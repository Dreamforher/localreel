"""SQLite online snapshots and portable library metadata."""
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ValidationError

from . import library, markers, playlists, smart_playlists
from .auth import require_host
from .db import SCHEMA_VERSION, data, database, disk_lock, exclusive_database, initialize, now
from .moves import require
from .paths import reject_link

router = APIRouter(prefix="/api/backup", dependencies=[Depends(require_host)])


def folder():
    path = data() / "backups"
    reject_link(path)
    path.mkdir(exist_ok=True)
    return path


def source(name):
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.db", name):
        raise HTTPException(400, "备份文件名无效")
    path = folder() / name
    reject_link(path)
    if not path.is_file():
        raise HTTPException(404, "备份不存在")
    return path


def describe(path):
    info = path.stat()
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return dict(name=path.name, size_bytes=info.st_size, sha256=digest,
                created_at=datetime.fromtimestamp(info.st_mtime, UTC).isoformat())


def snapshot(db, prefix="rasbora"):
    base = prefix + datetime.now().strftime("-%Y%m%d-%H%M%S")
    directory = folder()
    temp = directory / (uuid4().hex + ".tmp")
    try:
        with closing(sqlite3.connect(temp)) as target:
            db.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
        path = directory / (base + ".db")
        if path.exists():
            path = directory / (base + "-" + uuid4().hex[:8] + ".db")
        temp.rename(path)
        return describe(path)
    finally:
        temp.unlink(missing_ok=True)


@router.post("/create")
def create():
    with database() as db:
        return snapshot(db)


@router.get("/list")
def backups():
    result = []
    for path in folder().glob("*.db"):
        try:
            result.append(describe(source(path.name)))
        except (OSError, HTTPException):
            continue
    return sorted(result, key=lambda v: v["created_at"], reverse=True)


@router.get("/download/{name}")
def download(name: str):
    return FileResponse(source(name), filename=name, media_type="application/octet-stream")


class Restore(BaseModel):
    name: str


def idle(db):
    require(not db.execute("""SELECT 1 FROM moves WHERE phase!='done'
        UNION ALL SELECT 1 FROM file_intents
        UNION ALL SELECT 1 FROM duplicate_cleanup_log WHERE state='pending' LIMIT 1""").fetchone(),
            "数据库含未完成的文件操作，请先处理")


@router.post("/restore")
def restore(body: Restore, request: Request):
    path = source(body.name)
    try:
        with disk_lock, exclusive_database() as live, closing(sqlite3.connect(":memory:")) as stage:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
                src.backup(stage)
            stage.create_function("fold", 1, lambda s: (s or "").casefold(), deterministic=True)
            require(stage.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
                    and stage.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                    and not stage.execute("PRAGMA foreign_key_check").fetchone(), "备份版本或完整性校验失败")
            schema = "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            require(stage.execute(schema).fetchall() == list(map(tuple, live.execute(schema))), "备份结构不匹配")
            idle(live)
            idle(stage)
            require(not live.execute("SELECT 1 FROM uploads WHERE state='uploading'").fetchone(),
                    "请先完成或取消上传")
            # Never roll credentials, revocations or active transfer handles back.
            stage.execute("DELETE FROM uploads")
            stage.execute("DELETE FROM playing")
            credentials = """key IN ('password','auth_epoch','credential_fingerprint','session_secret')
                             OR key GLOB 'revoked:*'"""
            stage.execute("DELETE FROM settings WHERE " + credentials)
            stage.executemany("INSERT INTO settings VALUES(?,?)",
                              live.execute("SELECT * FROM settings WHERE " + credentials))
            stage.commit()
            previous = snapshot(live, "pre-restore")
            # SQLite replaces pages transactionally, including the active WAL.
            stage.backup(live)
            initialize()
            roots = list(live.execute("SELECT id FROM roots WHERE is_configured"))
    except sqlite3.Error as exc:
        raise HTTPException(400, "无法恢复，请检查 SQLite 备份文件") from exc
    for rid, in roots:
        request.app.state.scans.add(rid, changed=True)
    return dict(restored=body.name, pre_restore=previous)


