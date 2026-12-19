import hashlib
import json
import random
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictInt

from .db import cached_aggregate, database, natural_key, now, one
from .paths import BASELINE_PLAYABLE_EXTS, EXTENDED_MEDIA_EXTS

router = APIRouter(prefix="/api")
JOIN = " FROM videos v JOIN roots r ON r.id=v.root_id "
COLS = "v.*,r.name AS root_name,r.path AS root_path,r.is_available"
Sort = Literal["name", "size", "mtime", "created_at", "resolution", "last_played_at", "duration",
               "play_count", "rating", "random"]
TagList = Annotated[list[str] | None, Query()]
Nonnegative = Annotated[float | None, Query(ge=0, allow_inf_nan=False)]
ByteSize = Annotated[int | None, Query(ge=0, le=2**63 - 1)]
RESOLUTION = """CASE
    WHEN coalesce(width,0)<=0 OR coalesce(height,0)<=0 THEN 'unknown'
    WHEN min(width,height)>=2160 OR max(width,height)>=3840 THEN '4k'
    WHEN min(width,height)>=1080 OR max(width,height)>=1920 THEN '1080p'
    WHEN min(width,height)>=720 OR max(width,height)>=1280 THEN '720p'
    ELSE 'sd' END"""


TAG_FAMILY = """(WITH RECURSIVE family(id) AS (
    SELECT id FROM tags WHERE key=?
    UNION SELECT tag_id FROM tag_aliases WHERE fold(alias)=?
    UNION SELECT t.id FROM tags t JOIN family ON t.parent_id=family.id)
    SELECT id FROM family)"""
VIDEO_TAG = "EXISTS(SELECT 1 FROM video_tags vt WHERE vt.vid=v.id AND vt.tid IN " + TAG_FAMILY + ")"


def search_tokens(query):
    """Yield (text, excluded, tag) or None between alternatives. Quotes protect operators."""
    i = 0
    while i < len(query):
        if query[i].isspace():
            i += 1
            continue
        if query[i] == "|":
            yield None
            i += 1
            continue
        start = i
        negative = query[i] == "-"
        i += int(negative)
        tag = query.startswith("#", i)
        i += int(tag)
        quoted = False
        chars = []
        while i < len(query):
            ch = query[i]
            if ch == '"':
                quoted = not quoted
            elif not quoted and (ch.isspace() or ch == "|"):
                break
            else:
                chars.append(ch)
            i += 1
        if query[start:i].casefold() == "or":
            yield None
        elif chars:
            yield "".join(chars).casefold(), negative, tag


def keyword_filter(query, match_folder):
    fields = [
        "instr(fold(v.filename),?)",
        "instr(fold(v.notes),?)",
        "EXISTS(SELECT 1 FROM video_tags JOIN tags ON tid=tags.id WHERE vid=v.id AND instr(tags.key,?))",
        "EXISTS(SELECT 1 FROM video_tags JOIN tag_aliases ON tid=tag_id WHERE vid=v.id AND instr(fold(alias),?))",
        """EXISTS(SELECT 1 FROM video_markers m WHERE m.video_id=v.id
                  AND (instr(fold(m.title),?) OR instr(fold(m.note),?)))""",
    ]
    if match_folder:
        fields.append("instr(fold(v.folder_rel_path),?)")
    text = "(" + " OR ".join(fields) + ")"
    groups = [[]]
    args = []
    terms = 0
    for token in search_tokens(query):
        if token is None:
            if groups[-1]:
                groups.append([])
            continue
        terms += 1
        if terms > 500:
            raise HTTPException(422, "搜索条件过多")
        word, negative, tag = token
        condition = VIDEO_TAG if tag else text
        groups[-1].append(("NOT " if negative else "") + condition)
        args.extend([word] * condition.count("?"))
    return " OR ".join(" AND ".join(group) for group in groups if group), args


