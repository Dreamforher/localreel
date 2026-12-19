"""Named bookmarks, intervals and local stream-copy exports."""
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator

from . import library, media
from .db import data, database, now, one, root
from .paths import MEDIA, component, reject_link

router = APIRouter(prefix="/api")
JOIN = """ FROM video_markers m JOIN videos v ON v.id=m.video_id
    JOIN roots r ON r.id=v.root_id LEFT JOIN tags t ON t.id=m.tag_id """
SELECT = """SELECT m.*,t.name tag_name FROM video_markers m LEFT JOIN tags t ON t.id=m.tag_id """
ORDER = " ORDER BY m.start_sec,m.id"
NOTE = "无损流复制导出，起止点自动对齐最近关键帧"


class Changes(BaseModel):
    title: str | None = None
    start_sec: float | None = Field(None, ge=0, allow_inf_nan=False)
    end_sec: float | None = Field(None, allow_inf_nan=False)
    note: str | None = None
    tag_name: str | None = None
    tag_id: library.Identifier | None = None


class Marker(Changes):
    title: str
    start_sec: float = Field(ge=0, allow_inf_nan=False)
    note: str = ""

    @model_validator(mode="after")
    def validate_marker(self):
        self.title = self.title.strip()
        if not self.title or self.end_sec is not None and self.end_sec <= self.start_sec:
            raise ValueError("请填写标题，结束时间须晚于开始时间")
        return self


class Clip(Marker):
    end_sec: float = Field(allow_inf_nan=False)


def values(db, body):
    tid = body.tag_id
    if body.tag_name is not None:
        name = body.tag_name.strip()
        tid = library.tag_id(db, name) if name else None
    elif tid is not None:
        one(db, "SELECT id FROM tags WHERE id=?", (tid,))
    return body.start_sec, body.end_sec, body.title, body.note, tid


def insert(db, vid, body, *, merge=False):
    args = (vid, *values(db, body))
    if merge and db.execute("""SELECT 1 FROM video_markers WHERE video_id=? AND start_sec=?
        AND end_sec IS ? AND title=? AND note=? AND tag_id IS ?""", args).fetchone():
        return
    stamp = now()
    mid = db.execute("""INSERT INTO video_markers(video_id,start_sec,end_sec,title,note,tag_id,created_at,updated_at)
                      VALUES(?,?,?,?,?,?,?,?)""", (*args, stamp, stamp)).lastrowid
    return one(db, SELECT + "WHERE m.id=?", (mid,))


@router.get("/videos/{vid}/markers")
def video_markers(vid: int):
    with database() as db:
        library.active_video(db, vid)
        return list(map(dict, db.execute(SELECT + "WHERE m.video_id=?" + ORDER, (vid,))))


@router.get("/markers")
def search(q: str = "", tag: str = "", has_clip: bool = False,
           page: int | None = Query(None, ge=1, le=2**31 - 1),
           page_size: int | None = Query(None, ge=1, le=120)):
    where = "WHERE v.status='active' AND r.is_configured"
    args = []
    if has_clip:
        where += " AND m.end_sec IS NOT NULL"
    if tag.strip():
        where += " AND m.tag_id IN " + library.TAG_FAMILY
        args.extend([tag.strip().casefold()] * 2)
    if q.strip():
        where += " AND (instr(fold(m.title),?) OR instr(fold(m.note),?) OR instr(fold(v.filename),?))"
        args.extend([q.strip().casefold()] * 3)
    with database() as db:
        columns = """SELECT m.*,t.name tag_name,v.filename,v.duration_sec,v.cover_version,
            v.thumb_status,r.is_available,r.name root_name"""
        sql = columns + JOIN + where + ORDER
        # Preserve the array response for existing unpaged clients.
        if page is None and page_size is None:
            return list(map(dict, db.execute(sql, args)))
        page, page_size = page or 1, page_size or 48
        db.execute("BEGIN")
        total = db.execute("SELECT count(*)" + JOIN + where, args).fetchone()[0]
        rows = db.execute(sql + " LIMIT ? OFFSET ?", [*args, page_size, (page - 1) * page_size])
        return dict(total=total, page=page, page_size=page_size, items=list(map(dict, rows)))


@router.post("/videos/{vid}/markers", status_code=201)
def create(vid: int, body: Marker):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        library.active_video(db, vid)
        return insert(db, vid, body)


