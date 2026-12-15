"""Keyframe-only previews, priority, cache isolation and real browser rendering."""
import json
import subprocess
import sys
import time
from threading import Event

import pytest
from playwright.sync_api import expect

from backend import catalog, media, playback, sprites
from backend.db import data, database
from test_catalog import add, items, ok, wait
from test_desktop_acceptance import wait_until
from test_phase10_ui import browser_library, button

SETTINGS = "/api/settings/sprites"
CLEAR = "/api/maintenance/clear-sprites"


def clip(path):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=240x136:r=10", "-t", "12", "-g", "5", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-y", str(path)], check=True)


@pytest.fixture
def idle(client, monkeypatch):
    # Progress tests in other TestClient lifespans can leave a heartbeat alive for 12 seconds.
    activity = playback.PlaybackActivity()
    monkeypatch.setattr(playback, "activity", activity)
    monkeypatch.setattr(media, "activity", activity)
    return activity


def test_generate_source_cache_auth_and_clear(client, tmp_path, idle):
    folder = tmp_path / "films"
    folder.mkdir()
    movie = folder / "test.mp4"
    clip(movie)
    assert ok(client.get(SETTINGS)) == dict(enabled=True, quota_mb=2048, ready=0, bytes=0, pending=0)
    rid = add(client, folder)
    vid = items(client)[0]["id"]
    path = f"/api/videos/{vid}/sprite"
    meta = wait_until(lambda: ok(client.get(path + "/meta")), lambda s: s["ready"])
    assert (meta["cols"], meta["rows"], meta["frame_w"], meta["frame_h"]) == (6, 4, 192, 108)
    assert meta["pts"] == [n / 2 for n in range(24)] and meta["frame_count"] == 24
    with database() as db:
        row = db.execute("SELECT * FROM video_sprites").fetchone()
        assert row["source_size"] == movie.stat().st_size
        assert row["source_mtime_ns"] == movie.stat().st_mtime_ns
        assert json.loads(row["pts_json"]) == meta["pts"]
    image = client.get(meta["url"])
    assert image.headers["content-type"] == "image/jpeg" and image.content.startswith(b"\xff\xd8")
    assert image.headers["cache-control"] == "private, no-cache, max-age=0"
    assert image.headers["vary"] == "Cookie"
    etag = {"If-None-Match": image.headers["etag"]}
    assert client.get(path, headers=etag).status_code == 304
    sheet = data() / "sprites" / f"{vid}.jpg"
    dimensions = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                                          "-of", "csv=p=0:s=x", str(sheet)])
    assert dimensions.strip() == b"1152x432"
    assert ok(client.get(SETTINGS))["bytes"] == len(image.content)
    ok(client.put(SETTINGS, json={"enabled": False, "quota_mb": 4}))
    movie.touch()
    catalog.synchronize(rid)
    wait(client, media=True)
    assert not ok(client.get(path + "/meta"))["ready"]
    assert client.get(path, headers=etag).status_code == 404
    ok(client.put(SETTINGS, json={"enabled": True}))
    wait_until(lambda: ok(client.get(path + "/meta")), lambda s: s["version"] > meta["version"])
    assert client.get(path, headers=etag).status_code == 200
    ok(client.put(SETTINGS, json={"enabled": False}))
    cover = data() / "thumbnails" / f"{vid}.jpg"
    before = cover.read_bytes()
    result = ok(client.post(CLEAR))
    assert result["removed"] == 1 and result["ready"] == result["bytes"] == 0
    assert result["quota_mb"] == 4 and not result["enabled"]
    assert movie.exists() and cover.read_bytes() == before and not sheet.exists()
    assert client.put(SETTINGS, json={"quota_mb": -1}).status_code == 422


def test_logout_revokes_even_copied_cookie_before_etag(client, tmp_path, idle):
    folder = tmp_path / "films"
    folder.mkdir()
    clip(folder / "movie.mp4")
    add(client, folder)
    path = f"/api/videos/{items(client)[0]['id']}/sprite"
    wait_until(lambda: ok(client.get(path + "/meta")), lambda s: s["ready"])
    ok(client.post("/api/settings/password", json={"password": "secret"}))
    cookie = dict(client.cookies)
    headers = {"If-None-Match": client.get(path).headers["etag"]}
    assert client.get(path, headers=headers).status_code == 304
    ok(client.post("/api/auth/logout"))
    client.cookies.update(cookie)
    for method, endpoint in [("GET", path), ("GET", path + "/meta"), ("GET", SETTINGS),
                             ("PUT", SETTINGS), ("POST", CLEAR)]:
        assert client.request(method, endpoint, headers=headers).status_code == 401
    client.cookies.clear()
    ok(client.post("/api/auth/login", json={"password": "secret"}))
    assert client.get(path, headers=headers).status_code == 304


