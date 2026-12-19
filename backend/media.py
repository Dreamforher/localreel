import json
import logging
import math
import os
import re
import subprocess
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, local

from fastapi import APIRouter, HTTPException, Request, Response

from .db import cached_aggregate, data, database, disk_lock, root, video
from .paths import checked, stat_identity
from .playback import activity
from .scheduler import COVER, MANUAL, Scheduler

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)
# Keep version, ETag and JPEG in sync without holding disk_lock during reads.
cover_lock = Lock()
# Scan publication (including recovery) and the single DB consumer share this signal.
pending_changed = Event()
SOURCE_FIELDS = ("root_id", "rel_path", "file_identity", "mtime", "size_bytes", "cover_req_version")
# Even a playlist disguised as a movie must not open remote resources.
LOCAL_INPUT = ["-protocol_whitelist", "file"]


# Each worker thread owns the process it starts, including timeout and shutdown cleanup.
_context = local()


class MediaStopped(Exception):
    pass


def tool(argv):
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0
    stop = getattr(_context, "stop", None)
    if stop and stop.is_set():
        raise MediaStopped
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, creationflags=flags) as process:
        try:
            for _ in range(360):
                if (stop and stop.is_set()) or (getattr(_context, "yield_cover", None)
                                                and _context.yield_cover()):
                    raise MediaStopped
                try:
                    out, err = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                raise subprocess.TimeoutExpired(argv, 90)
        except BaseException:
            process.kill()
            process.communicate()
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, argv, out, err)
        return out


def counts(db):
    return cached_aggregate(db, "media", _counts, media=True)


def _counts(db):
    return dict(
        db.execute(
            """SELECT thumb_status,count(*) FROM videos JOIN roots ON roots.id=root_id
        WHERE is_configured AND is_available AND status='active' GROUP BY thumb_status"""
        )
    )


def source(r, row):
    path = checked(r, row["rel_path"])
    stat = path.stat()
    if (stat_identity(stat), stat.st_size, stat.st_mtime) != (
        row["file_identity"],
        row["size_bytes"],
        row["mtime"],
    ):
        raise HTTPException(409, "源文件已变更，请重新扫描")
    return path


def probe(path):
    info = json.loads(
        tool(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                *LOCAL_INPUT,
                str(path),
            ]
        )
    )
    streams = info["streams"]
    vis = next(
        s for s in streams if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
    )
    audio = next((s for s in streams if s["codec_type"] == "audio"), {})
    duration = float(info.get("format", {}).get("duration") or 0)
    return duration, vis["width"], vis["height"], vis["codec_name"], audio.get("codec_name")


def capture(path, frame, duration, position):
    seeks = [position] if position is not None else ([duration * 0.15, 0] if duration > 1 else [0])
    for seek in seeks:
        try:
            tool(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-ss",
                    str(seek),
                    *LOCAL_INPUT,
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-i",
                    str(path),
                    "-map",
                    "0:V:0",
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(480,iw)':-2",
                    "-threads",
                    "1",
                    str(frame),
                ]
            )
            if frame.is_file() and frame.stat().st_size:
                return
        except subprocess.CalledProcessError:
            if seek == seeks[-1]:
                raise
        frame.unlink(missing_ok=True)
    raise ValueError("指定位置没有可用视频帧")


