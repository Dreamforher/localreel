import hashlib
import os
import struct
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Event, Thread
from time import monotonic
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from PIL import Image
from playwright.sync_api import expect

from backend import faces, scheduler
from backend.db import database
from backend.main import app
from test_catalog import ok
from test_desktop_acceptance import wait_until
from test_aesthetic_polish import check_surface
from test_phase10_ui import browser_library
from test_v2_1_duplicates import setup_movies


class MockEngine:
    version = "mock-1"

    def missing(self):
        return [], []

    def extract(self, path, duration, sheet, proceed):
        buf = BytesIO()
        Image.new("RGB", (112, 112), "teal").save(buf, "JPEG")

        def hit(ts, q, a, b):
            return faces.Detection(ts, [1, 2, 48, 48], q, [a, b] + [0] * 126, buf.getvalue())

        if path.name.startswith("A"):
            return [hit(2, .6, 3, 1), hit(7, .9, 2, 0), hit(9, .8, 0, 2)]
        return [hit(4, .8, 1, 0)]


def test_unavailable(client, monkeypatch):
    monkeypatch.setattr(faces, "find_spec", lambda _: None)
    assert client.get("/").status_code == 200
    s = ok(client.get("/api/faces/status"))
    assert not s["enabled"] and not s["ready"] and not s["running"]
    assert s["setup"]["stage"] == "idle" and s["setup"]["checked_at"]
    assert "opencv-python-headless" in s["missing_deps"]
    assert s["missing_models"] == list(faces.OpenCVZooEngine.patterns)
    assert s["similarity_threshold"] == .38
    assert not (faces.data() / "models").exists()
    assert client.post("/api/faces/scan").status_code == 409
    ok(client.put("/api/faces/config", json={"enabled": True}))
    assert client.post("/api/faces/scan").status_code == 409
    assert client.put("/api/faces/config", json={"similarity_threshold": 2}).status_code == 422


@pytest.fixture
def model_server(monkeypatch):
    files, requests = {}, []
    monkeypatch.setattr(faces.OpenCVZooEngine, "load_models", MagicMock())
    monkeypatch.setattr(faces, "verify_models", lambda: faces.OpenCVZooEngine().load_models())
    release = Event()
    for folder, model in faces.ZOO_MODELS.items():
        content = folder.encode() * 16384
        files[f"/{folder}/{model.name}"] = content
        spec = faces.ZooModel(model.name, len(content), hashlib.sha256(content).hexdigest())
        monkeypatch.setitem(faces.ZOO_MODELS, folder, spec)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path not in files:
                return self.send_error(404)
            payload = files[self.path]
            offset = 0
            if self.headers.get("Range") and os.environ.get("TEST_RANGES"):
                offset = int(self.headers["Range"][6:-1])
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {offset}-{len(payload)-1}/{len(payload)}")
                payload = payload[offset:]
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[:131072])
            release.wait(10)
            try:
                self.wfile.write(payload[131072:])
            except ConnectionError:
                pass  # Cancelled by the client.

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setenv("FACE_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_port}/")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield files, requests, release
        finally:
            release.set()
            server.shutdown()
            thread.join()


def setup_complete(client):
    return wait_until(lambda: ok(client.get("/api/faces/status")), lambda s: not s["setup"]["running"])


def test_setup_install_and_download(client, monkeypatch, model_server):
    files, requests, release = model_server
    installed, proceed = Event(), Event()
    monkeypatch.setattr(faces, "find_spec", lambda module: object() if installed.is_set() else None)
    monkeypatch.setattr(faces.importlib, "invalidate_caches", installed.set)
    pip = MagicMock()
    process = pip.return_value.__enter__.return_value

    def output():
        for i in range(45):
            yield f"Collecting dep{i}"
        yield "Downloading numpy"
        proceed.wait(10)
        yield "Installing collected packages: numpy"
        yield "Successfully installed numpy"

    process.stdout = output()
    process.wait.return_value = 0
    monkeypatch.setattr(faces.subprocess, "Popen", pip)
    directory = faces.data() / "models/face"
    assert not setup_complete(client)["ready"] and not requests and not pip.called
    job = ok(client.post("/api/faces/setup"))
    assert job["running"] and job["stage"] == "deps"
    assert job["started_at"] and job["elapsed_sec"] == 0
    assert [s["id"] for s in job["steps"]] == ["deps", "yunet", "sface", "verify"]
    assert [s["status"] for s in job["steps"]] == ["running", "pending", "pending", "pending"]
    read = lambda: ok(client.get("/api/faces/status"))["setup"]
    try:
        job = wait_until(read, lambda j: "正在下载 numpy" in j["message"])
        assert job["steps"][0]["detail"] == "正在下载 numpy" and job["logs"][-1] == "Downloading numpy"
        assert len(job["logs"]) == 40 and job["logs"][0] == "Collecting dep6"
        assert 1 < job["progress"] < 35 and job["total_bytes"] == 0
        assert client.post("/api/faces/setup").status_code == 409
        assert not requests
    finally:
        proceed.set()
    pip.assert_called_once()
    assert pip.call_args.args[0] == [sys.executable, "-m", "pip", "install", "-r",
                                     str(faces.BASE / "requirements-face.txt")]
    # The desktop parent watcher may already be blocked reading the backend's stdin.
    assert pip.call_args.kwargs["stdin"] == faces.subprocess.DEVNULL
    assert pip.call_args.kwargs["text"] and pip.call_args.kwargs["stderr"] == faces.subprocess.STDOUT
    job = wait_until(read, lambda j: j["downloaded_bytes"] == 131072)
    assert job["stage"] == "models" and 35 < job["progress"] < 45
    assert [s["status"] for s in job["steps"]] == ["done", "running", "pending", "pending"]
    assert job["speed_bps"] > 0 and job["total_bytes"] == len(next(iter(files.values())))
    assert "128.0 KB / " in job["steps"][1]["detail"] and "/s" in job["steps"][1]["detail"]
    assert job["running"] and list(directory.glob("*.part")) and not list(directory.glob("*.onnx"))
    release.set()
    s = setup_complete(client)
    assert installed.is_set() and s["ready"] and not s["enabled"]
    assert s["setup"]["stage"] == "done" and s["setup"]["progress"] == 100
    assert [i["status"] for i in s["setup"]["steps"]] == ["done"] * 4
    faces.OpenCVZooEngine.load_models.assert_called_once()
    assert not list(directory.glob("*.part"))
    for path, payload in files.items():
        assert (directory / path.split("/")[-1]).read_bytes() == payload
    ok(client.post("/api/faces/setup"))
    s = setup_complete(client)
    assert s["ready"]
    assert [i["status"] for i in s["setup"]["steps"]] == ["skipped"] * 3 + ["done"]
    assert s["setup"]["steps"][0]["detail"] == "已就绪"
    pip.assert_called_once()
    assert requests == list(files)


