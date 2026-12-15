import hmac
import json
import re
import stat
import logging
import os
import sqlite3
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .auth import require_host
from .catalog import Name,path_fields
from .db import database,disk_lock,now,root,video
from .paths import checked,component,identity,stat_identity
from .moves import active_at, held, publish, require, reserved_paths, schedule

router=APIRouter(prefix="/api")
log=logging.getLogger(__name__)


class Destination(BaseModel):
    root_id:int
    folder:str=""


class Folder(Destination):
    name:str


def parents(db,rid,relative):
    path=Path(relative)
    for p in [path,*path.parents]:
        db.execute("INSERT OR IGNORE INTO folders VALUES(?,?)",(rid,p.as_posix() if p.parts else ""))


@router.post("/folders")
def mkdir(body:Folder):
    with disk_lock,database() as db:
        r=root(db,body.root_id)
        name=component(body.name)
        rel="/".join(filter(None,[body.folder,name]))
        if rel.casefold() in reserved_paths(db, r["id"]):
            raise HTTPException(409,"目标位置有未完成的文件操作")
        checked(r,rel).mkdir()
        parents(db,body.root_id,rel)
    return {"folder":rel}


def rename_unique(src, dst, *, job=None):
    # Windows rename fails if the destination already exists.
    delays = iter((.15, .35))
    while True:
        if job is not None:
            require(matches(src, job), "源文件已改变")
        try:
            src.rename(dst)
            return
        except PermissionError as exc:
            # Antivirus and thumbnail readers may briefly deny a rename.
            code = getattr(exc, "winerror", None)
            delay = next(delays, None)
            if code not in (None, 5, 32) or delay is None:
                raise
            time.sleep(delay)


def move_subtitles(src, dst):
    from .playback import subtitle_suffix

    try:
        names = os.listdir(src.parent)
    except OSError:
        return
    for name in names:
        if not name.lower().endswith((".srt", ".vtt")):
            continue
        try:
            target = dst.with_name(dst.stem + subtitle_suffix(src, name))
            source = src.with_name(name)
            info = source.lstat()
            if (stat.S_ISREG(info.st_mode) and not source.is_symlink()
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and not os.path.lexists(target)):
                rename_unique(source, target)
        except (HTTPException, OSError, ValueError):
            continue


def finish(db, job):
    vid, rid, rel = job["vid"], job["dst_root"], job["dst_rel"]
    restoring = job["action"] == "restore"
    with db:
        db.execute("BEGIN IMMEDIATE")
        v = video(db, vid)
        require(v["root_id"] == job["src_root"] and v["file_identity"] == job["file_identity"]
                and v["status"] == ("trashed" if restoring else "active")
                and v["trash_rel_path" if restoring else "rel_path"] == job["src_rel"],
                "影片索引发生变化，已保留现场")
        if job["action"] == "trash":
            db.execute("""UPDATE videos SET status='trashed',trash_rel_path=?,deleted_at=?,updated_at=?
                          WHERE id=?""", (rel, now(), now(), vid))
        else:
            require(not active_at(db, rid, rel, vid), "目标索引冲突，已保留现场")
            db.execute("""UPDATE videos SET root_id=?,rel_path=?,folder_rel_path=?,filename=?,ext=?,
                status='active',trash_rel_path=NULL,deleted_at=NULL,updated_at=? WHERE id=?""",
                (rid, *path_fields(rel), now(), vid))
            parents(db, rid, rel.rpartition("/")[0])
        db.execute("DELETE FROM file_intents WHERE vid=?", (vid,))


def matches(path, job):
    try:
        st = path.stat()
        return (stat_identity(st), st.st_size, st.st_mtime_ns) == (
            job["file_identity"], job["size"], job["mtime_ns"])
    except FileNotFoundError:
        return False


