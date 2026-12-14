from playwright.sync_api import expect

from backend import catalog
from backend.db import database
from test_aesthetic_polish import check_surface
from test_catalog import items, ok
from test_phase10_ui import browser_library, button
from test_v2_1_duplicates import setup_movies

API = "/api/smart-playlists"


def test_smart_crud_dynamic_matches_and_snapshot(client, tmp_path):
    folder = tmp_path / "films"
    rid, ids = setup_movies(client, folder, {"A2": b"a", "A10": b"b", "B": b"c"})
    revision = ok(client.get("/api/scan/status"))["playlist_revision"]
    assert ok(client.get(API)) == []
    filters = dict(q="A", played_state="unplayed", root_id=rid)
    row = ok(client.post(API, json=dict(name=" Straße ", filters=filters, sort="name_desc")))
    assert row["name"] == "Straße" and row["match_count"] == 2 and row["version"] == 1
    assert row["filters"] == filters and row["sort"] == "name_desc"
    assert client.post(API, json={"name": "STRASSE"}).status_code == 409
    path = f"{API}/{row['id']}"
    assert ok(client.get(path + "/videos?page_size=1&page=2"))["items"][0]["id"] == ids["A2"]
    (folder / "A1.mp4").touch()
    catalog.synchronize(rid)
    assert ok(client.get(API))[0]["match_count"] == 3
    frozen = ok(client.get(path + "/snapshot"))
    assert frozen["total"] == 3 and frozen["ids"][:2] == [ids["A10"], ids["A2"]]
    with database() as db:
        db.execute("UPDATE videos SET play_count=1 WHERE id=?", (frozen["ids"][0],))
    assert ok(client.get(path + "/snapshot"))["ids"] == frozen["ids"][1:]
    patch = dict(name="新名称", filters={"played_state": "played"}, sort="mtime_desc", version=1)
    changed = ok(client.patch(path, json=patch))
    assert changed["match_count"] == 1 and changed["version"] == 2
    assert client.patch(path, json=patch).status_code == 409
    assert client.delete(path + "?version=1").status_code == 409
    with database() as db:
        db.execute("UPDATE roots SET is_available=0")
    assert ok(client.get(path + "/snapshot")) == {"ids": [], "total": 0}
    assert ok(client.get(path + "/videos"))["total"] == 1
    ok(client.delete(path))
    assert not ok(client.get(API)) and len(items(client)) == 4
    assert client.get(path + "/videos").status_code == 404
    assert ok(client.get("/api/scan/status"))["playlist_revision"] == revision + 3


def test_smart_tag_filters_random_seed_and_aliases(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", {k: k.encode() for k in "abcd"})
    for key, vid in ids.items():
        ok(client.patch(f"/api/videos/{vid}/meta", json={
            "is_favorite": True, "rating": 4, "tags": ["夜景", key]}))
    filters = dict(tags=["夜景", "其他"], tag_mode="or", exclude_tags=["a"], min_rating=4,
                   favorite=True, played=False, match_dir=True, min_size=1, online_only=True)
    row = ok(client.post(API, json=dict(name="夜景", filters=filters, sort="random")))
    assert row["match_count"] == 3
    path = f"{API}/{row['id']}"
    for seed in ("17", "abc"):
        expected = ok(client.get("/api/videos", params={**row["filters"], "seed": seed, "sort": "random"}))
        pages = [ok(client.get(path + f"/videos?seed={seed}&page={n}&page_size=2")) for n in (1, 2)]
        frozen = ok(client.get(path + "/snapshot?seed=" + seed))
        assert frozen["ids"] == [r["id"] for r in expected["items"]] == [
            r["id"] for page in pages for r in page["items"]]
        assert set(frozen["ids"]) == {ids[k] for k in "bcd"}


def test_smart_whitelist_and_auth(client):
    for bad in ({"name": "  "}, {"sort": "rating_dsc"}, {"order": "asc"}, {"filters": []},
                *({"filters": f} for f in ({"sql": "x"}, {"page": 1}, {"rating": 6}, {"min_rating": 0},
                  {"min_size": -1}, {"max_size": 2**63}, {"max_duration": -1}, {"min_duration": "nan"},
                  {"min_size": 3, "max_size": 2}, {"played_state": "bad"}, {"root_id": True},
                  {"favorite_only": "false"}, {"tags": "abc"}, {"exclude_tags": [3]},
                  {"tag_mode": "any"}, {"resolution": "8k"}, {"thumb_status": "ok"}, {"ext_group": "foo"}))):
        assert client.post(API, json={"name": "测试", **bad}).status_code == 400, bad
    row = ok(client.post(API, json={"name": "测试"}))
    path = f"{API}/{row['id']}"
    for bad in ({"filters": {"rating": -1}}, {"sort": "xyz"}, {"bogus": True}):
        assert client.patch(path, json={"version": 1, **bad}).status_code == 400
    ok(client.post("/api/settings/password", json={"password": "test"}))
    ok(client.post("/api/auth/logout"))
    for method, url in [("GET", API), ("POST", API), ("PATCH", path), ("DELETE", path),
                        ("GET", path + "/videos"), ("GET", path + "/snapshot")]:
        assert client.request(method, url).status_code == 401


def test_smart_browser_create_play_edit_delete(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        with database() as db:
            db.execute("UPDATE videos SET is_favorite=1")
        page.locator("#filter-toggle").click()
        page.locator("#fav").check()
        page.locator("[name=min_size]").fill("0")
        button(page, "保存为智能片单").click()
        page.get_by_label("片单名称").fill("周末")
        button(page, "保存").click()
        link = page.locator("#smart-playlists button")
        expect(link).to_have_text("周末2")
        page.locator("#quick [data-view=all]").click()
        link.click()
        expect(page.locator("#title")).to_have_text("周末")
        expect(page.locator("#chips")).to_contain_text("最小大小")
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 880})
            for theme in ("dark", "light"):
                page.locator("html").evaluate("(e,t) => e.dataset.theme=t", theme)
                check_surface(page, "#smart-view")
                check_surface(page, "#smart-group")
        with page.expect_request("**/smart-playlists/*/snapshot*"):
            button(page, "从头顺序连播").click()
        player = page.locator("dialog.player")
        expect(player).to_have_accessible_name("A-1.mp4")
        page.wait_for_function("document.querySelector('video')?.currentTime > 0")
        with database() as db:
            db.execute("UPDATE videos SET is_favorite=0")
        page.locator("video").evaluate("v => v.dispatchEvent(new Event('ended'))")
        expect(player).to_have_accessible_name("B.mp4")
        button(player, "关闭").click()
        with database() as db:
            db.execute("UPDATE videos SET is_favorite=1")
        with page.expect_request("**/smart-playlists/*/snapshot*"):
            page.locator("#random").click()
        expect(player).to_be_visible()
        button(player, "关闭").click()
        button(page, "编辑条件").click()
        page.locator("[name=min_size]").fill("500")
        button(page, "更新智能片单").click()
        page.get_by_label("片单名称").fill("特别收藏")
        button(page, "保存").click()
        expect(link).to_have_text("特别收藏0")
        expect(page.locator("#cards article")).to_have_count(0)
        button(page, "删除智能片单").click()
        expect(link).to_have_count(0)
        expect(page.locator("#cards article")).to_have_count(2)
        assert len(items(api)) == 2