@pytest.mark.parametrize("error", ["文件不完整", "SHA-256", "404"])
def test_setup_failure_and_retry(client, monkeypatch, model_server, error):
    files, requests, release = model_server
    monkeypatch.setattr(faces, "find_spec", lambda module: object())
    release.set()
    first, second = files
    original = files.pop(second)
    if error != "404":
        files[second] = b"too short" if error == "文件不完整" else bytes(len(original))
    ok(client.post("/api/faces/setup", json={"install_deps": False}))
    s = setup_complete(client)
    assert not s["ready"] and s["setup"]["stage"] == "failed"
    assert error in s["setup"]["error"] and "sface" in s["setup"]["error"]
    directory = faces.data() / "models/face"
    assert [i["status"] for i in s["setup"]["steps"]] == ["skipped", "done", "failed", "pending"]
    assert len(list(directory.glob("*.onnx"))) == 1
    if error != "404":
        assert next(directory.glob("*.part")).read_bytes() == files[second]
    files[second] = original
    ok(client.post("/api/faces/setup"))
    assert setup_complete(client)["ready"]
    assert requests == [first, second, second]


@pytest.mark.parametrize("ranges", [True, False])
def test_setup_resume_and_fallback(client, monkeypatch, model_server, ranges):
    files, requests, release = model_server
    monkeypatch.setattr(faces, "find_spec", lambda module: object())
    if ranges:
        monkeypatch.setenv("TEST_RANGES", "1")
    base = os.environ["FACE_MODEL_BASE_URL"]
    monkeypatch.setenv("FACE_MODEL_BASE_URL", f"{base}bad,{base}")
    first, second = files
    original = files[first]
    files[first] = original[:32100]
    release.set()
    ok(client.post("/api/faces/setup"))
    job = setup_complete(client)["setup"]
    assert job["stage"] == "failed" and "文件不完整" in job["error"]
    part = next((faces.data() / "models/face").glob("*.part"))
    assert part.read_bytes() == files[first]
    files[first] = original
    get = MagicMock(wraps=faces.urlopen)
    monkeypatch.setattr(faces, "urlopen", get)
    ok(client.post("/api/faces/setup"))
    job = setup_complete(client)["setup"]
    assert job["stage"] == "done" and not part.exists()
    assert requests == ["/bad" + first, first] * 2 + ["/bad" + second, second]
    assert get.call_args_list[1].args[0].get_header("Range") == "bytes=32100-"
    assert part.with_suffix("").read_bytes() == original
    assert any("127.0.0.1" in line and "续传" in line for line in job["logs"])


def test_setup_cancel_download(client, monkeypatch, model_server):
    files, requests, release = model_server
    monkeypatch.setattr(faces, "find_spec", lambda module: object())
    ok(client.post("/api/faces/setup"))
    wait_until(lambda: ok(client.get("/api/faces/status"))["setup"], lambda j: j["downloaded_bytes"] == 131072)
    directory = faces.data() / "models/face"
    assert list(directory.glob("*.part"))
    job = ok(client.post("/api/faces/setup/cancel"))
    assert not job["running"] and job["stage"] == "cancelled" and not job["error"]
    assert not list(directory.iterdir()) and len(requests) == 1
    release.set()
    ok(client.post("/api/faces/setup"))
    assert setup_complete(client)["ready"]


def test_cancel_while_waiting_for_headers(client, monkeypatch, model_server):
    waiting, release, closed = Event(), Event(), Event()
    response = MagicMock()
    response.close.side_effect = closed.set

    def stalled(*args, **kwargs):
        waiting.set()
        release.wait(10)
        return response

    monkeypatch.setattr(faces, "find_spec", lambda module: object())
    with monkeypatch.context() as patch:
        patch.setattr(faces, "urlopen", stalled)
        ok(client.post("/api/faces/setup"))
        assert waiting.wait(3)
        job = ok(client.post("/api/faces/setup/cancel"))
        assert job["stage"] == "cancelled" and not job["running"]
    try:
        model_server[2].set()
        ok(client.post("/api/faces/setup"))
        assert setup_complete(client)["ready"]
    finally:
        release.set()
    assert closed.wait(3)
    assert setup_complete(client)["setup"]["stage"] == "done"


def test_setup_cancel_pip(client, monkeypatch):
    stopped = Event()
    monkeypatch.setattr(faces, "find_spec", lambda module: None)
    pip = MagicMock()
    pip.return_value.pid = 12345
    pip.return_value.poll.return_value = None
    pip.return_value.terminate.side_effect = stopped.set
    taskkill = MagicMock(side_effect=lambda *args, **kwargs: stopped.set())
    monkeypatch.setattr(faces.subprocess, "run", taskkill)

    def lines():
        yield "Collecting numpy"
        stopped.wait(10)

    pip.return_value.__enter__.return_value.stdout = lines()
    monkeypatch.setattr(faces.subprocess, "Popen", pip)
    ok(client.post("/api/faces/setup"))
    wait_until(lambda: ok(client.get("/api/faces/status"))["setup"], lambda j: "Collecting numpy" in j["logs"])
    job = ok(client.post("/api/faces/setup/cancel"))
    assert job["stage"] == "cancelled" and not job["running"] and stopped.is_set()
    pip.assert_called_once()
    if os.name == "nt":
        taskkill.assert_called_once()
        assert taskkill.call_args.args[0] == ["taskkill", "/PID", "12345", "/T", "/F"]
        assert taskkill.call_args.kwargs["stdin"] == faces.subprocess.DEVNULL
        pip.return_value.terminate.assert_not_called()
    else:
        taskkill.assert_not_called()
        pip.return_value.terminate.assert_called_once()


@pytest.mark.skipif(os.name != "nt", reason="Windows venv launcher")
@pytest.mark.parametrize("error", [FileNotFoundError(), faces.subprocess.CalledProcessError(1, "taskkill")])
def test_pip_shutdown_fallback(monkeypatch, error):
    setup = faces.FaceSetup()
    setup.stop.set()
    setup.pip = MagicMock()
    setup.pip.poll.return_value = None
    taskkill = MagicMock(side_effect=error)
    monkeypatch.setattr(faces.subprocess, "run", taskkill)
    setup.wake_for_stop()
    taskkill.assert_called_once()
    assert taskkill.call_args.kwargs["check"]
    setup.pip.terminate.assert_called_once()


