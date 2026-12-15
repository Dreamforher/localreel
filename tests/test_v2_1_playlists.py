"""API invariants and ordered playback against a real browser."""
from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import expect

from backend.db import database
from test_catalog import add, items, ok, wait
from test_phase10_ui import browser_library, button
from test_phase11_ui import player


def test_playlist_crud_versions_and_revision(client, tmp_path):
    base = tmp_path / "movies"
    base.mkdir()
    for name in "abc":
        (base / f"{name}.mp4").touch()
    add(client, base)
    wait(client, media=True)
    ids = [v["id"] for v in items(client)]
    url = "/api/playlists"
    original = ok(client.get("/api/scan/status"))
    assert ok(client.get(url)) == []
    assert client.post(url, json={"name": "  "}).status_code == 400
    p = ok(client.post(url, json={"name": " Straße "}))
    assert p["name"] == "Straße" and p["version"] == 1
    assert client.post(url, json={"name": "STRASSE"}).status_code == 409
    path = url + "/" + str(p["id"])
    second = ok(client.post(url, json={"name": "Other"}))
    assert client.patch(path, json={"name": "OTHER", "version": 1}).status_code == 409
    assert ok(client.patch(path, json={"name": "甲", "version": 1}))["version"] == 2
    assert client.patch(path, json={"name": "乙", "version": 1}).status_code == 409
    assert client.post(path + "/items", json={"video_ids": ids, "version": 1}).status_code == 409
    assert client.post(path + "/items", json={"video_ids": [*ids, 999]}).status_code == 400
    assert ok(client.get(path))["items"] == []
    assert ok(client.post(path + "/items", json={"video_ids": ids * 2, "version": 2})) == {
        "version": 3, "added": 3,
    }
    assert ok(client.post(path + "/items", json={"video_ids": ids})) == {"version": 3, "added": 0}
    for bad in [ids[:-1], [*ids, 999], [ids[0]] * 3]:
        assert client.put(path + "/order", json={"video_ids": bad, "version": 3}).status_code == 400
    with ThreadPoolExecutor(2) as pool:
        def replace(order):
            return client.put(path + "/order", json={"video_ids": order, "version": 3})
        orders = [ids[::-1], [ids[1], ids[0], ids[2]]]
        results = list(pool.map(replace, orders))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = orders[next(i for i, r in enumerate(results) if r.is_success)]
    assert [r["video_id"] for r in ok(client.get(path))["items"]] == winner
    removed = path + "/items/" + str(winner[1])
    assert client.delete(removed + "?version=3").status_code == 409
    assert ok(client.delete(removed))["version"] == 5
    detail = ok(client.get(path))
    assert [(r["position"], r["id"]) for r in detail["items"]] == list(enumerate(winner[::2]))
    assert detail["available_count"] == detail["item_count"] == 2
    assert client.delete(path + "?version=4").status_code == 409
    ok(client.delete(path))
    assert ok(client.get(url)) == [second]
    assert client.get(path).status_code == 404
    assert [v["id"] for v in items(client)] == ids
    with database() as db:
        assert not db.execute("SELECT 1 FROM playlist_items").fetchone()
    status = ok(client.get("/api/scan/status"))
    assert status["playlist_revision"] == original["playlist_revision"] + 7
    for field in ("structural_revision", "revision"):
        assert original[field] == status[field]


def test_playlist_unavailable_and_auth(client, tmp_path):
    for n in range(3):
        folder = tmp_path / str(n)
        folder.mkdir()
        for i in range(3 if n == 0 else 1):
            (folder / f"{n}{i}.mp4").touch()
        add(client, folder)
    wait(client, media=True)
    ids = [v["id"] for v in items(client)]
    p = ok(client.post("/api/playlists", json={"name": "场景"}))
    path = f"/api/playlists/{p['id']}"
    ok(client.post(path + "/items", json={"video_ids": ids}))
    ok(client.patch(f"/api/videos/{ids[0]}/meta", json={"add_tag_names": ["蓝色"]}))
    with database() as db:
        db.execute("UPDATE videos SET status='missing' WHERE id=?", (ids[1],))
        db.execute("UPDATE videos SET status='trashed' WHERE id=?", (ids[2],))
        db.execute("UPDATE roots SET is_available=0 WHERE id=2")
        db.execute("UPDATE roots SET is_configured=0 WHERE id=3")
    result = ok(client.get(path))
    assert result["item_count"] == 5 and result["available_count"] == 1
    assert [i["status"] for i in result["items"]] == ["active", "missing", "trashed", "offline", "removed"]
    assert [i["is_available"] for i in result["items"]] == [True, False, False, False, False]
    assert result["items"][0]["tags"] == ["蓝色"]
    ok(client.post("/api/settings/password", json={"password": "test"}))
    ok(client.post("/api/auth/logout"))
    for method, endpoint in [("GET", "/api/playlists"), ("POST", "/api/playlists"), ("GET", path),
                             ("PATCH", path), ("DELETE", path), ("POST", path + "/items"),
                             ("DELETE", path + "/items/1"), ("PUT", path + "/order")]:
        assert client.request(method, endpoint).status_code == 401