def reconcile(db, job, rollback=False):
    if job["action"] == "duplicate_undo":
        # A batch commits every video and removes all reservations together.
        # Any surviving intent belongs to an uncommitted batch. Roll back only
        # this verified file, never complete an individual restore in isolation.
        row = video(db, job["vid"])
        require(row["status"] == "trashed" and row["root_id"] == job["src_root"] == job["dst_root"]
                and row["trash_rel_path"] == job["src_rel"] and row["rel_path"] == job["dst_rel"]
                and row["file_identity"] == job["file_identity"] and job["src_rel"].startswith(".trash/"),
                "撤销记录与影片索引冲突，已保留现场")
        directory = root(db, job["src_root"])
        trash = checked(directory, job["src_rel"], trash=True, configured=False)
        original = checked(directory, job["dst_rel"], configured=False)
        if not trash.exists():
            with held(original, deletable=True, writable=True) as file:
                stat = os.fstat(file.fileno())
                require((stat_identity(stat), stat.st_size, stat.st_mtime_ns) ==
                        (job["file_identity"], job["size"], job["mtime_ns"]) and matches(original, job),
                        "撤销回滚文件身份不符，已保留现场")
                publish(file, trash)
        require(matches(trash, job), "回收站副本已变化，已保留现场")
        with db:
            db.execute("DELETE FROM file_intents WHERE vid=?", (job["vid"],))
        return
    # An unfinished intent means the DB still points to the source. On
    # restart complete an already published rename, never repeat it blindly.
    src = checked(root(db, job["src_root"]), job["src_rel"],
                  trash=job["action"] == "restore", configured=False)
    dst = checked(root(db, job["dst_root"]), job["dst_rel"],
                  trash=job["action"] == "trash", configured=False)
    published = matches(dst, job)
    if src == dst:  # A case-only rename aliases the same Windows file.
        published = published and dst.name in os.listdir(dst.parent)
    elif published:
        require(not src.exists(), "原路径已被占用，已保留两端文件")
    if published:
        if not rollback:
            finish(db, job)
            return move_subtitles(src, dst)
        rename_unique(dst, src)
    require(matches(src, job), "无法确认原文件身份，已保留现场")
    with db:
        db.execute("DELETE FROM file_intents WHERE vid=?", (job["vid"],))


def recover():
    with disk_lock, database() as db:
        for job in db.execute("SELECT * FROM file_intents").fetchall():
            try:
                reconcile(db, job)
            except (HTTPException, OSError, sqlite3.Error) as exc:
                reason = getattr(exc, "detail", str(exc))
                if reason != job["error"]:
                    with db:
                        db.execute("UPDATE file_intents SET error=? WHERE vid=?", (reason, job["vid"]))


def relocate(vid,action,dest=None,stem=None):
    with disk_lock,database() as db:
        v=video(db,vid)
        restoring=action=="restore"
        deleting=action=="trash"
        if v["status"]!=("trashed" if restoring else "active"):
            raise HTTPException(409,"影片状态已改变，请刷新")
        origin=root(db,v["root_id"])
        if (v["trash_rel_path"] if restoring else v["rel_path"]).casefold() in reserved_paths(db, origin["id"]):
            raise HTTPException(409,"影片有未完成的文件操作")
        src=checked(origin,v["trash_rel_path"] if restoring else v["rel_path"],trash=restoring,configured=not restoring)
        if not src.is_file():
            raise HTTPException(404,"文件已被移走或清理")
        if identity(src)!=v["file_identity"]:
            raise HTTPException(409,"文件已被外部替换")
        target_root=origin
        if deleting:
            checked(origin,".trash",trash=True).mkdir(exist_ok=True)
            rel=".trash/"+uuid.uuid4().hex+v["ext"]
        elif restoring:
            rel=v["rel_path"]
            target=checked(origin,rel,configured=False)
            # Existing library roots may allow file creation but deny mkdir.
            if not target.parent.is_dir():
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                except FileExistsError as exc:
                    raise HTTPException(409, "还原目录与已有文件同名，请先移走该文件") from exc
            while target.exists():
                target=target.with_name(Path(v["filename"]).stem[:80]+"_restored_"+uuid.uuid4().hex[:12]+v["ext"])
            rel=target.relative_to(origin["path"]).as_posix()
        elif dest:
            target_root=root(db,dest.root_id)
            parent=checked(target_root,dest.folder)
            if not parent.is_dir():
                raise HTTPException(404,"目标目录不存在")
            rel=(parent/v["filename"]).relative_to(target_root["path"]).as_posix()
        else:
            if stem.casefold().endswith(src.suffix.casefold()):
                stem = stem[:-len(src.suffix)]
            rel=(src.parent/component(component(stem)+src.suffix)).relative_to(origin["path"]).as_posix()
        dst=checked(target_root,rel,trash=deleting,configured=not restoring)
        if rel.casefold() in reserved_paths(db, target_root["id"]):
            raise HTTPException(409,"目标位置有未完成的文件操作")
        if src==dst and str(src)==str(dst):
            return {"rel_path":rel}
        if dest and src.stat().st_dev!=dst.parent.stat().st_dev:
            return schedule(db,v,target_root,rel,src,dst)
        if src != dst and dst.exists():
            raise HTTPException(409, "目标已存在同名文件")
        if not deleting and active_at(db, target_root["id"], rel, vid):
            raise HTTPException(409, "目标已有活动索引，请先重新扫描目标目录")
        st = src.stat()
        with db:
            job = db.execute("""INSERT INTO file_intents
                (vid,action,src_root,src_rel,dst_root,dst_rel,file_identity,size,mtime_ns)
                VALUES(?,?,?,?,?,?,?,?,?) RETURNING *""", (
                vid, action, origin["id"], v["trash_rel_path"] if restoring else v["rel_path"],
                target_root["id"], rel, v["file_identity"], st.st_size, st.st_mtime_ns)).fetchone()
        try:
            rename_unique(src, dst, job=job)
            require(matches(dst, job), "目标文件身份冲突")
            finish(db, job)
        except Exception:
            try:
                reconcile(db, job, rollback=True)
            except (OSError, HTTPException, sqlite3.Error):
                log.exception("文件操作无法立即回滚，保留恢复记录 %s", vid)
            raise
        # A sidecar error must never roll back an already committed video.
        move_subtitles(src, dst)
    return {"rel_path":rel}


