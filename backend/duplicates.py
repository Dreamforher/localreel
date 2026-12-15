"""Manual duplicate scans. Only a reviewed, still-current match can be resolved."""
from itertools import combinations
import hashlib
import json
import logging
import os
import uuid
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import Event, Lock, Thread
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool

from . import auth, duplicate_visual, files, library, moves, playlists
from .db import database, disk_lock, now, root, video
from .moves import require
from .scheduler import LOW, RECOVERY
from .paths import checked, stat_identity

router = APIRouter(prefix="/api/duplicates")
log = logging.getLogger(__name__)
ALGORITHM = 1
SAMPLE = 64 * 1024
BLOCK = 1024 * 1024
CHANGED = "文件或路径已变动，请重新扫描片库并检测重复影片"
Mode = Literal["exact", "visual"]


class Scan(BaseModel, extra="forbid"):
    mode: Mode = "exact"
    cross_root_only: StrictBool = False


class Resolve(BaseModel, extra="forbid"):
    keep_id: library.Identifier
    trash_ids: list[library.Identifier] = Field(min_length=1)
    mode: Mode = "exact"
    merge_metadata: StrictBool = True
    baseline: dict[str, dict[str, str]] = Field(default_factory=dict)
    note_choice: Literal["keep", "merge"] | library.Identifier = "keep"
    rating_choice: Literal["keep", "max"] | library.Identifier = "keep"


class Cancelled(Exception):
    pass


def stamp(stat):
    return stat_identity(stat), stat.st_size, stat.st_mtime_ns


@dataclass
class Source:
    row: dict
    directory: dict
    stamp: tuple
    digest: str = ""

    @property
    def vid(self):
        return self.row["id"]

    def verify(self, file):
        current = stamp(os.fstat(file.fileno()))
        path = checked(self.directory, self.row["rel_path"])
        require(current == self.stamp == stamp(path.stat()), CHANGED)

    def same_entry(self, row):
        return all(row[k] == self.row[k] for k in ("root_id", "rel_path", "file_identity", "size_bytes", "mtime"))

    def check_index(self, db, reserved=False):
        current = video(db, self.vid)
        directory = root(db, self.directory["id"])
        require(directory["is_configured"] and directory["is_available"] and
                directory["storage_identity"] == self.directory["storage_identity"] and
                directory["path"] == self.directory["path"] and current["status"] == "active" and
                self.same_entry(current) and
                (reserved or current["rel_path"].casefold() not in moves.reserved_paths(db, current["root_id"])), CHANGED)
        return current


