"""Opportunistic keyframe previews, independent of the cover consumers."""
import json
import logging
import math
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, StrictBool, StrictInt

from . import media, playback
from .auth import get, put
from .scheduler import LOW
from .db import data, database, disk_lock, now, root, video

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)
cache_lock = Lock()
TIMEOUT = 25
MB = 1024 * 1024
ONLINE = """ FROM videos v JOIN roots r ON r.id=v.root_id
             LEFT JOIN video_sprites s ON s.video_id=v.id
             WHERE r.is_available AND r.is_configured AND v.status='active' """


def cache():
    path = data() / "sprites"
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise HTTPException(409, "缓存目录不能是链接")
    path.mkdir(exist_ok=True)
    return path


def limits(db):
    return get(db, "sprites_enabled", "1") == "1", int(get(db, "sprites_quota_mb", "2048"))


def usage(db):
    return db.execute("SELECT count(*) FILTER (WHERE status='ready'),coalesce(sum(bytes),0) FROM video_sprites").fetchone()


def stats(db):
    enabled, quota = limits(db)
    ready, size = usage(db)
    pending = db.execute("SELECT count(*)" + ONLINE + """
        AND (s.status IS NULL OR s.status!='ready') AND (v.thumb_status='pending' OR v.duration_sec>0)
        """).fetchone()[0]
    return dict(enabled=enabled, quota_mb=quota, ready=ready, bytes=size, pending=pending)


def command(path, duration, target):
    # Compare time buckets instead of requiring a precise keyframe interval.
    bucket = duration / 24
    select = (f"select='lt(selected_n,24)*(isnan(prev_selected_t)+"
              f"gt(floor(t/{bucket}),floor(prev_selected_t/{bucket})))'")
    filters = (select + ",showinfo,scale=192:108:force_original_aspect_ratio=decrease,"
               "pad=192:108:(ow-iw)/2:(oh-ih)/2,setsar=1,tile=6x4")
    return ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", *media.LOCAL_INPUT,
            "-skip_frame", "nokey", "-threads", "1", "-i", str(path),
            "-map", "0:V:0", "-an", "-sn", "-filter_threads", "1", "-vf", filters,
            "-frames:v", "1", "-q:v", "6", "-threads", "1", str(target)]


class YieldWork(Exception):
    """Leave the row eligible for the next idle period."""


def render(path, duration, target, interrupted):
    argv = command(path, duration, target)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS if os.name == "nt" else 0
    deadline = monotonic() + TIMEOUT
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, creationflags=flags) as proc:
        try:
            while True:
                if interrupted():
                    raise YieldWork
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, TIMEOUT)
                try:
                    _, stderr = proc.communicate(timeout=min(remaining, .25))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            proc.terminate()
            try:
                proc.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            raise
    pts = [float(t) for t in re.findall(rb"Parsed_showinfo_[^\r\n]*?\bpts_time:\s*([-+0-9.eE]+)", stderr)]
    if proc.returncode or not 1 <= len(pts) <= 24 or not all(map(math.isfinite, pts)) or not target.stat().st_size:
        raise ValueError("未能提取有效的关键帧")
    return pts


def cover_waiting(db):
    return db.execute("""SELECT 1 FROM videos v JOIN roots r ON r.id=v.root_id
        WHERE v.thumb_status='pending' AND v.status='active' AND r.is_configured AND r.is_available
        LIMIT 1""").fetchone() is not None