@router.post("/videos/{vid}/rename")
def rename(vid:int,body:Name):
    return relocate(vid,"rename",stem=body.name)


@router.post("/videos/{vid}/move")
def move(vid:int,body:Destination):
    return relocate(vid,"move",dest=body)


@router.delete("/videos/{vid}")
def remove(vid:int):
    return relocate(vid,"trash")


@router.get("/trash")
def trash():
    with database() as db:
        return [dict(r) for r in db.execute("""SELECT v.*,r.name root_name,is_available,is_configured FROM videos v
            JOIN roots r ON r.id=v.root_id WHERE status='trashed' ORDER BY deleted_at DESC""")]


@router.get("/trash/summary")
def trash_summary():
    with database() as db:
        return [dict(row) for row in db.execute("""
            SELECT v.root_id,r.path AS root_path,r.name AS root_name,r.is_configured,
                   count(*) AS count,sum(v.size_bytes) AS bytes
            FROM videos v JOIN roots r ON r.id=v.root_id
            WHERE v.status='trashed' GROUP BY v.root_id ORDER BY v.root_id""")]


@router.post("/trash/{vid}/restore")
def restore(vid:int):
    return relocate(vid,"restore")


class Purge(BaseModel):
    scope: Literal["all", "missing", "root", "single"] = "all"
    root_id: int | None = None
    video_id: int | None = None
    token: str
    confirm_text: str = ""


_preview_key = os.urandom(32)


