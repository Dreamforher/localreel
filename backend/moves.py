"""Durable cross-volume moves. Paths and file identities are revalidated on replay."""
import ctypes
from ctypes import wintypes
import hashlib
import logging
import msvcrt
import os
from contextlib import contextmanager
from pathlib import Path
from threading import Condition, Event, Thread
import uuid
from time import monotonic

from fastapi import APIRouter, HTTPException

from .db import database,disk_lock,root,video,now
from .paths import checked,identity
from .scheduler import RECOVERY, Scheduler

router=APIRouter(prefix="/api")

win=ctypes.WinDLL("kernel32",use_last_error=True)
win.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
win.CreateFileW.restype=wintypes.HANDLE
win.SetFileInformationByHandle.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD]
win.CloseHandle.argtypes=[wintypes.HANDLE]
win.FlushFileBuffers.argtypes=[wintypes.HANDLE]


@contextmanager
def held(path,deletable=False,writable=False):
    # Allow concurrent readers, deny competing writers/renames during verification.
    access = 0x80000000 | (0x10000 if deletable else 0) | (0x40000000 if writable else 0)
    handle=win.CreateFileW(str(path),access,1,None,3,0,None)
    if handle==ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd=msvcrt.open_osfhandle(handle,os.O_RDONLY|os.O_BINARY)
    except BaseException:
        win.CloseHandle(handle)
        raise
    with os.fdopen(fd,"rb") as file:
        yield file


def handle_id(file):
    s=os.fstat(file.fileno())
    return f"{s.st_dev:x}/{s.st_ino:x}"


class DigestStopped(Exception):
    pass


def digest(file, cancel_requested=None, stop=None):
    file.seek(0)
    checksum = hashlib.sha256()
    while not _interrupted(cancel_requested, stop):
        chunk = file.read(1024 * 1024)
        if not chunk:
            return checksum.hexdigest()
        checksum.update(chunk)
        checkpoint("digesting")
    raise DigestStopped


def discard(file):
    flag=ctypes.c_ubyte(1)
    if not win.SetFileInformationByHandle(msvcrt.get_osfhandle(file.fileno()),4,ctypes.byref(flag),ctypes.sizeof(flag)):
        raise ctypes.WinError(ctypes.get_last_error())


def publish(file, destination):
    """Rename this verified open file, failing if the final name is taken."""
    class RenameInfo(ctypes.Structure):
        _fields_ = [("replace", wintypes.BOOLEAN), ("root", wintypes.HANDLE),
                    ("name_bytes", wintypes.DWORD), ("name", ctypes.c_wchar * 1)]

    name = str(destination).encode("utf-16-le")
    # FileNameLength excludes the terminator; the Win32 path conversion also
    # needs the trailing NUL in addressable, zero-initialized memory.
    size = max(ctypes.sizeof(RenameInfo), RenameInfo.name.offset + len(name) + ctypes.sizeof(ctypes.c_wchar))
    buffer = ctypes.create_string_buffer(size)
    info = RenameInfo.from_buffer(buffer)
    info.name_bytes = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.name.offset, name, len(name))
    handle = msvcrt.get_osfhandle(file.fileno())
    if not win.SetFileInformationByHandle(handle, 3, buffer, size):
        raise ctypes.WinError(ctypes.get_last_error())
    if not win.FlushFileBuffers(handle):
        raise ctypes.WinError(ctypes.get_last_error())


def require(condition,message):
    if not condition:
        raise HTTPException(409,message)


def checkpoint(stage):
    """Test instrumentation uses this boundary to kill a separate worker process."""


def busy(db,rid):
    return db.execute("""SELECT 1 FROM moves WHERE phase!='done' AND (src_root=? OR dst_root=?)
        UNION ALL SELECT 1 FROM file_intents WHERE src_root=? OR dst_root=?
        UNION ALL SELECT 1 FROM duplicate_cleanup_log WHERE state='pending' AND root_id=?""",
        (rid,) * 5).fetchone()


def reserved_paths(db, rid):
    """Both old and new locations remain reserved until cleanup is durable."""
    rows = db.execute("""SELECT src_rel FROM moves WHERE phase!='done' AND src_root=?
                         UNION ALL SELECT dst_rel FROM moves WHERE phase!='done' AND dst_root=?
                         UNION ALL SELECT src_rel FROM file_intents WHERE src_root=?
                         UNION ALL SELECT dst_rel FROM file_intents WHERE dst_root=?
                         UNION ALL SELECT orig_path FROM duplicate_cleanup_log
                             WHERE state='pending' AND root_id=?""",
                      (rid,) * 5)
    return {row[0].casefold() for row in rows}


