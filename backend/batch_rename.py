"""Plan and execute same-directory moves with reversible, collision-free staging."""
import hashlib
import json
import os
import re
import uuid
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from string import Formatter
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .db import database, disk_lock, now, root, video
from .files import rename_unique
from .moves import require, reserved_paths
from .paths import checked, component, stat_identity
from .playback import subtitle_suffix

router = APIRouter(prefix="/api/videos/batch-rename")


class Rule(BaseModel):
    video_ids: list[int] = Field(min_length=1, max_length=200)
    mode: Literal["template", "regex"]
    template: str = Field("{name}_{index:02d}", max_length=512)
    prefix: str = ""
    suffix: str = ""
    start_index: int = Field(1, ge=0)
    pattern: str = Field("", max_length=512)
    replacement: str = Field("", max_length=512)


class Apply(Rule):
    digest: str


def render(rule, path, index):
    try:
        if rule.mode == "regex":
            if not rule.pattern:
                raise ValueError
            stem = re.sub(rule.pattern, rule.replacement, path.stem)
        else:
            values = dict(name=path.stem, folder=path.parent.name, index=index,
                          prefix=rule.prefix, suffix=rule.suffix)
            for _, key, spec, conversion in Formatter().parse(rule.template):
                if key is not None and (key not in values or conversion or
                        (spec and (key != "index" or not re.fullmatch(r"0?\d{0,2}d", spec)))):
                    raise ValueError
            stem = rule.template.format_map(values)
    except (ValueError, IndexError, re.error, OverflowError, RecursionError):
        raise HTTPException(400, "模板或正则表达式无效")
    name = component(component(stem) + path.suffix)
    if len(name.encode("utf-16-le")) > 510:
        raise HTTPException(400, "文件名过长")
    return name


def stamp(path):
    require(path.is_file(), "源文件已移走")
    st = path.stat()
    return [stat_identity(st), st.st_size, st.st_mtime_ns]


def plan(db, rule):
    require(len(set(rule.video_ids)) == len(rule.video_ids), "不能重复选择影片")
    rows, moves, folders = [], [], {}
    for index, vid in enumerate(rule.video_ids, rule.start_index):
        v = video(db, vid)
        r = root(db, v["root_id"])
        require(v["status"] == "active" and r["is_available"], "影片非活跃或目录离线")
        src = checked(r, v["rel_path"])
        name = render(rule, src, index)
        item = dict(video_id=vid, old_name=src.name, new_name=name,
                    changed=name != src.name, conflict=None)
        rows.append(item)
        entry = dict(vid=vid, rid=r["id"], old=v["rel_path"],
                     new=Path(v["rel_path"]).with_name(name).as_posix(), stamp=stamp(src), movie=True)
        moves.append(entry)
        if not item["changed"]:
            continue
        if src.parent not in folders:
            folders[src.parent] = sorted(n for n in os.listdir(src.parent) if n.lower().endswith((".srt", ".vtt")))
        for sub in folders[src.parent]:
            try:
                suffix = subtitle_suffix(src, sub)
            except HTTPException:
                continue
            rel = Path(v["rel_path"]).with_name(sub)
            target = component(Path(name).stem + suffix)
            moves.append(dict(vid=vid, rid=r["id"], old=rel.as_posix(), new=rel.with_name(target).as_posix(),
                              stamp=stamp(checked(r, rel.as_posix())), movie=False))
    conflicts = validate(db, moves)
    for row in rows:
        row["conflict"] = conflicts.get(row["video_id"])
    digest = hashlib.sha256(json.dumps([moves, rows]).encode()).hexdigest()
    return dict(items=rows, digest=digest), [m for m in moves if m["old"] != m["new"]]