def test_setup_verify_failed(client, monkeypatch, model_server):
    monkeypatch.setattr(faces, "find_spec", lambda module: object())
    model_server[2].set()
    faces.OpenCVZooEngine.load_models.side_effect = ValueError("invalid model")
    ok(client.post("/api/faces/setup"))
    s = setup_complete(client)
    assert not s["ready"] and s["setup"]["steps"][-1]["status"] == "failed"
    assert "invalid model" in s["setup"]["error"]
    faces.OpenCVZooEngine.load_models.side_effect = None
    ok(client.post("/api/faces/setup"))
    assert setup_complete(client)["ready"]


@pytest.mark.parametrize(("failure", "expected"), [
    (faces.subprocess.CompletedProcess([], 1, "", "Traceback ...\nValueError: invalid model\n"), "invalid model"),
    (faces.subprocess.CompletedProcess([], 7, "", ""), "退出码 7"),
    (faces.subprocess.TimeoutExpired([], 30), "超时（30 秒）"),
])
def test_setup_verify_subprocess(client, monkeypatch, failure, expected):
    monkeypatch.setattr(faces, "find_spec", lambda module: object())
    directory = faces.data() / "models/face"
    directory.mkdir(parents=True)
    for pattern in faces.OpenCVZooEngine.patterns:
        (directory / pattern.replace("*", "_test")).write_bytes(b"fixture")
    cv2 = MagicMock()
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    started, release = Event(), Event()

    def verify(cmd, **kwargs):
        started.set()
        release.wait(5)
        if isinstance(failure, Exception):
            raise failure
        return failure

    run = MagicMock(side_effect=verify)
    monkeypatch.setattr(faces.subprocess, "run", run)
    ok(client.post("/api/faces/setup"))
    try:
        assert started.wait(3)
        job = ok(client.get("/api/faces/status"))["setup"]
        assert job["running"] and job["stage"] == "verify"
    finally:
        release.set()
    s = setup_complete(client)
    run.assert_called_once()
    cmd, = run.call_args.args
    assert cmd[:2] == [sys.executable, "-c"] and "OpenCVZooEngine().load_models()" in cmd[2]
    kwargs = run.call_args.kwargs
    assert kwargs["stdin"] == faces.subprocess.DEVNULL and kwargs["timeout"] == 30
    assert kwargs["env"]["APP_DATA_DIR"] == str(faces.data())
    assert not s["ready"] and s["setup"]["stage"] == "failed"
    assert s["setup"]["steps"][-1]["status"] == "failed"
    assert "模型加载失败" in s["setup"]["error"] and expected in s["setup"]["error"]

    run.side_effect = None
    run.return_value = faces.subprocess.CompletedProcess([], 0, "", "")
    ok(client.post("/api/faces/setup"))
    s = setup_complete(client)
    assert s["ready"] and s["setup"]["progress"] == 100 and run.call_count == 2
    cv2.setNumThreads.assert_not_called()


def test_setup_host_gate_and_options(client, monkeypatch):
    monkeypatch.setattr(faces, "find_spec", lambda module: None)
    options = {"install_deps": False, "download_models": False}
    remote = TestClient(app, client=("192.168.1.10", 9000), base_url="http://127.0.0.1")
    assert remote.post("/api/faces/setup", json=options).status_code == 403
    assert remote.post("/api/faces/setup/cancel").status_code == 403
    ok(client.post("/api/settings/password", json={"password": "example"}))
    assert remote.post("/api/faces/setup", json=options).status_code == 401
    assert remote.post("/api/faces/setup/cancel").status_code == 401
    ok(remote.post("/api/auth/login", json={"password": "example"}))
    ok(remote.post("/api/faces/setup", json=options))
    s = setup_complete(client)
    assert s["setup"]["stage"] == "done" and not s["ready"]
    assert not (faces.data() / "models").exists()
    remote.close()


@pytest.mark.parametrize("custom", [None, "https://example.org/simple"])
def test_pip_failure(client, monkeypatch, custom):
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    if custom:
        monkeypatch.setenv("PIP_INDEX_URL", custom)
    monkeypatch.setattr(faces, "find_spec", lambda module: None)
    pip = MagicMock()
    process = pip.return_value.__enter__.return_value
    process.stdout = ["ERROR: No matching distribution", "[notice] A newer pip is available"]
    process.wait.return_value = 1
    monkeypatch.setattr(faces.subprocess, "Popen", pip)
    ok(client.post("/api/faces/setup", json={"download_models": False}))
    s = setup_complete(client)
    assert not s["ready"] and s["setup"]["stage"] == "failed"
    assert "No matching distribution" in s["setup"]["error"]
    expected = [custom] if custom else ["https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"]
    assert [call.kwargs["env"]["PIP_INDEX_URL"] for call in pip.call_args_list] == expected
    assert not (faces.data() / "models").exists()