def filters(
    root_id: int | None = None,
    folder: str = "",
    include_subfolders: bool = True,
    q: str = "",
    favorite_only: bool = False,
    tags: TagList = None,
    any_tags: TagList = None,
    exclude_tags: TagList = None,
    tag_mode: Literal["and", "or"] = "and",
    match_folder: bool = False,
    min_duration: Nonnegative = None,
    max_duration: Nonnegative = None,
    duration_unknown: bool = False,
    min_size: ByteSize = None,
    max_size: ByteSize = None,
    resolution: Literal["4k", "1080p", "720p", "sd", "unknown"] | None = None,
    min_rating: Annotated[int | None, Query(ge=1, le=5)] = None,
    rating: Annotated[int | None, Query(ge=0, le=5)] = None,
    played_state: Literal["all", "played", "unplayed", "resumable"] = "all",
    online_only: bool = False,
    thumb_status: Literal["all", "ready", "failed", "pending"] = "all",
    ext_group: Literal["all", "baseline", "extended"] = "all",
):
    parts = ["r.is_configured=1", "v.status='active'"]
    args = []

    def require(condition, *values):
        parts.append(condition)
        args.extend(values)

    if root_id is not None:
        require("r.id=?", root_id)
    if not include_subfolders:
        require("v.folder_rel_path=?", folder)
    elif folder:
        require("(v.folder_rel_path=? OR instr(v.folder_rel_path,?)=1)", folder, folder + "/")
    if q:
        keywords, values = keyword_filter(q, match_folder)
        if keywords:
            require("(" + keywords + ")", *values)
    for group, exclude, either in ((tags, False, tag_mode == "or"), (any_tags, False, True),
                                   (exclude_tags, True, True)):
        keys = list(dict.fromkeys(tag.strip().casefold() for tag in group or []))
        if keys:
            tests = [VIDEO_TAG] * len(keys)
            joiner = " OR " if either else " AND "
            require(("NOT (" if exclude else "(") + joiner.join(tests) + ")", *(key for key in keys for _ in range(2)))
    if favorite_only:
        require("v.is_favorite=1")
    if online_only:
        require("r.is_available=1")
    if duration_unknown:
        require("coalesce(v.duration_sec,0)<=0")
    elif min_duration is not None or max_duration is not None:
        require("v.duration_sec>0")
        if min_duration is not None:
            require("v.duration_sec>=?", min_duration)
        if max_duration is not None:
            require("v.duration_sec<=?", max_duration)
    if min_size is not None:
        require("v.size_bytes>=?", min_size)
    if max_size is not None:
        require("v.size_bytes<=?", max_size)
    if resolution:
        require(RESOLUTION + "=?", resolution)
    if min_rating is not None:
        require("v.rating>=?", min_rating)
    if rating == 0:
        require("v.rating IS NULL")
    elif rating:
        require("v.rating=?", rating)
    if played_state != "all":
        require(
            {"played": "v.play_count>0", "unplayed": "v.play_count=0", "resumable": "v.last_position_sec>3"}[
                played_state
            ]
        )
    if thumb_status != "all":
        require("v.thumb_status=?", thumb_status)
    if ext_group != "all":
        extensions = BASELINE_PLAYABLE_EXTS if ext_group == "baseline" else EXTENDED_MEDIA_EXTS
        require("v.ext IN (" + ",".join("?" for _ in extensions) + ")", *extensions)
    return " WHERE " + " AND ".join(parts), args


def tagged(db, rows):
    items = {r["id"]: {**r, "tags": [], "tag_ids": []} for r in rows}
    for item in items.values():
        item.pop("natural_sort_key", None)
    if items:
        marks = ",".join("?" for _ in items)
        for vid, tid, name in db.execute(
            f"SELECT vid,tid,name FROM video_tags JOIN tags ON tid=id WHERE vid IN ({marks}) ORDER BY key",
            list(items),
        ):
            items[vid]["tags"].append(name)
            items[vid]["tag_ids"].append(tid)
    return list(items.values())


