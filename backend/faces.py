"""Optional local face index. No inference libraries are imported at startup."""
import hashlib
import importlib
import json
import logging
import math
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
from base64 import b64decode, b64encode
from concurrent.futures import Future
from dataclasses import dataclass
from http.client import HTTPException as HTTPError
from importlib.util import find_spec
from operator import add
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock, Thread
from time import monotonic
from typing import Protocol
from urllib.parse import urlsplit
from urllib.request import Request as URLRequest, urlopen

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, StrictBool

from . import library, media, sprites
from .auth import get, put, require_host
from .db import BASE, data, database, now, one, root, video
from .scheduler import LOW

router = APIRouter(prefix="/api")


@dataclass(frozen=True)
class ZooModel:
    name: str
    size: int
    sha256: str

    def present(self, path):
        if not path.is_file():
            return False
        length = path.stat().st_size
        # Preserve manually imported versions with different filenames.
        return length == self.size if path.name == self.name else length > 0


# The raw.githubusercontent.com versions are Git LFS pointers. Pin both
# the length and the digest from those pointers, including for mirrors.
ZOO_BASE = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models"
ZOO_MODELS = {
    "face_detection_yunet": ZooModel(
        "face_detection_yunet_2023mar.onnx", 232589,
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    "face_recognition_sface": ZooModel(
        "face_recognition_sface_2021dec.onnx", 38696353,
        "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
}


@dataclass
class Detection:
    timestamp: float
    box: list
    quality: float
    vector: list
    jpeg: bytes


class FaceEngine(Protocol):
    version: str

    def missing(self) -> tuple[list, list]: ...
    def extract(self, path, duration, sheet, proceed) -> list[Detection]: ...


class OpenCVZooEngine:
    patterns = tuple(folder + "*.onnx" for folder in ZOO_MODELS)

    def __init__(self):
        directory = data() / "models/face"
        self.models = [next((p for p in sorted(directory.glob(pattern)) if spec.present(p)), None)
                       for pattern, spec in zip(self.patterns, ZOO_MODELS.values())]
        self.version = "zoo1:" + "|".join(f"{p.name}:{p.stat().st_mtime_ns}" for p in self.models if p)
        self.detector = None

    def missing(self):
        deps = [package for module, package in (("cv2", "opencv-python-headless"),
                ("numpy", "numpy"), ("onnxruntime", "onnxruntime")) if find_spec(module) is None]
        if not shutil.which("ffmpeg"):
            deps.append("ffmpeg")
        return deps, [name for name, path in zip(self.patterns, self.models) if not path]

    def load_models(self):
        import cv2

        cv2.setNumThreads(1)
        self.recognizer = cv2.FaceRecognizerSF.create(str(self.models[1]), "")
        self.detector = cv2.FaceDetectorYN.create(str(self.models[0]), "", (192, 108), .7)

    def extract(self, path, duration, sheet, proceed):
        import cv2
        import numpy as np

        if self.detector is None:
            self.load_models()

        def detect(frame):
            self.detector.setInputSize((frame.shape[1], frame.shape[0]))
            rows = self.detector.detect(frame)[1]
            return [] if rows is None else rows

        def decode(blob):
            return cv2.imdecode(np.frombuffer(blob, np.uint8), cv2.IMREAD_COLOR)

        points = [duration * (i + .5) / 6 for i in range(6)] if duration else [0]
        if sheet:
            image = decode(sheet[0])
            if image is not None and image.shape[:2] == (432, 1152):
                points = []
                for i, ts in enumerate(sheet[1][:24]):
                    if not proceed():
                        return []
                    x, y = i % 6 * 192, i // 6 * 108
                    if len(detect(image[y:y+108, x:x+192])):
                        points.append(ts)

        hits = []
        for ts in points:
            if not proceed():
                break
            blob = subprocess.check_output([
                "ffmpeg", "-nostdin", "-v", "error", *media.LOCAL_INPUT,
                "-ss", str(ts), "-threads", "1", "-i", str(path), "-map", "0:V:0",
                "-filter_threads", "1", "-vf", "scale=-2:640", "-frames:v", "1",
                "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if not blob:
                continue
            frame = decode(blob)
            for row in detect(frame):
                x, y, w, h = map(float, row[:4])
                if min(w, h) < 24 or row[-1] < .8:
                    continue
                crop = self.recognizer.alignCrop(frame, row)
                vector = self.recognizer.feature(crop).flatten().tolist()
                quality = float(row[-1]) * min(1, min(w, h) / 112)
                hits.append(Detection(ts, [x, y, w, h], quality, vector,
                                      cv2.imencode(".jpg", crop)[1].tobytes()))
        return hits


SCAN_TIMEOUT = 90


def worker_main():
    """Only this process loads the native engine. EOF ends the batch."""
    engine = OpenCVZooEngine()

    def proceed():
        # Ask the host scheduler before each frame, including after playback starts.
        print('{"checkpoint":true}', flush=True)
        return bool(sys.stdin.readline())

    for line in sys.stdin:
        try:
            job = json.loads(line)
            sheet = (b64decode(job["sheet_b64"]), job["pts"]) if job["sheet_b64"] else None
            hits = engine.extract(Path(job["path"]), job["duration"], sheet,
                                  proceed if job.get("checkpoints") else lambda: True)
            reply = dict(hits=[dict(timestamp=h.timestamp, box=h.box, quality=h.quality,
                                    vector=h.vector, jpeg_b64=b64encode(h.jpeg).decode("ascii"))
                               for h in hits])
        except Exception as exc:
            reply = dict(error=str(exc)[:400] or type(exc).__name__)
        print(json.dumps(reply), flush=True)


def worker_io(process, requests, replies):
    # A large sheet can block the write before the worker even reads its first
    # line. Keep both sides of the pipe off the thread enforcing the deadline.
    try:
        with process.stdin, process.stdout:
            while (message := requests.get()) is not None:
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()
                line = process.stdout.readline()
                if not line:
                    raise RuntimeError("人脸扫描子进程意外退出")
                replies.put(json.loads(line))
    except Exception as exc:
        replies.put(exc)


class ScanProcess:
    """One lazy worker per batch, owned exclusively by the scanner thread."""
    def __init__(self, stop):
        self.stop = stop
        self.process = None

    def start(self):
        env = {**os.environ, "APP_DATA_DIR": str(data()), "PYTHONIOENCODING": "utf-8"}
        env.pop("RASBORA_DESKTOP_PIPE", None)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "backend.faces", "--worker"], cwd=BASE, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.requests, self.replies = Queue(), Queue()
        Thread(target=worker_io, args=(self.process, self.requests, self.replies),
               daemon=True, name="face-worker-io").start()

    def close(self, *, force=False):
        process, self.process = self.process, None
        if process is None:
            return
        self.requests.put(None)
        if not force and not self.stop.is_set():
            try:
                process.wait(timeout=1)
                return
            except subprocess.TimeoutExpired:
                pass
        terminate_tree(process)
        process.wait(timeout=2)

    def exchange(self, job, proceed):
        deadline = monotonic() + SCAN_TIMEOUT
        self.requests.put(job)
        while not self.stop.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError(f"人脸扫描超时（{SCAN_TIMEOUT} 秒）")
            try:
                reply = self.replies.get(timeout=min(.05, remaining))
            except Empty:
                continue
            if isinstance(reply, Exception):
                raise reply
            if not reply.get("checkpoint"):
                return reply
            # Time ceded to higher priority work is not inference time.
            paused = monotonic()
            if not proceed():
                break
            deadline += monotonic() - paused
            self.requests.put(True)
        return {"hits": []}

    def extract(self, path, duration, sheet, proceed):
        if self.process is None:
            self.start()
        job = dict(path=str(path), duration=duration, checkpoints=True,
                   sheet_b64=b64encode(sheet[0]).decode("ascii") if sheet else None,
                   pts=sheet[1] if sheet else None)
        try:
            reply = self.exchange(job, proceed)
        except Exception:
            self.close(force=True)
            raise
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return [Detection(h["timestamp"], h["box"], h["quality"], h["vector"],
                          b64decode(h["jpeg_b64"])) for h in reply["hits"]]


def normalize(vector):
    length = math.hypot(*vector)
    if not length or not math.isfinite(length):
        raise ValueError("无效人脸向量")
    return tuple(x / length for x in vector)


def unpack(blob):
    return normalize(struct.unpack(f"<{len(blob)//4}f", blob))


def cosine(a, b):
    if len(a) != len(b):
        return -1
    score = math.sumprod(a, b)
    return 1.0 if score >= 1 - 1e-12 else score


def cache():
    path = data() / "face_thumbs"
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise HTTPException(409, "头像目录不能是链接")
    return path


def config(db):
    return dict(enabled=get(db, "face_enabled") == "1",
                similarity_threshold=float(get(db, "face_threshold", ".38")))


def new_person(db):
    return db.execute("INSERT INTO people(created_at,updated_at) VALUES(?,?)", (now(), now())).lastrowid


def cleanup(db):
    db.execute("""UPDATE people SET cover_face_id=NULL WHERE cover_face_id IS NOT NULL AND NOT EXISTS
        (SELECT 1 FROM faces WHERE id=people.cover_face_id AND person_id=people.id AND NOT excluded)""")
    db.execute("DELETE FROM people WHERE NOT EXISTS (SELECT 1 FROM faces WHERE person_id=people.id)")


def publish(db, vid, hits):
    # Keep human decisions across source/model changes, including rejected boxes.
    protected = [(r[0], json.loads(r[1])) for r in db.execute(
        "SELECT timestamp_sec,box_json FROM faces WHERE video_id=? AND (manual OR excluded)", (vid,))]
    previous = []
    prior = {}
    for row in db.execute("""SELECT id,timestamp_sec,box_json,person_id FROM faces
        WHERE video_id=? AND NOT manual AND NOT excluded""", (vid,)):
        previous.append(row[0])
        prior[row[1], row[2]] = row[3]
    reps = {}
    for row in db.execute("""SELECT p.id,f.embedding FROM people p JOIN faces f ON f.id=(
        SELECT id FROM faces WHERE person_id=p.id AND NOT excluded ORDER BY quality DESC,id LIMIT 1)
        WHERE NOT p.hidden"""):
        reps[row[0]] = unpack(row[1])
    threshold = config(db)["similarity_threshold"]
    directory = cache()
    directory.mkdir(exist_ok=True)
    for hit in hits:
        if any(abs(ts-hit.timestamp) < .25 and math.dist(box[:2], hit.box[:2]) < max(8, box[2]/3)
               for ts, box in protected):
            continue
        vector = normalize(hit.vector)
        original = prior.get((hit.timestamp, json.dumps(hit.box)))
        score, _, pid = max(((cosine(vector, rep), pid == original, pid)
                             for pid, rep in reps.items()), default=(-1, False, None))
        if score < threshold:
            pid = new_person(db)
            reps[pid] = vector
        fid = db.execute("""INSERT INTO faces(video_id,person_id,timestamp_sec,box_json,quality,
            embedding,created_at) VALUES(?,?,?,?,?,?,?)""", (vid, pid, hit.timestamp, json.dumps(hit.box),
            hit.quality, struct.pack(f"<{len(vector)}f", *vector), now())).lastrowid
        path = directory / f"{fid}.jpg"
        path.unlink(missing_ok=True)
        path.write_bytes(hit.jpeg)
        db.execute("UPDATE faces SET thumb_rel=? WHERE id=?", (path.name, fid))
    db.executemany("DELETE FROM faces WHERE id=?", [(fid,) for fid in previous])
    cleanup(db)
    return previous


def signature(row):
    return json.dumps([row[k] for k in ("file_identity", "size_bytes", "mtime")])


def preview(db, vid, path):
    try:
        found = sprites.lookup(db, vid)
        if found and found[0]["source_mtime_ns"] == path.stat().st_mtime_ns:
            return found[1].read_bytes(), json.loads(found[0]["pts_json"])
    except (OSError, ValueError):
        pass


class Scanner:
    def __init__(self, scheduler, engine: FaceEngine | None = None):
        self.scheduler = scheduler
        self.engine = engine
        self.stop = Event()
        self.lock = Lock()
        self.thread = None
        self.done = self.total = 0
        self.error = None

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def run(self, engine, jobs):
        if not isinstance(engine, OpenCVZooEngine):
            return self.scan_jobs(engine.version, engine.extract, jobs)
        worker = ScanProcess(self.stop)
        try:
            self.scan_jobs(engine.version, worker.extract, jobs)
        finally:
            worker.close()

    def scan_jobs(self, version, extract, jobs):
        for row, directory in jobs:
            def proceed():
                return self.scheduler.wait(LOW, directory["id"], self.stop)

            if not proceed():
                break
            vid = row["id"]
            try:
                path = media.source(directory, row)
                with sprites.cache_lock, database() as db:
                    sheet = preview(db, vid, path)
                hits = extract(path, row["duration_sec"], sheet, proceed)
                if self.stop.is_set():
                    break
                media.source(directory, row)
                with database() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if self.stop.is_set():
                        break
                    if not sprites.current(db, row, directory):
                        continue
                    previous = publish(db, vid, hits)
                    db.execute("""INSERT OR REPLACE INTO face_runs SELECT ?,?,?,'ready',count(*),NULL,?
                        FROM faces WHERE video_id=? AND NOT excluded""",
                               (vid, signature(row), version, now(), vid))
                for fid in previous:
                    (cache() / f"{fid}.jpg").unlink(missing_ok=True)
            except Exception as exc:
                if self.stop.is_set():
                    break
                self.error = str(exc)[:400]
                with database() as db:
                    db.execute("""INSERT OR REPLACE INTO face_runs
                        SELECT id,?,?,'failed',0,?,? FROM videos WHERE id=?""",
                               (signature(row), version, self.error, now(), vid))
            finally:
                self.done += 1


class SetupOptions(BaseModel):
    install_deps: StrictBool = True
    download_models: StrictBool = True


SETUP_STEPS = (
    ("deps", "安装 Python 可选依赖"),
    ("yunet", "下载 YuNet 人脸检测模型"),
    ("sface", "下载 SFace 人脸识别模型"),
    ("verify", "复检环境与模型加载校验"),
)


def model_urls(folder, name):
    # A configured mirror (or comma-separated mirror list) replaces the public sources.
    custom = os.environ.get("FACE_MODEL_BASE_URL")
    if custom:
        return [f"{base.strip().rstrip('/')}/{folder}/{name}" for base in custom.split(",") if base.strip()]
    return [f"https://hf-mirror.com/opencv/{folder}/resolve/main/{name}", f"{ZOO_BASE}/{folder}/{name}"]


def setup_line(text):
    # Index URLs in pip output may include authentication information.
    return re.sub(r"(https?://)[^/\s]+@", r"\1***@", text.strip())[:500]


def byte_size(size):
    return f"{size / 1048576:.1f} MB" if size >= 1048576 else f"{size / 1024:.1f} KB"


def transfer_detail(received, total, speed):
    return f"{byte_size(received)} / {byte_size(total)} · {byte_size(speed)}/s"


def verify_models():
    # The first cv2 import after pip install can hang while holding the server's GIL.
    try:
        result = subprocess.run(
            [sys.executable, "-c", "from backend.faces import OpenCVZooEngine; OpenCVZooEngine().load_models()"],
            cwd=BASE, env={**os.environ, "APP_DATA_DIR": str(data()), "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"校验子进程超时（{exc.timeout} 秒）") from exc
    if result.returncode:
        output = result.stderr.strip() or result.stdout.strip()
        detail = f"：{output.splitlines()[-1]}" if output else ""
        raise RuntimeError(f"校验子进程退出码 {result.returncode}{detail}")


def terminate_tree(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        # Include the venv launcher's Python interpreter and any FFmpeg children.
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=2)
            return
        except (OSError, subprocess.SubprocessError):
            pass
    process.terminate()


class FaceSetup:
    def __init__(self):
        self.lock = Lock()
        self.stop = Event()
        self.cancelled = Event()
        self.thread = self.pip = self.connecting = self.connection = None
        self.invalid_version = None
        self.state = self.initial_state()

    @staticmethod
    def initial_state():
        return dict(running=False, stage="idle", progress=0, message="", error=None, checked_at=None,
                    steps=[dict(id=key, label=label, status="pending", detail="") for key, label in SETUP_STEPS],
                    logs=[], downloaded_bytes=0, total_bytes=0, speed_bps=0, started_at=None, elapsed_sec=0)

    def update(self, step, detail, status="running", *, log=None, **fields):
        with self.lock:
            self.check_stop()
            self.state["steps"][step].update(status=status, detail=detail)
            self.state.update(fields)
            self.updated = monotonic()
            if log:
                self.state["logs"] = self.state["logs"][-39:] + [setup_line(log)]

    def _snapshot(self):
        job = self.state.copy()
        job["steps"] = [step.copy() for step in job["steps"]]
        if job["running"]:
            current = monotonic()
            job["elapsed_sec"] = int(current - self.started)
            idle = int(current - self.updated)
            if idle >= 2 and job["speed_bps"]:
                job["speed_bps"] = 0
                for step in job["steps"]:
                    if step["status"] == "running":
                        step["detail"] = transfer_detail(job["downloaded_bytes"], job["total_bytes"], 0)
            if idle >= 2 and job["stage"] == "deps" and not self.cancelled.is_set():
                job["message"] += f" · 当前操作已用时 {idle} 秒"
        return job

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def start(self, options):
        with self.lock:
            if self.state["running"] or self.stop.is_set():
                raise HTTPException(409, "环境配置正在进行或服务正在退出")
            self.cancelled.clear()
            self.started = self.updated = monotonic()
            self.state = self.initial_state()
            self.state.update(running=True, stage="deps" if options.install_deps else "models",
                              progress=1, message="正在检测环境", started_at=now())
            self.state["steps"][0].update(status="running", detail="正在检测环境")
            self.thread = Thread(target=self.run, args=(options,), daemon=True, name="face-setup")
            self.thread.start()
            return self._snapshot()

    def wake_for_stop(self):
        with self.lock:
            if not (self.cancelled.is_set() or self.stop.is_set()):
                return
            if self.pip:
                terminate_tree(self.pip)
            if self.connecting:
                self.connecting.cancel()
            if self.connection:
                # Wake a blocked HTTPResponse.read1 even when a server stops sending.
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def cancel(self):
        with self.lock:
            if not self.state["running"]:
                return self._snapshot()
            self.cancelled.set()
            self.state["message"] = "正在取消配置…"
            thread = self.thread
        self.wake_for_stop()
        thread.join(timeout=2)
        return self.snapshot()

    def check_stop(self):
        if self.stop.is_set() or self.cancelled.is_set():
            raise RuntimeError("环境配置已中止")

    def install(self):
        cmd = [sys.executable, "-m", "pip", "install", "-r", str(BASE / "requirements-face.txt")]
        index = os.getenv("PIP_INDEX_URL")
        sources = [index] if index else ["https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"]
        progress = 3
        milestones = {
            "Collecting": (5, 12, "正在解析"),
            "Downloading": (13, 28, "正在下载"),
            "Installing collected packages": (29, 33, "正在安装"),
            "Successfully installed": (34, 34, "安装完成"),
        }
        for source in sources:
            message = "正在安装 Python 依赖 · " + (urlsplit(source).hostname or "自定义源")
            self.update(0, message, log=message, message=message, progress=progress)
            with self.lock:
                self.check_stop()
                # run.py may be blocked reading the desktop exit pipe on stdin.
                self.pip = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                         "PIP_NO_INPUT": "1", "PIP_PROGRESS_BAR": "off", "PIP_INDEX_URL": source},
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            last = error = ""
            try:
                with self.pip as process:
                    for line in process.stdout:
                        if not line.strip():
                            continue
                        last = setup_line(line)
                        if last.startswith("ERROR:"):
                            error = last
                        detail = last
                        for prefix, (minimum, maximum, action) in milestones.items():
                            if last.startswith(prefix):
                                progress = max(progress, min(maximum, max(progress + 1, minimum)))
                                package = last[len(prefix):].lstrip(": ").split(" (")[0]
                                detail = f"{action} {package[:80]}"
                                break
                        logging.getLogger(__name__).info("face setup: %s", last)
                        self.update(0, detail, log=last, message="Python 依赖 · " + detail, progress=progress)
                    if process.wait() == 0:
                        return
            finally:
                with self.lock:
                    self.pip = None
                importlib.invalidate_caches()
            self.update(0, "依赖安装失败", log="依赖安装失败 · " + (error or last))
        raise RuntimeError("依赖安装失败，请检查网络和 Python 环境。" + (error or last))

    def open_source(self, request):
        # DNS, TLS and response headers can block before a socket is available
        # to shut down. A cancelled handoff must never touch the new job's file.
        handoff = Future()

        def connect():
            try:
                response = urlopen(request, timeout=15)
            except Exception as exc:
                if handoff.set_running_or_notify_cancel():
                    handoff.set_exception(exc)
            else:
                if handoff.set_running_or_notify_cancel():
                    handoff.set_result(response)
                else:
                    response.close()

        with self.lock:
            self.check_stop()
            self.connecting = handoff
        try:
            Thread(target=connect, daemon=True, name="face-model-connect").start()
            return handoff.result()
        finally:
            with self.lock:
                self.connecting = None

    def transfer(self, step, url, model, part, start, end, resume=True):
        offset = 0
        if part.is_symlink():
            raise RuntimeError("模型临时文件不能是链接")
        if part.exists():
            info = part.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RuntimeError("模型临时文件无效")
            if resume and info.st_size < model.size:
                offset = info.st_size

        headers = {"Range": f"bytes={offset}-"} if offset else {}
        name = "YuNet" if step == 1 else "SFace"
        message = f"正在下载 {name} · {urlsplit(url).hostname}"
        if offset:
            message += f" · 从 {byte_size(offset)} 续传"
        self.update(step, message, stage="models", message=message, log=message,
                    progress=start + (end - start - 1) * offset // model.size,
                    downloaded_bytes=offset, total_bytes=model.size, speed_bps=0)
        with self.open_source(URLRequest(url, headers=headers)) as source:
            if source.status == 206:
                if source.headers.get("Content-Range") != f"bytes {offset}-{model.size-1}/{model.size}":
                    raise ValueError("续传范围不匹配")
            elif source.status == 200:
                if offset:
                    self.update(step, "重新下载", log="下载源不支持续传，从头下载", downloaded_bytes=0, progress=start)
                offset = 0
            else:
                raise ValueError(f"HTTP {source.status}")

            with self.lock:
                self.check_stop()
                self.connection = getattr(getattr(source.fp, "raw", None), "_sock", None)
            try:
                received = previous = offset
                since = last_log = monotonic()
                with part.open("ab" if offset else "wb") as out:
                    while chunk := source.read1(128 * 1024):
                        self.check_stop()
                        received += len(chunk)
                        if received > model.size:
                            raise ValueError("文件过大")
                        out.write(chunk)
                        current = monotonic()
                        speed = int((received - previous) / max(current - since, .1))
                        if current - since >= 1:
                            since, previous = current, received
                        detail = transfer_detail(received, model.size, speed)
                        log = None
                        if current - last_log >= 2:
                            log = f"{name} · {detail}"
                            last_log = current
                        self.update(step, detail, log=log, downloaded_bytes=received, speed_bps=speed,
                                    progress=start + (end - start - 1) * received // model.size)
            finally:
                with self.lock:
                    self.connection = None
        self.check_stop()
        if received != model.size:
            raise ValueError(f"文件不完整，收到 {received} 字节，应为 {model.size} 字节")
        with part.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != model.sha256:
            if offset:
                self.update(step, "重新下载", log="续传文件校验失败，重新下载完整文件")
                return self.transfer(step, url, model, part, start, end, resume=False)
            raise ValueError("SHA-256 校验失败")

    def download(self, step, folder, start, end):
        model = ZOO_MODELS[folder]
        directory = data() / "models/face"
        if directory.resolve() != directory:
            raise RuntimeError("模型目录不能是链接")
        directory.mkdir(parents=True, exist_ok=True)
        part = directory / (model.name + ".part")
        try:
            error = "模型下载源为空"
            for url in model_urls(folder, model.name):
                try:
                    self.transfer(step, url, model, part, start, end)
                except (OSError, ValueError, HTTPError) as exc:
                    self.check_stop()
                    error = setup_line(f"{model.name} 下载失败：{exc}")
                    self.update(step, error, log=error)
                    continue
                self.check_stop()
                os.replace(part, directory / model.name)
                return
            raise RuntimeError(error)
        finally:
            if self.cancelled.is_set():
                part.unlink(missing_ok=True)

    def run(self, options):
        step = 0
        try:
            engine = OpenCVZooEngine()
            deps, _ = engine.missing()
            if options.install_deps and set(deps) - {"ffmpeg"}:
                self.install()
                self.update(step, "安装完成", "done", log="Python 依赖安装完成", progress=35)
            else:
                detail = "未选择安装" if set(deps) - {"ffmpeg"} else "已就绪"
                self.update(step, detail, "skipped", log="Python 依赖 · " + detail, progress=35)

            for step, (folder, path, start, end) in enumerate(
                    zip(ZOO_MODELS, engine.models, (35, 45), (45, 95)), 1):
                model = ZOO_MODELS[folder]
                if path or not options.download_models:
                    detail = "已就绪" if path else "未选择下载"
                    self.update(step, detail, "skipped", log=f"{model.name} · {detail}", progress=end)
                    continue
                self.update(step, "正在准备下载", stage="models", message="正在准备下载")
                self.download(step, folder, start, end)
                self.update(step, "校验通过 · " + byte_size(model.size), "done", progress=end,
                            speed_bps=0, log=f"{model.name} 下载完成，SHA-256 校验通过")

            step = 3
            self.update(step, "正在复检", stage="verify", progress=96, message="正在复检环境与模型",
                        downloaded_bytes=0, total_bytes=0, speed_bps=0)
            engine = OpenCVZooEngine()
            deps, models = engine.missing()
            if (options.install_deps and deps) or (options.download_models and models):
                raise RuntimeError("请手动安装缺少的项目：" + "、".join(deps + models))
            if not (deps or models):
                try:
                    verify_models()
                except Exception as exc:
                    self.invalid_version = engine.version
                    raise RuntimeError(f"模型加载失败：{exc}") from exc
                self.invalid_version = None
                self.update(step, "加载通过", "done")
                message = "离线环境已就绪"
            else:
                self.update(step, "环境不完整，未加载模型", "skipped")
                message = "所选步骤已完成"
            self.finish(step, "done", message)
        except Exception as exc:
            self.finish(step, "failed", setup_line(str(exc)))

    def finish(self, step, stage, message):
        with self.lock:
            if self.cancelled.is_set() or self.stop.is_set():
                stage, message = "cancelled", "配置已取消"
            if stage == "done":
                self.state["progress"] = 100
            else:
                self.state["steps"][step].update(status="failed" if stage == "failed" else "skipped", detail=message)
            self.state.update(running=False, stage=stage, error=message if stage == "failed" else None,
                              message=message, checked_at=now(), elapsed_sec=int(monotonic() - self.started),
                              logs=self.state["logs"][-39:] + [message], speed_bps=0)


@router.post("/faces/setup")
def setup(request: Request, body: SetupOptions = SetupOptions()):
    require_host(request)
    return request.app.state.face_setup.start(body)


@router.post("/faces/setup/cancel")
def cancel_setup(request: Request):
    require_host(request)
    return request.app.state.face_setup.cancel()


@router.get("/faces/status")
def status(request: Request):
    worker = request.app.state.faces
    setup = request.app.state.face_setup.snapshot()
    engine = worker.engine or OpenCVZooEngine()
    deps, models = engine.missing()
    setup["checked_at"] = now()
    with database() as db:
        ready = not (deps or models) and engine.version != request.app.state.face_setup.invalid_version
        return dict(**config(db), ready=ready, missing_deps=deps, missing_models=models,
                    model_dir=str(data() / "models/face"), running=worker.running(), error=worker.error,
                    done=worker.done, total=worker.total, setup=setup,
                    people_count=db.execute("SELECT count(*) FROM people").fetchone()[0],
                    faces_count=db.execute("SELECT count(*) FROM faces WHERE NOT excluded").fetchone()[0])


class Config(BaseModel):
    enabled: StrictBool | None = None
    similarity_threshold: float | None = Field(None, ge=0, le=1)


@router.put("/faces/config")
def configure(body: Config, request: Request):
    worker = request.app.state.faces
    with worker.lock, database() as db:
        if body.enabled is not None:
            put(db, "face_enabled", str(int(body.enabled)))
            if not body.enabled:
                worker.stop.set()
        if body.similarity_threshold is not None:
            put(db, "face_threshold", str(body.similarity_threshold))
        return config(db)


class Scan(BaseModel):
    video_id: int | None = None


@router.post("/faces/scan")
def scan(request: Request, body: Scan = Scan()):
    worker = request.app.state.faces
    with worker.lock, database() as db:
        engine = worker.engine or OpenCVZooEngine()
        if (worker.running() or not config(db)["enabled"] or any(engine.missing())
                or engine.version == request.app.state.face_setup.invalid_version):
            raise HTTPException(409, "请先启用人脸分组、安装依赖和模型，并等待已有扫描结束")
        if body.video_id is not None:
            video(db, body.video_id)
        jobs = []
        directories = {}
        for row in db.execute("""SELECT v.*,f.source_sig,f.model_version,f.status AS run_status
            FROM videos v JOIN roots r ON v.root_id=r.id LEFT JOIN face_runs f ON v.id=f.video_id
            WHERE r.is_available AND r.is_configured AND v.status='active' AND (? IS NULL OR v.id=?)
            ORDER BY v.id""", (body.video_id, body.video_id)):
            if (row["run_status"], row["source_sig"], row["model_version"]) != (
                    "ready", signature(row), engine.version):
                rid = row["root_id"]
                if rid not in directories:
                    directories[rid] = root(db, rid)
                jobs.append((row, directories[rid]))
        worker.stop.clear()
        worker.done, worker.total, worker.error = 0, len(jobs), None
        worker.thread = Thread(target=worker.run, args=(engine, jobs), daemon=True, name="face-index")
        worker.thread.start()
        return dict(total=len(jobs))


class Centroids:
    """Anchor rows precede the automatic groups for each embedding size."""

    def __init__(self, size):
        try:
            import numpy as np
        except ImportError:
            np = None  # Existing albums remain usable after uninstalling the face dependencies.
        self.np = np
        self.people = []
        self.sums = []
        self.centers = [] if np is None else np.empty((16, size))
        self.anchors = 0

    def append(self, pid, center):
        index = len(self.people)
        if self.np is None:
            self.centers.append(None)
        elif index == len(self.centers):
            self.centers = self.np.concatenate((self.centers, self.np.empty_like(self.centers)))
        self.people.append(pid)
        self.sums.append(center)
        self.centers[index] = center

    def match(self, vector, threshold, start, end):
        if start == end:
            return None
        if self.np is None:
            scores = [cosine(vector, center) for center in self.centers[start:end]]
            best = scores.index(max(scores))
        else:
            # One vector against all current means without starting a BLAS thread pool.
            scores = self.np.einsum('ij,j->i', self.centers[start:end], vector)
            best = scores.argmax()
        if scores[best] >= min(threshold, 1 - 1e-12):
            return start + best

    def assign(self, db, blob, threshold):
        if self.np is None:
            vector = unpack(blob)
        else:
            vector = self.np.frombuffer(blob, dtype="<f4").astype(float)
            length = math.sqrt(vector.dot(vector))
            if not length or not math.isfinite(length):
                raise ValueError("无效人脸向量")
            vector /= length
        index = self.match(vector, threshold, 0, self.anchors)
        if index is not None:
            return self.people[index]
        index = self.match(vector, threshold, self.anchors, len(self.people))
        if index is None:
            pid = new_person(db)
            self.append(pid, vector)
            return pid
        if self.np is None:
            self.sums[index] = tuple(map(add, self.sums[index], vector))
            self.centers[index] = normalize(self.sums[index])
        else:
            total = self.sums[index]
            total += vector
            self.centers[index] = total / math.sqrt(total.dot(total))
        return self.people[index]


@router.post("/faces/recluster")
def recluster(request: Request):
    worker = request.app.state.faces
    with worker.lock, database() as db:
        if worker.running():
            raise HTTPException(409, "请等待人脸扫描结束后再重新聚类")
        db.execute("BEGIN IMMEDIATE")
        threshold = config(db)["similarity_threshold"]
        # Keep the entire membership of curated people, including their automatic faces.
        protected = {pid for pid, in db.execute("""SELECT id FROM people
            WHERE name!='' OR hidden OR starred
            UNION SELECT person_id FROM faces WHERE manual AND person_id IS NOT NULL""")}
        sums = {}
        pending = []
        count = 0
        for fid, pid, manual, blob in db.execute("""SELECT id,person_id,manual,embedding
                FROM faces WHERE NOT excluded ORDER BY quality DESC,id"""):
            count += 1
            if pid in protected:
                vector = unpack(blob)
                key = (pid, len(vector))
                sums[key] = tuple(map(add, sums[key], vector)) if key in sums else vector
            elif not manual:
                pending.append((fid, blob))

        # An exact cancellation has no direction. Preserve that person without matching to it.
        groups = {}
        for (pid, size), total in sums.items():
            if any(total):
                if size not in groups:
                    groups[size] = Centroids(size)
                groups[size].append(pid, normalize(total))
                groups[size].anchors += 1
        moves = []
        for fid, blob in pending:
            size = len(blob) // 4
            if size not in groups:
                groups[size] = Centroids(size)
            moves.append((groups[size].assign(db, blob, threshold), fid))
        db.executemany("UPDATE faces SET person_id=? WHERE id=?", moves)
        cleanup(db)
        return dict(people_count=db.execute("SELECT count(*) FROM people").fetchone()[0],
                    faces_count=count, threshold=threshold)


@router.post("/faces/cancel")
def cancel(request: Request):
    request.app.state.faces.stop.set()
    return dict(cancelled=True)


@router.delete("/faces/index")
def clear(request: Request):
    worker = request.app.state.faces
    with worker.lock:
        worker.stop.set()
        if worker.thread:
            worker.thread.join()
        with database() as db:
            db.execute("DELETE FROM faces")
            db.execute("DELETE FROM people")
            db.execute("DELETE FROM face_runs")
            if cache().exists():
                shutil.rmtree(cache())
        worker.done = worker.total = 0
        worker.error = None
    return dict(cleared=True)


PEOPLE = """SELECT p.id,p.name,p.hidden,p.starred,count(*) face_count,count(DISTINCT f.video_id) video_count,
    coalesce(max(CASE WHEN f.id=p.cover_face_id THEN f.id END),
        (SELECT id FROM faces WHERE person_id=p.id AND NOT excluded
         ORDER BY quality DESC,id LIMIT 1)) cover_face_id
    FROM people p JOIN faces f ON f.person_id=p.id JOIN videos v ON v.id=f.video_id
    JOIN roots r ON v.root_id=r.id WHERE NOT f.excluded AND v.status='active' AND r.is_configured """


@router.get("/people")
def people(include_hidden: bool = False, q: str = ""):
    with database() as db:
        return [dict(row) for row in db.execute(PEOPLE + """
            AND (? OR NOT p.hidden) AND instr(fold(p.name),fold(?))
            GROUP BY p.id ORDER BY p.starred DESC,video_count DESC,p.id""", (include_hidden, q))]


def appearances(db, pid=None, vector=None):
    threshold = config(db)["similarity_threshold"]
    movies = {}
    scores = {}
    query = """SELECT f.*,v.filename,v.rel_path,r.name root_name FROM faces f
        JOIN videos v ON v.id=f.video_id JOIN roots r ON r.id=v.root_id
        JOIN people p ON p.id=f.person_id WHERE NOT f.excluded AND r.is_configured
        AND v.status='active' """
    query += "AND f.person_id=?" if pid is not None else "AND NOT p.hidden"
    for row in db.execute(query + " ORDER BY f.video_id,f.timestamp_sec", () if pid is None else (pid,)):
        score = row["quality"]
        if vector is not None:
            score = cosine(vector, unpack(row["embedding"]))
            if score < threshold:
                continue
        vid, ts = row["video_id"], row["timestamp_sec"]
        if vid not in movies:
            movies[vid] = dict(video_id=vid, filename=row["filename"], root_name=row["root_name"],
                               rel_path=row["rel_path"], appearances=[], face_ids=[])
        item = movies[vid]
        if not item["appearances"] or ts != item["appearances"][-1]:
            item["appearances"].append(ts)
        item["face_ids"].append(row["id"])
        if score > scores.get(vid, -math.inf):
            scores[vid] = score
            item.update(best_timestamp_sec=ts, best_face_id=row["id"])
            if vector is not None:
                item["similarity"] = score
    return [movies[k] for k in sorted(scores, key=scores.get, reverse=True)]


@router.get("/people/{pid}")
def detail(pid: int):
    with database() as db:
        person = one(db, PEOPLE + " AND p.id=? GROUP BY p.id", (pid,))
        return dict(**person, videos=appearances(db, pid))


class Patch(BaseModel):
    name: str | None = Field(None, max_length=128)
    hidden: StrictBool | None = None
    starred: StrictBool | None = None
    cover_face_id: int | None = None


@router.patch("/people/{pid}")
def patch(pid: int, body: Patch):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        one(db, "SELECT id FROM people WHERE id=?", (pid,))
        if body.cover_face_id is not None:
            one(db, "SELECT id FROM faces WHERE id=? AND person_id=? AND NOT excluded",
                (body.cover_face_id, pid))
        db.execute("""UPDATE people SET name=coalesce(?,name),hidden=coalesce(?,hidden),
            starred=coalesce(?,starred),cover_face_id=coalesce(?,cover_face_id),updated_at=? WHERE id=?""",
                   (body.name, body.hidden, body.starred, body.cover_face_id, now(), pid))
    return dict(id=pid)


class Merge(BaseModel):
    source_ids: list[int] = Field(min_length=1)
    target_id: int


@router.post("/people/merge")
def merge(body: Merge):
    if body.target_id in body.source_ids:
        raise HTTPException(422, "不能合并到自身")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        starred = one(db, "SELECT starred FROM people WHERE id=?", (body.target_id,))["starred"]
        for pid in set(body.source_ids):
            starred = max(starred, one(db, "SELECT starred FROM people WHERE id=?", (pid,))["starred"])
            db.execute("UPDATE faces SET person_id=?,manual=1 WHERE person_id=?", (body.target_id, pid))
            db.execute("DELETE FROM people WHERE id=?", (pid,))
        db.execute("UPDATE people SET starred=?,updated_at=? WHERE id=?", (starred, now(), body.target_id))
    return dict(id=body.target_id)


class BatchTag(BaseModel):
    person_ids: list[library.Identifier] = Field(min_length=1)
    tag_names: list[str] = Field(default_factory=list)
    as_person_name: StrictBool = False


@router.post("/people/batch-tag")
def batch_tag(body: BatchTag):
    names = {name.strip() for name in body.tag_names if name.strip()}
    if not names and not body.as_person_name:
        raise HTTPException(400, "请选择或输入标签，或勾选使用人物姓名")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT DISTINCT p.id,p.name,f.video_id FROM people p
            JOIN faces f ON f.person_id=p.id JOIN videos v ON v.id=f.video_id
            JOIN roots r ON r.id=v.root_id WHERE NOT f.excluded AND v.status='active'
            AND r.is_configured AND p.id IN (SELECT value FROM json_each(?))""",
                          (json.dumps(body.person_ids),))
        people_ids, videos = set(), set()
        by_name = {}
        for pid, name, vid in rows:
            people_ids.add(pid)
            videos.add(vid)
            if body.as_person_name and name.strip():
                by_name.setdefault(name.strip(), set()).add(vid)
        if videos:
            by_name.update(dict.fromkeys(names, videos))
        applied = 0
        changed = set()
        for name, ids in by_name.items():
            tid = library.tag_id(db, name)
            for vid in ids:
                if db.execute("INSERT OR IGNORE INTO video_tags(vid,tid) VALUES(?,?)", (vid, tid)).rowcount:
                    changed.add(vid)
                    applied += 1
        return dict(people_count=len(people_ids), videos_count=len(changed), tags_applied=applied)


class Assignment(BaseModel):
    person_id: int | None = None
    new_person: StrictBool = False
    excluded: StrictBool = False


@router.post("/faces/{fid}/assign")
def assign(fid: int, body: Assignment):
    if sum((body.person_id is not None, body.new_person, body.excluded)) != 1:
        raise HTTPException(422, "请选择一种归属操作")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        face = one(db, "SELECT video_id FROM faces WHERE id=?", (fid,))
        pid = body.person_id
        if pid is not None:
            one(db, "SELECT id FROM people WHERE id=?", (pid,))
        if body.new_person:
            pid = new_person(db)
        db.execute("UPDATE faces SET person_id=?,excluded=?,manual=1 WHERE id=?", (pid, body.excluded, fid))
        db.execute("""UPDATE face_runs SET face_count=(SELECT count(*) FROM faces
            WHERE video_id=? AND NOT excluded) WHERE video_id=?""", (face["video_id"], face["video_id"]))
        cleanup(db)
    return dict(person_id=pid, excluded=body.excluded)


@router.get("/faces/{fid}/thumb")
def thumb(fid: int):
    with database() as db:
        row = one(db, "SELECT thumb_rel FROM faces WHERE id=? AND NOT excluded", (fid,))
        path = cache() / f"{fid}.jpg"
        if row["thumb_rel"] == path.name and not path.is_symlink() and path.is_file():
            return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        raise HTTPException(404, "头像不存在")


@router.get("/videos/{vid}/faces")
def video_faces(vid: int):
    with database() as db:
        video(db, vid)
        result = {}
        for row in db.execute("""SELECT p.id,p.name,f.timestamp_sec,f.id fid FROM people p
            JOIN faces f ON f.person_id=p.id WHERE f.video_id=? AND NOT f.excluded AND NOT p.hidden
            ORDER BY f.timestamp_sec""", (vid,)):
            item = result.setdefault(row["id"], dict(id=row["id"], name=row["name"],
                                                      face_id=row["fid"], appearances=[]))
            item["appearances"].append(row["timestamp_sec"])
        return list(result.values())


class Search(BaseModel):
    face_id: int


@router.post("/faces/search")
def search(body: Search):
    with database() as db:
        face = one(db, "SELECT embedding FROM faces WHERE id=? AND NOT excluded", (body.face_id,))
        return appearances(db, vector=unpack(face["embedding"]))


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    worker_main()