def validate(db, moves):
    sources = Counter((m["rid"], m["old"].casefold()) for m in moves)
    targets = Counter((m["rid"], m["new"].casefold()) for m in moves)
    conflicts = {}
    reserved, indexed, names = {}, {}, {}
    for rid in {m["rid"] for m in moves}:
        reserved[rid] = reserved_paths(db, rid)
        indexed[rid] = {r[0].casefold(): r[1] for r in db.execute(
            "SELECT rel_path,id FROM videos WHERE root_id=? AND status='active'", (rid,))}
    for m in moves:
        rid, vid = m["rid"], m["vid"]
        old, new = m["old"].casefold(), m["new"].casefold()
        r = root(db, rid)
        require(r["is_available"], "目录离线")
        src = checked(r, m["old"])
        if src.parent not in names:
            names[src.parent] = set(os.listdir(src.parent))
        require(src.name in names[src.parent] and stamp(src) == m["stamp"], "文件已被替换、修改或移走")
        target = Path(m["new"])
        require(target.parent == Path(m["old"]).parent and target.suffix == src.suffix,
                "目标目录或扩展名已改变")
        component(target.name)
        if m["movie"]:
            v = video(db, vid)
            require(indexed[rid].get(old) == vid and v["rel_path"] == m["old"]
                    and v["file_identity"] == m["stamp"][0], "影片位置或身份已改变")
        if old in reserved[rid] or new in reserved[rid]:
            conflicts[vid] = "有未完成的文件操作"
        elif sources[rid, old] > 1 or targets[rid, new] > 1:
            conflicts[vid] = "目标重名或字幕归属不明确"
        elif not sources[rid, new] and (new in indexed[rid] or os.path.lexists(src.with_name(Path(m["new"]).name))):
            conflicts[vid] = "目标已存在"
    return conflicts


def execute(db, moves):
    # Hold the disk lock through commit. Reverse phase two before restoring sources.
    with ExitStack() as rollback:
        staged = []
        for m in moves:
            src = checked(root(db, m["rid"]), m["old"])
            require(stamp(src) == m["stamp"], "源文件已改变")
            temp = src.with_name(".rename-" + uuid.uuid4().hex)
            rename_unique(src, temp)
            rollback.callback(rename_unique, temp, src)
            staged.append((m, temp, src.with_name(Path(m["new"]).name)))
            if m["movie"]:
                db.execute("UPDATE videos SET rel_path=? WHERE id=?", (temp.name, m["vid"]))
        for m, temp, dst in staged:
            rename_unique(temp, dst)
            rollback.callback(rename_unique, dst, temp)
            if m["movie"]:
                db.execute("UPDATE videos SET rel_path=?,filename=?,updated_at=? WHERE id=?",
                           (m["new"], dst.name, now(), m["vid"]))
        db.commit()
        rollback.pop_all()


@router.post("/preview")
def preview(rule: Rule):
    with database() as db:
        db.execute("BEGIN")
        return plan(db, rule)[0]


@router.post("/apply")
def apply(rule: Apply):
    with disk_lock, database() as db:
        db.execute("BEGIN IMMEDIATE")
        result, moves = plan(db, rule)
        require(result["digest"] == rule.digest, "预览已失效，请重新预览")
        require(moves and not any(i["conflict"] for i in result["items"]), "存在冲突或没有变化")
        bid = db.execute("INSERT INTO rename_batches(snapshot,created_at) VALUES(?,?)",
                         (json.dumps(moves), now())).lastrowid
        execute(db, moves)
        return dict(batch_id=bid, renamed_count=sum(m["movie"] for m in moves))


@router.post("/undo/{bid}")
def undo(bid: int):
    with disk_lock, database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT snapshot FROM rename_batches WHERE id=? AND undone_at IS NULL", (bid,)).fetchone()
        require(row, "批次不存在或已撤销")
        moves = [dict(m, old=m["new"], new=m["old"]) for m in json.loads(row[0])]
        try:
            require(not validate(db, moves), "原名已被占用，无法撤销")
        except HTTPException as exc:
            raise HTTPException(409, exc.detail) from exc
        db.execute("UPDATE rename_batches SET undone_at=? WHERE id=?", (now(), bid))
        execute(db, moves)
        return dict(batch_id=bid, renamed_count=sum(m["movie"] for m in moves))