@router.get("/videos")
def videos(
    selection=Depends(filters),
    page: int = Query(1, ge=1),
    page_size: int = Query(48, ge=1, le=120),
    limit: int | None = Query(None, ge=1, le=120),
    sort: Sort = "name",
    order: Literal["asc", "desc"] | None = None,
    seed: str = "1",
    cursor: str | None = None,
):
    with database() as db:
        db.execute("BEGIN")
        return video_page(db, selection, page, limit or page_size, sort, order, seed, cursor)


def order_by(db, sort, order, seed):
    db.create_function(
        "shuffle",
        1,
        lambda vid: hashlib.blake2s(f"{seed}/{vid}".encode(), digest_size=8).digest(),
        deterministic=True,
    )
    key = {
        "name": "natural_sort_key",
        "size": "size_bytes",
        "mtime": "mtime",
        "created_at": "v.created_at",
        "resolution": "CASE WHEN width>0 AND height>0 THEN width * height END",
        "last_played_at": "CASE WHEN play_count>0 THEN last_played_at END",
        "duration": "CASE WHEN duration_sec>0 THEN duration_sec END",
        "play_count": "play_count",
        "rating": "rating",
        "random": "shuffle(v.id)",
    }[sort]
    direction = "DESC" if order == "desc" or (order is None and sort == "last_played_at") else "ASC"
    return f"{key} {direction} NULLS LAST,v.id"


def video_page(db, selection, page, page_size, sort, order, seed, cursor):
    where, args = selection
    total = db.execute("SELECT count(*)" + JOIN + where, args).fetchone()[0]
    revision = db.execute("SELECT value FROM library_revision").fetchone()[0]
    version = hashlib.blake2s(json.dumps([revision, where, args, sort, order, seed]).encode(),
                              digest_size=12).hexdigest()
    result = dict(total=total, query_version=version, next_cursor=None, items=[])
    offset = (page - 1) * page_size
    if cursor:
        token, _, raw = cursor.partition(".")
        if sort != "name" or token != version or not raw.isdecimal() or len(raw) > 19 or int(raw) >= 2**63:
            raise HTTPException(409, "查询已变化，请从第一页重新加载")
        anchor = db.execute("SELECT natural_sort_key FROM videos WHERE id=?", (int(raw),)).fetchone()
        if not anchor:
            raise HTTPException(409, "影片已变动，请刷新列表")
        # Ties use ascending ID in both directions, as in the original page API.
        if order == "desc":
            where += " AND natural_sort_key<=? AND (natural_sort_key<? OR v.id>?)"
            args = [*args, anchor[0], anchor[0], int(raw)]
        else:
            where += " AND (natural_sort_key,v.id)>(?,?)"
            args = [*args, anchor[0], int(raw)]
        offset = 0
    if offset >= total:
        return result
    ordering = order_by(db, sort, order, seed)
    rows = db.execute(
        "SELECT " + COLS + JOIN + where + f" ORDER BY {ordering} LIMIT ? OFFSET ?",
        [*args, page_size + 1, offset],
    ).fetchall()
    result["items"] = tagged(db, rows[:page_size])
    if sort == "name" and len(rows) > page_size:
        result["next_cursor"] = f"{version}.{rows[page_size - 1]['id']}"
    return result


def active_video(db, vid):
    return one(
        db, "SELECT " + COLS + JOIN + " WHERE v.id=? AND r.is_configured AND v.status='active'", (vid,)
    )


@router.get("/videos/{vid:int}")
def details(vid: int, request: Request):
    with database() as db:
        db.execute("BEGIN")
        item = tagged(db, [active_video(db, vid)])[0]
        item["play_generation"] = db.execute(
            "SELECT coalesce((SELECT generation FROM play_generations WHERE vid=?),0)", (vid,)
        ).fetchone()[0]
        item["cover_pending"] = request.app.state.media.is_pending(vid)
        return item


