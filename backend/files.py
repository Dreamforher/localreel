import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path

from fastapi import APIRouter,HTTPException
from pydantic import BaseModel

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


def rename_unique(src,dst):
    # Windows rename fails if the destination already exists.
    for attempt in range(3):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if attempt==2:
                raise
            time.sleep(.15)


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
            return finish(db, job)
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
            target.parent.mkdir(parents=True,exist_ok=True)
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
            require(matches(src, job), "源文件已改变")
            rename_unique(src,dst)
            require(matches(dst, job), "目标文件身份冲突")
            finish(db, job)
        except Exception:
            try:
                reconcile(db, job, rollback=True)
            except (OSError, HTTPException, sqlite3.Error):
                log.exception("文件操作无法立即回滚，保留恢复记录 %s", vid)
            raise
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
