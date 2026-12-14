"""Playback hot paths, background work and real Chrome request counts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, get_ident
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from backend import catalog, media, network, playback
from backend.db import database, disk_lock
from test_catalog import add, items, ok, wait
from test_desktop_acceptance import open_movie
from test_phase10_ui import browser_library, button
from test_phase11_ui import player


@pytest.fixture
def indexed(client, tmp_path, monkeypatch):
    client.app.state.media.close()
    monkeypatch.setattr(playback, "activity", playback.PlaybackActivity())
    path = tmp_path / "films" / "clip.mp4"
    path.parent.mkdir()
    path.write_bytes(bytes(range(256)) * 2200)
    add(client, path.parent)
    return items(client)[0]["id"], path


def test_stream_contract_and_single_lookup(client, indexed, monkeypatch):
    vid, path = indexed
    url = f"/api/videos/{vid}/stream"
    raw = path.read_bytes()
    statements, stats = [], []
    one, stat = playback.one, Path.stat

    def trace(db, *args):
        db.set_trace_callback(statements.append)
        return one(db, *args)

    def record(target, **kwargs):
        if target == path and kwargs.get("follow_symlinks", True):
            stats.append(target)
        return stat(target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(playback, "one", trace)
        patch.setattr(Path, "stat", record)
        response = playback.stream(vid)
    assert isinstance(response, playback.StreamFileResponse)
    assert response.chunk_size == 256 * 1024 and response.stat_result.st_size == len(raw)
    assert len(statements) == 1 and "JOIN roots" in statements[0] and "*" not in statements[0]
    assert stats == [path]

    def check(method, code, content, **headers):
        result = client.request(method, url, headers=headers)
        assert result.status_code == code and result.content == content
        assert result.headers["cache-control"] == "private, no-cache, max-age=0"
        assert result.headers["vary"] == "Cookie"
        assert not playback.activity.active()
        return result.headers

    etag = check("GET", 200, raw)["etag"]
    assert check("HEAD", 200, b"")["content-length"] == str(len(raw))
    assert check("GET", 206, raw, Range="bytes=0-")["content-range"] == f"bytes 0-{len(raw)-1}/{len(raw)}"
    check("GET", 206, raw[4:12], Range="bytes=4-11", **{"If-Range": etag})
    check("GET", 200, raw, Range="bytes=4-11", **{"If-Range": '"stale"'})
    invalid = client.get(url, headers={"Range": f"bytes={len(raw)+1}-"})
    assert invalid.status_code == 416 and invalid.headers["content-range"] == f"bytes */{len(raw)}"
    assert invalid.headers["cache-control"] == "private, no-cache, max-age=0"
    assert invalid.headers["vary"] == "Cookie" and not playback.activity.active()


def test_stream_revalidates_every_request(client, indexed, monkeypatch):
    vid, path = indexed
    url = f"/api/videos/{vid}/stream"
    assert client.get(url).status_code == 200
    for table, field, bad, code in [
        ("roots", "is_configured", 0, 409),
        ("roots", "storage_identity", "other", 409),
        ("videos", "status", "missing", 404),
        ("videos", "rel_path", "../clip.mp4", 400),
        ("videos", "file_identity", "other", 409),
    ]:
        with database() as db:
            original = db.execute(f"SELECT {field} FROM {table}").fetchone()[0]
            db.execute(f"UPDATE {table} SET {field}=?", (bad,))
        assert client.get(url).status_code == code
        with database() as db:
            db.execute(f"UPDATE {table} SET {field}=?", (original,))
    for method in ("is_symlink", "is_junction"):
        with monkeypatch.context() as patch:
            patch.setattr(Path, method, lambda p: p == path)
            assert client.get(url).status_code == 400
    path.rename(path.with_suffix(".old"))
    assert client.get(url).status_code == 409
    path.mkdir()
    assert client.get(url).status_code == 409
    ok(client.post("/api/settings/password", json={"password": "local"}))
    ok(client.post("/api/auth/logout"))
    assert client.get(url, headers={"Range": "bytes=0-"}).status_code == 401


def test_disconnect_closes_file_and_its_own_activity(indexed):
    vid, path = indexed

    async def disconnect():
        received = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body":
                assert len(message["body"]) == 256 * 1024 and message["more_body"]
                assert playback.activity.active()
                received.set()
                await asyncio.Future()

        async def receive():
            await received.wait()
            return {"type": "http.disconnect"}

        scope = {"type": "http", "method": "GET", "headers": [(b"range", b"bytes=0-")]}
        await asyncio.wait_for(playback.stream(vid)(scope, receive, send), timeout=5)
        assert received.is_set()

    asyncio.run(disconnect())
    assert not playback.activity.active()
    path.rename(path.with_suffix(".released"))


def test_progress_multiple_clients_and_expiry(client, indexed, monkeypatch):
    vid, _ = indexed
    clock = 100
    monkeypatch.setattr(playback, "monotonic", lambda: clock)
    activity = playback.activity

    def report(session, seq, **body):
        ok(client.post(f"/api/videos/{vid}/progress", json=dict(session=session, seq=seq, **body)))

    report("pc", 0, started=True)
    report("phone", 0, started=True)
    clock += activity.ttl - 1
    report("pc", 1, played=5)
    report("phone", 1, ended=True)
    clock += 2
    assert activity.active()
    clock += activity.ttl
    assert not activity.active()
    report("pc", 2, played=15)
    assert activity.active()
    report("pc", 3, ended=True)
    assert not activity.active()


def test_capture_limits_input_and_filter_threads(tmp_path, monkeypatch):
    frame = tmp_path / "frame.jpg"
    calls = []

    def capture(argv):
        calls.append(argv)
        frame.write_bytes(b"frame")

    monkeypatch.setattr(media, "tool", capture)
    media.capture(tmp_path / "input.mp4", frame, 30, None)
    argv, = calls
    for flag, value in [("-threads", "1"), ("-filter_threads", "1"), ("-protocol_whitelist", "file"),
                        ("-frames:v", "1")]:
        assert argv[argv.index(flag) + 1] == value
    assert argv.index("-threads") < argv.index("-i")
    assert argv.index("-protocol_whitelist") < argv.index("-i")


def test_loopback_fast_path_and_coalesced_lan_refresh(client, monkeypatch):
    entered, release = Event(), Event()
    calls = []
    lan = "192.168.1.42"

    def slow():
        calls.append(get_ident())
        entered.set()
        assert release.wait(5)
        return [(lan, True, True)]

    monkeypatch.setattr(network, "interfaces", slow)
    monkeypatch.setattr(network, "_cache", (0, [], network.LOOPBACK))
    for host in network.LOOPBACK:
        assert host in network.local_hosts(host)
    assert not calls

    def request(host):
        return client.get("/api/auth/status", headers={"host": host}).status_code

    loop_thread = client.portal.call(get_ident)
    with ThreadPoolExecutor(6) as pool:
        requests = [pool.submit(request, lan) for _ in range(5)]
        try:
            assert entered.wait(3)
            assert pool.submit(request, "127.0.0.1").result(timeout=2) == 200
        finally:
            release.set()
        assert all(r.result() == 200 for r in requests)
    assert len(calls) == 1 and calls[0] != loop_thread
    monkeypatch.setattr(network, "_cache", (0, [lan], {lan}))

    def unavailable():
        raise OSError("offline")

    monkeypatch.setattr(network, "interfaces", unavailable)
    assert request(lan) == 400 and request("localhost") == 200
    assert network.local_hosts() == network.LOOPBACK


def test_media_sleeps_until_publication_and_manual_cover_bypasses_pause(client, tmp_path, monkeypatch):
    client.app.state.media.close()
    root = tmp_path / "films"
    root.mkdir()
    rid = add(client, root)
    idle, paused, resume, manual = Event(), Event(), Event(), Event()
    waits = []
    original_wait = media.pending_changed.wait

    def record_wait(timeout):
        waits.append(timeout)
        if timeout >= 1:
            idle.set()
            return original_wait(timeout)
        paused.set()
        assert resume.wait(5)
        return original_wait(0)

    def generate(row, r, position, requested):
        if requested:
            manual.set()
        with database() as db:
            db.execute("UPDATE videos SET thumb_status='ready' WHERE id=?", (row["id"],))

    monkeypatch.setattr(media.pending_changed, "wait", record_wait)
    monkeypatch.setattr(media.activity, "active", lambda: True)
    monkeypatch.setattr(media, "generate", generate)
    worker = client.app.state.media = media.Worker()
    try:
        assert idle.wait(2)
        assert not paused.wait(0.35) and len(waits) == 1
        (root / "a.mp4").touch()
        catalog.synchronize(rid)
        assert paused.wait(2) and 0 < waits[1] < 1
        assert disk_lock.acquire(timeout=1)
        disk_lock.release()
        with database() as db:
            db.execute("PRAGMA busy_timeout=500")
            db.execute("BEGIN IMMEDIATE")
        vid = items(client)[0]["id"]
        ok(client.post(f"/api/videos/{vid}/cover", json={"reset": True}))
        assert manual.wait(2)
    finally:
        resume.set()
        worker.close()


def test_automatic_scan_bounded_manual_and_recovery_unthrottled(client, tmp_path, monkeypatch):
    root = tmp_path / "films"
    root.mkdir()
    rid = add(client, root)
    for n in range(33):
        (root / str(n)).mkdir()
    waits = []

    class ManualSignal(Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return super().wait(timeout)

    monkeypatch.setattr(catalog, "Event", ManualSignal)
    monkeypatch.setattr(catalog.activity, "active", lambda: True)
    client.app.state.scans.add(rid, automatic=True)
    wait(client)
    assert len(waits) == 2 and all(0 < duration < 1 for duration in waits)
    assert len(ok(client.get("/api/folders/tree"))[0]["children"]) == 33
    ok(client.post("/api/scan", json={"root_id": rid}))
    wait(client)
    assert catalog.synchronize(rid)
    assert len(waits) == 2


def library_requests(page):
    requests = []

    def record(request):
        path = urlsplit(request.url).path
        if path in ("/api/folders/tree", "/api/videos", "/api/stats", "/api/trash/summary"):
            requests.append(path)

    page.on("request", record)
    return requests


def poll(page):
    with page.expect_response("**/api/scan/status"):
        page.evaluate("document.dispatchEvent(new Event('poll'))")
    page.wait_for_timeout(150)


def test_count_and_queue_defer_background_refresh_until_exit(tmp_path):
    with player(tmp_path, ["a.mp4", "b.mp4"]) as (page, api, ids):
        expect(page.locator("#stats")).to_contain_text("全库 2 部")
        requests = library_requests(page)
        dialog = open_movie(page, "a.mp4")
        page.wait_for_function("document.querySelector('video')?.currentTime > 5.3")
        page.locator("video").evaluate("v => v.pause()")
        expect(dialog).to_contain_text("播放 1 次")
        assert dialog.evaluate("""d => {
          const video = getComputedStyle(d.querySelector('video'));
          const badge = getComputedStyle(document.querySelector('.cover .badge'));
          return getComputedStyle(d, '::backdrop').backdropFilter === 'none' &&
            video.boxShadow === 'none' && video.borderRadius === '6px' &&
            badge.backdropFilter === 'none';
        }""")
        second = f"/api/videos/{ids['b.mp4']}"
        api.patch(second + "/meta", json={"rating": 4}).raise_for_status()
        poll(page)
        assert not requests

        # Hold the next detail response so a poll lands with no dialog in the DOM.
        held = []
        page.route("**" + second, lambda route: held.append(route))
        with page.expect_request("**" + second):
            button(dialog, "下一部").click()
        poll(page)
        assert not requests and len(held) == 1
        held[0].continue_()
        page.wait_for_function("document.querySelector('video')?.currentTime > 0.1")
        button(page, "上一部").click()
        expect(dialog).to_be_visible()
        assert not requests
        with page.expect_response("**/api/stats"):
            button(dialog, "关闭").click()
        expect(page.locator("#cards")).to_contain_text("4 星")
        poll(page)
        assert requests.count("/api/folders/tree") == requests.count("/api/videos") == 1
        assert requests.count("/api/stats") == requests.count("/api/trash/summary") == 1


def test_random_autoplay_manual_cover_and_final_refresh(tmp_path):
    with player(tmp_path, ["a.mp4", "b.mp4"]) as (page, api, ids):
        page.route("**/api/videos/random-queue?*", lambda r: r.fulfill(json={"ids": list(ids.values())}))
        page.locator("#random").click()
        page.wait_for_function("document.querySelector('video')?.currentTime > 0.1")
        requests = library_requests(page)
        first, second = ids.values()
        with page.expect_response(f"**/api/videos/{second}/stream"):
            page.locator("video").evaluate("v => v.dispatchEvent(new Event('ended'))")
        assert not requests
        button(page, "播放工具").click()
        button(page, "将当前画面设为封面").click()
        expect(page.locator(f'article[data-id="{second}"] .cover img')).to_have_attribute(
            "src", f"/api/videos/{second}/thumb?v=3"
        )
        expect(page.locator("dialog.player")).to_be_visible()
        assert api.get(f"/api/videos/{first}").json()["cover_version"] == 2
        button(page, "关闭").click()
        expect(page.locator(".player-menu:visible")).to_have_count(0)
        expect(page.locator("dialog.player")).to_be_visible()
        with page.expect_response("**/api/stats"):
            button(page, "关闭").click()
        assert requests.count("/api/videos") == 2


def test_progress_only_close_recomputes_resumable(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.locator("#filter-toggle").click()
        page.locator("[name=played_state]").select_option("resumable")
        button(page, "完成").click()
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        before = api.get("/api/scan/status").json()["revision"]
        requests = library_requests(page)
        dialog = open_movie(page, "A-1.mp4")
        page.wait_for_function("document.querySelector('video')?.currentTime > 5.1")
        page.locator("video").evaluate("v => {v.pause(); v.currentTime = 1;}")
        page.wait_for_function("!document.querySelector('video').seeking")
        button(dialog, "关闭").click()
        expect(page.locator(".filename")).to_have_count(0)
        assert api.get("/api/scan/status").json()["revision"] == before
        assert requests.count("/api/videos") == 1