def test_cover_queue_priority_and_quota(client, tmp_path, monkeypatch, idle):
    worker = client.app.state.sprites
    covers = client.app.state.media
    assert worker.thread not in covers.threads and len(covers.threads) == 2
    idle.touch("playing")
    folder = tmp_path / "films"
    folder.mkdir()
    clip(folder / "movie.mp4")
    add(client, folder)
    wait(client, media=True)
    vid = items(client)[0]["id"]
    calls = []
    original = sprites.render

    def record(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(sprites, "render", record)
    assert not worker.step()
    # Hold the real cover consumers out of this deterministic scheduling test.
    worker.close()
    worker.stop.clear()
    covers.close()
    idle.finish("playing")
    with database() as db:
        db.execute("UPDATE videos SET thumb_status='pending'")
    assert not worker.step()
    with database() as db:
        db.execute("UPDATE videos SET thumb_status='ready'")
    covers.extracting.set()
    assert not worker.step()
    covers.extracting.clear()
    covers.pending[vid] = 1
    assert not worker.step()
    covers.pending.clear()
    ok(client.put(SETTINGS, json={"enabled": False}))
    assert not worker.step()
    ok(client.put(SETTINGS, json={"enabled": True, "quota_mb": 1}))
    with database() as db:
        db.execute("INSERT INTO video_sprites(video_id,bytes) VALUES(?,?)", (vid, sprites.MB))
    assert not worker.step() and not calls
    ok(client.post(CLEAR))
    assert worker.step() and len(calls) == 1


def test_inflight_yield_restart_and_timeout(client, tmp_path, monkeypatch, idle):
    real_command = sprites.command
    argv = real_command("a.mp4", 12, "out.jpg")
    for flag, value in [("-protocol_whitelist", "file"), ("-skip_frame", "nokey"), ("-threads", "1")]:
        assert argv.index(flag) < argv.index("-i") and argv[argv.index(flag) + 1] == value
    assert argv.count("-threads") == 2 and "0:V:0" in argv
    assert "showinfo" in argv[argv.index("-vf") + 1]
    folder = tmp_path / "films"
    folder.mkdir()
    clip(folder / "movie.mp4")
    started = Event()
    stopped = Event()
    original = sprites.render

    def delay(*args):
        started.set()
        return [sys.executable, "-c", "import time; time.sleep(60)"]

    def render(*args):
        try:
            return original(*args)
        except sprites.YieldWork:
            stopped.set()
            raise

    monkeypatch.setattr(sprites, "command", delay)
    monkeypatch.setattr(sprites, "render", render)
    add(client, folder)
    assert started.wait(8)
    idle.touch("playing")
    assert stopped.wait(2)
    with database() as db:
        assert not db.execute("SELECT * FROM video_sprites").fetchall()
    worker = client.app.state.sprites
    for begin, end in [(worker.covers.extracting.set, worker.covers.extracting.clear),
                       (lambda: ok(client.put(SETTINGS, json={"enabled": False})),
                        lambda: ok(client.put(SETTINGS, json={"enabled": True})))]:
        started.clear()
        stopped.clear()
        idle.finish("playing")
        worker.wake.set()
        assert started.wait(5)
        begin()
        assert stopped.wait(2)
        idle.touch("playing")
        end()
    monkeypatch.setattr(sprites, "TIMEOUT", .4)
    idle.finish("playing")
    worker.wake.set()

    def failure():
        with database() as db:
            return db.execute("SELECT status,retries,error FROM video_sprites").fetchone()

    assert tuple(wait_until(failure, bool, timeout=6)) == ("failed", 1, "TimeoutExpired")
    worker.wake.set()
    time.sleep(.6)
    assert failure()[1] == 1
    monkeypatch.setattr(sprites, "command", real_command)
    monkeypatch.setattr(sprites, "TIMEOUT", 25)
    ok(client.post(CLEAR))
    wait_until(lambda: ok(client.get(SETTINGS)), lambda s: s["ready"] == 1)


def test_stale_source_cannot_publish_and_cache_clear_cancels_job(client, tmp_path, monkeypatch, idle):
    folder = tmp_path / "films"
    folder.mkdir()
    movie = folder / "movie.mp4"
    clip(movie)
    finished, release = Event(), Event()
    original = sprites.render

    def hold_result(*args):
        pts = original(*args)
        finished.set()
        assert release.wait(10)
        return pts

    monkeypatch.setattr(sprites, "render", hold_result)
    rid = add(client, folder)
    vid = items(client)[0]["id"]
    path = f"/api/videos/{vid}/sprite/meta"
    worker = client.app.state.sprites
    try:
        assert finished.wait(8)
        # No writer lock spans extraction. A scan can replace the source before publication.
        with database() as db:
            db.execute("PRAGMA busy_timeout=500")
            db.execute("BEGIN IMMEDIATE")
        movie.touch()
        catalog.synchronize(rid)
        wait(client, media=True)
        finished.clear()
        release.set()
        wait_until(lambda: ok(client.get(path)), lambda m: m["ready"])
        with database() as db:
            current = db.execute("SELECT source_mtime_ns,version FROM video_sprites").fetchone()
            assert tuple(current) == (movie.stat().st_mtime_ns, 1)
        release.clear()
        finished.clear()
        ok(client.post(CLEAR))
        assert finished.wait(8)
        ok(client.put(SETTINGS, json={"enabled": False}))
        ok(client.post(CLEAR))
    finally:
        release.set()
        worker.close()
    assert not ok(client.get(path))["ready"]
    assert not (data() / "sprites" / f"{vid}.jpg").exists()
    with database() as db:
        assert not db.execute("SELECT * FROM video_sprites").fetchall()


def test_desktop_hover_conceal_timeline_and_settings(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        ok(api.put(SETTINGS, json={"enabled": False}))
        clip(tmp_path / "films" / "Album" / "A-1.mp4")
        ok(api.post("/api/scan", json={}))
        wait(api, media=True)
        ok(api.put(SETTINGS, json={"enabled": True}))
        vid = items(api)[0]["id"]
        path = f"/api/videos/{vid}/sprite"
        wait_until(lambda: ok(api.get(path + "/meta")), lambda s: s["frame_count"] == 24)
        page.reload()
        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/api/videos/" in r.url and "/sprite" in r.url else None)
        cover = page.locator("article .cover").first
        page.locator("#display").click()
        page.locator("#conceal").check()
        page.keyboard.press("Escape")
        cover.hover()
        cover.click()
        cover.hover(position={"x": 20, "y": 15})
        assert not requests
        expect(cover.locator("canvas")).to_have_count(0)
        page.locator("#display").click()
        page.locator("#conceal").uncheck()
        page.keyboard.press("Escape")
        cover.hover(position={"x": 3, "y": 24})
        canvas = cover.locator("canvas")
        expect(canvas).to_have_attribute("data-frame", "0")
        assert cover.evaluate("""node => {
            const bar = getComputedStyle(node, '::after');
            const progress = node.querySelector('progress');
            return bar.height === '3px' && (!progress || getComputedStyle(progress).visibility === 'hidden');
        }""")
        first = canvas.evaluate("c=>c.toDataURL()")
        cover.hover(position={"x": cover.bounding_box()["width"] - 5, "y": 70})
        expect(canvas).to_have_attribute("data-frame", "23")
        assert cover.evaluate("node => Number(node.style.getPropertyValue('--sprite-progress')) > .9")
        assert canvas.evaluate("c=>c.toDataURL()") != first
        page.mouse.move(1, 1)
        expect(canvas).to_have_count(0)
        assert cover.evaluate("node => !node.style.getPropertyValue('--sprite-progress')")
        cover.click()
        seek = page.get_by_role("slider", name="播放进度")
        expect(seek).to_be_enabled()
        for left, frame in [(2, "0"), (seek.bounding_box()["width"] - 2, "23")]:
            seek.hover(position={"x": left, "y": 12})
            thumb = page.locator(".time-preview canvas")
            expect(thumb).to_have_attribute("data-frame", frame)
            assert thumb.evaluate("""c => {
              const r=c.getBoundingClientRect(), rail=c.closest('.seek-rail').getBoundingClientRect();
              return r.width===192 && r.height===108 && r.left>=rail.left && r.right<=rail.right;
            }""")
        button(page.locator("dialog.player"), "关闭").click()
        page.locator("#settings").click()
        page.locator('[aria-controls="maintenance"]').click()
        auto = page.get_by_label("后台自动生成雪碧图预览")
        expect(auto).to_be_checked()
        auto.uncheck()
        quota = page.get_by_label("雪碧图磁盘上限（MB）")
        quota.fill("42")
        button(page, "保存上限").click()
        button(page, "清理雪碧图缓存").click()
        expect(page.locator(".sprite-settings")).to_contain_text("已生成 0 张")
        settings = ok(api.get(SETTINGS))
        assert settings["quota_mb"] == 42 and not settings["enabled"] and not settings["ready"]
        assert not ok(api.get(path + "/meta"))["ready"]

        mobile = page.context.browser.new_page(has_touch=True, is_mobile=True, viewport={"width": 390, "height": 800})
        mobile_requests = []
        mobile.on("request", lambda r: mobile_requests.append(r.url)
                  if "/api/videos/" in r.url and "/sprite" in r.url else None)
        mobile.goto(page.url)
        mobile.locator(".cover").first.hover()
        mobile.wait_for_timeout(200)
        assert not mobile_requests
        mobile.close()
