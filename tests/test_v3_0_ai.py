from io import BytesIO
from threading import Event

from PIL import Image
from playwright.sync_api import expect

from backend import faces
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
    assert "opencv-python-headless" in s["missing_deps"]
    assert s["missing_models"] == list(faces.OpenCVZooEngine.patterns)
    assert s["similarity_threshold"] == .55
    assert not (faces.data() / "models").exists()
    assert client.post("/api/faces/scan").status_code == 409
    ok(client.put("/api/faces/config", json={"enabled": True}))
    assert client.post("/api/faces/scan").status_code == 409
    assert client.put("/api/faces/config", json={"similarity_threshold": 2}).status_code == 422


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
        page.locator("#settings").click()
        page.locator('#scenes [aria-controls="faces"]').click()
        page.get_by_label("离线 AI 人脸分组").check()
        expect(page.locator("#people")).not_to_have_attribute("hidden", "")
        page.locator("#back").click()
        page.locator("#people").click()
        sheet = page.locator(".people-album")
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
        expect(page.locator(".player-info")).to_contain_text("本片人物")
        expect(page.locator(".player-info")).to_contain_text("阿青")
        page.locator(".player-info").get_by_text("阿青", exact=True).click()
        sheet.get_by_text("按脸找同人").click()
        expect(sheet.get_by_text("返回人物")).to_be_visible()
        expect(sheet.locator(".face-film")).to_have_count(2)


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
        pane.get_by_text("复制安装命令").click()
        assert page.evaluate("copied") == r".\.venv\Scripts\python -m pip install -r requirements-face.txt"
        pane.get_by_text("复制模型目录").click()
        directory = tmp_path / "db/models/face"
        assert page.evaluate("copied") == str(directory)
        expect(pane.get_by_text("开始扫描")).to_be_disabled()
        directory.mkdir(parents=True)
        (directory / "face_detection_yunet_test.onnx").write_bytes(b"fixture")
        pane.get_by_text("重新检测环境").click()
        expect(pane.locator(".ready").filter(has_text="YuNet")).to_be_visible()
        slider = pane.get_by_label("聚类相似度阈值")
        with page.expect_response("**/api/faces/config"):
            slider.press("ArrowRight")
        assert ok(api.get("/api/faces/status"))["similarity_threshold"] == .56
        expect(pane.locator("output")).to_have_text("0.56")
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


def test_zoo_prefilter_and_fallback(tmp_path, monkeypatch):
    """Exercise the real sampling and extraction loop without any optional packages."""
    import sys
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
        storage.initialize()
    with database() as db:
        assert not db.execute("PRAGMA table_info(faces)").fetchall()
        db.execute("INSERT INTO tags(name,key) VALUES('保留','保留')")
    storage.initialize()
    storage.initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert db.execute("SELECT name FROM tags").fetchone()[0] == "保留"
        assert {"faces_person", "faces_video"} <= {r[1] for r in db.execute("PRAGMA index_list(faces)")}
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