def active_at(db, rid, rel, exclude):
    return db.execute("""SELECT id,file_identity FROM videos WHERE root_id=?
        AND fold(rel_path)=fold(?) AND status='active' AND id!=?""", (rid, rel, exclude)).fetchone()


def schedule(db,v,r,rel,src,dst):
    require(not dst.exists(),"目标已有同名文件")
    require(not active_at(db, r["id"], rel, v["id"]), "目标已有活动索引，请先重新扫描目标目录")
    require(rel.casefold() not in reserved_paths(db, r["id"]), "目标位置已有未完成的文件操作")
    token=uuid.uuid4().hex
    stat=src.stat()
    db.execute("""INSERT INTO moves(token,vid,src_root,src_rel,src_id,size,mtime_ns,dst_root,dst_rel,phase)
        VALUES(?,?,?,?,?,?,?,?,?,'new')""",(token,v["id"],v["root_id"],v["rel_path"],v["file_identity"],stat.st_size,stat.st_mtime_ns,r["id"],rel))
    return {"operation":token,"message":"已安排跨盘移动，进度可在设置中查看"}


def mark(db,token,phase,**fields):
    values={"phase":phase,"error":None,**fields}
    assignments=",".join(k+"=?" for k in values)
    db.execute("UPDATE moves SET "+assignments+" WHERE token=?",(*values.values(),token))
    db.commit()
    checkpoint(phase)


def _interrupted(cancel_requested, stop):
    return ((cancel_requested is not None and cancel_requested.is_set()) or
            (stop is not None and stop.is_set()))


