"""Ordered snapshots. Only the parent mutation advances the playlist revision."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from .db import database, now, one
from .library import COLS, Identifier, tagged

router = APIRouter(prefix="/api/playlists")
SUMMARY = """SELECT p.id,p.name,p.version,p.created_at,p.updated_at,count(i.video_id) item_count,
    count(*) FILTER (WHERE v.status='active' AND r.is_available AND r.is_configured) available_count
    FROM playlists p LEFT JOIN playlist_items i ON i.playlist_id=p.id
    LEFT JOIN videos v ON v.id=i.video_id LEFT JOIN roots r ON r.id=v.root_id """


class Name(BaseModel, extra="forbid"):
    name: str


class Rename(Name):
    version: Identifier


class Order(BaseModel, extra="forbid"):
    video_ids: list[Identifier]
    version: Identifier


class Append(Order):
    version: Identifier | None = None


def checked_name(db, value, pid=None):
    name = value.strip()
    if not name:
        raise HTTPException(400, "片单名不能为空")
    if "\0" in name:
        raise HTTPException(400, "片单名不能包含空字符")
    key = name.casefold()
    if db.execute("SELECT 1 FROM playlists WHERE name_key=? AND id IS NOT ?", (key, pid)).fetchone():
        raise HTTPException(409, "已存在同名片单")
    return name, key


def check_version(db, pid, expected):
    db.execute("BEGIN IMMEDIATE")
    version = one(db, "SELECT version FROM playlists WHERE id=?", (pid,))["version"]
    if expected is not None and version != expected:
        raise HTTPException(409, "片单已更新，请刷新后重试")
    return version


def summary(db, pid):
    return one(db, SUMMARY + "WHERE p.id=? GROUP BY p.id", (pid,))


@router.get("")
def playlists():
    with database() as db:
        return [dict(row) for row in db.execute(SUMMARY + "GROUP BY p.id ORDER BY p.id")]


@router.post("", status_code=201)
def create(body: Name):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        stamp = now()
        pid = db.execute(
            "INSERT INTO playlists(name,name_key,created_at,updated_at) VALUES(?,?,?,?)",
            (*checked_name(db, body.name), stamp, stamp),
        ).lastrowid
        return summary(db, pid)


@router.get("/{pid}")
def detail(pid: int, ids_only: bool = False, page: int = Query(1, ge=1),
           page_size: int | None = Query(None, ge=1, le=500)):
    with database() as db:
        db.execute("BEGIN")
        result = summary(db, pid)
        if ids_only:
            ids = [r[0] for r in db.execute("""SELECT i.video_id FROM playlist_items i
                JOIN videos v ON v.id=i.video_id JOIN roots r ON r.id=v.root_id
                WHERE i.playlist_id=? AND v.status='active' AND r.is_configured AND r.is_available
                ORDER BY i.position""", (pid,))]
            return dict(id=pid, version=result["version"], ids=ids)
        limit = page_size or result["item_count"]
        rows = db.execute(
            "SELECT " + COLS + """,r.is_configured,i.video_id,i.position,i.added_at
            FROM playlist_items i JOIN videos v ON v.id=i.video_id JOIN roots r ON r.id=v.root_id
            WHERE i.playlist_id=? ORDER BY i.position LIMIT ? OFFSET ?""",
            (pid, limit, min(result["item_count"], (page - 1) * limit)),
        )
        items = []
        while batch := rows.fetchmany(500):
            items.extend(tagged(db, batch))
        for item in items:
            if item["status"] == "active":
                if not item["is_configured"]:
                    item["status"] = "removed"
                elif not item["is_available"]:
                    item["status"] = "offline"
            item["is_available"] = item["status"] == "active"
        return {**result, "items": items}


@router.patch("/{pid}")
def rename(pid: int, body: Rename):
    with database() as db:
        check_version(db, pid, body.version)
        db.execute("UPDATE playlists SET name=?,name_key=?,updated_at=?,version=version+1 WHERE id=?",
                   (*checked_name(db, body.name, pid), now(), pid))
        return summary(db, pid)


@router.delete("/{pid}")
def delete(pid: int, version: int | None = None):
    with database() as db:
        check_version(db, pid, version)
        db.execute("DELETE FROM playlists WHERE id=?", (pid,))
        return {"deleted": pid}


def advance(db, pid):
    return db.execute("UPDATE playlists SET updated_at=?,version=version+1 WHERE id=? RETURNING version",
                      (now(), pid)).fetchone()[0]


def members(db, pid):
    return [r[0] for r in db.execute(
        "SELECT video_id FROM playlist_items WHERE playlist_id=? ORDER BY position", (pid,)
    )]


@router.post("/{pid}/items")
def append(pid: int, body: Append):
    if not body.video_ids:
        raise HTTPException(400, "请选择影片")
    with database() as db:
        version = check_version(db, pid, body.version)
        existing = set(members(db, pid))
        new = [vid for vid in dict.fromkeys(body.video_ids) if vid not in existing]
        if new:
            stamp = now()
            start = db.execute("SELECT coalesce(max(position)+1,0) FROM playlist_items WHERE playlist_id=?",
                               (pid,)).fetchone()[0]
            for pos, vid in enumerate(new, start):
                if not db.execute("SELECT 1 FROM videos WHERE id=?", (vid,)).fetchone():
                    raise HTTPException(400, "影片不存在")
                db.execute("INSERT INTO playlist_items VALUES(?,?,?,?)", (pid, vid, pos, stamp))
            version = advance(db, pid)
        return {"added": len(new), "version": version}


def reorder(db, pid, ids):
    # Negative positions form a disjoint temporary range, even after a deletion.
    db.execute("UPDATE playlist_items SET position=-position-1 WHERE playlist_id=?", (pid,))
    db.executemany("UPDATE playlist_items SET position=? WHERE playlist_id=? AND video_id=?",
                   ((pos, pid, vid) for pos, vid in enumerate(ids)))
    return {"version": advance(db, pid)}


@router.delete("/{pid}/items/{vid}")
def remove(pid: int, vid: int, version: int | None = None):
    with database() as db:
        check_version(db, pid, version)
        if not db.execute("DELETE FROM playlist_items WHERE playlist_id=? AND video_id=?", (pid, vid)).rowcount:
            raise HTTPException(404, "片单中没有该影片")
        return reorder(db, pid, members(db, pid))


@router.put("/{pid}/order")
def order(pid: int, body: Order):
    with database() as db:
        check_version(db, pid, body.version)
        ids = members(db, pid)
        if len(body.video_ids) != len(ids) or set(body.video_ids) != set(ids):
            raise HTTPException(400, "请提交片单内全部影片且每部仅一次")
        return reorder(db, pid, body.video_ids)