def hash_file(file, size, partial, pause):
    digest = hashlib.sha256()
    if partial:
        for pos in (0, max(0, (size - SAMPLE) // 2), max(0, size - SAMPLE)):
            pause()
            file.seek(pos)
            digest.update(file.read(SAMPLE))
    else:
        file.seek(0)
        remaining = size
        while remaining:
            pause()
            chunk = file.read(min(BLOCK, remaining))
            require(chunk, CHANGED)
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def fingerprint(db, source, partial, pause):
    cached = db.execute("SELECT * FROM video_hashes WHERE video_id=?", (source.vid,)).fetchone()
    hit = cached and (cached["algo_version"], cached["file_identity"], cached["source_size"],
                      cached["source_mtime_ns"]) == (ALGORITHM, *source.stamp)
    sample = cached["partial_sha256"] if hit else ""
    full = cached["full_sha256"] if hit else ""
    with checked(source.directory, source.row["rel_path"]).open("rb") as file:
        source.verify(file)
        value = sample if partial else full
        if not value:
            value = hash_file(file, source.stamp[1], partial, pause)
        source.verify(file)
    if value != (sample if partial else full):
        with db:
            db.execute("BEGIN IMMEDIATE")
            source.check_index(db)
            db.execute("""INSERT OR REPLACE INTO video_hashes VALUES(?,?,?,?,?,?,?,?)""",
                       (source.vid, ALGORITHM, *source.stamp, value if partial else sample,
                        full if partial else value, now()))
    return value


@dataclass
class Match:
    kind: Mode
    sources: list[Source]
    similarity: float = 1.

    def crosses(self):
        return len({s.row["root_id"] for s in self.sources}) >= 2

    def result(self, rows, preferred):
        members = [rows[s.vid] for s in self.sources if s.vid in rows and s.same_entry(rows[s.vid])]
        if len(members) < 2:
            return
        links = Counter(v["file_identity"] for v in members)
        copies = []
        for v in members:
            duration = v["duration_sec"]
            bitrate = round(v["size_bytes"] * 8 / duration) if duration and duration > 0 else None
            copies.append(dict(id=v["id"], filename=v["filename"], root_id=v["root_id"],
                               root_name=v["root_name"], rel_path=v["rel_path"], size=v["size_bytes"],
                               duration=duration, width=v["width"], height=v["height"], bitrate=bitrate,
                               favorite=bool(v["is_favorite"]), rating=v["rating"], notes=v["notes"],
                               play_count=v["play_count"], tags=v["tags"], thumb_status=v["thumb_status"],
                               cover_version=v["cover_version"],
                               hardlink_group=v["file_identity"] if links[v["file_identity"]] > 1 else None))

        def priority(v):
            if self.kind == "visual":
                return (str(v["root_id"]) == preferred, (v["width"] or 0) * (v["height"] or 0),
                        v["bitrate"] or 0, v["size"])
            return (str(v["root_id"]) == preferred, v["favorite"], v["rating"] or 0,
                    len(v["tags"]), bool(v["notes"]), v["play_count"])

        recommended = max(copies, key=priority)["id"]
        return dict(type=self.kind, similarity=self.similarity, copies=copies,
                    hardlink_groups=sum(n > 1 for n in links.values()),
                    redundant_bytes=(len(links) - 1) * copies[0]["size"] if self.kind == "exact" else 0,
                    baseline={str(v["id"]): v["baseline"] for v in members},
                    recommended_keep_id=recommended)


def totals(matches, cross):
    selected = [m for m in matches if not cross or m.crosses()]
    links = Counter(s.stamp[0] for m in selected if m.kind == "exact" for s in m.sources)
    return dict(exact_groups=sum(m.kind == "exact" for m in selected),
                visual_groups=sum(m.kind == "visual" for m in selected),
                hardlink_groups=sum(n > 1 for n in links.values()))


class Scanner:
    def __init__(self, sprites):
        self.sprites = sprites
        self.scheduler = sprites.scheduler
        self.lock = Lock()
        self.foreground = Lock()
        self.stop = Event()
        self.closed = False
        self.thread = None
        self.matches = []
        self.status = self.initial(Scan(), False)

    @staticmethod
    def initial(body, running):
        return dict(**body.model_dump(), running=running, stage="size" if running else "idle",
                    truncated=False, candidates_checked=0, comparisons=0,
                    done=0, total=0, uncovered_count=0, changed_count=0, error=None, updated_at=now(),
                    **totals([], False))

    def update(self, **fields):
        with self.lock:
            self.status.update(fields, updated_at=now())

    def start(self, body):
        with self.lock:
            if self.closed:
                raise HTTPException(503, "查重服务正在关闭")
            require(not self.status["running"], "已有检测任务正在运行")
            self.stop.clear()
            self.status = self.initial(body, True)
            self.matches = []
            self.thread = Thread(target=self.run, args=(body,), name="duplicates", daemon=True)
            self.thread.start()
            return self.status.copy()

    def wake_for_stop(self):
        with self.lock:
            self.closed = True
            self.stop.set()

    def close(self):
        self.wake_for_stop()
        if self.thread:
            self.thread.join()

    def pause(self, rid=None):
        while self.sprites.covers.busy() or self.scheduler.busy(LOW, rid):
            if self.stop.wait(.05):
                raise Cancelled
        if self.stop.is_set():
            raise Cancelled

    def changed(self, db, vid):
        with db:
            db.execute("DELETE FROM video_hashes WHERE video_id=?", (vid,))
        self.update(changed_count=self.status["changed_count"] + 1)

    def exact(self, db):
        roots = {r["id"]: dict(r) for r in db.execute("SELECT * FROM roots WHERE is_configured AND is_available")}
        reserved = {rid: moves.reserved_paths(db, rid) for rid in roots}
        rows = db.execute("""SELECT v.* FROM videos v JOIN roots r ON v.root_id=r.id
            WHERE v.status='active' AND v.size_bytes>0 AND r.is_configured AND r.is_available
            ORDER BY v.id""").fetchall()
        self.update(total=len(rows))
        physical = defaultdict(list)
        for n, row in enumerate(rows, 1):
            self.pause(row["root_id"])
            self.update(done=n)
            rid = row["root_id"]
            if rid not in roots or row["rel_path"].casefold() in reserved[rid]:
                continue
            try:
                stat = checked(roots[rid], row["rel_path"]).stat()
                snapshot = stamp(stat)
                require(snapshot[:2] == (row["file_identity"], row["size_bytes"]) and
                        row["mtime"] == stat.st_mtime, CHANGED)
                physical[snapshot[0]].append(Source(dict(row), roots[rid], snapshot))
            except (HTTPException, OSError):
                self.changed(db, row["id"])

        buckets = defaultdict(list)
        for copies in physical.values():
            buckets[copies[0].stamp[1]].append(copies[0])
        for stage in ("partial", "full"):
            candidates = [s for group in buckets.values() if len(group) > 1 for s in group]
            buckets = defaultdict(list)
            self.update(stage=stage, done=0, total=len(candidates))
            for n, source in enumerate(candidates, 1):
                def checkpoint():
                    self.pause(source.row["root_id"])

                checkpoint()
                try:
                    value = fingerprint(db, source, stage == "partial", checkpoint)
                    buckets[value].append(source)
                    if stage == "full":
                        for item in physical[source.stamp[0]]:
                            item.digest = value
                except (HTTPException, OSError):
                    for item in physical.pop(source.stamp[0]):
                        self.changed(db, item.vid)
                self.update(done=n)

        # Use the physical identity as a fallback for hard links with no other size match.
        self.update(stage="verify", done=0, total=sum(map(len, physical.values())))
        groups = defaultdict(list)
        sources = []
        for key, copies in physical.items():
            for source in copies:
                self.pause(source.row["root_id"])
                self.update(done=self.status["done"] + 1)
                try:
                    require(stamp(checked(source.directory, source.row["rel_path"]).stat()) == source.stamp, CHANGED)
                except (OSError, HTTPException):
                    self.changed(db, source.vid)
                    continue
                groups[source.digest or key].append(source)
                sources.append(source)
        return [Match("exact", group) for group in groups.values() if len(group) > 1], sources

    @contextmanager
    def suspend_sprites(self, *, wait=True):
        # FFmpeg's Windows reader can prevent a verified handle from opening
        # with DELETE access. Let it yield before taking any DB or disk lock.
        require(self.foreground.acquire(blocking=wait), "检测或清理正在进行，请稍后重试")
        self.sprites.scanning.set()
        try:
            with self.sprites.low_priority:
                yield
        finally:
            self.sprites.scanning.clear()
            self.sprites.wake.set()
            self.foreground.release()

    def run(self, body):
        stage, error, matches = "done", None, []
        try:
            with self.suspend_sprites(), database() as db:
                exact, sources = self.exact(db)
                self.update(**totals(exact, body.cross_root_only))
                visual = []
                if body.mode == "visual":
                    for a, b, score in duplicate_visual.pairs(sources, self.pause, self.update, db):
                        group = Match("visual", [a, b], score)
                        visual.append(group)
                        if not body.cross_root_only or group.crosses():
                            self.update(visual_groups=self.status["visual_groups"] + 1)
                self.pause()
                matches = exact + visual
        except Cancelled:
            stage = "cancelled"
        except Exception:
            log.exception("重复影片检测失败")
            stage, error = "failed", "检测失败，请检查主机日志"
        finally:
            with self.lock:
                self.matches = matches
                self.status.update(stage=stage, running=False, error=error, updated_at=now(),
                                   **totals(matches, body.cross_root_only))

    def results(self, cross, preferred, page=1, page_size=None, include_ignored=False):
        with self.lock:
            status, matches = self.status.copy(), self.matches
        if cross is None:
            cross = status["cross_root_only"]
        if cross:
            matches = [m for m in matches if m.crosses()]
        if matches and not include_ignored:
            with database() as db:
                ignored = set(map(tuple, db.execute("SELECT video_a,video_b,kind FROM duplicate_ignores")))
            if ignored:
                matches = [m for m in matches if not all(
                    (a, b, "any") in ignored or (a, b, m.kind) in ignored
                    for a, b in combinations(sorted(s.vid for s in m.sources), 2))]
        total = len(matches)
        if page_size:
            matches = matches[(page - 1) * page_size:page * page_size]
        ids = list({s.vid for m in matches for s in m.sources})
        rows = {}
        with database() as db:
            db.execute("BEGIN")
            preferred = str(preferred or auth.get(db, "preferred_root_id"))
            reserved = {rid: moves.reserved_paths(db, rid)
                        for rid in {s.row["root_id"] for m in matches for s in m.sources}}
            for i in range(0, len(ids), 500):
                batch = ids[i:i + 500]
                marks = ",".join("?" for _ in batch)
                query = "SELECT " + library.COLS + library.JOIN + f"""
                    WHERE v.id IN ({marks}) AND v.status='active' AND r.is_configured AND r.is_available"""
                rows.update((r["id"], r) for r in library.tagged(db, db.execute(query, batch))
                            if r["rel_path"].casefold() not in reserved.get(r["root_id"], ()))
            for row in rows.values():
                row["baseline"] = baseline(db, row)
        groups = []
        for match in matches:
            group = match.result(rows, preferred)
            if group and (not cross or len({v["root_id"] for v in group["copies"]}) >= 2):
                groups.append(group)
        return dict(groups=groups, total_candidates=total, truncated=status["truncated"],
                    redundant_bytes=sum(g["redundant_bytes"] for g in groups),
                    uncovered_count=status["uncovered_count"], cross_root_only=cross, mode=status["mode"])

    def reviewed(self, body, ids):
        with self.lock:
            for group in self.matches:
                if group.kind == body.mode:
                    members = {s.vid: s for s in group.sources}
                    if members.keys() >= set(ids):
                        return [members[vid] for vid in ids]
        raise HTTPException(409, "未找到对应的检测结果，请重新检测并复核")

    def remove(self, ids):
        with self.lock:
            remaining = []
            for m in self.matches:
                sources = [s for s in m.sources if s.vid not in ids]
                if len(sources) > 1:
                    remaining.append(Match(m.kind, sources, m.similarity))
            self.matches = remaining
            self.status.update(updated_at=now(), **totals(remaining, self.status["cross_root_only"]))


@router.post("/scan")
def scan(request: Request, body: Scan = Scan()):
    return request.app.state.duplicates.start(body)


@router.get("/status")
def status(request: Request):
    scanner = request.app.state.duplicates
    with scanner.lock:
        return scanner.status.copy()


@router.post("/cancel")
def cancel(request: Request):
    scanner = request.app.state.duplicates
    with scanner.lock:
        scanner.stop.set()
        return scanner.status.copy()


@router.get("/results")
def results(request: Request, cross_root_only: bool | None = None, preferred_root_id: int | None = None,
            include_ignored: bool = False, page: int = Query(1, ge=1), page_size: int | None = Query(None, ge=1, le=200)):
    return request.app.state.duplicates.results(cross_root_only, preferred_root_id, page, page_size, include_ignored)


class Ignore(BaseModel):
    video_ids: list[int] = Field(min_length=2, max_length=500)
    kind: Literal["exact", "visual", "any"] = "any"
    reason: Literal["not_duplicate", "different_version"] = "not_duplicate"


@router.post("/ignore")
def ignore(body: Ignore):
    ids = sorted(set(body.video_ids))
    if len(ids) < 2:
        raise HTTPException(400, "至少选择两部不同影片")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        for vid in ids:
            library.active_video(db, vid)
        stamp = now()
        db.executemany("""INSERT INTO duplicate_ignores(video_a,video_b,kind,reason,created_at)
            VALUES(?,?,?,?,?) ON CONFLICT(video_a,video_b,kind) DO UPDATE SET
            reason=excluded.reason,created_at=excluded.created_at""",
            ((a, b, body.kind, body.reason, stamp) for a, b in combinations(ids, 2)))
    return dict(ignored_count=len(ids) * (len(ids) - 1) // 2)


@router.get("/ignores")
def ignores():
    with database() as db:
        return [dict(r) for r in db.execute("""SELECT i.*,a.filename AS name_a,b.filename AS name_b,
            ra.path || '/' || a.rel_path AS path_a,rb.path || '/' || b.rel_path AS path_b
            FROM duplicate_ignores i JOIN videos a ON a.id=i.video_a JOIN videos b ON b.id=i.video_b
            JOIN roots ra ON ra.id=a.root_id JOIN roots rb ON rb.id=b.root_id ORDER BY i.id DESC""")]


@router.delete("/ignores/{ignore_id}")
def unignore(ignore_id: int):
    with database() as db:
        if not db.execute("DELETE FROM duplicate_ignores WHERE id=?", (ignore_id,)).rowcount:
            raise HTTPException(404, "忽略记录不存在")
    return dict(deleted=ignore_id)


def baseline(db, row):
    def token(value):
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()

    lists = [tuple(r) for r in db.execute("""SELECT playlist_id,version FROM playlist_items
             JOIN playlists ON id=playlist_id WHERE video_id=? ORDER BY playlist_id""", (row["id"],))]
    return dict(fields=token([row["notes"], row["rating"]]), playlists=token(lists))


def review(db, body, sources, reserved=False):
    rows = [s.check_index(db, reserved) for s in sources]
    if body.merge_metadata:
        for row in rows:
            expected = body.baseline.get(str(row["id"]), {})
            current = baseline(db, row)
            require(expected.get("fields") == current["fields"] and
                    (row["id"] == body.keep_id or expected.get("playlists") == current["playlists"]),
                    "备注、评分或片单已变动，请刷新结果并重新复核")
    return rows


def merge(db, body, rows, affected):
    keep = body.keep_id
    trash = set(body.trash_ids)

    def decide(field, choice):
        values = {v["id"]: v[field] for v in rows if v[field]}
        distinct = list(dict.fromkeys(values.values()))
        if len(distinct) <= 1:
            return distinct[0] if distinct else None
        if choice == "merge":
            return "\n\n".join(distinct)
        if choice == "max":
            return max(distinct)
        return values.get(keep if choice == "keep" else choice, distinct[0])

    db.execute("UPDATE videos SET is_favorite=?,notes=?,rating=?,updated_at=? WHERE id=?",
               (any(v["is_favorite"] for v in rows), decide("notes", body.note_choice) or "",
                decide("rating", body.rating_choice), now(), keep))
    db.executemany("INSERT OR IGNORE INTO video_tags SELECT ?,tid FROM video_tags WHERE vid=?",
                   ((keep, vid) for vid in trash))
    for playlist in affected:
        pid = playlist["playlist_id"]
        # Replace at the first occurrence and retain that slot's added_at.
        ordered = {}
        for item in playlist["items_order"]:
            vid = item["video_id"]
            ordered.setdefault(keep if vid in trash else vid, item["added_at"])
        db.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
        db.executemany("INSERT INTO playlist_items VALUES(?,?,?,?)",
                       ((pid, vid, i, added) for i, (vid, added) in enumerate(ordered.items())))
        playlists.advance(db, pid)
    return len(affected)


def recover():
    # The final DB transaction atomically publishes metadata, trash status and
    # 'done'. A surviving intent therefore always means undo, even mid-batch.
    with disk_lock, database() as db:
        jobs = db.execute("SELECT * FROM duplicate_cleanup_log WHERE state='pending'").fetchall()
        for job in jobs:
            try:
                v = video(db, job["trash_video_id"])
                directory = root(db, v["root_id"])
                require(v["status"] == "active" and v["rel_path"] == job["orig_path"] and
                        v["root_id"] == job["root_id"] and v["file_identity"] == job["file_identity"]
                        and job["trash_path"].startswith(".trash/"), CHANGED)
                original = checked(directory, job["orig_path"], configured=False)
                target = checked(directory, job["trash_path"], trash=True, configured=False)
                expected = job["file_identity"], job["source_size"], job["source_mtime_ns"]
                if not original.exists():
                    with moves.held(target, deletable=True, writable=True) as file:
                        require(stamp(os.fstat(file.fileno())) == expected == stamp(target.stat()), CHANGED)
                        moves.publish(file, original)
                require(not target.exists() and stamp(original.stat()) == expected,
                        "原路径冲突，已保留现场，请移走占用原路径的文件")
                with db:
                    db.execute("UPDATE duplicate_cleanup_log SET state='rolled_back',error=NULL,updated_at=? WHERE id=?",
                               (now(), job["id"]))
            except (OSError, HTTPException) as exc:
                reason = getattr(exc, "detail", str(exc))
                if reason != job["error"]:
                    with db:
                        db.execute("UPDATE duplicate_cleanup_log SET error=?,updated_at=? WHERE id=?",
                                   (reason, now(), job["id"]))


def cleanup(db, body, sources, handles):
    destinations = {}
    for s in sources[1:]:
        checked(s.directory, ".trash", trash=True).mkdir(exist_ok=True)
        destinations[s.vid] = ".trash/" + uuid.uuid4().hex + s.row["ext"]
    for s in sources:
        s.verify(handles[s.vid])
    with db:
        db.execute("BEGIN IMMEDIATE")
        review(db, body, sources)
        intents = {}
        for s in sources[1:]:
            intents[s.vid] = db.execute("""INSERT INTO duplicate_cleanup_log(
                keep_video_id,trash_video_id,orig_path,trash_path,state,created_at,updated_at,
                root_id,file_identity,source_size,source_mtime_ns) VALUES(?,?,?,?,'pending',?,?,?,?,?,?)""",
                (body.keep_id, s.vid, s.row["rel_path"], destinations[s.vid], now(), now(),
                 s.directory["id"], *s.stamp)).lastrowid
    # The committed reservations, disk_lock and open handles span publication.
    # No SQLite writer is held during any filesystem call or volume flush.
    for s in sources[1:]:
        target = checked(s.directory, destinations[s.vid], trash=True)
        s.verify(handles[s.vid])
        moves.publish(handles[s.vid], target)
        require(stamp(target.stat()) == s.stamp, CHANGED)
    sources[0].verify(handles[body.keep_id])
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = review(db, body, sources, reserved=True)
        snapshot = capture_batch(db, rows, sources, destinations, body)
        affected = merge(db, body, rows, snapshot["playlists"]) if body.merge_metadata else 0
        for s in sources[1:]:
            require(db.execute("SELECT 1 FROM duplicate_cleanup_log WHERE id=? AND state='pending'",
                               (intents[s.vid],)).fetchone(), CHANGED)
            db.execute("""UPDATE videos SET status='trashed',trash_rel_path=?,deleted_at=?,updated_at=?
                          WHERE id=?""", (destinations[s.vid], now(), now(), s.vid))
            db.execute("UPDATE duplicate_cleanup_log SET state='done',updated_at=? WHERE id=?",
                       (now(), intents[s.vid]))
        snapshot["keep_after"] = metadata(db, video(db, body.keep_id))
        batch_id = db.execute("""INSERT INTO duplicate_undo_records(keep_video_id,snapshot_json,created_at)
                               VALUES(?,?,?)""", (body.keep_id, json.dumps(snapshot, ensure_ascii=False), now())).lastrowid
    return affected, batch_id


@router.post("/resolve")
def resolve(request: Request, body: Resolve):
    scanner = request.app.state.duplicates
    ids = [body.keep_id, *body.trash_ids]
    if len(set(ids)) != len(ids) or any(isinstance(c, int) and c not in ids
                                       for c in (body.note_choice, body.rating_choice)):
        raise HTTPException(400, "请检查保留项、待移入回收站项及冲突选择")
    if body.mode == "visual" and len(body.trash_ids) != 1:
        raise HTTPException(400, "画面相似结果仅支持逐对人工复核")
    sources = scanner.reviewed(body, ids)
    require(len({s.stamp[0] for s in sources}) == len(ids), "硬链接共享同一文件，无法合并清理")
    handles = {}
    with scanner.suspend_sprites(wait=False), ExitStack() as stack, database() as db:
        stack.enter_context(scanner.scheduler.claim(RECOVERY, *(s.row["root_id"] for s in sources)))
        for s in sources:
            try:
                s.check_index(db)
                path = checked(s.directory, s.row["rel_path"])
                deleting = s.vid != body.keep_id
                file = stack.enter_context(moves.held(path, deletable=deleting, writable=deleting))
                handles[s.vid] = file
                s.verify(file)
                if body.mode == "exact":
                    # Never trust even a valid cache for cleanup.
                    require(s.digest and moves.digest(file) == s.digest == sources[0].digest, CHANGED)
                s.verify(file)
            except (OSError, HTTPException) as exc:
                with db:
                    db.execute("DELETE FROM video_hashes WHERE video_id=?", (s.vid,))
                raise HTTPException(409, CHANGED + "，或关闭正在占用文件的程序") from exc
        with disk_lock:
            try:
                affected, batch_id = cleanup(db, body, sources, handles)
            except Exception:
                stack.close()
                recover()
                raise
        scanner.remove(set(body.trash_ids))
    return dict(keep_id=body.keep_id, trashed_ids=body.trash_ids, merged=body.merge_metadata,
                playlists_updated=affected, undo_batch_id=batch_id,
                message="已移入 .trash，软删不立即释放磁盘空间，请确认无误后在主机手动清理。")


def metadata(db, row):
    tags = [dict(t) for t in db.execute("""SELECT id,name FROM video_tags JOIN tags ON tid=id
                                         WHERE vid=? ORDER BY id""", (row["id"],))]
    return dict(tags=tags, favorite=row["is_favorite"], rating=row["rating"], notes=row["notes"])


def capture_batch(db, rows, sources, destinations, body):
    videos = []
    for row, source in zip(rows, sources):
        videos.append(dict(id=row["id"], filename=row["filename"], rel_path=row["rel_path"],
                           root_id=row["root_id"], root_path=source.directory["path"],
                           storage_identity=source.directory["storage_identity"],
                           trash_path=destinations.get(row["id"]), file_identity=row["file_identity"],
                           size=row["size_bytes"], mtime=row["mtime"], mtime_ns=source.stamp[2],
                           **metadata(db, row)))
    affected = {r[0] for vid in body.trash_ids for r in db.execute(
        "SELECT playlist_id FROM playlist_items WHERE video_id=?", (vid,))}
    lists = []
    for pid in sorted(affected):
        version = db.execute("SELECT version FROM playlists WHERE id=?", (pid,)).fetchone()[0]
        order = [dict(r) for r in db.execute("""SELECT video_id,position,added_at FROM playlist_items
                                              WHERE playlist_id=? ORDER BY position""", (pid,))]
        lists.append(dict(playlist_id=pid, version=version, items_order=order))
    return dict(videos=videos, playlists=lists, merged=body.merge_metadata)


@router.get("/history")
def history():
    with database() as db:
        records = []
        for row in db.execute("SELECT * FROM duplicate_undo_records ORDER BY created_at DESC,batch_id DESC LIMIT 100"):
            entry = dict(row)
            keep, *copies = json.loads(entry.pop("snapshot_json"))["videos"]
            records.append(dict(**entry, keep_filename=keep["filename"], trash_count=len(copies),
                                trash_filenames=[v["filename"] for v in copies]))
        return records


def check_undo(db, batch_id, snapshot, *, reserved=False):
    record = db.execute("SELECT state FROM duplicate_undo_records WHERE batch_id=?", (batch_id,)).fetchone()
    require(record and record[0] == "available", "该批次已经撤销或失效，请刷新清理记录")
    directories = {}
    paths = {}
    for index, item in enumerate(snapshot["videos"]):
        vid, rid = item["id"], item["root_id"]
        label = ("副本" if index else "保留件") + "「" + item["filename"] + "」"
        if rid not in directories:
            directories[rid] = root(db, rid)
            paths[rid] = moves.reserved_paths(db, rid)
        directory = directories[rid]
        require(directory["is_configured"] and directory["is_available"] and
                directory["storage_identity"] == item["storage_identity"] and directory["path"] == item["root_path"],
                label + "所在的根目录已离线或改变")
        row = db.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
        require(row and row["status"] == ("trashed" if index else "active")
                and row["trash_rel_path"] == item["trash_path"] and row["size_bytes"] == item["size"]
                and all(row[k] == item[k] for k in ("root_id", "rel_path", "filename", "file_identity", "mtime")),
                label + "的文件记录已变动，请人工核对")
        expected = item if index else snapshot["keep_after"]
        require(all(expected[k] == value for k, value in metadata(db, row).items()),
                label + "的标签、收藏、评分或备注已修改，请人工核对")
        if index:
            require(not moves.active_at(db, rid, item["rel_path"], vid), label + "原路径已有活动索引")
            require(item["trash_path"].startswith(".trash/"), label + "的回收站路径无效")
        if reserved and index:
            require(db.execute("""SELECT 1 FROM file_intents WHERE vid=? AND action='duplicate_undo'
                               AND src_root=? AND src_rel=? AND dst_root=? AND dst_rel=?""",
                               (vid, rid, item["trash_path"], rid, item["rel_path"])).fetchone(),
                    label + "的还原预订已变动")
        else:
            require(item["rel_path"].casefold() not in paths[rid] and
                    (not index or item["trash_path"].casefold() not in paths[rid]),
                    label + "的路径有未完成的文件操作")
    if not snapshot["merged"]:
        return directories
    for playlist in snapshot["playlists"]:
        require(db.execute("SELECT 1 FROM playlists WHERE id=? AND version=?",
                           (playlist["playlist_id"], playlist["version"] + 1)).fetchone(),
                f"受影响的片单（编号 {playlist['playlist_id']}）已修改或删除，请人工核对")
    return directories


def restore_metadata(db, batch_id, snapshot):
    with db:
        db.execute("BEGIN IMMEDIATE")
        check_undo(db, batch_id, snapshot, reserved=True)
        for item in snapshot["videos"]:
            vid = item["id"]
            db.execute("""UPDATE videos SET status='active',trash_rel_path=NULL,deleted_at=NULL,
                       is_favorite=?,rating=?,notes=?,updated_at=? WHERE id=?""",
                       (item["favorite"], item["rating"], item["notes"], now(), vid))
            db.execute("DELETE FROM video_tags WHERE vid=?", (vid,))
            db.executemany("INSERT INTO video_tags VALUES(?,?)", ((vid, tag["id"]) for tag in item["tags"]))
            if item["trash_path"]:
                files.parents(db, item["root_id"], item["rel_path"].rpartition("/")[0])
                db.execute("DELETE FROM file_intents WHERE vid=?", (vid,))
        if snapshot["merged"]:
            for playlist in snapshot["playlists"]:
                pid = playlist["playlist_id"]
                db.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
                db.executemany("INSERT INTO playlist_items VALUES(?,?,?,?)",
                               ((pid, r["video_id"], r["position"], r["added_at"]) for r in playlist["items_order"]))
                playlists.advance(db, pid)
        db.execute("UPDATE duplicate_undo_records SET state='undone',undone_at=? WHERE batch_id=?", (now(), batch_id))


def undo_batch(db, batch_id, snapshot):
    with db:
        db.execute("BEGIN")
        directories = check_undo(db, batch_id, snapshot)
    with ExitStack() as stack:
        restores = []
        for item in snapshot["videos"]:
            directory = directories[item["root_id"]]
            trash = item["trash_path"]
            original = checked(directory, item["rel_path"])
            if trash:
                require(not original.exists(), f"原路径已被占用：{item['rel_path']}，请先人工处理")
                require(original.parent.is_dir(), f"原路径所在目录不存在：{item['rel_path']}")
            path = checked(directory, trash, trash=True) if trash else original
            label = ("回收站副本" if trash else "保留件") + "「" + item["filename"] + "」"
            require(path.is_file(), label + "已被移走或清理")
            file = stack.enter_context(moves.held(path, deletable=bool(trash), writable=bool(trash)))
            expected = item["file_identity"], item["size"], item["mtime_ns"]
            require(stamp(os.fstat(file.fileno())) == expected == stamp(path.stat()), label + "身份或大小已变化")
            if trash:
                restores.append((item, file, expected))
        with db:
            db.execute("BEGIN IMMEDIATE")
            check_undo(db, batch_id, snapshot)
            for item, _, expected in restores:
                db.execute("""INSERT INTO file_intents
                    (vid,action,src_root,src_rel,dst_root,dst_rel,file_identity,size,mtime_ns)
                    VALUES(?,'duplicate_undo',?,?,?,?,?,?,?)""",
                    (item["id"], item["root_id"], item["trash_path"], item["root_id"], item["rel_path"], *expected))
        # No writer during publication. Until the final commit, recovery always
        # returns a partially restored batch to .trash with no metadata edits.
        for item, file, expected in restores:
            directory = directories[item["root_id"]]
            target = checked(directory, item["rel_path"])
            require(not target.exists(), f"原路径已被占用：{item['rel_path']}")
            moves.publish(file, target)
            require(stamp(target.stat()) == expected, "还原后的文件身份已变化，请人工核对")
        restore_metadata(db, batch_id, snapshot)


@router.post("/undo/{batch_id}")
def undo(batch_id: int, request: Request):
    scanner = request.app.state.duplicates
    with scanner.suspend_sprites(wait=False), database() as db:
        row = db.execute("SELECT * FROM duplicate_undo_records WHERE batch_id=?", (batch_id,)).fetchone()
        if not row:
            raise HTTPException(404, "清理批次不存在")
        require(row["state"] == "available", "该批次已经撤销或失效")
        snapshot = json.loads(row["snapshot_json"])
        roots = {v["root_id"] for v in snapshot["videos"]}
        with scanner.scheduler.claim(RECOVERY, *roots), disk_lock:
            try:
                undo_batch(db, batch_id, snapshot)
            except Exception as exc:
                files.recover()
                if isinstance(exc, HTTPException) and exc.status_code != 409:
                    raise HTTPException(409, exc.detail) from exc
                raise
    return dict(batch_id=batch_id, state="undone", restored=len(snapshot["videos"]) - 1)