def generate(row, r, position, requested):
    cache = data() / "thumbnails"
    with TemporaryDirectory(dir=cache) as temp:
        frame = Path(temp) / "frame.jpg"
        values = None
        error = None
        try:
            path = source(r, row)
            if not requested or not row["duration_sec"]:
                values = probe(path)
            capture(path, frame, values[0] if values else row["duration_sec"], position)
        except MediaStopped:
            return
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            error = f"{row['filename']}：封面提取失败（{reason}）"

        with cover_lock, disk_lock, database() as db:
            current = video(db, row["id"])
            latest = root(db, row["root_id"])
            if (
                not latest["is_configured"]
                or not latest["is_available"]
                or current["status"] != "active"
                or any(r[k] != latest[k] for k in ("path", "storage_identity"))
                or any(row[k] != current[k] for k in SOURCE_FIELDS)
            ):
                return
            try:
                source(latest, current)
            except (HTTPException, OSError) as exc:
                try:
                    checked(latest)
                except (HTTPException, OSError):
                    db.execute("UPDATE roots SET is_available=0,error=? WHERE id=?", (str(exc), latest["id"]))
                    return
                error = "源文件已变更，请重新扫描"
            if not error:
                try:
                    frame.replace(cache / f"{row['id']}.jpg")
                except OSError as exc:
                    error = f"封面发布失败（{type(exc).__name__}）"
            if error and requested:
                db.execute("UPDATE videos SET cover_error=? WHERE id=?", (error, row["id"]))
                return
            if values:
                db.execute(
                    """UPDATE videos SET duration_sec=?,width=?,height=?,video_codec=?,audio_codec=?
                              WHERE id=?""",
                    (*values, row["id"]),
                )
            if error:
                db.execute("UPDATE videos SET thumb_status='failed' WHERE id=?", (row["id"],))
                db.execute("INSERT OR REPLACE INTO settings VALUES('media_error',?)", (error,))
            else:
                db.execute(
                    """UPDATE videos SET thumb_status='ready',cover_version=cover_version+1,
                              cover_time_sec=?,cover_error=NULL WHERE id=?""",
                    (position, row["id"]),
                )
                if not db.execute("""SELECT 1 FROM videos JOIN roots ON roots.id=root_id
                        WHERE is_configured AND is_available AND status='active'
                        AND thumb_status='failed' LIMIT 1""").fetchone():
                    db.execute("DELETE FROM settings WHERE key='media_error'")


def extract(worker=None):
    with disk_lock, database() as db:
        rows = db.execute(
            """SELECT v.* FROM videos v JOIN roots r ON r.id=root_id WHERE is_available
                           AND is_configured AND status='active' AND thumb_status='pending' ORDER BY v.id"""
        )
        blocked = set()
        for row in rows:
            rid = row["root_id"]
            if worker and (rid in blocked or worker.scheduler.busy(COVER, rid)):
                blocked.add(rid)
                continue
            if not worker or not worker.is_pending(row["id"]):
                r = root(db, rid)
                break
        else:
            row = None
    if row is None:
        # Recheck every root outside the DB, disk lock and global decoder budget.
        return bool(blocked) and not worker.stop.wait(.05)
    if worker and activity.active():
        # A single bounded pause, interruptible by an explicit cover or shutdown.
        pending_changed.wait(0.15)
        if worker.stop.is_set() or not worker.jobs.empty() or worker.is_pending(row["id"]):
            return True
    if worker is None:
        generate(row, r, row["cover_time_sec"], False)
        return True
    with worker.scheduler.claim(COVER, r["id"], skip_busy=True) as acquired:
        if worker.stop.is_set():
            return False
        if not acquired:
            return True
        if worker.is_pending(row["id"]) or not worker.jobs.empty():
            return True
        worker.extracting.set()
        _context.yield_cover = lambda: worker.scheduler.busy(COVER, r["id"])
        try:
            generate(row, r, row["cover_time_sec"], False)
        finally:
            _context.yield_cover = None
            worker.extracting.clear()
            worker.idle_changed.set()
    return True


class Worker:
    def __init__(self, scheduler=None):
        self.scheduler = scheduler or Scheduler()
        self.stop = Event()
        self.manual = Event()
        self.extracting = Event()
        self.idle_changed = Event()
        self.jobs = Queue()
        self.lock = Lock()
        self.pending = {}
        # Only one consumer scans the pending DB rows. Both can take explicit requests.
        self.threads = [Thread(target=self.work, args=(scan,), daemon=True) for scan in (True, False)]
        for thread in self.threads:
            thread.start()

    def is_pending(self, vid, version=None):
        with self.lock:
            return vid in self.pending and (version is None or self.pending[vid] == version)

    def busy(self):
        with self.lock:
            return self.extracting.is_set() or bool(self.pending) or self.jobs.unfinished_tasks > 0

    def submit(self, row, r, position):
        with self.lock:
            self.pending[row["id"]] = row["cover_req_version"]
        self.jobs.put((row, r, position))
        self.manual.set()
        pending_changed.set()

    def work(self, scan):
        _context.stop = self.stop
        wake = pending_changed if scan else self.manual
        while not self.stop.is_set():
            # Clear before checking both sources so a concurrent submit can't be lost.
            wake.clear()
            if self.stop.is_set():
                return
            try:
                row, r, position = self.jobs.get_nowait()
            except Empty:
                try:
                    if scan and extract(self):
                        continue
                    wake.wait(10 if scan else None)
                except Exception:
                    log.exception("媒体提取任务异常")
                    wake.wait(0.5)
                continue
            vid, version = row["id"], row["cover_req_version"]
            try:
                with self.scheduler.claim(MANUAL, r["id"]):
                    if self.scheduler.wait(MANUAL, r["id"], self.stop) and self.is_pending(vid, version):
                        generate(row, r, position, True)
            except Exception:
                log.exception("自定义封面任务异常")
                with database() as db:
                    db.execute(
                        """UPDATE videos SET cover_error='封面任务异常，请检查缓存目录'
                                  WHERE id=? AND cover_req_version=?""",
                        (vid, version),
                    )
            finally:
                with self.lock:
                    if self.pending.get(vid) == version:
                        del self.pending[vid]
                self.jobs.task_done()
                pending_changed.set()
                self.idle_changed.set()

    def wake_for_stop(self):
        pending_changed.set()
        self.manual.set()

    def close(self):
        self.stop.set()
        self.wake_for_stop()
        for thread in self.threads:
            thread.join()