@router.get("/videos/random-queue")
def queue(selection=Depends(filters), include_extended: bool = False, ext_group: str = "all"):
    where, args = selection
    if not include_extended and ext_group == "all":
        where += " AND v.ext IN (" + ",".join("?" for _ in BASELINE_PLAYABLE_EXTS) + ")"
        args = [*args, *BASELINE_PLAYABLE_EXTS]
    with database() as db:
        ids = [r[0] for r in db.execute("SELECT v.id" + JOIN + where + " AND is_available", args)]
    random.shuffle(ids)
    return {"ids": ids}


Identifier = Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]


class Delta(BaseModel, extra="forbid"):
    is_favorite: bool | None = None
    rating: Annotated[StrictInt, Field(ge=1, le=5)] | None = None
    add_tag_ids: list[Identifier] = Field(default_factory=list)
    remove_tag_ids: list[Identifier] = Field(default_factory=list)
    add_tag_names: list[str] = Field(default_factory=list)


class Meta(Delta):
    notes: str | None = None
    tags: list[str] | None = None


class Batch(Delta):
    video_ids: list[Identifier]


def alias_owner(db, key):
    return db.execute("SELECT tag_id FROM tag_aliases WHERE fold(alias)=?", (key,)).fetchone()


def tag_id(db, name):
    key = name.casefold()
    if owner := alias_owner(db, key):
        return owner[0]
    # Legacy tags.id is an INTEGER PRIMARY KEY without AUTOINCREMENT. Never
    # recycle a merged or deleted id, even if it was the largest rowid.
    db.execute("INSERT OR IGNORE INTO tags(id,name,key) SELECT tag_max+1,?,? FROM change_state", (name, key))
    return db.execute("SELECT id FROM tags WHERE key=?", (key,)).fetchone()[0]


def apply_meta(db, vids, body):
    fields = body.model_fields_set
    if "tags" in fields and fields & {"add_tag_ids", "remove_tag_ids", "add_tag_names"}:
        raise HTTPException(400, "整套标签与差量标签不能同时提交")
    if not vids:
        return
    adding = set(body.add_tag_ids)
    removing = set(body.remove_tag_ids)
    for tid in adding | removing:
        if not db.execute("SELECT 1 FROM tags WHERE id=?", (tid,)).fetchone():
            raise HTTPException(409, "标签已经合并或删除，请刷新后重试")
    replacing = getattr(body, "tags", None) is not None
    names = body.tags if replacing else body.add_tag_names
    adding.update(tag_id(db, name.strip()) for name in names if name.strip())
    if adding & removing:
        raise HTTPException(400, "不能同时增减同一标签")
    changes = {
        k: getattr(body, k)
        for k in ("notes", "is_favorite", "rating")
        if k in fields and (k == "rating" or getattr(body, k) is not None)
    }
    changes["updated_at"] = now()
    sql = "UPDATE videos SET " + ",".join(k + "=?" for k in changes) + " WHERE id=?"
    db.executemany(sql, [(*changes.values(), vid) for vid in vids])
    for vid in vids:
        if replacing:
            db.execute("DELETE FROM video_tags WHERE vid=?", (vid,))
        db.executemany("DELETE FROM video_tags WHERE vid=? AND tid=?", [(vid, t) for t in removing])
        db.executemany("INSERT OR IGNORE INTO video_tags VALUES(?,?)", [(vid, t) for t in adding])


@router.patch("/videos/{vid}/meta")
def meta(vid: int, body: Meta):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        active_video(db, vid)
        before = revisions(db)
        apply_meta(db, [vid], body)
        return dict(tagged(db, [active_video(db, vid)])[0], before=before, after=revisions(db))


def revisions(db):
    return dict(db.execute("SELECT structural,value AS revision FROM change_state,library_revision").fetchone())


