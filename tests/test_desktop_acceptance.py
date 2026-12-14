"""Desktop acceptance on real browser engines. Network isolation applies to page requests."""
import hashlib
import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from live import live_server, sample


def wait_until(read, condition, *, timeout=25):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if condition(value):
            return value
        if time.monotonic() >= deadline:
            pytest.fail(f"Timed out waiting for expected state. Last value: {value!r}")
        time.sleep(0.1)


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    path = tmp_path_factory.mktemp("acceptance-samples") / "baseline.mp4"
    sample(path)
    probe = subprocess.check_output([
        "ffprobe", "-v", "error", "-of", "json", "-show_streams", str(path),
    ])
    assert {s["codec_name"] for s in json.loads(probe)["streams"]} == {"aac", "h264"}
    print("Shared H.264/AAC sample SHA-256", hashlib.sha256(path.read_bytes()).hexdigest())
    return path


@contextmanager
def library(tmp_path, folder):
    with live_server(tmp_path / "data") as url, httpx.Client(base_url=url) as api:
        response = api.post("/api/roots", json={"path": str(folder)})
        response.raise_for_status()
        wait_until(lambda: api.get("/api/scan/status").json(), lambda s: not s["scanning"] and not s["pending"])
        items = api.get("/api/videos").json()["items"]
        assert len(items) == len(list(folder.iterdir()))
        yield url, api, {item["filename"]: item["id"] for item in items}


def launch(p, engine):
    if engine == "firefox":
        return p.firefox.launch(firefox_user_prefs={"media.autoplay.default": 0})
    return p.chromium.launch(channel=engine, args=["--autoplay-policy=no-user-gesture-required"])


def open_movie(page, filename):
    page.get_by_role("button", name="播放 " + filename, exact=True).click()
    return page.get_by_role("dialog", name=filename, exact=True)


def seek_and_pause(page, seconds):
    movie = page.locator("video")
    movie.evaluate("(v,seconds) => {v.currentTime=seconds;}", seconds)
    page.wait_for_function(
        "seconds => {const v=document.querySelector('video');return !v.seeking && v.currentTime>=seconds;}",
        arg=seconds,
    )
    movie.evaluate("v => v.pause()")


@pytest.mark.parametrize("engine", ["chrome", "msedge", "firefox"])
def test_baseline_play_seek_resume_without_external_requests(tmp_path, baseline, engine):
    folder = tmp_path / "movies"
    folder.mkdir()
    shutil.copyfile(baseline, folder / baseline.name)
    with library(tmp_path, folder) as (url, api, ids), sync_playwright() as p:
        browser = launch(p, engine)
        print("Acceptance browser:", engine, browser.version)
        context = browser.new_context(service_workers="block")
        external = []
        local_paths = set()

        def allow_library_only(route):
            parsed = urlsplit(route.request.url)
            if parsed.netloc != urlsplit(url).netloc:
                external.append(route.request.url)
                route.abort()
            else:
                local_paths.add(parsed.path)
                route.continue_()

        context.route("**/*", allow_library_only)
        page = context.new_page()
        page.goto(url)
        page.locator("#share").click()
        page.get_by_role("button", name="二维码", exact=True).click()
        page.wait_for_function("document.querySelector('dialog img')?.naturalWidth>0")
        page.get_by_role("button", name="关闭", exact=True).click()
        dialog = open_movie(page, baseline.name)
        page.wait_for_function("document.querySelector('video')?.currentTime > 0.15")
        assert page.locator("video").evaluate("v => v.videoWidth") == 160
        seek_and_pause(page, 9)
        dialog.get_by_role("button", name="关闭", exact=True).click()
        detail = "/api/videos/" + str(ids[baseline.name])
        wait_until(lambda: api.get(detail).json()["last_position_sec"], lambda t: 9 <= t < 10)
        dialog = open_movie(page, baseline.name)
        expect(dialog.get_by_text("已从 0:09 继续播放")).to_be_visible()
        page.wait_for_function("document.querySelector('video')?.currentTime >= 9")
        assert {"/api/network/qrcode", detail + "/stream", "/assets/styles.css"} <= local_paths
        assert not external
        browser.close()


