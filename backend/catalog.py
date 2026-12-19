import ctypes
import json
import logging
import os
from collections import defaultdict
from pathlib import Path
from threading import Condition, Event, Thread

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import ignore
from .db import cached_aggregate, database, disk_lock, now, root
from .media import counts, pending_changed
from .paths import SCANNABLE_MEDIA_EXTS, checked, identity, stat_identity
from .moves import busy, reserved_paths
from .playback import activity
from .scheduler import Scheduler, SCAN

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)


def path_fields(rel):
    return rel, rel.rpartition("/")[0], Path(rel).name, Path(rel).suffix.lower()


SYSTEM_DIRS = {"$recycle.bin", "system volume information"}


class ScanStopped(Exception):
    """A partial walk must never publish or mark a root offline."""


def check_stop(stop):
    if stop is not None and stop.is_set():
        raise ScanStopped


class ScanSignal:
    """Cooperate only during the walk and verification, away from writer locks."""
    def __init__(self, stop, scheduler, rid):
        self.stop = stop
        self.scheduler = scheduler
        self.rid = rid

    def is_set(self):
        return self.stop.is_set()

    def wait(self, timeout=None):
        return self.stop.wait(timeout)

    def checkpoint(self):
        if not self.scheduler.wait(SCAN, self.rid, self.stop):
            raise ScanStopped


def collect(base, stop=None, manual=None):
    dirs, files = {}, {}
    skipped = 0
    samples = []

    def skip(path, reason):
        nonlocal skipped
        skipped += 1
        if len(samples) < 20:
            samples.append(f"{path.relative_to(base).as_posix()} · {reason}")
        elif reason == "忽略规则" and not any(s.endswith(" · 忽略规则") for s in samples):
            samples[-1] = f"{path.relative_to(base).as_posix()} · {reason}"

    def yield_to_playback():
        if isinstance(stop, ScanSignal):
            stop.checkpoint()
        if manual is not None and not manual.is_set() and activity.active():
            manual.wait(0.025)
            check_stop(stop)

    for index, (directory, children, names, rules) in enumerate(ignore.walk(base)):
        check_stop(stop)
        if index % 32 == 0:
            yield_to_playback()
        kept = []
        for n in children:
            check_stop(stop)
            if n.startswith(".") or n.casefold() in SYSTEM_DIRS:
                skip(directory / n, "隐藏或系统目录")
                continue
            child = directory / n
            if child.is_symlink() or child.is_junction():
                skip(child, "目录链接")
                continue
            if ignore.ignored(child, rules, directory=True):
                skip(child, "忽略规则")
                continue
            kept.append(n)
        children[:] = kept
        dirs[directory.relative_to(base).as_posix() if directory != base else ""] = (
            directory.stat().st_mtime_ns
        )
        for number, name in enumerate(names):
            check_stop(stop)
            if number and number % 256 == 0:
                yield_to_playback()
            p = directory / name
            if name in ignore.SOURCES:
                continue
            if ignore.ignored(p, rules):
                skip(p, "忽略规则")
                continue
            if name.startswith(".") or p.suffix.lower() not in SCANNABLE_MEDIA_EXTS:
                skip(p, "隐藏文件" if name.startswith(".") else "格式未支持")
                continue
            if p.is_symlink():
                skip(p, "文件链接")
                continue
            stat = p.stat()
            ident = stat_identity(stat)
            rel = p.relative_to(base).as_posix()
            files[rel.casefold()] = (*path_fields(rel), ident, stat.st_size, stat.st_mtime, stat.st_mtime_ns)
    return dirs, files, skipped, samples