def candidate(db, row):
    directory = root(db, row["root_id"])
    rel = row["trash_rel_path"] or ""
    require(directory["is_available"] and re.fullmatch(r"\.trash/[0-9a-f]{32}\.[a-zA-Z0-9]+", rel),
            "回收站路径异常或离线")
    path = checked(directory, rel, trash=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    require(stat.S_ISREG(info.st_mode) and stat_identity(info) == row["file_identity"]
            and info.st_size == row["size_bytes"] and info.st_mtime == row["mtime"], "文件已变化")
    return path, info


def purge_plan(db, scope, root_id, video_id):
    if (scope == "single" and video_id is None) or (scope == "root" and root_id is None):
        raise HTTPException(400, "请选择要清理的范围")
    items = {}
    skipped = 0
    links = Counter()
    rows = db.execute("""SELECT * FROM videos WHERE status='trashed'
        AND (? IS NULL OR root_id=?) AND (? IS NULL OR id=?) ORDER BY id""",
                      (root_id, root_id, video_id, video_id))
    busy = {v for v, in db.execute("""SELECT vid FROM file_intents UNION SELECT vid FROM moves
        WHERE phase!='done' UNION SELECT trash_video_id FROM duplicate_cleanup_log WHERE state='pending'""")}
    for row in rows:
        try:
            vid = row["id"]
            require(vid not in busy, "文件操作未结束")
            path, info = candidate(db, row)
            if info and scope == "missing":
                continue
            items[vid] = (row, path, info)
            if info:
                links[row["file_identity"]] += 1
        except (HTTPException, OSError, ValueError):
            skipped += 1
    batches = {}
    for bid, snapshot in db.execute("SELECT batch_id,snapshot_json FROM duplicate_undo_records WHERE state='available'"):
        affected = items.keys() & {v["id"] for v in json.loads(snapshot)["videos"]}
        if affected:
            batches[bid] = affected
    sizes = {r["file_identity"]: s.st_size for r, _, s in items.values()
             if s and links[r["file_identity"]] == s.st_nlink}
    stats = dict(missing_count=len(items) - links.total(), file_count=links.total(),
                 reclaim_bytes=sum(sizes.values()), skipped_count=skipped, affected_undo_batches=len(batches))
    signature = [(v, str(p), r["file_identity"], s and (s.st_size, s.st_mtime_ns, s.st_nlink))
                 for v, (r, p, s) in items.items()]
    payload = json.dumps([scope, root_id, video_id, signature, list(batches), stats]).encode()
    return items, batches, stats, payload


def preview_token(payload, stamp):
    return str(stamp) + "." + hmac.digest(_preview_key, str(stamp).encode() + payload, "sha256").hex()


@router.get("/trash/purge-preview")
def purge_preview(scope: Literal["all", "missing", "root", "single"] = "all",
                  root_id: int | None = None, video_id: int | None = None):
    with disk_lock, database() as db:
        _, _, stats, payload = purge_plan(db, scope, root_id, video_id)
        return dict(**stats, token=preview_token(payload, int(time.time())))


def execute_purge(body):
    with disk_lock, database() as db:
        db.execute("BEGIN IMMEDIATE")
        items, batches, stats, payload = purge_plan(db, body.scope, body.root_id, body.video_id)
        stamp = body.token.partition(".")[0]
        require(stamp.isascii() and stamp.isdigit() and len(stamp) <= 12
                and 0 <= time.time() - int(stamp) <= 180
                and hmac.compare_digest(body.token.encode(), preview_token(payload, int(stamp)).encode()),
                "预览已失效，请重新确认")
        removed = set()
        reclaimed = deleted = 0
        for vid, (row, path, before) in items.items():
            try:
                current, info = candidate(db, row)
                require(current == path and bool(before) == bool(info), "文件状态已变化")
                if info:
                    require(body.scope != "missing", "仅清理缺失记录")
                    os.unlink(path)
                    deleted += 1
                    if info.st_nlink == 1:
                        reclaimed += info.st_size
            except (HTTPException, OSError):
                stats["skipped_count"] += 1
                continue
            removed.add(vid)
            db.execute("DELETE FROM plays WHERE vid=?", (vid,))
            db.execute("DELETE FROM playing WHERE vid=?", (vid,))
            db.execute("DELETE FROM move_stage_names WHERE token IN (SELECT token FROM moves WHERE vid=?)", (vid,))
            db.execute("DELETE FROM moves WHERE vid=?", (vid,))
            db.execute("""UPDATE playlists SET version=version+1,updated_at=? WHERE id IN
                (SELECT playlist_id FROM playlist_items WHERE video_id=?)""", (now(), vid))
            db.execute("DELETE FROM videos WHERE id=?", (vid,))
        expired = [(bid,) for bid, vids in batches.items() if vids & removed]
        db.executemany("UPDATE duplicate_undo_records SET state='expired' WHERE batch_id=?", expired)
        return dict(deleted_count=deleted, missing_count=len(removed)-deleted, reclaimed_bytes=reclaimed,
                    skipped_count=stats["skipped_count"], expired_undo_count=len(expired))


@router.post("/trash/purge-missing")
def purge_missing(body: Purge):
    return execute_purge(body.model_copy(update={"scope": "missing"}))


@router.post("/trash/purge", dependencies=[Depends(require_host)])
def purge(body: Purge):
    if body.confirm_text != "永久删除" or body.scope == "missing":
        raise HTTPException(400, "请输入永久删除并确认清理范围")
    return execute_purge(body)