@router.get("/export-json")
def export_json(include_markers: bool = True):
    with database() as db:
        db.execute("BEGIN")
        roots = list(map(dict, db.execute("SELECT id,name FROM roots")))
        tags = defaultdict(list)
        for vid, name in db.execute("SELECT vid,name FROM video_tags JOIN tags ON tid=tags.id"):
            tags[vid].append(name)
        videos = [dict(row, tags=tags[row["id"]]) for row in db.execute("""
            SELECT v.id,r.name AS root_name,rel_path,filename,size_bytes,is_favorite,rating,notes,
                   play_count,last_position_sec,last_played_at FROM videos v JOIN roots r ON r.id=v.root_id
            WHERE status!='trashed'""")]
        if include_markers:
            grouped = defaultdict(list)
            for row in db.execute("""SELECT video_id,start_sec,end_sec,title,note,t.name tag_name
                                     FROM video_markers m LEFT JOIN tags t ON t.id=m.tag_id ORDER BY m.id"""):
                entry = dict(row)
                grouped[entry.pop("video_id")].append(entry)
            for item in videos:
                item["markers"] = grouped[item["id"]]
        lists = [dict(name=name, video_ids=playlists.members(db, pid))
                 for pid, name in db.execute("SELECT id,name FROM playlists")]
        smart = [smart_playlists.get_list(db, sid) for sid, in db.execute("SELECT id FROM smart_playlists")]
    return JSONResponse(dict(version=1, exported_at=now(), roots=roots, videos=videos,
                             playlists=lists, smart_playlists=smart),
                        headers={"Content-Disposition": 'attachment; filename="rasbora.json"'})


def merge_lists(db, doc, ids):
    count = 0
    for entry in doc.get("playlists", []):
        name = entry["name"].strip()
        if not name:
            raise ValueError
        key = name.casefold()
        db.execute("INSERT OR IGNORE INTO playlists(name,name_key,created_at,updated_at) VALUES(?,?,?,?)",
                   (name, key, now(), now()))
        pid = db.execute("SELECT id FROM playlists WHERE name_key=?", (key,)).fetchone()[0]
        existing = set(playlists.members(db, pid))
        start = db.execute("SELECT coalesce(max(position)+1,0) FROM playlist_items WHERE playlist_id=?",
                           (pid,)).fetchone()[0]
        new = dict.fromkeys(ids[i] for i in entry["video_ids"] if i in ids and ids[i] not in existing)
        db.executemany("INSERT INTO playlist_items VALUES(?,?,?,?)",
                       [(pid, vid, pos, now()) for pos, vid in enumerate(new, start)])
        if new:
            playlists.advance(db, pid)
        count += 1
    roots = {r["id"]: r["name"] for r in doc.get("roots", [])}
    for entry in doc.get("smart_playlists", []):
        name = entry["name"].strip()
        filters = smart_playlists.validate_filters(entry["filters"])
        if "root_id" in filters:
            matches = db.execute("SELECT id FROM roots WHERE name=?", (roots.get(filters["root_id"]),)).fetchall()
            if len(matches) != 1:
                continue
            filters["root_id"] = matches[0][0]
        sort = entry.get("sort", "name_asc")
        if not name or sort not in smart_playlists.SORTS:
            raise ValueError
        count += db.execute("""INSERT OR IGNORE INTO smart_playlists
            (name,name_key,filters_json,sort,created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                            (name, name.casefold(), json.dumps(filters), sort, now(), now())).rowcount
    return count


@router.post("/import-json")
def import_json(body: dict, dry_run: bool = False):
    doc = body.get("data", body)
    ids = {}
    matched = 0
    try:
        if doc.get("version") != 1 or not isinstance(doc["videos"], list):
            raise ValueError
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            paths, files = defaultdict(list), defaultdict(list)
            for row in db.execute("""SELECT v.*,r.name AS root_name FROM videos v JOIN roots r ON r.id=v.root_id
                                   WHERE status='active'"""):
                paths[row["root_name"], row["rel_path"]].append(row)
                files[row["filename"], row["size_bytes"]].append(row)
            for item in doc["videos"]:
                rows = paths.get((item.get("root_name"), item.get("rel_path"))) or files[item["filename"], item["size_bytes"]]
                if len(rows) != 1:
                    continue
                row = rows[0]
                vid = row["id"]
                if "id" in item:
                    ids[item["id"]] = vid
                notes = row["notes"] or ""
                extra = item.get("notes") or ""
                if extra and extra != notes and not notes.endswith("\n" + extra):
                    notes = "\n".join(filter(None, (notes, extra)))
                meta = library.Meta(add_tag_names=item.get("tags", []), notes=notes,
                                    rating=item.get("rating") or row["rating"],
                                    is_favorite=row["is_favorite"] or item.get("is_favorite", False))
                library.apply_meta(db, [vid], meta)
                for marker in item.get("markers", []):
                    markers.insert(db, vid, markers.Marker(**marker), merge=True)
                matched += 1
            count = merge_lists(db, doc, ids)
            if dry_run or body.get("dry_run"):
                db.rollback()
        return dict(matched=matched, updated=matched, skipped=len(doc["videos"])-matched, playlists_imported=count)
    except (ValidationError, TypeError, KeyError, ValueError, AttributeError, OverflowError) as exc:
        raise HTTPException(400, "元数据格式或版本无效") from exc
