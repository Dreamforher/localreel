import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from backend import catalog
from backend.db import database
from backend.main import app
from test_catalog import add, items, ok, wait
from test_phase10_ui import browser_library
from test_v2_1_duplicates import setup_movies, scan


def test_insights_and_clear(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", {"A": b"a", "B": b"bbb", "C": b"cc"})
    vid = ids["A"]
    ok(client.patch(f"/api/videos/{vid}/meta", json=dict(
        is_favorite=True, tags=["旅行"], notes="保留", rating=2)))
    with database() as db:
        db.execute("INSERT INTO playlists VALUES(1,'list','list',1,'now','now')")
        db.execute("INSERT INTO playlist_items VALUES(1,?,0,'now')", (vid,))
        db.execute("UPDATE videos SET duration_sec=30")
        db.execute("UPDATE videos SET last_position_sec=8,play_count=3,last_played_at='2026' WHERE id=?", (vid,))
        db.execute("INSERT INTO plays VALUES(?, 'test', 1, 1)", (vid,))
    data = ok(client.get("/api/stats/insights"))
    assert data["estimated_completed"] == 0
    assert data["overview"] == dict(total_videos=3, total_bytes=6, total_duration_sec=90,
                                    watched_count=1, in_progress_count=1, unwatched_count=2,
                                    total_play_count=3, favorites_count=1, tagged_count=1)
    for group in ["by_root", "by_format"]:
        assert data[group][0]["bytes"] == 6 and data[group][0]["count"] == 3
    assert data["top_tags"] == [{"name": "旅行", "count": 1}]
    assert [v["filename"] for v in data["large_unwatched"]] == ["B.mp4", "C.mp4"]
    assert data["in_progress"] == data["low_rated"]
    assert data["in_progress"][0]["id"] == vid
    with database() as db:
        db.execute("UPDATE videos SET last_position_sec=0 WHERE id=?", (vid,))
    assert ok(client.get("/api/stats/insights"))["estimated_completed"] == 1
    ok(client.post("/api/playback/clear-history"))
    with database() as db:
        assert not db.execute("SELECT * FROM plays").fetchall()
        assert db.execute("SELECT video_id FROM playlist_items").fetchone()[0] == vid
        assert tuple(db.execute("""SELECT play_count,last_position_sec,last_played_at,is_favorite,
            notes,rating FROM videos WHERE id=?""", (vid,)).fetchone()) == (0, 0, None, 1, "保留", 2)
    assert ok(client.get("/api/stats/insights"))["top_tags"] == data["top_tags"]


def test_startup_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "db"))
    root = tmp_path / "films"
    root.mkdir()
    url = "/api/settings/preferences"
    options = dict(base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    with TestClient(app, **options) as c:
        assert ok(c.get(url)) == {"auto_scan_on_start": False}
        add(c, root)
    (root / "new.mp4").write_bytes(b"1")
    with TestClient(app, **options) as c:
        wait(c)
        assert not items(c)
        ok(c.put(url, json={"auto_scan_on_start": True}))
    with TestClient(app, **options) as c:
        wait(c)
        assert ok(c.get(url))["auto_scan_on_start"]
        assert items(c)[0]["filename"] == "new.mp4"


def test_smart_tag_sync(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", {"A": b"x", "B": b"y"})
    ok(client.patch(f"/api/videos/{ids['A']}/meta", json={"tags": ["old", "target"]}))
    source, target = [row["id"] for row in ok(client.get("/api/tags?scope=all"))]
    api = "/api/smart-playlists"
    for field in ["tags", "any_tags", "exclude_tags"]:
        ok(client.post(api, json=dict(name=field, filters={field: ["OLD", "target"]}, sort="name_asc")))
    tag = f"/api/tags/{source}"
    plan = ok(client.get(tag + "/impact?name=new"))
    ok(client.patch(tag, json=dict(name="new", baseline=plan["baseline"])))
    for row in ok(client.get(api)):
        assert row["filters"][row["name"]] == ["new", "target"] and row["match_count"] == 1
    plan = ok(client.get(tag + f"/impact?target_id={target}"))
    ok(client.post("/api/tags/merge", json=dict(source_id=source, target_id=target, baseline=plan["baseline"])))
    for row in ok(client.get(api)):
        assert row["filters"][row["name"]] == ["target"] and row["match_count"] == 1
        assert row["version"] == 3


def test_subtitle_roundtrip(client, tmp_path):
    root = tmp_path / "films"
    rid, ids = setup_movies(client, root, {"A": b"movie"})
    suffixes = [".srt", ".zh.srt", ".vtt", ".en.vtt"]
    for suffix in suffixes + [".fr.srt"]:
        (root / ("A" + suffix)).write_text(suffix)
    (root / "B.fr.srt").write_text("existing")
    url = f"/api/videos/{ids['A']}"
    ok(client.post(url + "/rename", json={"name": "B"}))
    assert (root / "B.fr.srt").read_text() == "existing"
    assert (root / "A.fr.srt").exists()
    (root / "dir").mkdir()
    ok(client.post(url + "/move", json={"root_id": rid, "folder": "dir"}))
    ok(client.delete(url))
    movie, = (root / ".trash").glob("*.mp4")
    for suffix in suffixes:
        assert movie.with_suffix(suffix).read_text() == suffix
    ok(client.post(f"/api/trash/{ids['A']}/restore"))
    for suffix in suffixes:
        assert (root / "dir" / ("B" + suffix)).read_text() == suffix


@pytest.mark.parametrize("cached,same", [(False, False), (True, False), (True, True)])
def test_move_identity(client, tmp_path, cached, same):
    root = tmp_path / "films"
    rid, ids = setup_movies(client, root, {"A": b"abc", "B": b"abc"})
    ok(client.patch(f"/api/videos/{ids['A']}/meta", json={"notes": "original"}))
    if cached:
        scan(client)
    (root / "A.mp4").rename(tmp_path / "outside")
    (root / "dir").mkdir()
    (root / "dir/A.mp4").write_bytes(b"abc" if same else b"def")
    catalog.synchronize(rid)
    row = next(v for v in items(client) if v["filename"] == "A.mp4")
    assert (row["id"] == ids["A"]) == same
    assert row["notes"] == ("original" if same else "")


def test_dashboard_browser(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        with database() as db:
            db.execute("UPDATE videos SET rating=1,play_count=0 WHERE filename='B.mp4'")
        page.locator("#stats").click()
        sheet = page.locator("dialog.insights")
        expect(sheet.locator(".candidate")).to_have_count(3)
        for width in (390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 840})
            assert sheet.evaluate("e => e.scrollWidth <= e.clientWidth")
        sheet.get_by_text("移入回收站", exact=True).first.click()
        expect(sheet.locator(".candidate")).to_have_count(1)
        expect(page.locator("article")).to_have_count(1)
        assert next((tmp_path / "films/.trash").glob("*.mp4")).stat().st_size > 0
        sheet.get_by_text("播放", exact=True).click()
        expect(page.locator("video").first).to_be_visible()


def test_settings_browser(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.locator("#settings").click()
        page.locator('[aria-controls="appearance"]').click()
        page.locator("#themeChoice").select_option("auto", force=True)
        for theme in ("dark", "light"):
            page.emulate_media(color_scheme=theme)
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
        page.locator("#pageSizeChoice").select_option("24", force=True)
        page.get_by_label("随机播放包含扩展格式").check()
        page.locator('[aria-controls="maintenance"]').click()
        with page.expect_response(lambda r: r.url.endswith("/settings/preferences") and r.request.method == "PUT"):
            page.get_by_label("启动自动扫描").check()
        with page.expect_response("**/api/playback/clear-history"):
            page.get_by_text("清除播放记录", exact=True).click()
        assert api.get("/api/settings/preferences").json()["auto_scan_on_start"]
        with page.expect_request("**/api/videos?*limit=24*"):
            page.reload()
        with page.expect_request("**/api/videos/random-queue?*include_extended=true*"):
            page.locator("#random").click()


def test_tray_preference(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.add_init_script("""
            window.__TAURI__ = {core: {invoke: async (command, args) => {
              if (command !== 'close_to_tray') return false;
              if (args.enabled !== undefined) localStorage.traySetting = args.enabled;
              return localStorage.traySetting === 'true';
            }}};
        """)
        for expected in (False, True, False):
            page.reload()
            page.locator("#settings").click()
            page.locator('[aria-controls="appearance"]').click()
            toggle = page.get_by_label("关闭窗口时最小化到托盘")
            expect(page.locator("#appearance")).to_contain_text("关闭后点击右上角 × 将直接退出应用")
            expect(toggle).to_be_enabled()
            assert toggle.is_checked() is expected
            toggle.set_checked(not expected)
            expect(toggle).to_be_enabled()


def test_insight_limits_and_permissions(client, tmp_path):
    root = tmp_path / "films"
    root.mkdir()
    for n in range(25):
        (root / f"{n}.mp4").write_bytes(b"x" * (n + 1))
    add(client, root)
    assert len(ok(client.get("/api/videos?limit=24"))["items"]) == 24
    with database() as db:
        db.execute("UPDATE videos SET rating=2,last_position_sec=3")
    data = ok(client.get("/api/stats/insights"))
    assert data["in_progress"] == []
    for key in ("low_rated", "large_unwatched"):
        assert [row["size_bytes"] for row in data[key]] == list(range(25, 5, -1))
    ok(client.post("/api/settings/password", json={"password": "example"}))
    ok(client.post("/api/auth/logout"))
    assert client.get("/api/stats/insights").status_code == 401
    assert client.put("/api/settings/preferences", json={"auto_scan_on_start": True}).status_code == 401
    assert client.post("/api/playback/clear-history").status_code == 401