def structure(db, rid):
    # Ignore background probes, playback and user edits while detecting changes
    # from rename, move, trash, restore, mkdir and concurrent scan publication.
    r = root(db, rid)
    videos = db.execute(
        """SELECT id,rel_path,status,file_identity,size_bytes,mtime
        FROM videos WHERE root_id=? ORDER BY id""",
        (rid,),
    ).fetchall()
    folders = db.execute("SELECT path FROM folders WHERE root_id=? ORDER BY path", (rid,)).fetchall()
    return (
        r["path"],
        r["storage_identity"],
        r["is_configured"],
        r["last_scanned_at"],
        videos,
        folders,
        reserved_paths(db, rid),
    )


def still_current(base, dirs, files, frozen, stop=None):
    # The filesystem is also editable outside this process. Keep the slow
    # second stat pass outside the file-operation lock.
    for index, (key, entry) in enumerate(files.items()):
        check_stop(stop)
        if index % 256 == 0 and isinstance(stop, ScanSignal):
            stop.checkpoint()
        if key not in frozen:
            try:
                st = (base / entry[0]).stat()
            except FileNotFoundError:
                return False
            if (stat_identity(st), st.st_size, st.st_mtime, st.st_mtime_ns) != entry[4:]:
                return False
    try:
        for rel, stamp in dirs.items():
            check_stop(stop)
            if (base / rel).stat().st_mtime_ns != stamp:
                return False
        return True
    except FileNotFoundError:
        return False


def finish_scan(db, r, summary, error=None):
    success = r["last_scanned_at"] if error else now()
    summary.update(last_success=success, status="failed" if error else "success")
    if error:
        summary["samples"] = [error, *summary["samples"][:19]]
    db.execute(
        """UPDATE roots SET last_scanned_at=?,is_available=?,error=?,last_scan_summary=? WHERE id=?""",
        (success, not error, error, json.dumps(summary, ensure_ascii=False), r["id"]),
    )


def empty_summary():
    return dict(added=0, updated=0, moved=0, reappeared=0, missing=0, skipped=0, samples=[])


def scan_once(rid, stop=None, manual=None):
    check_stop(stop)
    with disk_lock, database() as db:
        r = root(db, rid)
        if not r["is_configured"]:
            return True
        before = structure(db, rid)
    summary = empty_summary()
    error = None
    try:
        base = checked(r)
        dirs, files, summary["skipped"], summary["samples"] = (
            collect(base, stop, manual) if stop else collect(base)
        )
        verified = verify_copies(r, before[4], files, stop)
        if not still_current(base, dirs, files, before[-1], stop):
            return False
    except (OSError, HTTPException) as exc:
        error = str(exc) or type(exc).__name__
    with disk_lock, database() as db:
        check_stop(stop)
        db.execute("BEGIN IMMEDIATE")
        if structure(db, rid) != before:
            return False
        try:
            checked(r)
        except (OSError, HTTPException) as exc:
            error = str(exc) or type(exc).__name__
        if not error:
            publish(db, rid, before[-1], dirs, files, summary, verified, stop)
        finish_scan(db, r, summary, error)
        check_stop(stop)
    if not error:
        pending_changed.set()
    return True


def synchronize(rid, stop=None, manual=None):
    # Retry a conflict immediately. Return False on sustained churn so Scans
    # can put this root behind other queued roots without spinning under lock.
    return scan_once(rid, stop, manual) or scan_once(rid, stop, manual)


def verify_copies(directory, previous, files, stop):
    # Sample only possible copies, outside the writer transaction and disk lock.
    from .duplicates import ALGORITHM, hash_file

    active = {row["rel_path"].casefold(): row for row in previous if row["status"] == "active"}
    missing = defaultdict(list)
    for key, row in active.items():
        if key not in files:
            missing[key.rpartition("/")[2], row["size_bytes"]].append(row)
    verified = set()
    if not missing:
        return verified
    with database() as db:
        for key, entry in files.items():
            check_stop(stop)
            candidates = missing.get((entry[2].casefold(), entry[5]), ())
            if key in active or len(candidates) != 1 or candidates[0]["file_identity"] == entry[4]:
                continue
            old = candidates[0]
            cached = db.execute("""SELECT partial_sha256 FROM video_hashes WHERE video_id=?
                AND algo_version=? AND file_identity=? AND source_size=?""",
                (old["id"], ALGORITHM, old["file_identity"], entry[5])).fetchone()
            if cached and cached[0]:
                try:
                    with checked(directory, entry[0]).open("rb") as stream:
                        digest = hash_file(stream, entry[5], True, lambda: check_stop(stop))
                    if digest == cached[0]:
                        verified.add((old["id"], key))
                except (OSError, HTTPException):
                    continue
    return verified