def advance(db, job, cancel_requested=None, stop=None):
    from .catalog import path_fields
    from .files import parents
    key=job["token"]
    origin,target=root(db,job["src_root"]),root(db,job["dst_root"])
    src=checked(origin,job["src_rel"])
    dst=checked(target,job["dst_rel"])
    alias=db.execute("SELECT nonce FROM move_stage_names WHERE token=?",(key,)).fetchone()
    tmp=dst.with_name(".rasbora-"+(alias[0] if alias else key)+".part")
    require(not tmp.is_symlink() and not tmp.is_junction(),"临时路径身份冲突")
    phase=job["phase"]
    if phase=="new":
        require(not dst.exists(),"目标位置被占用")
        # An orphan empty file from a crash before its ID was persisted is left untouched.
        if tmp.exists():
            db.execute("INSERT OR REPLACE INTO move_stage_names VALUES(?,?)",(key,uuid.uuid4().hex))
            db.commit()
        else:
            with tmp.open("xb") as out:
                temp_id=handle_id(out)
                mark(db,key,"copy",temp_id=temp_id)
        return
    if phase=="copy":
        require(tmp.is_file() and identity(tmp)==job["temp_id"],"复制临时文件身份冲突")
        require(not dst.exists(),"目标位置被占用")
        with held(src) as inp:
            stat=os.fstat(inp.fileno())
            require(handle_id(inp)==job["src_id"] and (stat.st_size,stat.st_mtime_ns)==(job["size"],job["mtime_ns"]),"源文件已改变")
            with tmp.open("r+b") as out:
                require(handle_id(out)==job["temp_id"],"临时文件已被替换")
                out.truncate(0)
                checksum=hashlib.sha256()
                while chunk:=inp.read(1024*1024):
                    out.write(chunk)
                    checksum.update(chunk)
                    checkpoint("copying")
                    if _interrupted(cancel_requested, stop):
                        return
                out.flush()
                os.fsync(out.fileno())
                require(os.fstat(out.fileno()).st_size==job["size"],"复制大小校验失败")
        mark(db,key,"verified",checksum=checksum.hexdigest())
        return
    if phase=="verified":
        def index_target(target_file):
            # Older builds could reserve a missing file still indexed as
            # active. Only retire that row after both physical copies match.
            occupant = active_at(db, target["id"], job["dst_rel"], job["vid"])
            if occupant:
                with held(src) as original:
                    require(handle_id(original) == job["src_id"] and
                            digest(original, cancel_requested, stop) == job["checksum"],
                            "源文件冲突，保留旧索引和两端文件")
            stat = os.fstat(target_file.fileno())
            with disk_lock:
                db.execute("BEGIN IMMEDIATE")
                require(occupant == active_at(db, target["id"], job["dst_rel"], job["vid"]),
                        "目标索引已变化，保留现场")
                if occupant:
                    require(occupant["file_identity"] != job["temp_id"] and
                            not db.execute("SELECT 1 FROM moves WHERE vid=? AND phase!='done'",
                                           (occupant["id"],)).fetchone(),
                            "目标已关联其他影片，保留现场")
                    db.execute("UPDATE videos SET status='missing' WHERE id=?", (occupant["id"],))
                v=video(db,job["vid"])
                require(v["root_id"] == origin["id"] and v["rel_path"] == job["src_rel"]
                        and v["status"] == "active" and v["file_identity"] == job["src_id"],
                        "影片索引已变化")
                db.execute("""UPDATE videos SET root_id=?,rel_path=?,folder_rel_path=?,filename=?,ext=?,
                    file_identity=?,size_bytes=?,mtime=?,updated_at=? WHERE id=?""",
                    (target["id"],*path_fields(job["dst_rel"]),job["temp_id"],stat.st_size,stat.st_mtime,now(),job["vid"]))
                parents(db,target["id"],job["dst_rel"].rpartition("/")[0])
                mark(db,key,"indexed")
        if not dst.exists():
            require(tmp.is_file() and identity(tmp)==job["temp_id"],"完整副本缺失")
            with held(tmp,deletable=True,writable=True) as staged:
                require(handle_id(staged)==job["temp_id"] and digest(staged, cancel_requested, stop)==job["checksum"],
                        "临时副本已改变，保留源文件")
                if _interrupted(cancel_requested, stop):
                    return
                publish(staged,dst)
                checkpoint("published")
                if _interrupted(cancel_requested, stop):
                    return
                index_target(staged)
                # Keep the very same verified handle through cleanup. Replays of
                # indexed jobs always reopen and hash the destination from scratch.
                src = checked(origin, job["src_rel"])
                require(identity(checked(target, job["dst_rel"])) == job["temp_id"], "目标文件冲突")
                finish_indexed(db, job, src, cancel_requested, stop)
        else:
            checkpoint("published")
            with held(dst) as target_file:
                require(handle_id(target_file)==job["temp_id"] and digest(target_file, cancel_requested, stop)==job["checksum"],"目标文件冲突")
                index_target(target_file)
        return
    if phase=="indexed":
        with held(dst) as target_file:
            require(handle_id(target_file)==job["temp_id"] and digest(target_file, cancel_requested, stop)==job["checksum"],"目标已改变，保留源文件")
            finish_indexed(db, job, src, cancel_requested, stop)


def finish_indexed(db, job, src, cancel_requested, stop):
    """Called only while the verified destination is held against writers and renames."""
    try:
        src.stat()
    except FileNotFoundError:
        pass
    else:
        with held(src,True) as original:
            require(handle_id(original)==job["src_id"] and digest(original, cancel_requested, stop)==job["checksum"],"源文件已改变，保留现场")
            discard(original)
    checkpoint("cleaned")
    mark(db,job["token"],"done")


_active_moves: dict[str, Event | None] = {}
_claims = Condition()


@contextmanager
def claim_move(token, *, cancelling=False):
    # Serialise recovery and cancellation for this token only. Long copies
    # must not hold disk_lock and stall all unrelated file operations.
    signal = None if cancelling else Event()
    with _claims:
        if cancelling and _active_moves.get(token) is not None:
            _active_moves[token].set()
            _claims.notify_all()
            _claims.wait_for(lambda: token not in _active_moves, timeout=5)
        require(token not in _active_moves, "正在处理该移动任务，请稍后重试")
        _active_moves[token] = signal
    try:
        yield signal
    finally:
        with _claims:
            del _active_moves[token]
            _claims.notify_all()