@router.post("/videos/batch-meta")
def batch_meta(body: Batch):
    if not 1 <= len(body.video_ids) <= 200:
        raise HTTPException(400, "每批请选择 1 至 200 部影片")
    ids = list(dict.fromkeys(body.video_ids))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        marks = ",".join("?" for _ in ids)
        valid = {
            row[0]
            for row in db.execute(
                "SELECT v.id" + JOIN + f"WHERE r.is_configured AND status='active' AND v.id IN ({marks})", ids
            )
        }
        apply_meta(db, valid, body)
        return {"updated": len(valid), "skipped_ids": [vid for vid in ids if vid not in valid]}


@router.get("/tags")
def tags(scope: Literal["active", "all"] = "active", sort: Literal["name", "count"] = "name"):
    sql = """WITH RECURSIVE links(tid,vid) AS (
        SELECT tid,vid FROM video_tags JOIN videos v ON vid=v.id JOIN roots r ON r.id=v.root_id
        WHERE v.status='active' AND r.is_configured
        UNION SELECT parent_id,vid FROM links JOIN tags ON tags.id=links.tid WHERE parent_id IS NOT NULL)
        SELECT t.id,t.name,t.parent_id,p.name AS parent_name,count(vid) AS count FROM tags t
        LEFT JOIN tags p ON p.id=t.parent_id """
    sql += "JOIN links ON tid=t.id" if scope == "active" else "LEFT JOIN video_tags ON tid=t.id"
    sql += " GROUP BY t.id ORDER BY " + ("count DESC," if sort == "count" else "") + "t.key"
    with database() as db:
        db.execute("BEGIN")
        aliases = {}
        for row in db.execute("SELECT * FROM tag_aliases ORDER BY alias"):
            aliases.setdefault(row["tag_id"], []).append(dict(id=row["id"], alias=row["alias"]))
        return [dict(r, aliases=aliases.get(r["id"], [])) for r in db.execute(sql)]


class Hierarchy(BaseModel):
    parent_id: int | None


@router.patch("/tags/{tid}/hierarchy")
def hierarchy(tid: int, body: Hierarchy):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        one(db, "SELECT id FROM tags WHERE id=?", (tid,))
        parent = body.parent_id
        seen = {tid}
        while parent is not None:
            if parent in seen:
                raise HTTPException(400, "父标签不能是自身或子孙标签")
            seen.add(parent)
            parent = one(db, "SELECT parent_id FROM tags WHERE id=?", (parent,))["parent_id"]
        db.execute("UPDATE tags SET parent_id=? WHERE id=?", (body.parent_id, tid))
    return body


class Alias(BaseModel):
    alias: str


@router.post("/tags/{tid}/aliases")
def add_alias(tid: int, body: Alias):
    alias = body.alias.strip()
    if not alias:
        raise HTTPException(400, "别名不能为空")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        one(db, "SELECT id FROM tags WHERE id=?", (tid,))
        key = alias.casefold()
        if alias_owner(db, key) or db.execute("SELECT 1 FROM tags WHERE key=?", (key,)).fetchone():
            raise HTTPException(409, "正式名称或别名已存在")
        aid = db.execute("INSERT INTO tag_aliases(tag_id,alias) VALUES(?,?)", (tid, alias)).lastrowid
        db.execute("UPDATE change_state SET structural=structural+1")
        return dict(id=aid, alias=alias)


@router.delete("/tags/{tid}/aliases/{aid}")
def delete_alias(tid: int, aid: int):
    with database() as db:
        if not db.execute("DELETE FROM tag_aliases WHERE id=? AND tag_id=?", (aid, tid)).rowcount:
            raise HTTPException(404, "别名不存在")
        db.execute("UPDATE change_state SET structural=structural+1")
    return dict(deleted=aid)


class TagName(BaseModel):
    name: str


@router.post("/tags", status_code=201)
def create_tag(body: TagName):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "标签名不能为空")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if alias_owner(db, name.casefold()) or db.execute("SELECT 1 FROM tags WHERE key=?", (name.casefold(),)).fetchone():
            raise HTTPException(409, "标签已存在")
        return {"id": tag_id(db, name), "name": name, "count": 0}