def test_real_browser_sessions_keep_latest_resume_point(tmp_path, baseline):
    folder = tmp_path / "movies"
    folder.mkdir()
    long_movie = folder / "long.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-stream_loop", "-1", "-i", str(baseline),
                    "-t", "2100", "-c", "copy", "-movflags", "+faststart", str(long_movie)], check=True)
    with library(tmp_path, folder) as (url, api, ids), sync_playwright() as p:
        detail = "/api/videos/" + str(ids[long_movie.name])
        browser = launch(p, "chrome")
        older = browser.new_page()
        newer = browser.new_page()
        older.goto(url)
        newer.goto(url)
        old_player = open_movie(older, long_movie.name)
        older.wait_for_function("document.querySelector('video')?.currentTime>5.2")
        older.locator("video").evaluate("v=>v.pause()")
        wait_until(lambda: api.get(detail).json()["play_count"], lambda n: n == 1)
        new_player = open_movie(newer, long_movie.name)
        wait_until(lambda: api.get(detail).json()["play_count"], lambda n: n == 2)
        seek_and_pause(newer, 1800)
        position = wait_until(lambda: api.get(detail).json()["last_position_sec"], lambda t: 1800 <= t < 1801)
        with older.expect_response(lambda r: urlsplit(r.url).path == detail + "/progress" and r.ok):
            old_player.get_by_role("button", name="关闭", exact=True).click()
        saved = api.get(detail).json()
        assert saved["play_count"] == 2 and saved["last_position_sec"] == position
        new_player.get_by_role("button", name="关闭", exact=True).click()
        reopened = open_movie(older, long_movie.name)
        expect(reopened.get_by_text("已从 30:00 继续播放")).to_be_visible()
        browser.close()


def test_immediate_reopen_waits_for_the_last_progress_save(tmp_path, baseline):
    folder = tmp_path / "movies"
    folder.mkdir()
    shutil.copyfile(baseline, folder / baseline.name)
    with library(tmp_path, folder) as (url, _, ids), sync_playwright() as p:
        browser = launch(p, "chrome")
        page = browser.new_page()
        page.goto(url)
        detail = f"/api/videos/{ids[baseline.name]}"
        with page.expect_response(lambda r: urlsplit(r.url).path == detail + "/progress" and r.ok):
            dialog = open_movie(page, baseline.name)
        movie = page.locator("video")
        movie.evaluate("v => {v.currentTime=9;}")
        page.wait_for_function("!document.querySelector('video').seeking && document.querySelector('video').currentTime >= 9")
        # A delayed final POST models the LAN round trip after closing the player.
        held = []
        page.route("**" + detail + "/progress", lambda route: held.append(route))
        with page.expect_request(lambda req: urlsplit(req.url).path == detail + "/progress"):
            dialog.get_by_role("button", name="关闭", exact=True).click()
        reopened = open_movie(page, baseline.name)
        # Flush earlier browser requests while the progress POST is still held.
        page.evaluate("() => fetch('/api/stats').then(r => r.json())")
        assert len(held) == 1
        expect(reopened).not_to_be_visible()
        held[0].continue_()
        page.unroute("**" + detail + "/progress")
        expect(reopened.get_by_text("已从 0:09 继续播放")).to_be_visible()
        browser.close()


def test_random_queue_advances_once_and_can_stop(tmp_path, baseline):
    folder = tmp_path / "movies"
    folder.mkdir()
    for filename in ("a.mp4", "b.mp4"):
        shutil.copyfile(baseline, folder / filename)
    with library(tmp_path, folder) as (url, _, ids), sync_playwright() as p:
        browser = launch(p, "chrome")
        page = browser.new_page()
        page.goto(url)
        page.get_by_role("button", name="随机播放", exact=False).click()
        page.wait_for_function("document.querySelector('video')?.currentTime>0.1")
        first = page.get_by_role("dialog").get_attribute("aria-label")
        second, = ids.keys() - {first}
        expect(page.get_by_role("button", name="上一个随机")).to_be_disabled()
        page.locator("video").evaluate("v=>{v.currentTime=v.duration-0.4;}")
        expect(page.get_by_role("dialog", name=second)).to_be_visible()
        page.wait_for_function("document.querySelector('video')?.currentTime>0.1")
        page.get_by_label("播完自动播下一个").uncheck()
        progress_path = f"/api/videos/{ids[second]}/progress"
        with page.expect_response(lambda r: urlsplit(r.url).path == progress_path and
                                  r.request.post_data_json.get("ended") is True and r.ok):
            page.locator("video").evaluate("v=>{v.currentTime=v.duration-0.4;}")
        expect(page.get_by_role("dialog", name=second)).to_be_visible()
        page.get_by_role("button", name="上一个随机").click()
        expect(page.get_by_role("dialog", name=first)).to_be_visible()
        page.get_by_role("button", name="下一个随机").click()
        expect(page.get_by_role("dialog", name=second)).to_be_visible()
        browser.close()


