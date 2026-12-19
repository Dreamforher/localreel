"""Debounced, root-local media snapshots. Only Scans publishes index changes."""
import logging
from threading import Event, RLock, Thread
from time import monotonic

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool

from . import auth, ignore
from .catalog import SYSTEM_DIRS
from .db import database, now
from .paths import checked, SCANNABLE_MEDIA_EXTS, stat_identity
from .scheduler import LOW

router = APIRouter(prefix="/api/watcher")


class Config(BaseModel):
    enabled: StrictBool
    interval_sec: float | None = Field(None, ge=.05, le=3600)
    debounce_sec: float | None = Field(None, ge=.05, le=3600)


class Watcher:
    def __init__(self, scans):
        self.scans = scans
        self.stop = Event()
        self.wake = Event()
        self.lock = RLock()
        self.last_event = self.last_scan = None
        self.watched = []
        self.generation = 0
        with database() as db:
            self.enabled = auth.get(db, "watch_enabled") == "true"
            self.interval = float(auth.get(db, "watch_interval_sec", "5"))
            self.debounce = float(auth.get(db, "watch_debounce_sec", "2"))
        self.thread = Thread(target=self.run, daemon=True, name="directory-watcher")
        self.thread.start()

    def wake_for_stop(self):
        self.wake.set()

    def status(self):
        with self.lock:
            return dict(enabled=self.enabled, running=self.enabled and self.thread.is_alive(),
                        mode="polling", interval_sec=self.interval, debounce_sec=self.debounce,
                        watched_roots=self.watched, last_event_at=self.last_event, last_scan_at=self.last_scan)

    def snapshot(self, root):
        base = checked(root)
        files = {}
        for directory, dirs, names, rules in ignore.walk(base):
            if self.stop.is_set() or self.wake.is_set():
                return None
            dirs[:] = [d for d in dirs if not d.startswith(".") and d.casefold() not in SYSTEM_DIRS
                       and not (directory / d).is_junction() and not (directory / d).is_symlink()
                       and not ignore.ignored(directory / d, rules, directory=True)]
            for i, name in enumerate(names):
                if i % 128 == 0 and (self.stop.is_set() or self.wake.is_set()
                                     or self.scans.scheduler.busy(LOW, root["id"])):
                    return None
                path = directory / name
                if (name.startswith(".") or path.suffix.lower() not in SCANNABLE_MEDIA_EXTS
                        or path.is_symlink() or ignore.ignored(path, rules)):
                    continue
                st = path.stat()
                files[path.relative_to(base).as_posix()] = (stat_identity(st), st.st_size, st.st_mtime)
        return files

    def poll(self, previous, pending, generation):
        with database() as db:
            roots = db.execute("SELECT * FROM roots WHERE is_configured AND is_available").fetchall()
        watched = []
        for root in roots:
            rid = root["id"]
            if self.stop.is_set() or self.wake.is_set():
                return
            try:
                if rid not in previous:
                    with database() as db:
                        previous[rid] = {r[0]: tuple(r[1:]) for r in db.execute(
                            """SELECT rel_path,file_identity,size_bytes,mtime FROM videos
                               WHERE root_id=? AND status='active'""", (rid,))}
                current = self.snapshot(root)
            except (HTTPException, OSError):
                continue
            watched.append(rid)
            if current is None:
                continue
            with self.lock:
                if generation != self.generation or self.stop.is_set():
                    return
                if current != previous[rid]:
                    previous[rid] = current
                    pending[rid] = monotonic()
                    self.last_event = now()
                elif rid in pending and monotonic() - pending[rid] >= self.debounce:
                    self.scans.scheduler.rescan(self.scans, rid)
                    pending.pop(rid)
                    self.last_scan = now()
        for rid in previous.keys() - set(watched):
            previous.pop(rid)
            pending.pop(rid, None)
        with self.lock:
            if generation == self.generation:
                self.watched = watched

    def run(self):
        generation = -1
        while not self.stop.is_set():
            with self.lock:
                self.wake.clear()
                if self.stop.is_set():
                    return
                if generation != self.generation:
                    generation = self.generation
                    previous, pending = {}, {}
                interval = self.interval if self.enabled else None
            if interval:
                try:
                    self.poll(previous, pending, generation)
                    if pending:
                        interval = min(interval, self.debounce)
                except Exception:
                    logging.exception("目录监听失败，将重试")
            self.wake.wait(interval)


@router.get("/status")
def status(request: Request):
    return request.app.state.watcher.status()


@router.put("/config")
def configure(request: Request, body: Config):
    watcher = request.app.state.watcher
    with watcher.lock:
        interval = body.interval_sec or watcher.interval
        debounce = body.debounce_sec or watcher.debounce
        with database() as db:
            auth.put(db, "watch_enabled", str(body.enabled).lower())
            auth.put(db, "watch_interval_sec", str(interval))
            auth.put(db, "watch_debounce_sec", str(debounce))
        watcher.enabled, watcher.interval, watcher.debounce = body.enabled, interval, debounce
        watcher.generation += 1
        watcher.watched = []
        watcher.wake.set()
        return watcher.status()