def preview(db, source_id, target_id=None, name=None):
    if name is not None:
        name = name.strip()
        if not name or target_id is not None:
            raise HTTPException(400, "请输入新名称或选择合并目标")
        if alias_owner(db, name.casefold()):
            raise HTTPException(409, "名称已被别名占用")
        existing = db.execute("SELECT id FROM tags WHERE key=?", (name.casefold(),)).fetchone()
        if existing and existing[0] != source_id:
            target_id = existing[0]
    elif source_id == target_id:
        raise HTTPException(400, "不能合并到自身")

    def snapshot(tid):
        row = db.execute("SELECT name FROM tags WHERE id=?", (tid,)).fetchone()
        if not row:
            raise HTTPException(409, "标签已变化，请重新预览")
        vids = [v[0] for v in db.execute("SELECT vid FROM video_tags WHERE tid=? ORDER BY vid", (tid,))]
        return {"id": tid, "name": row[0], "count": len(vids)}, vids

    source, src = snapshot(source_id)
    target, dst = snapshot(target_id) if target_id is not None else (None, [])
    # Bind to actual memberships, including changes that leave counts equal.
    digest = hashlib.sha256(json.dumps([source, src, target, dst, name]).encode()).hexdigest()
    return {
        "source": source,
        "target": target,
        "name": name,
        "count": len(src),
        "merged_count": len(set(src) | set(dst)),
        "baseline": digest,
    }


@router.get("/tags/{tid}/impact")
def impact(tid: int, target_id: int | None = None, name: str | None = None):
    with database() as db:
        db.execute("BEGIN")
        return preview(db, tid, target_id, name)


class Rename(TagName):
    baseline: str


class Merge(BaseModel):
    source_id: Identifier
    target_id: Identifier
    baseline: str


def checked_preview(db, source_id, baseline, **operation):
    plan = preview(db, source_id, **operation)
    if plan["baseline"] != baseline:
        raise HTTPException(409, "标签或关联已变化，请重新预览")
    return plan


@router.delete("/tags/{tid}")
def delete_tag(tid: int, baseline: str):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        plan = checked_preview(db, tid, baseline)
        db.execute("DELETE FROM tags WHERE id=?", (tid,))
        return {"deleted": plan["source"], "affected": plan["count"]}


def rewrite_tag_rules(db, old, new):
    for sid, raw in db.execute("SELECT id,filters_json FROM smart_playlists").fetchall():
        rules = json.loads(raw)
        changed = False
        for field, tags in rules.items():
            if field != "tags" and not field.endswith("_tags"):
                continue
            if not any(tag.strip().casefold() == old.casefold() for tag in tags):
                continue
            unique = {}
            for tag in tags:
                key = tag.strip().casefold()
                if key in (old.casefold(), new.casefold()):
                    tag = new
                unique.setdefault(tag.strip().casefold(), tag)
            rules[field] = list(unique.values())
            changed = True
        if changed:
            db.execute("""UPDATE smart_playlists SET filters_json=?,version=version+1,updated_at=?
                          WHERE id=?""", (json.dumps(rules, ensure_ascii=False), now(), sid))


def commit_tag(source_id, baseline, **operation):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        plan = checked_preview(db, source_id, baseline, **operation)
        rewrite_tag_rules(db, plan["source"]["name"], plan["target"]["name"] if plan["target"] else plan["name"])
        if plan["target"]:
            db.execute(
                "INSERT OR IGNORE INTO video_tags SELECT vid,? FROM video_tags WHERE tid=?",
                (plan["target"]["id"], source_id),
            )
            db.execute("UPDATE video_markers SET tag_id=?,updated_at=? WHERE tag_id=?",
                       (plan["target"]["id"], now(), source_id))
            db.execute("UPDATE tag_aliases SET tag_id=? WHERE tag_id=?", (plan["target"]["id"], source_id))
            db.execute("DELETE FROM tags WHERE id=?", (source_id,))
        else:
            name = plan["name"]
            db.execute("UPDATE tags SET name=?,key=? WHERE id=?", (name, name.casefold(), source_id))
        return plan