class SpriteWorker:
    def __init__(self, covers):
        self.covers = covers
        self.wake = covers.idle_changed
        self.stop = Event()
        self.scanning = Event()
        self.rendering = Event()
        self.scheduler = covers.scheduler
        self.low_priority = self.scheduler.low_priority
        self.generation = 0
        self.full = False
        self.thread = Thread(target=self.work, name="sprite-worker", daemon=True)
        self.thread.start()

    def wake_for_stop(self):
        self.wake.set()

    def close(self):
        self.stop.set()
        self.wake_for_stop()
        self.thread.join()

    def reset(self):
        self.generation += 1
        self.full = False
        self.wake.set()

    def busy(self, ticket):
        return (self.stop.is_set() or ticket != self.generation or self.covers.busy()
                or self.scanning.is_set() or playback.activity.active())

    def interrupted(self, ticket, rid):
        if self.busy(ticket) or self.scheduler.busy(LOW, rid):
            return True
        with database() as db:
            return cover_waiting(db) or not limits(db)[0]

    def work(self):
        while not self.stop.is_set():
            self.wake.clear()
            # Give a burst of cover requests a continuous quiet second to drain.
            # Once idle, process the backlog without delaying each individual title.
            if self.stop.is_set() or self.wake.wait(1):
                continue
            try:
                while not self.wake.is_set() and self.step():
                    pass
            except Exception:
                log.exception("雪碧图任务异常")
            if not self.stop.is_set():
                self.wake.wait(5)

    def step(self):
        if self.scanning.is_set():
            return False
        with self.low_priority:
            return self._step()

    def _step(self):
        ticket = self.generation
        if self.full or self.busy(ticket):
            return False
        with database() as db:
            enabled, quota = limits(db)
            if not enabled or cover_waiting(db) or usage(db)[1] >= quota * MB:
                return False
            # Missing rows include the entire legacy library. Fetch just one candidate.
            row = db.execute("SELECT v.*" + ONLINE + """
                AND v.duration_sec>0 AND (s.status IS NULL OR s.status='pending' OR
                    (s.status='failed' AND (julianday('now')-julianday(s.updated_at))*86400
                        >= min(3600,30*(1 << min(7,s.retries-1)))))
                ORDER BY v.id LIMIT 1""").fetchone()
            if row is None:
                return False
            r = root(db, row["root_id"])
        if self.scheduler.busy(LOW, r["id"]):
            return False
        self.rendering.set()
        try:
            path = media.source(r, row)
            stamp = path.stat().st_mtime_ns
            # Keep temporary output outside sprites/ so clearing never races an open file.
            with TemporaryDirectory(dir=data()) as temp:
                target = Path(temp) / "sheet.jpg"
                if self.interrupted(ticket, r["id"]):
                    return False
                pts = render(path, row["duration_sec"], target, lambda: self.interrupted(ticket, r["id"]))
                return self.publish(ticket, row, r, stamp, pts, target)
        except YieldWork:
            return False
        except (OSError, ValueError, HTTPException, subprocess.SubprocessError) as exc:
            with cache_lock, database() as db:
                db.execute("BEGIN IMMEDIATE")
                if self.busy(ticket) or not current(db, row, r):
                    return False
                db.execute("""INSERT INTO video_sprites(video_id,status,retries,error,updated_at)
                    VALUES(?,'failed',1,?,?) ON CONFLICT(video_id) DO UPDATE SET
                    status='failed',retries=retries+1,error=excluded.error,updated_at=excluded.updated_at""",
                           (row["id"], type(exc).__name__, now()))
            return True
        finally:
            self.rendering.clear()

    def publish(self, ticket, row, r, stamp, pts, target):
        size = target.stat().st_size
        vid = row["id"]
        with disk_lock, cache_lock, database() as db:
            if self.busy(ticket) or not current(db, row, r):
                return False
            # A source on removable storage may stall. Avoid taking the SQLite
            # writer lock while verifying its identity and precise timestamp.
            if media.source(r, row).stat().st_mtime_ns != stamp:
                return False
            db.execute("BEGIN IMMEDIATE")
            enabled, quota = limits(db)
            if not enabled or cover_waiting(db) or self.busy(ticket) or not current(db, row, r):
                return False
            used = db.execute("SELECT coalesce(sum(bytes),0) FROM video_sprites WHERE video_id!=?", (vid,)).fetchone()[0]
            if used + size > quota * MB:
                self.full = True
                return False
            db.execute("""INSERT INTO video_sprites(video_id,source_size,source_mtime_ns,version,status,
                    frame_count,pts_json,bytes,updated_at) VALUES(?,?,?,1,'ready',?,?,?,?)
                ON CONFLICT(video_id) DO UPDATE SET source_size=excluded.source_size,
                    source_mtime_ns=excluded.source_mtime_ns,version=version+1,status='ready',
                    frame_count=excluded.frame_count,pts_json=excluded.pts_json,bytes=excluded.bytes,
                    updated_at=excluded.updated_at,retries=0,error=''""",
                       (vid, row["size_bytes"], stamp, len(pts), json.dumps(pts), size, now()))
            target.replace(cache() / f"{vid}.jpg")
        return True


