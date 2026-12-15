"""Optional local face index. No inference libraries are imported at startup."""
import json
import math
import shutil
import struct
import subprocess
from dataclasses import dataclass
from importlib.util import find_spec
from threading import Event, Lock, Thread
from typing import Protocol

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, StrictBool

from . import media, sprites
from .auth import get, put
from .db import data, database, now, one, root, video
from .scheduler import LOW

router = APIRouter(prefix="/api")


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
    patterns = ("face_detection_yunet*.onnx", "face_recognition_sface*.onnx")

    def __init__(self):
        directory = data() / "models/face"
        self.models = [next((p for p in sorted(directory.glob(pattern))
                             if p.is_file() and p.stat().st_size), None) for pattern in self.patterns]
        self.version = "zoo1:" + "|".join(f"{p.name}:{p.stat().st_mtime_ns}" for p in self.models if p)
        self.detector = None

    def missing(self):
        deps = [package for module, package in (("cv2", "opencv-python-headless"),
                ("numpy", "numpy"), ("onnxruntime", "onnxruntime")) if find_spec(module) is None]
        if not shutil.which("ffmpeg"):
            deps.append("ffmpeg")
        return deps, [name for name, path in zip(self.patterns, self.models) if not path]

    def extract(self, path, duration, sheet, proceed):
        import cv2
        import numpy as np

        if self.detector is None:
            cv2.setNumThreads(1)
            self.recognizer = cv2.FaceRecognizerSF.create(str(self.models[1]), "")
            self.detector = cv2.FaceDetectorYN.create(str(self.models[0]), "", (192, 108), .7)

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
                stderr=subprocess.DEVNULL, timeout=20)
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
                similarity_threshold=float(get(db, "face_threshold", ".55")))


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
                hits = engine.extract(path, row["duration_sec"], sheet, proceed)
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
                               (vid, signature(row), engine.version, now(), vid))
                for fid in previous:
                    (cache() / f"{fid}.jpg").unlink(missing_ok=True)
            except Exception as exc:
                self.error = str(exc)[:400]
                with database() as db:
                    db.execute("""INSERT OR REPLACE INTO face_runs
                        SELECT id,?,?,'failed',0,?,? FROM videos WHERE id=?""",
                               (signature(row), engine.version, self.error, now(), vid))
            finally:
                self.done += 1


@router.get("/faces/status")
def status(request: Request):
    worker = request.app.state.faces
    engine = worker.engine or OpenCVZooEngine()
    deps, models = engine.missing()
    with database() as db:
        return dict(**config(db), ready=not (deps or models), missing_deps=deps, missing_models=models,
                    model_dir=str(data() / "models/face"), running=worker.running(), error=worker.error,
                    done=worker.done, total=worker.total,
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
        if worker.running() or not config(db)["enabled"] or any(engine.missing()):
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


PEOPLE = """SELECT p.id,p.name,p.hidden,count(*) face_count,count(DISTINCT f.video_id) video_count,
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
            GROUP BY p.id ORDER BY video_count DESC,p.id""", (include_hidden, q))]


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
            cover_face_id=coalesce(?,cover_face_id),updated_at=? WHERE id=?""",
                   (body.name, body.hidden, body.cover_face_id, now(), pid))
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
        one(db, "SELECT id FROM people WHERE id=?", (body.target_id,))
        for pid in set(body.source_ids):
            one(db, "SELECT id FROM people WHERE id=?", (pid,))
            db.execute("UPDATE faces SET person_id=?,manual=1 WHERE person_id=?", (body.target_id, pid))
            db.execute("DELETE FROM people WHERE id=?", (pid,))
        db.execute("UPDATE people SET updated_at=? WHERE id=?", (now(), body.target_id))
    return dict(id=body.target_id)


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