@router.patch("/tags/{tid}")
def rename_tag(tid: int, body: Rename):
    return commit_tag(tid, body.baseline, name=body.name)


@router.post("/tags/merge")
def merge_tags(body: Merge):
    return commit_tag(body.source_id, body.baseline, target_id=body.target_id)


@router.get("/stats")
def stats():
    with database() as db:
        db.execute("BEGIN")
        return cached_aggregate(db, "stats", _stats)


def _stats(db):
    return dict(
        db.execute(
            """SELECT count(*) total,coalesce(sum(size_bytes),0) bytes,
        coalesce(sum(is_favorite),0) favorites,coalesce(sum(play_count>0),0) played,
        (SELECT count(*) FROM folders JOIN roots ON root_id=id WHERE is_configured) folders
        FROM videos v JOIN roots r ON r.id=v.root_id WHERE status='active' AND is_configured"""
        ).fetchone()
    )


@router.get("/stats/insights")
def insights():
    active = JOIN + " WHERE v.status='active' AND r.is_configured"
    progress = "v.last_position_sec>3 AND (coalesce(v.duration_sec,0)<=0 OR v.last_position_sec<v.duration_sec)"
    with database() as db:
        db.execute("BEGIN")

        def rows(sql):
            return [dict(row) for row in db.execute(sql)]

        def candidates(condition, order="v.size_bytes"):
            return rows("""SELECT v.id,v.filename,r.name root_name,v.rel_path,v.size_bytes,
                        v.duration_sec,v.last_position_sec,v.rating""" + active +
                        f" AND {condition} ORDER BY {order} DESC,v.id LIMIT 20")

        overview = rows(f"""SELECT count(*) total_videos,coalesce(sum(size_bytes),0) total_bytes,
            coalesce(sum(duration_sec),0) total_duration_sec,count(*) FILTER(WHERE play_count>0) watched_count,
            count(*) FILTER(WHERE play_count>0 AND last_position_sec=0) estimated_completed,
            count(*) FILTER(WHERE {progress}) in_progress_count,
            count(*) FILTER(WHERE play_count=0) unwatched_count,coalesce(sum(play_count),0) total_play_count,
            count(*) FILTER(WHERE is_favorite) favorites_count,
            count(*) FILTER(WHERE EXISTS(SELECT 1 FROM video_tags WHERE vid=v.id)) tagged_count""" + active)[0]
        totals = "count(*) count,sum(size_bytes) bytes"
        return dict(
            # Playback clears the resume position at or near the end, but seeking
            # back to the start can also clear it. This is only an estimate.
            estimated_completed=overview.pop("estimated_completed"),
            overview=overview,
            by_root=rows("SELECT r.id root_id,r.name root_name," + totals + active +
                         " GROUP BY r.id ORDER BY bytes DESC,r.id"),
            by_format=rows("SELECT lower(ext) format," + totals + active +
                           " GROUP BY lower(ext) ORDER BY bytes DESC,format"),
            top_tags=rows("""SELECT t.name,count(*) count FROM video_tags vt JOIN tags t ON t.id=vt.tid
                         JOIN videos v ON v.id=vt.vid JOIN roots r ON r.id=v.root_id
                         WHERE v.status='active' AND r.is_configured GROUP BY t.id
                         ORDER BY count DESC,t.name LIMIT 10"""),
            large_unwatched=candidates("v.play_count=0"),
            in_progress=candidates(progress, "v.last_played_at"),
            low_rated=candidates("v.rating IN (1,2)"),
        )


@router.post("/playback/clear-history")
def clear_history():
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM playing")
        db.execute("DELETE FROM plays")
        db.execute("UPDATE videos SET play_count=0,last_position_sec=0,last_played_at=NULL")
    return {"ok": True}