def current(db, row, r):
    latest = video(db, row["id"])
    directory = root(db, r["id"])
    return (latest["status"] == "active" and directory["is_configured"] and directory["is_available"]
            and all(r[k] == directory[k] for k in ("path", "storage_identity"))
            and all(row[k] == latest[k] for k in media.SOURCE_FIELDS))


class Preferences(BaseModel, extra="forbid"):
    enabled: StrictBool | None = None
    quota_mb: StrictInt | None = Field(default=None, ge=1, le=2**31 - 1)


@router.get("/settings/sprites")
def settings():
    with database() as db:
        db.execute("BEGIN")
        return stats(db)


@router.put("/settings/sprites")
def configure(body: Preferences, request: Request):
    with cache_lock:
        with database() as db:
            if body.enabled is not None:
                put(db, "sprites_enabled", str(int(body.enabled)))
            if body.quota_mb is not None:
                put(db, "sprites_quota_mb", str(body.quota_mb))
            result = stats(db)
        request.app.state.sprites.reset()
        return result


@router.post("/maintenance/clear-sprites")
def clear(request: Request):
    removed = 0
    with cache_lock:
        with database() as db:
            for path in cache().iterdir():
                if re.fullmatch(r"[0-9]+\.jpg", path.name) and not path.is_symlink() and path.is_file():
                    path.unlink()
                    removed += 1
            db.execute("DELETE FROM video_sprites")
            result = stats(db)
        request.app.state.sprites.reset()
        return dict(result, removed=removed)


def lookup(db, vid):
    row = video(db, vid)
    directory = root(db, row["root_id"])
    sprite = db.execute("SELECT * FROM video_sprites WHERE video_id=?", (vid,)).fetchone()
    if not sprite or sprite["status"] != "ready" or row["status"] != "active" or not directory["is_configured"]:
        return None
    path = cache() / f"{vid}.jpg"
    if not path.is_symlink() and path.is_file() and path.stat().st_size == sprite["bytes"]:
        return sprite, path
    db.execute("UPDATE video_sprites SET status='pending',bytes=0 WHERE video_id=?", (vid,))
    return None


@router.get("/videos/{vid}/sprite/meta")
def metadata(vid: int):
    with cache_lock, database() as db:
        found = lookup(db, vid)
        if not found:
            return dict(ready=False, version=0, cols=6, rows=4, frame_w=192, frame_h=108,
                        frame_count=0, pts=[], url=None)
        s, _ = found
        return dict(ready=True, version=s["version"], cols=s["cols"], rows=s["rows"],
                    frame_w=s["frame_w"], frame_h=s["frame_h"], frame_count=s["frame_count"],
                    pts=json.loads(s["pts_json"]), url=f'/api/videos/{vid}/sprite?v={s["version"]}')


@router.get("/videos/{vid}/sprite")
def image(vid: int, request: Request):
    with cache_lock, database() as db:
        found = lookup(db, vid)
        if found:
            s, path = found
            etag = f'"sprite-{vid}-{s["version"]}-{path.stat().st_mtime_ns}-{s["bytes"]}"'
            headers = {"ETag": etag}
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers=headers)
            return Response(path.read_bytes(), media_type="image/jpeg", headers=headers)
    raise HTTPException(404, "雪碧图未就绪")