@router.patch("/markers/{mid}")
def update(mid: int, body: Changes):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = one(db, "SELECT * FROM video_markers WHERE id=?", (mid,))
        updates = body.model_dump(exclude_unset=True)
        if "tag_name" in updates:
            current["tag_id"] = None
        try:
            marker = Marker(**(current | updates))
        except ValueError as exc:
            raise HTTPException(422, "请检查标题、备注和起止时间") from exc
        db.execute("""UPDATE video_markers SET start_sec=?,end_sec=?,title=?,note=?,tag_id=?,updated_at=?
                      WHERE id=?""", (*values(db, marker), now(), mid))
        return one(db, SELECT + "WHERE m.id=?", (mid,))


@router.delete("/markers/{mid}")
def remove(mid: int):
    with database() as db:
        if not db.execute("DELETE FROM video_markers WHERE id=?", (mid,)).rowcount:
            raise HTTPException(404, "标记不存在")
        return {"deleted": mid}


def folder():
    path = data() / "exports"
    reject_link(path)
    with database() as db:
        if any(path.is_relative_to(Path(r)) for r, in db.execute("SELECT path FROM roots")):
            raise HTTPException(409, "导出目录不能位于影片库中")
    path.mkdir(exist_ok=True)
    return path


def file_path(directory, name):
    path = directory / component(name)
    reject_link(path)
    if path.suffix.lower() not in MEDIA or not path.is_file():
        raise HTTPException(404, "切片不存在")
    return path


def describe(path):
    info = path.stat()
    return dict(filename=path.name, size_bytes=info.st_size,
                modified_at=datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
                download_url="/api/exports/" + quote(path.name))


@router.get("/exports")
def exports():
    directory = folder()
    result = []
    for path in directory.iterdir():
        try:
            result.append(describe(file_path(directory, path.name)))
        except (HTTPException, OSError):
            continue
    return sorted(result, key=lambda item: item["modified_at"], reverse=True)


@router.get("/exports/{filename}")
def download(filename: str):
    return FileResponse(file_path(folder(), filename), filename=filename)


@router.delete("/exports/{filename}")
def delete_export(filename: str):
    file_path(folder(), filename).unlink()
    return {"deleted": filename}


def clean(text):
    if ".." in re.split(r"[/\\]", text):
        raise HTTPException(400, "文件名不能包含上级路径")
    return component(re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)[:40].strip().rstrip(". "))


def timestamp(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02}{seconds:02}"


def export(vid, start, end, title):
    if end is None or end <= start:
        raise HTTPException(422, "请指定有效片段")
    with database() as db:
        video = library.active_video(db, vid)
        if not video["is_available"]:
            raise HTTPException(409, "影片根目录离线")
        try:
            src = media.source(root(db, video["root_id"]), video)
        except OSError as exc:
            raise HTTPException(409, "影片离线或文件不存在") from exc
    if not src.is_file() or src.suffix.lower() not in MEDIA:
        raise HTTPException(409, "影片离线或文件不存在")
    stem = f"{clean(src.stem)}_{timestamp(start)}-{timestamp(end)}_{clean(title)}"
    directory = folder()
    try:
        # Windows rename and POSIX hard links both refuse to replace existing files.
        with TemporaryDirectory(dir=directory) as temp:
            output = Path(temp) / ("clip" + src.suffix)
            media.tool(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", str(start), "-to", str(end),
                        *media.LOCAL_INPUT, "-i", str(src), "-c", "copy", "-avoid_negative_ts", "make_zero", str(output)])
            if not output.stat().st_size:
                raise HTTPException(422, "导出为空，请检查片段时间")
            index = 0
            while True:
                dst = directory / (stem + (f"_{index}" if index else "") + src.suffix)
                try:
                    if os.name == "nt":
                        output.rename(dst)
                    else:
                        dst.hardlink_to(output)
                    return dict(describe(dst), keyframe_note=NOTE)
                except FileExistsError:
                    index += 1
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "FFmpeg 导出超时") from exc
    except subprocess.CalledProcessError as exc:
        raise HTTPException(422, "FFmpeg 无损导出失败，请检查源片和片段时间") from exc
    except OSError as exc:
        raise HTTPException(500, "请检查 FFmpeg 安装及导出目录写入权限和空间") from exc


@router.post("/markers/{mid}/export")
def export_marker(mid: int):
    with database() as db:
        row = one(db, "SELECT * FROM video_markers WHERE id=?", (mid,))
    return export(row["video_id"], row["start_sec"], row["end_sec"], row["title"])


@router.post("/videos/{vid}/export-clip")
def export_clip(vid: int, body: Clip):
    return export(vid, body.start_sec, body.end_sec, body.title)