@router.post("/videos/{vid}/cover", status_code=202)
def set_cover(vid: int, body: dict, request: Request):
    reset = body.get("reset") is True
    if not (reset and len(body) == 1 or set(body) == {"position_sec"}):
        raise HTTPException(400, "请选择指定时间或恢复默认封面")
    position = body.get("position_sec")
    worker = request.app.state.media
    with disk_lock:
        with database() as db:
            row = video(db, vid)
            r = root(db, row["root_id"])
            if row["status"] != "active" or not r["is_available"]:
                raise HTTPException(409, "影片不在线")
            duration = row["duration_sec"] or 0
            if not reset and (
                type(position) not in (int, float)
                or not math.isfinite(duration)
                or duration <= 0
                or not 0 <= position <= duration
            ):
                raise HTTPException(400, "需要已知时长且时间须在影片范围内")
            source(r, row)
            row = db.execute(
                """UPDATE videos SET cover_req_version=cover_req_version+1
                                WHERE id=? RETURNING *""",
                (vid,),
            ).fetchone()
        worker.submit(row, r, position)
    return {"cover_req_version": row["cover_req_version"]}


@router.post("/scan/retry-failed")
def retry():
    with database() as db:
        n = db.execute(
            """UPDATE videos SET thumb_status='pending' WHERE status='active' AND thumb_status='failed'
                    AND root_id IN (SELECT id FROM roots WHERE is_configured AND is_available)"""
        ).rowcount
        db.execute("DELETE FROM settings WHERE key='media_error'")
    if n:
        pending_changed.set()
    return {"scheduled": n}


@router.get("/videos/{vid}/thumb")
def thumbnail(vid: int, request: Request):
    path = data() / "thumbnails" / f"{vid}.jpg"
    with cover_lock, database() as db:
        v = video(db, vid)
        if (
            v["status"] != "active"
            or not root(db, v["root_id"])["is_configured"]
            or v["thumb_status"] != "ready"
        ):
            raise HTTPException(404, "封面未就绪")
        try:
            stat = path.stat()
            etag = f'"{vid}-{v["cover_version"]}-{stat.st_mtime_ns}-{stat.st_size}"'
            headers = {"ETag": etag}
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers=headers)
            return Response(path.read_bytes(), media_type="image/jpeg", headers=headers)
        except FileNotFoundError:
            db.execute("UPDATE videos SET thumb_status='pending' WHERE id=?", (vid,))
    pending_changed.set()
    raise HTTPException(404, "封面缺失，已安排重建")


@router.post("/maintenance/clean-thumbnails")
def clean_thumbnails():
    cache = data() / "thumbnails"
    if cache.resolve() != cache:
        raise HTTPException(409, "缓存目录不能是链接")
    removed = 0
    with database() as db:
        for path in cache.iterdir():
            if not re.fullmatch(r"[0-9]+\.jpg", path.name):
                continue
            with disk_lock:
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and not db.execute("SELECT 1 FROM videos WHERE id=?", (path.stem,)).fetchone()
                ):
                    path.unlink()
                    removed += 1
    return {"removed": removed}