def publish(db, rid, frozen, dirs, files, summary, verified, stop=None):
    for key in frozen:
        if files.pop(key, None):
            summary["skipped"] += 1
            if len(summary["samples"]) < 20:
                summary["samples"].append(key + " · 移动保留路径")
    rows = db.execute(
        """SELECT id,rel_path,folder_rel_path,filename,ext,file_identity,
                        size_bytes,mtime,status,thumb_status,
                        (SELECT source_mtime_ns FROM video_sprites
                         WHERE video_id=videos.id AND video_sprites.status='ready') AS sprite_mtime
                        FROM videos
                        WHERE root_id=? AND status!='trashed' ORDER BY id DESC""",
        (rid,),
    )
    existing = {}
    missing = {}
    for row in rows:
        check_stop(stop)
        key = row["rel_path"].casefold()
        if key in frozen:
            continue
        if row["status"] == "active":
            existing[key] = row
        elif key in files and files[key][4] == row["file_identity"]:
            missing.setdefault(key, row)
    old, new = defaultdict(list), defaultdict(list)
    for key, row in existing.items():
        if key not in files and row["status"] == "active":
            old[row["filename"].casefold(), row["size_bytes"]].append(row)
    for key, entry in files.items():
        if key not in existing:
            new[entry[2].casefold(), entry[5]].append(key)
    for signature, candidates in old.items():
        check_stop(stop)
        if (len(candidates) == 1 and len(new[signature]) == 1 and
                (candidates[0]["file_identity"] == files[new[signature][0]][4] or
                 (candidates[0]["id"], new[signature][0]) in verified)):
            summary["moved"] += 1
            existing[new[signature][0]] = candidates[0]
        else:
            summary["missing"] += len(candidates)
            db.executemany("UPDATE videos SET status='missing' WHERE id=?", [(v["id"],) for v in candidates])
    for key, snapshot in files.items():
        check_stop(stop)
        entry, mtime_ns = snapshot[:-1], snapshot[-1]
        row = existing.get(key)
        # A unique move in this scan takes priority over an older occupant.
        if row is None and (entry[2].casefold(), entry[5]) not in old:
            row = missing.get(key)
        if row is not None and row["sprite_mtime"] not in (None, mtime_ns):
            # A float mtime may round two distinct Windows timestamps to the same value.
            db.execute("""UPDATE video_sprites SET status='pending',retries=0,error=''
                WHERE video_id=?""", (row["id"],))
        if row is None:
            summary["added"] += 1
            db.execute(
                """INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
                       size_bytes,mtime,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (rid, *entry, now(), now()),
            )
        elif (
            entry
            != tuple(
                row[f]
                for f in (
                    "rel_path",
                    "folder_rel_path",
                    "filename",
                    "ext",
                    "file_identity",
                    "size_bytes",
                    "mtime",
                )
            )
            or row["status"] != "active"
        ):
            summary["updated"] += 1
            summary["reappeared"] += int(row["status"] == "missing")
            changed = entry[4:] != (row["file_identity"], row["size_bytes"], row["mtime"])
            if changed:
                db.execute(
                    """UPDATE videos SET duration_sec=NULL,width=NULL,height=NULL,video_codec=NULL,
                           audio_codec=NULL,cover_time_sec=NULL,cover_error=NULL WHERE id=?""",
                    (row["id"],),
                )
            db.execute(
                """UPDATE videos SET rel_path=?,folder_rel_path=?,filename=?,ext=?,file_identity=?,
                       size_bytes=?,mtime=?,status='active',thumb_status=?,updated_at=? WHERE id=?""",
                (*entry, "pending" if changed else row["thumb_status"], now(), row["id"]),
            )
    previous_dirs = {row[0] for row in db.execute("SELECT path FROM folders WHERE root_id=?", (rid,))}
    # A reserved file may live below a temporarily missing folder.
    # Keep that branch navigable while recovery owns the index entry.
    indexed_dirs = set(dirs)
    for (folder,) in db.execute(
        "SELECT DISTINCT folder_rel_path FROM videos WHERE root_id=? AND status='active'", (rid,)
    ):
        if folder:
            indexed_dirs.update(p.as_posix() for p in (Path(folder), *Path(folder).parents) if p.parts)
    db.executemany(
        "DELETE FROM folders WHERE root_id=? AND path=?", [(rid, d) for d in previous_dirs - indexed_dirs]
    )
    db.executemany("INSERT INTO folders VALUES(?,?)", [(rid, d) for d in indexed_dirs - previous_dirs])


class Scans:
    def __init__(self, scheduler=None):
        self.scheduler = scheduler or Scheduler()
        self.running = None
        self.dirty = False
        self.stop = Event()
        self.interrupt = Event()
        self.completed = self.total = 0
        self.cancelled = False
        # Insertion order is the queue, including the currently running root.
        self.pending = {}
        self.lock = Condition()
        self.thread = Thread(target=self.work, daemon=True)
        self.thread.start()

    def add(self, rid, *, automatic=False, changed=False):
        with self.lock:
            if self.stop.is_set():
                return
            if not self.pending:
                self.completed = self.total = 0
                self.cancelled = False
            if (changed or not automatic) and self.running == rid and not self.interrupt.is_set():
                self.dirty = True
            if rid not in self.pending:
                self.pending[rid] = Event()
                self.total += 1
                self.lock.notify()
            # A manual request also promotes an already running startup scan.
            if not automatic:
                self.pending[rid].set()

    def cancel(self):
        with self.lock:
            if self.pending:
                self.cancelled = True
                self.interrupt.set()
                self.pending.clear()
            return {"cancelled": self.cancelled, "running": self.running is not None}

    def snapshot(self):
        with self.lock:
            ids = set(self.pending)
            if self.running is not None:
                ids.add(self.running)
            return dict(scanning=sorted(ids), cancelled=self.cancelled,
                        done=self.completed, total=self.total)

    def work(self):
        while True:
            with self.lock:
                self.lock.wait_for(lambda: self.pending or self.stop.is_set())
                if self.stop.is_set():
                    return
                rid, manual = next(iter(self.pending.items()))
                self.running = rid
                self.interrupt = Event()
            retry = False
            try:
                with self.scheduler.claim(SCAN, rid):
                    signal = ScanSignal(self.interrupt, self.scheduler, rid)
                    signal.checkpoint()
                    log.info("开始扫描目录 #%s", rid)
                    retry = synchronize(rid, signal, manual) is False
                    if not retry:
                        log.info("目录 #%s 扫描结束", rid)
            except ScanStopped:
                log.info("目录 #%s 扫描已取消", rid)
            except Exception as exc:
                log.exception("目录 #%s 扫描失败", rid)
                with disk_lock, database() as db:
                    finish_scan(db, root(db, rid), empty_summary(), str(exc) or type(exc).__name__)
            finally:
                with self.lock:
                    retry = retry or self.dirty
                    self.running, self.dirty = None, False
                    # A fresh request can arrive while a cancelled walk unwinds.
                    if self.pending.get(rid) is manual:
                        del self.pending[rid]
                        if retry and not self.stop.is_set():
                            self.pending[rid] = manual
                        else:
                            self.completed += 1

    def wake_for_stop(self):
        with self.lock:
            self.interrupt.set()
            self.lock.notify()

    def close(self):
        self.stop.set()
        self.wake_for_stop()
        self.thread.join()
        with self.lock:
            self.pending.clear()


class BrowseInput(BaseModel):
    path: str = ""


class RootInput(BaseModel):
    path: str
    name: str = ""
    storage_identity: str | None = None


class Name(BaseModel):
    name: str


class Scan(BaseModel):
    root_id: int | None = None


@router.get("/roots")
def roots():
    with database() as db:
        return [
            {**r, "last_scan_summary": json.loads(r["last_scan_summary"] or "null")}
            for r in db.execute("SELECT * FROM roots WHERE is_configured ORDER BY id")
        ]


def local_drives():
    # Fixed and removable Windows volumes. Avoid connecting to network shares.
    return [drive for drive in os.listdrives() if ctypes.windll.kernel32.GetDriveTypeW(drive) in (2, 3)]


def host_folder(value):
    path = Path(value)
    if not path.is_absolute() or path.anchor.upper() not in local_drives():
        raise HTTPException(400, "请选择主机本地磁盘上的绝对目录路径")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        if part.casefold() in SYSTEM_DIRS or part.casefold() == ".trash" or part == "..":
            raise HTTPException(400, "无法选择系统保留目录、回收站或上级路径")
        if part.endswith((" ", ".")) or os.path.isreserved(part):
            raise HTTPException(400, "目录名称无效")
        current /= part
        if current.is_symlink() or current.is_junction():
            raise HTTPException(400, "请选择实际目录，路径中不能含链接或目录联接")
    if not path.is_dir():
        raise HTTPException(404, "文件夹不存在或磁盘已离线")
    if path.resolve(strict=True) != path:
        raise HTTPException(400, "请选择文件夹的实际路径")
    return path


@router.post("/roots/browse")
def browse_folders(body: BrowseInput):
    if not body.path:
        return {
            "path": "",
            "parent": None,
            "folders": [{"name": drive, "path": drive} for drive in local_drives()],
        }
    path = host_folder(body.path)
    before = identity(path)
    folders = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith(".") or entry.name.casefold() in SYSTEM_DIRS:
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                        folders.append({"name": entry.name, "path": entry.path})
                except OSError:
                    continue
    except PermissionError as exc:
        raise HTTPException(403, "主机没有读取此文件夹的权限") from exc
    if identity(path) != before:
        raise HTTPException(409, "文件夹已变更，请重新选择")
    folders.sort(key=lambda item: item["name"].casefold())
    return {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else "",
        "storage_identity": before,
        "folders": folders,
    }


@router.post("/roots")
def add_root(body: RootInput, request: Request):
    with disk_lock, database() as db:
        p = host_folder(body.path)
        ident = identity(p)
        if body.storage_identity is not None and body.storage_identity != ident:
            raise HTTPException(409, "文件夹或磁盘已更换，请重新选择")
        for row in db.execute("SELECT path FROM roots WHERE is_configured"):
            other = Path(row[0])
            if other.is_relative_to(p) or p.is_relative_to(other):
                raise HTTPException(409, "与已配置目录重叠")
        rid = db.execute(
            """INSERT INTO roots(name,path,storage_identity,created_at) VALUES(?,?,?,?)
            ON CONFLICT(storage_identity) DO UPDATE SET name=excluded.name,path=excluded.path,
            is_available=1,is_configured=1 RETURNING id""",
            (body.name.strip() or p.name or str(p), str(p), ident, now()),
        ).fetchone()[0]
    request.app.state.scans.add(rid)
    return {"id": rid}


@router.patch("/roots/{rid}")
def alias(rid: int, body: Name):
    if not body.name.strip():
        raise HTTPException(400, "别名不能为空")
    with database() as db:
        root(db, rid)
        db.execute("UPDATE roots SET name=? WHERE id=?", (body.name.strip(), rid))
    return {"ok": True}


@router.delete("/roots/{rid}")
def detach(rid: int):
    with disk_lock, database() as db:
        root(db, rid)
        if busy(db, rid):
            raise HTTPException(409, "有未完成的文件操作，请先恢复")
        db.execute("UPDATE roots SET is_configured=0 WHERE id=?", (rid,))
    return {"ok": True}


@router.post("/scan")
def scan(request: Request, body: Scan = Scan()):
    ids = [r["id"] for r in roots()]
    if body.root_id is not None:
        if body.root_id not in ids:
            raise HTTPException(404, "根目录未配置")
        ids = [body.root_id]
    for rid in ids:
        request.app.state.scans.add(rid)
    return {"scheduled": len(ids)}


@router.post("/scan/cancel")
def cancel_scan(request: Request):
    return request.app.state.scans.cancel()


@router.get("/scan/status")
def status(request: Request):
    scan_state = request.app.state.scans.snapshot()
    pending = scan_state["scanning"]
    with database() as db:
        db.execute("BEGIN")
        entries = db.execute(
            "SELECT id,name,last_scanned_at,error FROM roots WHERE is_configured ORDER BY id"
        ).fetchall()
        totals = counts(db)
        structural, playlists = db.execute("SELECT structural,playlist_revision FROM change_state").fetchone()
        revision = db.execute("SELECT value FROM library_revision WHERE id=1").fetchone()[0]
        moves = [
            dict(row)
            for row in db.execute(
                "SELECT token,vid,src_rel,dst_rel,phase,error FROM moves WHERE phase!='done'"
            )
        ]
        recovery_errors = [
            f"{kind} · {path} · {reason}" for kind, path, reason in db.execute("""
                SELECT '查重回滚',orig_path,error FROM duplicate_cleanup_log
                WHERE state='pending' AND error IS NOT NULL
                UNION ALL SELECT '文件恢复',src_rel,error FROM file_intents WHERE error IS NOT NULL""")
        ]
        error = None
        if totals.get("failed"):
            error = db.execute("SELECT value FROM settings WHERE key='media_error'").fetchone()
    return {
        "revision": revision,
        "structural_revision": structural,
        "playlist_revision": playlists,
        "scanning": pending,
        "cancelled": scan_state["cancelled"],
        "moves": moves,
        "last_scan": [r["last_scanned_at"] for r in entries],
        "scanning_names": [r["name"] for r in entries if r["id"] in pending],
        "pending": totals.get("pending", 0),
        "failed": totals.get("failed", 0),
        "media_error": error[0] if error else None,
        "errors": [r["error"] for r in entries if r["error"]] + recovery_errors + ([error[0]] if error else []),
    }


@router.get("/folders/tree")
def tree():
    with database() as db:
        db.execute("BEGIN")
        trees = cached_aggregate(db, "tree", _trees)
        # Summaries and timestamps may change without a structural edit.
        return [{**r, **trees[r["id"]]} for r in db.execute(
            "SELECT * FROM roots WHERE is_configured ORDER BY id")]


def _trees(db):
    trees = {}
    for r in db.execute("SELECT * FROM roots WHERE is_configured ORDER BY id"):
        counts = dict(
            db.execute(
                "SELECT folder_rel_path,count(*) FROM videos WHERE root_id=? AND status='active' GROUP BY folder_rel_path",
                (r["id"],),
            )
        )
        nodes = {"": {"path": "", "name": r["name"], "count": counts.get("", 0), "children": []}}
        for (folder,) in db.execute(
            "SELECT path FROM folders WHERE root_id=? AND path!='' ORDER BY path", (r["id"],)
        ):
            n = {
                "path": folder,
                "name": Path(folder).name,
                "count": counts.get(folder, 0),
                "children": [],
            }
            nodes[folder] = n
            nodes[folder.rpartition("/")[0]]["children"].append(n)
        for path in reversed(nodes):
            if path:
                nodes[path.rpartition("/")[0]]["count"] += nodes[path]["count"]
        trees[r["id"]] = nodes[""]
    return trees
