"""Bounded, resumable, same-volume uploads."""
import os
import shutil
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .auth import require_host
from .db import database, disk_lock, one, root
from .moves import active_at, require, reserved_paths
from .paths import SCANNABLE_MEDIA_EXTS, checked, component, identity, stat_identity

router = APIRouter(prefix="/api/uploads", dependencies=[Depends(require_host)])
RESERVE_BYTES = 256 * 1024**2
STAGE = ".rasbora-uploads"


class Upload(BaseModel):
    root_id: int
    folder: str = ""
    filename: str
    size_bytes: int = Field(gt=0, lt=2**63)
    conflict: Literal["reject", "rename"] = "rename"


def destination(db, directory, item):
    folder = checked(directory, item["folder"])
    require(directory["is_available"] and folder.is_dir(), "目标目录不存在或离线")
    reserved = reserved_paths(db, directory["id"])
    name = Path(item["filename"])
    for i in range(10000):
        filename = name.name if not i else f"{name.stem} ({i}){name.suffix}"
        rel = "/".join(filter(None, (item["folder"], filename)))
        target = checked(directory, rel)
        if (not target.exists() and rel.casefold() not in reserved
                and not active_at(db, directory["id"], rel, -1)):
            return rel, target
        require(item["conflict"] == "rename", "目标已存在同名文件")
    raise HTTPException(409, "同名文件过多")


@router.post("")
def create(body: Upload):
    if Path(component(body.filename)).suffix.lower() not in SCANNABLE_MEDIA_EXTS:
        raise HTTPException(400, "不支持该影片格式")
    with disk_lock, database() as db:
        directory = root(db, body.root_id)
        destination(db, directory, body.model_dump())
        stage = checked(directory, STAGE, staging=True)
        volume = directory["storage_identity"].split("/")[0]
        pending = db.execute("""SELECT coalesce(sum(size_bytes-offset),0) FROM uploads u
            JOIN roots r ON r.id=u.root_id WHERE state='uploading' AND storage_identity LIKE ?""",
                             (volume + "/%",)).fetchone()[0]
        if shutil.disk_usage(directory["path"]).free - pending - body.size_bytes < RESERVE_BYTES:
            raise HTTPException(507, "磁盘剩余空间不足，需预留 256 MB")
        stage.mkdir(exist_ok=True)
        uid = uuid4().hex
        part = stage / (uid + ".part")
        part.touch(exist_ok=False)
        try:
            db.execute("""INSERT INTO uploads(id,root_id,folder,filename,size_bytes,conflict,part_identity)
                VALUES(?,?,?,?,?,?,?)""", (uid, body.root_id, body.folder, body.filename, body.size_bytes,
                                           body.conflict, identity(part)))
            db.commit()
        except Exception:
            part.unlink(missing_ok=True)
            raise
        return dict(id=uid, offset=0, state="uploading")


def session(db, uid):
    return one(db, "SELECT * FROM uploads WHERE id=?", (uid,))


def verified_part(directory, item):
    path = checked(directory, f"{STAGE}/{item['id']}.part", staging=True)
    require(directory["is_available"] and path.is_file() and identity(path) == item["part_identity"]
            and path.stat().st_nlink == 1, "暂存文件异常或目录离线")
    return path


@router.head("/{uid}")
def head(uid: str):
    with database() as db:
        item = session(db, uid)
        return Response(headers={"Upload-Offset": str(item["offset"]), "Upload-State": item["state"]})


@router.patch("/{uid}")
async def patch(uid: str, request: Request, upload_offset: int = Header(ge=0)):
    chunk = bytearray()
    async for block in request.stream():
        if len(chunk) + len(block) > 4 * 1024**2:
            raise HTTPException(413, "单个分片不能超过 4 MB")
        chunk.extend(block)
    return await run_in_threadpool(append, uid, upload_offset, chunk, request.app.state.scans)


def append(uid, offset, chunk, scans):
    with disk_lock, database() as db:
        item = session(db, uid)
        require(item["state"] == "uploading" and offset == item["offset"], "上传偏移量错误")
        end = offset + len(chunk)
        require(chunk and end <= item["size_bytes"], "分片大小错误")
        directory = root(db, item["root_id"])
        part = verified_part(directory, item)
        require(part.stat().st_size >= offset, "暂存文件已损坏")
        complete = end == item["size_bytes"]
        if complete:
            rel, target = destination(db, directory, item)
        with part.open("r+b") as stream:
            info = os.fstat(stream.fileno())
            require(stat_identity(info) == item["part_identity"] and info.st_nlink == 1, "暂存文件已改变")
            stream.seek(offset)
            stream.write(chunk)
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
        db.execute("UPDATE uploads SET offset=? WHERE id=?", (end, uid))
        if not complete:
            return dict(offset=end, state="uploading")
        db.execute("UPDATE uploads SET state='completed',rel_path=? WHERE id=?", (rel, uid))
        # Windows rename is atomic and fails if a competing writer won the name.
        os.rename(verified_part(directory, item), target)
        db.commit()
    scans.add(item["root_id"], changed=True)
    return dict(offset=end, state="completed", rel_path=rel)


@router.delete("/{uid}")
def cancel(uid: str):
    with disk_lock, database() as db:
        item = session(db, uid)
        require(item["state"] == "uploading", "上传已完成")
        verified_part(root(db, item["root_id"]), item).unlink()
        db.execute("DELETE FROM uploads WHERE id=?", (uid,))
        return dict(state="cancelled")