def test_loaded_second_page_survives_another_clients_edit(tmp_path, baseline):
    folder = tmp_path / "movies"
    folder.mkdir()
    names = [f"movie-{number:02d}.mp4" for number in range(49)]
    for name in names:
        shutil.copyfile(baseline, folder / name)

    with live_server(tmp_path / "data") as url, httpx.Client(base_url=url) as api, sync_playwright() as p:
        api.post("/api/roots", json={"path": str(folder)}).raise_for_status()
        wait_until(lambda: api.get("/api/scan/status").json(), lambda s: not s["scanning"])
        last_video = api.get("/api/videos", params={"page": 2}).json()["items"][0]
        assert last_video["filename"] == names[-1]
        browser = launch(p, "chrome")
        page = browser.new_page()
        page.goto(url)
        filenames = page.locator("#cards .filename")
        expect(filenames).to_have_text(names[:48])
        more = page.get_by_role("button", name="加载更多")
        # Hold the append request while a second client makes the poller refresh the list.
        held = []
        def hold_first_append(route):
            if not held and parse_qs(urlsplit(route.request.url).query).get("page") == ["2"]:
                held.append(route)
            else:
                route.continue_()

        page.route("**/api/videos?*", hold_first_append)
        more.click()
        api.patch(f"/api/videos/{last_video['id']}/meta", json={"is_favorite": True}).raise_for_status()
        expect(page.locator("#stats")).to_contain_text("1 收藏", timeout=15000)
        assert held
        held[0].continue_()
        last_card = page.locator("article").filter(has=page.get_by_role("button", name=names[-1]))
        expect(last_card.get_by_role("button", name="★ 已收藏")).to_be_visible(timeout=15000)
        api.patch(f"/api/videos/{last_video['id']}/meta", json={"tags": ["跨客户端同步"]}).raise_for_status()
        expect(last_card.get_by_role("button", name="跨客户端同步")).to_be_visible(timeout=15000)
        expect(filenames).to_have_text(names)
        expect(more).to_be_hidden()
        page.locator("#filter-toggle").click()
        page.get_by_label("只看收藏").check()
        expect(filenames).to_have_text(names[-1:])
        page.get_by_label("只看收藏").uncheck()
        expect(filenames).to_have_text(names[:48])
        expect(more).to_be_visible()
        browser.close()


def test_unsupported_movie_shows_codec_path_and_saves_notes(tmp_path):
    folder = tmp_path / "movies"
    folder.mkdir()
    path = folder / "quicktime-animation.mov"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=120x80:rate=4",
                    "-t", "2", "-c:v", "qtrle", str(path)], check=True)
    with library(tmp_path, folder) as (url, api, ids), sync_playwright() as p:
        detail = "/api/videos/" + str(ids[path.name])
        assert api.get(detail).json()["video_codec"] == "qtrle"
        browser = launch(p, "chrome")
        page = browser.new_page()
        page.goto(url)
        dialog = open_movie(page, path.name)
        warning = dialog.get_by_text("当前浏览器无法播放", exact=False)
        expect(warning).to_be_visible()
        expect(warning).to_contain_text("qtrle")
        assert os.path.normcase(str(path)) in os.path.normcase(warning.inner_text())
        dialog.get_by_label("备注", exact=True).fill("已核实原片路径")
        dialog.get_by_role("button", name="保存标签和备注").click()
        wait_until(lambda: api.get(detail).json()["notes"], lambda value: value == "已核实原片路径")
        browser.close()
