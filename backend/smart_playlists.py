"""Saved offline queries. Only the player receives a frozen, online-only list."""
import inspect
import json
from typing import Any, get_args

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import ConfigDict, ValidationError, create_model

from . import library
from .db import database, now, one

router = APIRouter(prefix="/api/smart-playlists")

# Reuse the /videos parameter definitions (including Query bounds and Literals).
# JSON values must already have the correct types, unlike URL query strings.
Filters = create_model(
    "Filters", __config__=ConfigDict(extra="forbid", strict=True),
    **{key: (param.annotation, param.default)
       for key, param in inspect.signature(library.filters).parameters.items()},
)
SORTS = {f"{key}_{order}": (key, order)
         for key in get_args(library.Sort) if key != "random" for order in ("asc", "desc")}
SORTS["random"] = ("random", "asc")
ALIASES = {"favorite": "favorite_only", "match_dir": "match_folder",
           "unknown_duration": "duration_unknown", "played": "played_state"}


def validate_filters(raw):
    if not isinstance(raw, dict):
        raise HTTPException(400, "筛选条件必须是对象")
    values = {}
    for field, value in raw.items():
        key = ALIASES.get(field, field)
        if key in values or value is None:
            raise HTTPException(400, f"筛选项重复或为空：{key}")
        if field == "played" and isinstance(value, bool):
            value = "played" if value else "unplayed"
        values[key] = value
    try:
        result = Filters.model_validate(values).model_dump(exclude_unset=True)
    except ValidationError as exc:
        field = exc.errors()[0]["loc"][0]
        raise HTTPException(400, f"不支持的筛选项或取值：{field}") from exc
    if not 0 < result.get("root_id", 1) < 2**63:
        raise HTTPException(400, "目录编号无效")
    for unit in ("duration", "size"):
        low, high = result.get("min_" + unit), result.get("max_" + unit)
        if low is not None and high is not None and low > high:
            raise HTTPException(400, "筛选下限不能高于上限")
    tags = result.get("tags", []) + result.get("any_tags", []) + result.get("exclude_tags", [])
    terms = sum(token is not None for token in library.search_tokens(result.get("q", "")))
    if any(not tag.strip() for tag in tags) or len(tags) + terms > 500:
        raise HTTPException(400, "标签为空或筛选条件过多")
    return result


def get_list(db, sid):
    row = one(db, "SELECT id,name,version,filters_json,sort,updated_at FROM smart_playlists WHERE id=?", (sid,))
    row["filters"] = json.loads(row.pop("filters_json"))
    return row


def summary(db, row):
    where, args = library.filters(**row["filters"])
    row["match_count"] = db.execute("SELECT count(*)" + library.JOIN + where, args).fetchone()[0]
    return row


@router.get("")
def lists():
    with database() as db:
        db.execute("BEGIN")
        return [summary(db, get_list(db, sid)) for sid, in db.execute("SELECT id FROM smart_playlists ORDER BY id")]


def write_list(body, sid=None):
    allowed = {"name", "filters", "sort"}
    if sid is not None:
        allowed.add("version")
    if not isinstance(body, dict) or body.keys() - allowed or not body.keys() - {"version"}:
        raise HTTPException(400, "请检查智能片单字段")
    if sid is not None and (type(body.get("version")) is not int or body["version"] < 1):
        raise HTTPException(400, "请提供有效的片单版本")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        current = get_list(db, sid) if sid is not None else {}
        if current and current["version"] != body["version"]:
            raise HTTPException(409, "智能片单已更新，请刷新后重试")
        values = {**current, **body}
        name = values.get("name")
        if not isinstance(name, str) or not name.strip() or "\0" in name:
            raise HTTPException(400, "请输入有效的片单名称")
        name = name.strip()
        key = name.casefold()
        if db.execute("SELECT 1 FROM smart_playlists WHERE name_key=? AND id IS NOT ?", (key, sid)).fetchone():
            raise HTTPException(409, "已存在同名智能片单")
        filters = validate_filters(values.get("filters", {}))
        sort = values.get("sort", "name_asc")
        if not isinstance(sort, str) or sort not in SORTS:
            raise HTTPException(400, "不支持的排序方式")
        stamp = now()
        args = (name, key, json.dumps(filters, ensure_ascii=False), sort, stamp)
        if current:
            db.execute("""UPDATE smart_playlists SET name=?,name_key=?,filters_json=?,sort=?,
                       updated_at=?,version=version+1 WHERE id=?""", (*args, sid))
        else:
            sid = db.execute("""INSERT INTO smart_playlists(name,name_key,filters_json,sort,updated_at,created_at)
                              VALUES(?,?,?,?,?,?)""", (*args, stamp)).lastrowid
        # Return this writer's version even if another client immediately edits
        # the list. Release the writer before running an arbitrary library count.
        saved = get_list(db, sid)
        db.commit()
        return summary(db, saved)


@router.post("", status_code=201)
def create(body: Any = Body(None)):
    return write_list(body)


@router.patch("/{sid}")
def update(sid: int, body: Any = Body(None)):
    return write_list(body, sid)


@router.delete("/{sid}")
def delete(sid: int, version: int | None = None):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = get_list(db, sid)
        if version is not None and row["version"] != version:
            raise HTTPException(409, "智能片单已更新，请刷新后重试")
        db.execute("DELETE FROM smart_playlists WHERE id=?", (sid,))
        return {"deleted": sid}


@router.get("/{sid}/videos")
def videos(sid: int, page: int = Query(1, ge=1), page_size: int = Query(48, ge=1, le=120),
           seed: str = "1", cursor: str | None = None):
    with database() as db:
        db.execute("BEGIN")
        row = get_list(db, sid)
        selection = library.filters(**row["filters"])
        return library.video_page(db, selection, page, page_size, *SORTS[row["sort"]], seed, cursor)


@router.get("/{sid}/snapshot")
def snapshot(sid: int, seed: str = "1"):
    with database() as db:
        db.execute("BEGIN")
        row = get_list(db, sid)
        where, args = library.filters(**{**row["filters"], "online_only": True})
        order = library.order_by(db, *SORTS[row["sort"]], seed)
        ids = [r[0] for r in db.execute("SELECT v.id" + library.JOIN + where + " ORDER BY " + order, args)]
        return {"ids": ids, "total": len(ids)}
