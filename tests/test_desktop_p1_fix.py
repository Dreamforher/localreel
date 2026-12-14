from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from playwright.sync_api import expect

from backend import catalog, duplicates, media, playback, scheduler
from backend.db import database
from test_catalog import ok, wait
from test_context_menus import item, right_click
from test_phase10_ui import browser_library, button
from test_v2_1_duplicates import API, resolve, scan, setup_movies


def test_shutdown_wins_over_duplicate_restart(client, monkeypatch):
    scanner = client.app.state.duplicates
    scanner.stop.set()
    monkeypatch.setattr(scanner, "run", lambda body: scanner.stop.wait(5))
    scanner.start(duplicates.Scan())
    assert not scanner.stop.is_set()
    assert not scheduler.shutdown([scanner])
    with pytest.raises(HTTPException) as error:
        scanner.start(duplicates.Scan())
    assert error.value.status_code == 503 and scanner.stop.is_set()
    assert not scanner.thread.is_alive()


def test_cover_skips_busy_root_and_waits_without_global_claim(client, tmp_path, monkeypatch):
    first, _ = setup_movies(client, tmp_path / "one", {"a": b"x"})
    second, _ = setup_movies(client, tmp_path / "two", {"b": b"y"})
    client.app.state.media.close()
    with database() as db:
        db.execute("UPDATE videos SET thumb_status='pending'")
    budget = scheduler.Scheduler()
    worker = SimpleNamespace(jobs=Queue(), scheduler=budget, is_pending=lambda vid: False,
                             extracting=Event(), idle_changed=Event(), stop=Event())
    monkeypatch.setattr(playback.activity, "active", lambda: False)
    decoded = []
    monkeypatch.setattr(media, "generate", lambda row, *args: decoded.append(row["root_id"]))

    def waiting(timeout):
        assert not budget.busy(scheduler.LOW, 999)
        return False

    monkeypatch.setattr(worker.stop, "wait", waiting)
    with budget.claim(scheduler.SCAN, first):
        assert media.extract(worker)
        with budget.claim(scheduler.SCAN, second):
            assert media.extract(worker)
    assert decoded == [second]


def test_manual_scan_during_walk_coalesces_tail(client, tmp_path, monkeypatch):
    rid, _ = setup_movies(client, tmp_path / "one", {"a": b"x"})
    started, release = Event(), Event()
    calls = []

    def walk(root, stop, manual):
        calls.append(root)
        started.set()
        return release.wait(5)

    monkeypatch.setattr(catalog, "synchronize", walk)
    client.app.state.scans.add(rid, automatic=True)
    try:
        assert started.wait(2)
        for _ in range(3):
            ok(client.post("/api/scan", json={"root_id": rid}))
    finally:
        release.set()
    wait(client)
    assert calls == [rid, rid]


def test_unmerged_undo_preserves_later_playlist_changes(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", dict(a=b"x", b=b"x"))
    path = "/api/playlists/" + str(ok(client.post("/api/playlists", json={"name": "old"}))["id"])
    ok(client.post(path + "/items", json={"video_ids": [ids["b"]]}))
    scan(client)
    batch = ok(resolve(client, ids["a"], ids["b"], merge_metadata=False))["undo_batch_id"]
    ok(client.patch(path, json={"name": "new", "version": 2}))
    ok(client.post(API + f"undo/{batch}"))
    assert ok(client.get(path))["name"] == "new"


def test_smart_retry_reseed_layer_and_deleted_edit(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        row = ok(api.post("/api/smart-playlists", json={"name": "周末", "sort": "random"}))
        path = "/api/smart-playlists/" + str(row["id"])
        page.reload()
        link = page.locator("#smart-playlists button")
        link.click()
        page.locator("#reseed").click()
        button(page, "编辑条件").click()
        assert page.evaluate("document.querySelector('#refine').contains(document.activeElement)")
        page.locator("[name=min_size]").fill("2")
        button(page, "更新智能片单").click()
        ok(api.patch(path, json={"name": "changed", "version": 1}))
        button(page, "保存").click()
        expect(page.locator("#prompt-error")).to_contain_text("已刷新版本")
        button(page, "保存").click()
        expect(page.locator(".prompt-dialog")).to_have_count(0)
        latest, = ok(api.get("/api/smart-playlists"))
        assert latest["filters"]["min_size"] == 2 * 1024 ** 2
        item(right_click(page.locator(".tree-row").first), "仅看当前层").click()
        expect(page.locator("#layer")).to_be_checked()
        expect(page.locator("#chips")).to_contain_text("仅看当前层")
        link.click()
        button(page, "编辑条件").click()
        button(page, "更新智能片单").click()
        ok(api.delete(path + "?version=3"))
        button(page, "保存").click()
        expect(page.locator("#title")).to_have_text("全部影片")
        expect(page.locator(".prompt-dialog")).to_have_count(0)


def test_picker_conflict_and_post_write_refresh_failure(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        row = ok(api.post("/api/playlists", json={"name": "old"}))
        path = "/api/playlists/" + str(row["id"])
        vid = ok(api.get("/api/videos"))["items"][0]["id"]
        page.evaluate("""async id => (await import('/assets/js/playlists.js')).choosePlaylist([id])""", vid)
        picker = page.locator(".playlist-picker")
        ok(api.patch(path, json={"name": "new", "version": 1}))
        picker.get_by_text("old").click()
        expect(picker).to_contain_text("new")
        page.route("**/api/playlists", lambda route: route.fulfill(status=503, json={}))
        picker.get_by_text("new").click()
        expect(picker).to_have_count(0)
        expect(page.locator("#toast")).to_contain_text("已加入")
        assert ok(api.get(path))["item_count"] == 1


def test_history_error_retry(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.locator("#duplicates").click()
        page.route("**/duplicates/history", lambda route: route.fulfill(status=503, json={}), times=1)
        button(page, "最近清理记录").click()
        history = page.locator(".dup-history")
        expect(history).to_contain_text("无法加载清理记录")
        button(history, "重试").click()
        expect(history).to_contain_text("暂无清理记录")


def test_shuffle_advances_after_wrap_and_long_time_fits(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.locator("#random").click()
        player = page.locator("dialog.player")
        expect(player).to_be_visible()
        for _ in range(3):
            name = player.locator("h2").inner_text()
            button(player, "随机下一部").click()
            expect(player).not_to_have_accessible_name(name)
        button(player, "上一个随机").click()
        expect(player).to_have_accessible_name(name)
        expect(button(player, "上一个随机")).to_be_enabled()
        page.set_viewport_size({"width": 360, "height": 790})
        assert player.evaluate("""box => {
          const clock = box.querySelector('.player-time');
          clock.textContent = '1:23:45 / 2:34:56';
          const time = clock.getBoundingClientRect();
          const rail = box.querySelector('.seek-rail').getBoundingClientRect();
          return rail.width > 0 && rail.right <= time.left && time.right <= innerWidth
              && rail.top <= time.top && time.bottom <= rail.bottom;
        }""")