def test_playlist_sidebar_add_reorder_and_delete(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.locator("article").first.click(button="right")
        page.get_by_role("menuitem", name="加入播放列表").click()
        button(page, "新建并加入").click()
        page.get_by_label("片单名称").fill("周末")
        button(page, "新建").click()
        link = page.locator("#playlists button")
        expect(link).to_have_text("周末1")
        page.locator("article").last.locator(".inspect-button").click()
        button(page, "加入播放列表").click()
        page.locator(".playlist-picker button").filter(has_text="周末").click()
        expect(link).to_have_text("周末2")
        link.click()
        titles = page.locator(".playlist-title strong")
        expect(titles).to_have_text(["A-1.mp4", "B.mp4"])
        covers = page.locator(".playlist-cover img")
        expect(covers).to_have_count(2)
        expect(covers.first).to_have_attribute("loading", "lazy")
        expect(covers.first).to_have_attribute("draggable", "false")
        for width, size in ((390, (60, 34)), (1280, (72, 40))):
            page.set_viewport_size({"width": width, "height": 844})
            rect = covers.first.bounding_box()
            assert (rect["width"], rect["height"]) == size
            info = page.locator(".playlist-info").first.bounding_box()
            assert rect["x"] + rect["width"] < info["x"] and info["width"] > 0
            assert abs(rect["y"] + rect["height"]/2 - info["y"] - info["height"]/2) < 1
        covers.first.dispatch_event("error")
        expect(covers).to_have_count(1)
        button(page, "下移").first.press("Enter")
        expect(titles).to_have_text(["B.mp4", "A-1.mp4"])
        rows = page.locator(".playlist-item")
        expect(rows.last.locator(":focus")).to_have_count(1)
        rows.last.drag_to(rows.first)
        expect(titles).to_have_text(["A-1.mp4", "B.mp4"])
        expect(rows.first.locator(":focus")).to_have_count(1)
        page.locator("#conceal").evaluate("n => { n.checked = true; n.dispatchEvent(new Event('change', {bubbles:true})) }")
        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/thumb" in r.url else None)
        link.click()
        expect(covers).to_have_count(0)
        assert not requests
        link.click(button="right")
        page.get_by_role("menuitem", name="改名").click()
        page.get_by_label("片单名称").fill("假期")
        button(page, "保存").click()
        expect(page.locator("#title")).to_have_text("假期")
        button(page, "移出片单").first.click()
        expect(titles).to_have_text(["B.mp4"])
        button(page, "删除片单").click()
        expect(page.locator("article")).to_have_count(2)
        assert not ok(api.get("/api/playlists"))


def test_playlist_snapshot_skips_unavailable_and_decode_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    with player(tmp_path, ["a.mp4", "b.mp4", "c.mkv", "d.mp4", "e.mp4"]) as (page, api, ids):
        p = ok(api.post("/api/playlists", json={"name": "顺序"}))
        path = f"/api/playlists/{p['id']}"
        ok(api.post(path + "/items", json={"video_ids": list(ids.values())}))
        with database() as db:
            db.execute("UPDATE videos SET status='missing' WHERE filename='b.mp4'")
            db.execute("UPDATE videos SET status='trashed' WHERE filename='e.mp4'")
        page.reload()
        page.locator("#playlists button").click()
        expect(page.locator(".playlist-title:disabled")).to_have_count(2)
        expect(page.locator("#playlist-view")).to_contain_text("缺失")
        expect(page.locator("#playlist-view")).to_contain_text("回收站")
        streams = []
        page.on("request", lambda r: streams.append(r.url) if r.url.endswith("/stream") else None)
        button(page, "从头顺序连播").click()
        dialog = page.locator("dialog.player[open]")
        expect(dialog).to_have_accessible_name("a.mp4")
        expect(button(dialog, "加入播放列表")).to_be_visible()
        page.wait_for_function("document.querySelector('video')?.currentTime > 0")
        ok(api.delete(path))
        page.locator("video").evaluate("v => v.dispatchEvent(new Event('ended'))")
        expect(dialog).to_have_accessible_name("d.mp4", timeout=12000)
        assert any(f"/{ids['c.mkv']}/stream" in url for url in streams)
        assert not any(f"/{ids['b.mp4']}/stream" in url for url in streams)
        page.locator("video").evaluate("v => v.dispatchEvent(new Event('ended'))")
        expect(dialog).to_have_count(0)
        expect(page.locator("#toast")).to_have_text("没有更多可播放的在线影片")


def test_batch_add_version_display_order_and_random_snapshot(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        ids = [v["id"] for v in items(api)]
        button(page, "批量选择").click()
        boxes = page.locator("#cards .pick")
        boxes.last.check()
        boxes.first.check()
        button(page, "加入片单").click()
        button(page, "新建并加入").click()
        page.get_by_label("片单名称").fill("双片")
        with page.expect_request("**/playlists/*/items") as request:
            button(page, "新建").click()
        assert request.value.post_data_json == {"video_ids": ids, "version": 1}
        expect(page.locator("#playlists button")).to_have_text("双片2")
        one = ok(api.post("/api/playlists", json={"name": "单片"}))
        boxes.first.uncheck()
        button(page, "加入片单").click()
        page.locator(".playlist-picker button").filter(has_text="单片").click()
        link = page.locator("#playlists button").filter(has_text="单片")
        expect(link).to_have_text("单片1")
        link.click()
        expect(page.locator(".playlist-title strong")).to_have_text("B.mp4")
        random_requests = []
        page.on("request", lambda r: random_requests.append(r.url) if "/random-queue" in r.url else None)
        page.locator("#random").click()
        player_dialog = page.locator("dialog.player")
        expect(player_dialog).to_have_accessible_name("B.mp4")
        ok(api.post(f"/api/playlists/{one['id']}/items", json={"video_ids": [ids[0]]}))
        with page.expect_request(f"**/api/videos/{ids[1]}"):
            button(player_dialog, "下一个随机").click()
        expect(player_dialog).to_have_accessible_name("B.mp4")
        assert not random_requests