@pytest.fixture
def scan_worker(client, monkeypatch, tmp_path):
    # Run the real CLI, pipe protocol and OpenCVZooEngine without optional
    # dependencies. Only the child sees these stand-ins for native libraries.
    (tmp_path / "cv2.py").write_text("""
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

root = Path(os.environ["APP_DATA_DIR"])
assert "RASBORA_DESKTOP_PIPE" not in os.environ
sys.modules["numpy"] = SimpleNamespace(uint8=int, frombuffer=lambda raw, dtype: raw)
IMREAD_COLOR = 1

def setNumThreads(n):
    with (root / "loads").open("a") as log:
        print(os.getpid(), file=log)
    if (root / "hang").exists():
        (root / "hang").unlink()
        time.sleep(60)
    if (root / "crash").exists():
        (root / "crash").unlink()
        os._exit(17)

def frame(args, **kwargs):
    assert Path(args[args.index("-i") + 1]).is_file()
    if (root / "decode_error").exists():
        (root / "decode_error").unlink()
        raise ValueError("bad frame")
    return b"frame"

subprocess.check_output = frame

class Sheet:
    shape = (432, 1152, 3)
    def __getitem__(self, key):
        return SimpleNamespace(shape=(108, 192, 3))

def imdecode(blob, mode):
    if blob == b"frame":
        return SimpleNamespace(shape=(640, 960, 3))
    assert blob == bytes(range(256)) * 1024
    return Sheet()

def imencode(ext, img):
    return True, SimpleNamespace(tobytes=lambda: bytes(range(256)))

class Model:
    @classmethod
    def create(cls, *args):
        return cls()
    def setInputSize(self, size):
        pass
    def detect(self, image):
        return None, [[1, 2, 112, 112, .9]]
    def alignCrop(self, frame, row):
        return frame
    def feature(self, crop):
        return SimpleNamespace(flatten=lambda: SimpleNamespace(tolist=lambda: [1, 0]))

FaceRecognizerSF = FaceDetectorYN = Model
""", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("RASBORA_DESKTOP_PIPE", "1")
    monkeypatch.setattr(faces.OpenCVZooEngine, "missing", lambda self: ([], []))
    monkeypatch.setattr(faces.OpenCVZooEngine, "extract", MagicMock(side_effect=AssertionError))
    _, ids = setup_movies(client, tmp_path / "影片", {"A": b"a", "B": b"b"})
    with database() as db:
        db.execute("UPDATE videos SET duration_sec=24")
    monkeypatch.setattr(faces, "preview", lambda db, vid, path:
                        (bytes(range(256)) * 1024, [7.5]) if vid == min(ids.values()) else None)
    processes = []
    popen = faces.subprocess.Popen

    def launch(cmd, **kwargs):
        process = popen(cmd, **kwargs)
        if "--worker" in cmd:
            processes.append(process)
            assert kwargs["stdin"] == kwargs["stdout"] == faces.subprocess.PIPE
            assert kwargs["stderr"] == faces.subprocess.DEVNULL
        return process

    monkeypatch.setattr(faces.subprocess, "Popen", launch)
    ok(client.put("/api/faces/config", json={"enabled": True}))
    yield processes
    faces.OpenCVZooEngine.extract.assert_not_called()


def test_worker_batch_reuses_models_and_round_trips_sheet_and_hits(client, scan_worker):
    assert ok(client.post("/api/faces/scan"))["total"] == 2
    status = wait_until(lambda: ok(client.get("/api/faces/status")), lambda s: not s["running"])
    assert status["done"] == 2 and not status["error"], status
    assert status["faces_count"] == 7 and status["people_count"] == 1
    process, = scan_worker
    assert process.poll() == 0  # EOF after the batch
    pid, = (faces.data() / "loads").read_text().splitlines()
    assert int(pid) != os.getpid()
    with database() as db:
        rows = db.execute("SELECT timestamp_sec,thumb_rel FROM faces ORDER BY id").fetchall()
    assert [row[0] for row in rows] == [7.5, 2, 6, 10, 14, 18, 22]
    assert (faces.cache() / rows[0][1]).read_bytes() == bytes(range(256))
    assert ok(client.post("/api/faces/scan"))["total"] == 0
    app.state.faces.thread.join(2)
    assert len(scan_worker) == 1


@pytest.mark.parametrize("fault", ["hang", "blocked_write", "crash", "decode_error"])
def test_worker_failure_only_fails_current_video(client, scan_worker, tmp_path, monkeypatch, fault):
    if fault == "blocked_write":
        # Stall before reading stdin. The first sheet is larger than the pipe.
        (tmp_path / "sitecustomize.py").write_text("""
import os, time
from pathlib import Path
flag = Path(os.environ["APP_DATA_DIR"]) / "blocked_write"
if flag.exists():
    flag.unlink()
    time.sleep(60)
""", encoding="utf-8")
    (faces.data() / fault).touch()
    monkeypatch.setattr(faces, "SCAN_TIMEOUT", 6)
    ok(client.post("/api/faces/scan"))
    status = wait_until(lambda: ok(client.get("/api/faces/status")), lambda s: not s["running"], timeout=20)
    assert status["done"] == 2 and status["faces_count"] == 6, status
    with database() as db:
        failed, ready = db.execute("SELECT status,error FROM face_runs ORDER BY video_id").fetchall()
    assert failed[0] == "failed" and ready[0] == "ready"
    if fault == "decode_error":
        assert failed[1] == "bad frame" and len(scan_worker) == 1
    else:
        first, second = scan_worker
        assert first.poll() and second.poll() == 0
    if fault in ("hang", "blocked_write"):
        assert "超时" in failed[1]


@pytest.mark.parametrize("shutdown", [False, True])
def test_hung_worker_keeps_http_responsive_and_stops_promptly(client, scan_worker, shutdown):
    (faces.data() / "hang").touch()
    ok(client.post("/api/faces/scan"))
    wait_until(lambda: (faces.data() / "hang").exists(), lambda pending: not pending, timeout=10)
    process, = scan_worker
    for endpoint in ("/api/stats", "/api/faces/status"):
        start = monotonic()
        result = ok(client.get(endpoint))
        assert monotonic() - start < .5
    assert result["running"] and result["done"] == 0 and process.poll() is None
    start = monotonic()
    if shutdown:
        assert not scheduler.shutdown([app.state.faces], timeout=2)
    else:
        ok(client.post("/api/faces/cancel"))
        app.state.faces.thread.join(timeout=2)
    assert not app.state.faces.running() and process.poll() is not None
    assert monotonic() - start < 2
    with database() as db:
        assert not db.execute("SELECT * FROM face_runs").fetchall()


def test_face_index(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", {"A": b"a", "B": b"b"})
    engine = app.state.faces.engine = MockEngine()
    ok(client.put("/api/faces/config", json={"enabled": True}))

    def scan(total, **options):
        assert ok(client.post("/api/faces/scan", json=options))["total"] == total
        s = wait_until(lambda: ok(client.get("/api/faces/status")), lambda r: not r["running"])
        assert not s["error"] and s["done"] == total, s
        return s

    assert scan(1, video_id=ids["A"])["people_count"] == 2
    assert scan(1)["faces_count"] == 4
    scan(0)
    a, b = ok(client.get("/api/people"))
    pid = a["id"]
    url = f"/api/people/{pid}"
    assert a["video_count"] == 2 and a["face_count"] == 3
    assert not a["starred"] and not b["starred"]
    ok(client.patch(f"/api/people/{b['id']}", json={"starred": True}))
    b["starred"] = 1
    assert ok(client.get("/api/people")) == [b, a]
    movie = ok(client.get(url))["videos"][0]
    assert movie["appearances"] == [2, 7] and movie["best_timestamp_sec"] == 7
    first, best = movie["face_ids"]
    thumb = f"/api/faces/{best}/thumb"
    assert client.get(thumb).content.startswith(b"\xff\xd8")
    result = ok(client.post("/api/faces/search", json={"face_id": best}))
    assert {r["video_id"]: r["best_timestamp_sec"] for r in result} == {ids["A"]: 7, ids["B"]: 4}
    ok(client.put("/api/faces/config", json={"similarity_threshold": 1}))
    exact = ok(client.post("/api/faces/search", json={"face_id": first}))
    assert len(exact) == 1 and exact[0]["appearances"] == [2]
    ok(client.put("/api/faces/config", json={"similarity_threshold": .55}))
    assert client.patch(url, json={"cover_face_id": b["cover_face_id"]}).status_code == 404
    ok(client.patch(url, json={"name": "Alice", "hidden": True, "cover_face_id": first}))
    assert ok(client.get("/api/people")) == [b]
    assert ok(client.get("/api/people?q=ali&include_hidden=true"))[0]["cover_face_id"] == first
    ok(client.patch(url, json={"hidden": False}))
    ok(client.post("/api/people/merge", json={"source_ids": [b["id"]], "target_id": pid}))
    assert ok(client.get(url))["starred"]
    assert len(ok(client.get(f"/api/videos/{ids['A']}/faces"))) == 1

    def assign(fid, **body):
        return ok(client.post(f"/api/faces/{fid}/assign", json=body))["person_id"]

    split = assign(first, new_person=True)
    assert split != pid
    assign(best, person_id=split)
    assign(b["cover_face_id"], excluded=True)
    engine.version = "mock-2"
    assert scan(2)["faces_count"] == 3
    assert ok(client.get(f"/api/people/{split}"))["face_count"] == 2
    with database() as db:
        assert {r[0] for r in db.execute("SELECT id FROM faces WHERE person_id=?", (split,))} == {first, best}
        assert db.execute("SELECT count(*) FROM faces WHERE excluded").fetchone()[0] == 1
        db.execute("UPDATE faces SET thumb_rel='../app.db' WHERE id=?", (best,))
    assert client.get(thumb).status_code == 404
    ok(client.delete("/api/faces/index"))
    assert not faces.cache().exists()
    with database() as db:
        for table in ("face_runs", "people", "faces"):
            assert not db.execute("SELECT * FROM " + table).fetchall()


def seed_videos(db, count):
    db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES('p','films','disk','t')")
    db.executemany("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
        size_bytes,mtime) VALUES(1,?1,'',?1,'.mp4',?1,1,1)""", [(f"{i}.mp4",) for i in range(count)])


def add_face(db, pid, vid, vector, *, quality=1, manual=False, excluded=False):
    blob = struct.pack(f"<{len(vector)}f", *vector)
    return db.execute("""INSERT INTO faces(person_id,video_id,embedding,quality,manual,excluded,
        timestamp_sec,box_json,created_at) VALUES(?,?,?,?,?,?,0,'[]','t')""",
        (pid, vid, blob, quality, manual, excluded)).lastrowid


def test_people_batch_tag(client):
    with database() as db:
        seed_videos(db, 205)
        a, b, unnamed = [faces.new_person(db) for _ in range(3)]
        db.executemany("UPDATE people SET name=? WHERE id=?", [("阿青", a), ("小白", b)])
        for vid in range(1, 202):
            add_face(db, a, vid, [1, 0])
        add_face(db, b, 1, [0, 1])
        add_face(db, b, 1, [0, 1])
        add_face(db, b, 202, [0, 1])
        add_face(db, unnamed, 203, [1, 1])
        add_face(db, a, 204, [1, 0], excluded=True)
        add_face(db, b, 205, [0, 1])
        db.execute("UPDATE videos SET status='trash' WHERE id=205")
    url = "/api/people/batch-tag"
    assert client.post(url, json={"person_ids": [], "tag_names": ["x"]}).status_code == 422
    body = dict(person_ids=[a, b, unnamed, b], tag_names=[" "])
    assert client.post(url, json=body).status_code == 400
    body.update(tag_names=[" 旅行 ", "旅行"], as_person_name=True)
    assert ok(client.post(url, json=body)) == dict(people_count=3, videos_count=203, tags_applied=406)
    assert ok(client.post(url, json=body)) == dict(people_count=3, videos_count=0, tags_applied=0)
    with database() as db:
        tagged = {}
        for name, vid in db.execute("SELECT name,vid FROM video_tags JOIN tags ON tid=tags.id"):
            tagged.setdefault(name, set()).add(vid)
        assert tagged == {"阿青": set(range(1, 202)), "小白": {1, 202}, "旅行": set(range(1, 204))}


@pytest.mark.parametrize("without_numpy", [False, True])
def test_recluster_preserves_anchors_without_scanning(client, monkeypatch, without_numpy):
    if without_numpy:
        monkeypatch.setitem(sys.modules, "numpy", None)
    with database() as db:
        seed_videos(db, 1)
        named, starred, hidden, merged, auto = [faces.new_person(db) for _ in range(5)]
        db.execute("UPDATE people SET name='阿青' WHERE id=?", (named,))
        db.execute("UPDATE people SET starred=1 WHERE id=?", (starred,))
        db.execute("UPDATE people SET hidden=1 WHERE id=?", (hidden,))
        protected = {}
        for i, pid in enumerate([named, starred, hidden, merged]):
            for j in (0, 1):
                vector = [0] * 10
                vector[i * 2 + j] = 1
                fid = add_face(db, pid, 1, vector, manual=pid == merged and j == 1)
                protected[fid] = pid
        excluded = add_face(db, None, 1, [1, 0], manual=True, excluded=True)
        # Only the normalized mean of the two named faces matches at threshold 1.
        match = add_face(db, auto, 1, [1, 1] + [0] * 8)
        first = add_face(db, auto, 1, [0] * 8 + [1, 0])
        second = add_face(db, auto, 1, [0] * 8 + [3, 4])
    monkeypatch.setattr(faces, "OpenCVZooEngine", lambda: pytest.fail("loaded engine"))
    monkeypatch.setattr(faces.subprocess, "Popen", lambda *a, **kw: pytest.fail("launched process"))
    for threshold, count in [(1, 6), (.38, 5), (.8, 6)]:
        ok(client.put("/api/faces/config", json={"similarity_threshold": threshold}))
        assert ok(client.post("/api/faces/recluster")) == dict(
            threshold=threshold, people_count=count, faces_count=11)
        with database() as db:
            groups = dict(db.execute("SELECT id,person_id FROM faces"))
            assert all(groups[fid] == pid for fid, pid in protected.items())
            assert groups[match] == named and groups[excluded] is None
            assert (groups[first] == groups[second]) == (count == 5)
            assert db.execute("SELECT count(*) FROM faces WHERE manual").fetchone()[0] == 2
            assert not db.execute("SELECT * FROM face_runs").fetchall()


def test_recluster_quality_order_and_running_mean(client):
    with database() as db:
        seed_videos(db, 1)
        pid = faces.new_person(db)
        # The lowest-quality face ties both groups and joins the first one created.
        last = add_face(db, pid, 1, [1, 1], quality=.5)
        second = add_face(db, pid, 1, [0, 1], quality=.9)
        first = add_face(db, pid, 1, [1, 0], quality=1)
    ok(client.put("/api/faces/config", json={"similarity_threshold": .6}))
    assert ok(client.post("/api/faces/recluster"))["people_count"] == 2
    with database() as db:
        groups = dict(db.execute("SELECT id,person_id FROM faces"))
        assert groups[last] == groups[first] != groups[second]
        # At .6, [3,4] joins [1,0]. Their mean then admits [0.2,1] despite
        # its low similarity to the first representative.
        db.execute("UPDATE faces SET embedding=? WHERE id=?", (struct.pack("<2f", 3, 4), second))
        db.execute("UPDATE faces SET embedding=? WHERE id=?", (struct.pack("<2f", .2, 1), last))
    assert ok(client.post("/api/faces/recluster"))["people_count"] == 1


def test_cancel(client, tmp_path):
    setup_movies(client, tmp_path / "films", {"A": b"x"})
    entered = Event()

    class Blocking(MockEngine):
        def extract(self, *args):
            entered.set()
            app.state.faces.stop.wait(5)
            return super().extract(*args)

    app.state.faces.engine = Blocking()
    ok(client.put("/api/faces/config", json={"enabled": True}))
    ok(client.post("/api/faces/scan"))
    assert entered.wait(5)
    assert client.post("/api/faces/scan").status_code == 409
    assert client.post("/api/faces/recluster").status_code == 409
    ok(client.post("/api/faces/cancel"))
    ok(client.delete("/api/faces/index"))
    assert not ok(client.get("/api/faces/status"))["faces_count"]


def test_people_browser(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        with database() as db:
            for vid, name in db.execute("SELECT id,filename FROM videos ORDER BY filename").fetchall():
                hits = MockEngine().extract(tmp_path / name, None, None, None)
                faces.publish(db, vid, hits)
        expect(page.locator("#people")).to_be_hidden()
        # Existing albums remain accessible even after the models are removed.
        ok(api.put("/api/faces/config", json={"enabled": True}))
        page.locator("#settings").click()
        page.locator('#scenes [aria-controls="faces"]').click()
        expect(page.get_by_label("离线 AI 人脸分组")).to_be_checked()
        expect(page.locator("#people")).not_to_have_attribute("hidden", "")
        page.locator("#back").click()
        page.locator("#people").click()
        sheet = page.locator(".people-album[open]")
        expect(sheet.locator(".face-card")).to_have_count(2)
        expect(sheet).to_contain_text("face_detection_yunet")
        for theme in ("dark", "light"):
            page.evaluate("t => document.documentElement.dataset.theme=t", theme)
            for width in (390, 768, 1280):
                page.set_viewport_size({"width": width, "height": 840})
                assert sheet.evaluate("e => e.scrollWidth <= e.clientWidth")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        sheet.locator(".face-card button").first.click()
        expect(sheet.locator(".face-film")).to_have_count(2)
        sheet.get_by_text("重命名").click()
        page.locator(".prompt-dialog input").fill("阿青")
        page.locator(".prompt-dialog").get_by_text("保存").click()
        expect(sheet).to_contain_text("阿青")
        sheet.get_by_text("全部人物").click()
        checks = sheet.locator(".face-card input")
        checks.first.check()
        checks.last.check()
        cards = sheet.locator(".face-card")
        assert cards.first.evaluate("""c => c.querySelector('strong').getBoundingClientRect().top >
            c.querySelector('img').getBoundingClientRect().bottom""")
        expect(cards.first).to_contain_text("目标人物")
        expect(cards.last).to_contain_text("待并入")
        checks.first.uncheck()
        expect(cards.last).to_contain_text("目标人物")
        checks.last.uncheck()
        checks.first.check()
        checks.last.check()
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 840})
            for theme in ("dark", "light"):
                page.evaluate("t => document.documentElement.dataset.theme=t", theme)
                check_surface(page, ".people-album")
        sheet.get_by_text("合并人物").click()
        expect(sheet.get_by_text("0:09")).to_be_visible()
        assert len(ok(api.get("/api/people"))) == 1
        sheet.get_by_text("0:07").click()
        page.wait_for_function("document.querySelector('video')?.currentTime >= 7", timeout=5000)
        expect(sheet).to_be_hidden()
        page.locator("dialog.player .close").click()
        expect(sheet.get_by_text("0:07")).to_be_visible()
        sheet.get_by_text("0:07").click()
        expect(page.locator(".player-info")).to_contain_text("本片人物")
        expect(page.locator(".player-info")).to_contain_text("阿青")
        page.locator(".player-info").get_by_text("阿青", exact=True).click()
        sheet.get_by_text("按脸找同人").click()
        expect(sheet.get_by_text("返回人物")).to_be_visible()
        expect(sheet.locator(".face-film")).to_have_count(2)
        with page.expect_response("**/api/videos/*") as response:
            sheet.get_by_text("0:02").click()
        assert response.value.ok
        expect(page.locator("dialog.player[open]")).to_have_count(1)
        expect(sheet).to_be_hidden()
        page.wait_for_function("document.querySelector('dialog.player[open] video')?.currentTime >= 2")
        page.locator("dialog.player[open] .close").click()
        expect(sheet.get_by_text("0:07")).to_be_visible()
        sheet.locator(".close").click()
        expect(page.locator("#center")).to_be_hidden()


def test_people_from_settings_playback_tags_and_recluster(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        with database() as db:
            for vid, name in db.execute("SELECT id,filename FROM videos ORDER BY filename").fetchall():
                faces.publish(db, vid, MockEngine().extract(tmp_path / name, None, None, None))
        a, b = ok(api.get("/api/people"))
        ok(api.patch(f"/api/people/{a['id']}", json={"name": "阿青"}))
        ok(api.patch(f"/api/people/{b['id']}", json={"name": "小白"}))
        vid = ok(api.get(f"/api/people/{b['id']}"))["videos"][0]["video_id"]
        ok(api.patch(f"/api/videos/{vid}/meta", json={"tags": ["旅行"]}))
        page.locator("#settings").click()
        page.locator('#scenes [aria-controls="faces"]').click()
        pane = page.locator("#faces")
        pane.get_by_text("打开人物相册").click()
        album = page.locator(".people-album")
        cards = album.locator(".face-card")
        expect(cards.locator("strong")).to_have_text(["阿青", "小白"])
        cards.last.locator(".person-star").click()
        expect(cards.locator("strong")).to_have_text(["小白", "阿青"])
        for theme in ("dark", "light"):
            page.evaluate("t => document.documentElement.dataset.theme=t", theme)
            check_surface(page, ".people-album")
        cards.first.locator("input").check()
        cards.last.locator("input").check()
        album.get_by_text("添加到标签").click()
        dialog = page.locator(".people-tags")
        dialog.get_by_text("旅行").click()
        dialog.get_by_label("自定义标签").fill("合照，朋友")
        dialog.get_by_label("按已命名人物的姓名各自生成标签").check()
        for theme in ("dark", "light"):
            page.evaluate("t => document.documentElement.dataset.theme=t", theme)
            check_surface(page, ".people-tags")
        dialog.get_by_text("确认添加").click()
        expect(page.locator("#toast")).to_contain_text("已为 2 部影片添加标签")
        assert {t["name"]: t["count"] for t in ok(api.get("/api/tags"))} == {
            "阿青": 2, "小白": 1, "旅行": 2, "合照": 2, "朋友": 2}
        cards.first.get_by_text("小白").click()
        star = album.locator(".face-actions .person-star")
        expect(star).to_have_attribute("aria-pressed", "true")
        star.click()
        expect(star).to_have_attribute("aria-pressed", "false")
        album.get_by_text("添加到标签").click()
        dialog.get_by_label("自定义标签").fill("独照")
        dialog.get_by_text("确认添加").click()
        expect(page.locator("#toast")).to_contain_text("已为 1 部影片添加标签")
        film = album.locator(".face-film")
        film.evaluate("b => { b.click(); b.click(); }")
        player = page.locator("dialog.player")
        expect(player).to_be_visible()
        expect(album).to_be_hidden()
        page.wait_for_function("document.querySelector('video')?.currentTime >= 9", timeout=5000)
        player.locator(".close").click()
        expect(album.get_by_text("小白", exact=True)).to_be_visible()
        expect(film).to_be_focused()
        album.locator(".close").click()
        expect(album).to_have_count(0)
        expect(pane).to_be_visible()
        pane.get_by_label("聚类相似度阈值").press("ArrowRight")
        pane.get_by_text("按当前阈值重新聚类").click()
        expect(page.locator("#toast")).to_contain_text("已按阈值 0.39 重新聚类")
        expect(pane).to_contain_text("2 位人物 · 4 张人脸")


def test_face_settings_guide(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {value:{
            writeText: async text => { window.copied = text; }
        }})""")
        page.locator("#settings").click()
        page.locator('#scenes [aria-controls="faces"]').click()
        pane = page.locator("#faces")
        expect(pane.locator("h2")).to_have_text("AI 人脸分组主机")
        expect(pane.locator(".setting-card h3")).to_have_text([
            "步骤 1 · 离线环境与模型准备", "步骤 2 · 开启模块与扫描", "步骤 3 · 人物相册与隐私清理"])
        expect(page.locator("#maintenance")).not_to_contain_text("人脸")
        for name in ("onnxruntime", "opencv-python-headless", "numpy", "YuNet", "SFace"):
            expect(pane.locator(".face-checks span").filter(has_text=name)).to_be_visible()
        pane.get_by_text("手动离线配置").click()
        pane.get_by_text("复制安装命令").click()
        assert page.evaluate("copied") == r".\.venv\Scripts\python -m pip install -r requirements-face.txt"
        pane.get_by_text("复制模型目录").click()
        directory = tmp_path / "db/models/face"
        assert page.evaluate("copied") == str(directory)
        expect(pane.get_by_text("开始扫描")).to_be_disabled()
        directory.mkdir(parents=True)
        (directory / "face_detection_yunet_test.onnx").write_bytes(b"fixture")
        button = pane.get_by_role("button", name="重新检测环境")
        button.evaluate("""b => {
            new MutationObserver(() => {
                if (b.classList.contains('is-spinning')) window.started = performance.now();
                else window.elapsed = performance.now() - window.started;
            }).observe(b, {attributes: true, attributeFilter: ['class']});
        }""")
        button.click()
        expect(button).to_be_disabled()
        expect(button).to_have_attribute("aria-busy", "true")
        expect(button.locator(".icon")).to_have_css("animation-name", "face-spin")
        expect(button).to_be_enabled()
        assert page.evaluate("elapsed") >= 445
        expect(page.locator("#toast")).to_contain_text("仍缺少")
        expect(pane).to_contain_text("上次检测时间")
        expect(pane.locator(".ready").filter(has_text="YuNet")).to_be_visible()
        page.emulate_media(reduced_motion="reduce")
        button.click()
        expect(button).to_be_disabled()
        expect(button.locator(".icon")).to_have_css("animation-name", "none")
        expect(button).to_be_enabled()
        page.emulate_media(reduced_motion="no-preference")
        slider = pane.get_by_label("聚类相似度阈值")
        with page.expect_response("**/api/faces/config"):
            slider.press("ArrowRight")
        assert ok(api.get("/api/faces/status"))["similarity_threshold"] == .39
        expect(pane.locator("output")).to_have_text("0.39")
        for width in (390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("light", "dark"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, "#faces")
        pane.get_by_text("打开人物相册").click()
        expect(page.locator(".people-album")).to_be_visible()
        page.keyboard.press("Escape")
        with page.expect_response("**/api/faces/index"):
            pane.get_by_text("清空全部人脸索引与头像缓存").click()


def test_one_click_browser(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        s = ok(api.get("/api/faces/status"))
        s.update(ready=False, missing_deps=["numpy"])
        starts, polls = [], []
        job = s["setup"]

        def status(route):
            polls.append(job["stage"])
            route.fulfill(json=s)

        def start(route):
            starts.append(route.request.method)
            job.update(stage="models", running=True, progress=42, message="正在下载 YuNet", error=None,
                       logs=["Collecting numpy", "正在下载 YuNet"], elapsed_sec=18)
            job["steps"][0].update(status="done", detail="安装完成")
            job["steps"][1].update(status="running", detail="128.0 KB / 227.1 KB · 1.2 MB/s")
            job["steps"][2].update(status="pending", detail="")
            route.fulfill(json=job)

        def cancel(route):
            assert route.request.method == "POST"
            job.update(stage="cancelled", running=False, message="配置已取消")
            job["steps"][2].update(status="skipped", detail="配置已取消")
            route.fulfill(json=job)

        page.route("**/api/faces/status", status)
        page.route("**/api/faces/setup", start)
        page.route("**/api/faces/setup/cancel", cancel)
        page.locator("#settings").click()
        page.locator('#scenes [aria-controls="faces"]').click()
        pane = page.locator("#faces")
        toggle = pane.get_by_label("离线 AI 人脸分组")
        expect(toggle).to_be_disabled()
        assert not starts
        pane.get_by_role("button", name="一键安装依赖并下载模型").click()
        expect(pane.locator("progress")).to_have_attribute("value", "42")
        expect(pane).to_contain_text("42% · 已用时 00:18")
        rows = pane.locator(".face-setup-steps li")
        expect(rows).to_have_count(4)
        for row, step in zip(rows.all(), job["steps"]):
            expect(row).to_contain_text(step["label"])
            expect(row).to_have_attribute("data-status", step["status"])
        expect(rows.nth(1).locator(".icon")).to_have_css("animation-name", "face-spin")
        expect(rows.nth(1)).to_contain_text("1.2 MB/s")
        logs = pane.get_by_label("配置日志")
        expect(logs).to_contain_text("Collecting numpy")
        job.update(progress=58, elapsed_sec=21, logs=["x" * 300] * 39 + ["正在下载 SFace"])
        job["steps"][1].update(status="done", detail="校验通过")
        job["steps"][2].update(status="running", detail="18.4 MB / 36.9 MB · 2.1 MB/s")
        expect(logs).to_contain_text("正在下载 SFace")
        expect(pane).to_contain_text("58% · 已用时 00:21")
        expect(rows.nth(2)).to_contain_text("18.4 MB / 36.9 MB · 2.1 MB/s")
        assert logs.evaluate("n => n.scrollTop > 0 && n.scrollHeight - n.scrollTop <= n.clientHeight + 1")
        cancel_button = pane.get_by_role("button", name="取消配置")
        expect(cancel_button).to_be_enabled()
        for width in (390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("light", "dark"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, "#faces")
                assert logs.evaluate("n => n.scrollWidth <= n.clientWidth")
        cancel_button.click()
        expect(pane.locator(".face-setup-status")).to_have_text("配置已取消")
        expect(cancel_button).to_be_hidden()
        expect(toggle).to_be_disabled()
        pane.get_by_role("button", name="一键安装依赖并下载模型").click()
        expect(cancel_button).to_be_visible()
        s.update(missing_deps=[])
        job.update(stage="failed", running=False, error="YuNet 下载失败")
        job["steps"][1].update(status="failed", detail="下载失败")
        expect(pane.locator(".face-setup-status")).to_have_text("YuNet 下载失败")
        expect(rows.nth(1)).to_have_attribute("data-status", "failed")
        pane.get_by_role("button", name="重试配置").click()
        expect(cancel_button).to_be_visible()
        s.update(ready=True, missing_models=[])
        job.update(stage="done", running=False, progress=100)
        for step in job["steps"]:
            step.update(status="done", detail="已就绪")
        expect(toggle).to_be_enabled()
        expect(page.locator("#toast")).to_contain_text("配置完成")
        expect(pane.locator("progress")).to_have_attribute("value", "100")
        expect(pane.locator('.face-setup-steps [data-status="done"]')).to_have_count(4)
        expect(cancel_button).to_be_hidden()
        assert starts == ["POST"] * 3
        count = len(polls)
        page.wait_for_timeout(700)
        assert len(polls) == count
        pane.get_by_role("button", name="重新检测环境").click()
        expect(page.locator("#toast")).to_contain_text("环境检测完成，依赖与模型已就绪")
        s.update(enabled=True)
        toggle.check()
        expect(pane.get_by_text("开始扫描")).to_be_enabled()


def test_zoo_prefilter_and_fallback(tmp_path, monkeypatch):
    """Exercise the real sampling and extraction loop without any optional packages."""
    from types import SimpleNamespace

    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    models = tmp_path / "models/face"
    models.mkdir(parents=True)
    for pattern in faces.OpenCVZooEngine.patterns:
        (models / pattern.replace("*", "_test")).write_bytes(b"fixture")
    engine = faces.OpenCVZooEngine()
    assert not engine.missing()[1]
    calls = []

    class Sheet:
        shape = (432, 1152, 3)

        def __getitem__(self, key):
            y, x = key
            return SimpleNamespace(shape=(108, 192, 3), candidate=(y.start, x.start) == (108, 192))

    class Detector:
        def setInputSize(self, size):
            self.size = size

        def detect(self, image):
            if self.size == (192, 108):
                return None, [[1]] if image.candidate else None
            return None, [[1, 1, 96, 96, .96], [1, 1, 8, 8, .99]]

    feature = SimpleNamespace(tolist=lambda: [2] + [0] * 127)
    engine.detector = Detector()
    engine.recognizer = SimpleNamespace(alignCrop=lambda frame, row: frame,
        feature=lambda crop: SimpleNamespace(flatten=lambda: feature))
    cv = SimpleNamespace(IMREAD_COLOR=1,
        imdecode=lambda raw, mode: Sheet() if raw == b"sheet" else SimpleNamespace(shape=(640, 960, 3)),
        imencode=lambda ext, img: (True, SimpleNamespace(tobytes=lambda: b"jpg")))
    monkeypatch.setitem(sys.modules, "cv2", cv)
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace(uint8=int, frombuffer=lambda raw, dtype: raw))

    def frame(cmd, **kwargs):
        assert kwargs["stdin"] == faces.subprocess.DEVNULL
        assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"
        assert "scale=-2:640" in cmd
        calls.append(float(cmd[cmd.index("-ss") + 1]))
        return b"frame"

    monkeypatch.setattr(faces.subprocess, "check_output", frame)
    hit, = engine.extract(tmp_path / "movie", 24, (b"sheet", list(range(24))), lambda: True)
    assert calls == [7] and hit.timestamp == 7 and hit.jpeg == b"jpg"
    calls.clear()
    assert len(engine.extract(tmp_path / "movie", 24, None, lambda: True)) == 6
    assert calls == [2, 6, 10, 14, 18, 22]


def test_v9_upgrade(tmp_path, monkeypatch):
    from backend import db as storage

    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(storage, "SCHEMA_VERSION", 9)
        patch.setattr(storage, "migrate_v10", lambda db: None)
        patch.setattr(storage, "migrate_v11", lambda db: None)
        storage.initialize()
    with database() as db:
        assert not db.execute("PRAGMA table_info(faces)").fetchall()
        db.execute("INSERT INTO tags(name,key) VALUES('保留','保留')")
    storage.initialize()
    storage.initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert db.execute("SELECT name FROM tags").fetchone()[0] == "保留"
        assert {"faces_person", "faces_video"} <= {r[1] for r in db.execute("PRAGMA index_list(faces)")}
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