def recover(token, stop=None, scans=None):
    with claim_move(token) as cancel_requested, database() as db:
        while not _interrupted(cancel_requested, stop):
            job=db.execute("SELECT * FROM moves WHERE token=?",(token,)).fetchone()
            if job is None:
                return True
            if job["phase"]=="done":
                if scans is not None:
                    scans.scheduler.rescan(scans, job["src_root"], job["dst_root"])
                    return True
                # Synchronous replay without a running service (maintenance/tests).
                from .catalog import ScanStopped, synchronize
                try:
                    for rid in (job["src_root"],job["dst_root"]):
                        if _interrupted(cancel_requested, stop):
                            return False
                        if synchronize(rid, stop) is False:
                            return False
                except ScanStopped:
                    return False
                return True
            try:
                advance(db, job, cancel_requested, stop=stop)
            except DigestStopped:
                return False
            except Exception as exc:
                db.rollback()
                message=exc.detail if isinstance(exc,HTTPException) else str(exc)
                db.execute("UPDATE moves SET error=? WHERE token=?",(message,token))
                return False
        return False


class Recovery:
    def __init__(self, scans=None):
        self.scans = scans
        self.scheduler = scans.scheduler if scans else Scheduler()
        self.stop=Event()
        self.thread=Thread(target=self.work,daemon=True)
        self.thread.start()

    def work(self):
        from . import duplicates, files
        retries = {}
        while not self.stop.is_set():
            try:
                with database() as db:
                    tokens = {r[0]: tuple(r)[1:] for r in db.execute(
                        "SELECT token,src_root,dst_root FROM moves WHERE phase!='done'")}
                    file_jobs = db.execute("SELECT src_root,dst_root FROM file_intents").fetchall()
                    cleanup = db.execute("SELECT root_id FROM duplicate_cleanup_log WHERE state='pending'").fetchall()
                if file_jobs:
                    with self.scheduler.claim(RECOVERY, *(rid for job in file_jobs for rid in job)):
                        files.recover()
                if cleanup:
                    with self.scheduler.claim(RECOVERY, *(job[0] for job in cleanup)):
                        duplicates.recover()
                for stale in retries.keys() - set(tokens):
                    del retries[stale]
                for token in tokens:
                    if self.stop.is_set():
                        return
                    deadline, delay = retries.get(token, (0, 1))
                    if monotonic() < deadline:
                        continue
                    with self.scheduler.claim(RECOVERY, *tokens[token]):
                        done = recover(token, stop=self.stop, scans=self.scans)
                    if done:
                        retries.pop(token, None)
                    else:
                        retries[token] = monotonic() + delay, min(60, delay * 2)
            except Exception:
                logging.getLogger(__name__).exception("读取或更新移动日志失败，将重新核对")
            self.stop.wait(1)

    def close(self):
        self.stop.set()
        self.thread.join()


@router.delete("/moves/{token}")
def cancel(token:str):
    with claim_move(token, cancelling=True), database() as db:
        job=db.execute("SELECT * FROM moves WHERE token=?",(token,)).fetchone()
        if job is None:
            raise HTTPException(404,"移动任务不存在")
        if job["phase"]=="done":
            raise HTTPException(409,"移动任务已完成")
        if job["phase"]=="indexed":
            raise HTTPException(409,"影片已切换至目标目录，无法取消，请等待清理完成")
        if job["temp_id"]:
            src = checked(root(db, job["src_root"]), job["src_rel"])
            dst = checked(root(db, job["dst_root"]), job["dst_rel"])
            require(src.is_file(), "原件缺失，已保留移动记录和副本")
            require(not dst.exists() or identity(dst) != job["temp_id"],
                    "目标已发布，请等待索引恢复")
            alias = db.execute("SELECT nonce FROM move_stage_names WHERE token=?", (token,)).fetchone()
            tmp = dst.with_name(".rasbora-" + (alias[0] if alias else token) + ".part")
            with held(src) as original:
                stat = os.fstat(original.fileno())
                require(handle_id(original) == job["src_id"] and
                        (stat.st_size, stat.st_mtime_ns) == (job["size"], job["mtime_ns"]),
                        "原件已改变，已保留移动记录和副本")
                if job["checksum"]:
                    require(digest(original) == job["checksum"], "原件内容已改变，已保留副本")
                require(not tmp.is_symlink() and not tmp.is_junction(), "临时路径身份冲突")
                if tmp.exists():
                    with held(tmp, deletable=True) as staged:
                        require(handle_id(staged) == job["temp_id"], "临时文件已被替换")
                        if job["checksum"]:
                            require(digest(staged) == job["checksum"], "临时副本已改变，保留现场")
                        discard(staged)
        db.execute("DELETE FROM move_stage_names WHERE token=?",(token,))
        db.execute("DELETE FROM moves WHERE token=?",(token,))
    return {"ok":True}
