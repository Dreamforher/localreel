"""Read-only snapshots of the host workers and the current host's log tail."""
from collections import deque
from contextlib import contextmanager
import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import auth, media, playback, sprites
from .db import database, now

router = APIRouter(prefix="/api")
STAGES = {
    "size": "核对文件", "partial": "抽样校验", "full": "完整校验", "verify": "复核文件",
    "sprites": "读取雪碧图", "visual": "比对画面", "done": "检测完成", "cancelled": "已取消",
    "failed": "检测失败",
}


def redact(text):
    text = re.sub(r"://[^/\s]+@", "://***@", text)
    return re.sub(r"(?i)([?&](?:access_token|token|password|api_key|key|signature)=)[^&\s#]+", r"\1***", text)


class HostLogs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.entries = deque(maxlen=300)
        self.seq = 0

    def emit(self, record):
        # Handler.handle holds the handler lock during emit.
        try:
            message = redact(self.format(record))[:4000]
            self.seq += 1
            self.entries.append(dict(seq=self.seq, ts=now(), level=record.levelname,
                                     logger=redact(record.name), message=message))
        except Exception:
            self.handleError(record)

    def read(self, after, limit, level):
        with self.lock:
            items = []
            for entry in self.entries:
                if entry["seq"] > after and (not level or entry["level"] == level):
                    items.append(entry)
                    if len(items) == limit:
                        break
            cursor = items[-1]["seq"] if len(items) == limit else self.seq
            return dict(items=items, next_after=cursor)


@contextmanager
def capture_logs():
    handler = HostLogs()
    root = logging.getLogger()
    backend = logging.getLogger("backend")
    previous = backend.level
    if backend.getEffectiveLevel() > logging.INFO:
        backend.setLevel(logging.INFO)
    root.addHandler(handler)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        backend.setLevel(previous)
        handler.close()


@router.get("/logs", dependencies=[Depends(auth.require_host)])
def logs(request: Request, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=300),
         level: str = ""):
    level = level.upper()
    if level and level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise HTTPException(422, "未知日志级别")
    return request.app.state.logs.read(after, limit, level)


def task(key, name, running, done=0, total=0, detail="", *, cancel=False, progress=None):
    if progress is None:
        progress = round(100 * done / total) if total else 0
    return dict(id=key, name=name, running=running, progress=progress, done=done, total=total,
                detail=detail, cancellable=running and cancel)


def move_task(db):
    # These durable transitions are the available progress checkpoints for each move.
    phases = {"new": (0, "准备"), "copy": (1, "复制"), "verified": (2, "校验"), "indexed": (3, "清理源文件")}
    rows = db.execute("SELECT phase,error FROM moves WHERE phase!='done'").fetchall()
    errors = sum(bool(row["error"]) for row in rows)
    stages = [phases.get(row["phase"], (0, "等待恢复")) for row in rows]
    detail = ""
    if rows:
        detail = stages[0][1] if len(rows) == 1 else f"{len(rows)} 项"
        if errors:
            detail += f" · 异常 {errors}"
    return task("moves", "跨盘移动", len(rows) > errors,
                sum(step for step, _ in stages), len(rows) * len(phases), detail)


@router.get("/tasks/status")
def status(request: Request):
    state = request.app.state
    playing = playback.activity.active()
    with state.scheduler.lock:
        claims = [dict(root_id=rid, priority=priority, count=count)
                  for (rid, priority), count in state.scheduler.claims.items()]
    scan = state.scans.snapshot()
    scanning = bool(scan["scanning"])
    scan_detail = ""
    if scan["cancelled"]:
        scan_detail = "正在停止" if scanning else "已取消"
    elif scanning:
        scan_detail = f"剩余 {len(scan['scanning'])} 个目录"
    with state.duplicates.lock:
        dup = state.duplicates.status.copy()
    with state.faces.lock:
        faces = state.faces
        face_task = task("faces", "AI 人脸扫描", faces.running(), faces.done, faces.total,
                         "已取消" if faces.stop.is_set() else "有失败项" if faces.error else "", cancel=True)
    setup = state.face_setup.snapshot()
    watch = state.watcher.status()
    with database() as db:
        db.execute("BEGIN")
        counts = media.counts(db)
        sheets = sprites.stats(db)
        moves = move_task(db)
    pending = counts.get("pending", 0)
    total = sum(counts.values())
    ready = sheets["ready"]
    sheet_detail = ""
    if not sheets["enabled"]:
        sheet_detail = "已关闭"
    elif state.sprites.full or sheets["bytes"] >= sheets["quota_mb"] * sprites.MB:
        sheet_detail = "缓存已满"
    elif sheets["pending"]:
        sheet_detail = f"待处理 {sheets['pending']}"
    tasks = [
        task("scan", "目录扫描", scanning, scan["done"], scan["total"], scan_detail, cancel=not scan["cancelled"]),
        task("media", "封面与媒体探测", bool(pending) or state.media.busy(), total - pending, total,
             f"失败 {counts['failed']}" if counts.get("failed") else ""),
        task("sprites", "雪碧图生成", state.sprites.rendering.is_set(), ready, ready + sheets["pending"], sheet_detail),
        task("duplicates", "查重检测", dup["running"], dup["done"], dup["total"], STAGES.get(dup["stage"], ""),
             cancel=True),
        face_task,
        task("face_setup", "AI 环境配置", setup["running"],
             sum(s["status"] in ("done", "skipped") for s in setup["steps"]), len(setup["steps"]),
             redact(setup["message"]), cancel=True, progress=setup["progress"]),
        moves,
        task("watcher", "目录监听", watch["running"],
             detail=f"{len(watch['watched_roots'])} 个目录" if watch["enabled"] else "已关闭"),
    ]
    return dict(playback_active=playing, scheduler_claims=claims, tasks=tasks)
