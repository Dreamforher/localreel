"""Marker discovery, advanced queries and local layout preferences."""

from playwright.sync_api import expect

from backend import library
from backend.db import database
from test_aesthetic_polish import check_surface, offline_page
from test_catalog import items, ok, wait
from test_desktop_acceptance import wait_until
from test_phase10_ui import browser_library, button
from test_v2_1_duplicates import setup_movies
from test_v2_1_sprites import clip


def marker(api, vid, title, start, **kwargs):
    body = dict(title=title, start_sec=start, **kwargs)
    return ok(api.post(f"/api/videos/{vid}/markers", json=body))


def hierarchy():
    with database() as db:
        parent, child, leaf = [library.tag_id(db, name) for name in ("风景", "四季", "秋日")]
        db.executemany("UPDATE tags SET parent_id=? WHERE id=?", [(parent, child), (child, leaf)])
        db.execute("INSERT INTO tag_aliases(tag_id,alias) VALUES(?, 'Nature')", (parent,))


def test_marker_pages_and_tag_family(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "media", {"A": b"a", "B": b"b"})
    hierarchy()
    marker(client, ids["A"], "开头", 1, tag_name="秋日")
    scene = marker(client, ids["B"], "海边", 2, end_sec=6, tag_name="四季", note="金色")
    marker(client, ids["A"], "结尾", 9, end_sec=10)
    params = dict(page_size=1, page=2, tag="风景")
    result = ok(client.get("/api/markers", params=params))
    assert (result["total"], result["page"], result["page_size"]) == (2, 2, 1)
    row, = result["items"]
    assert row["id"] == scene["id"] and row["filename"] == "B.mp4"
    assert {"duration_sec", "cover_version", "thumb_status", "is_available", "root_name"} <= row.keys()
    result = ok(client.get("/api/markers", params=dict(page=1, tag="nature", q="金色", has_clip=True)))
    assert result["items"] == [row] and result["total"] == 1
    assert not ok(client.get("/api/markers", params={**params, "page": 3}))["items"]
    assert client.get("/api/markers?page_size=0").status_code == 422


def test_query_language_and_order(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "media", {"blue sky": b"a", "blue dark sky": b"b", "sea": b"c"})
    hierarchy()
    ok(client.patch(f"/api/videos/{ids['sea']}/meta", json={"tags": ["秋日"]}))
    marker(client, ids["sea"], "浪花", 1, note="浅色 沙滩")
    with database() as db:
        db.executemany("UPDATE videos SET created_at=?,width=?,height=? WHERE id=?", [
            ("2025-01-01", 1920, 300, ids["blue sky"]),
            ("2025-03-01", 1280, 720, ids["blue dark sky"]),
            ("2025-02-01", None, None, ids["sea"]),
        ])

    def find(q="", **params):
        return [v["id"] for v in ok(client.get("/api/videos", params={"q": q, **params}))["items"]]

    assert find('"blue sky"') == find("blue -dark") == [ids["blue sky"]]
    assert find("浪花") == find('"浅色 沙滩"') == find("#风景") == find("#NATURE") == [ids["sea"]]
    assert find('blue -dark OR 浪花') == find('"blue sky"|#风景') == [ids["blue sky"], ids["sea"]]
    assert find("blue -\"dark sky\"") == [ids["blue sky"]]
    assert find(sort="created_at", order="desc") == [ids["blue dark sky"], ids["sea"], ids["blue sky"]]
    assert find(sort="resolution", order="desc") == [ids["blue dark sky"], ids["blue sky"], ids["sea"]]
    assert find(sort="resolution", order="asc") == [ids["blue sky"], ids["blue dark sky"], ids["sea"]]
    too_many = "|".join(["sky"] * 501)
    assert client.get("/api/videos", params={"q": too_many}).status_code == 422
    assert client.post("/api/smart-playlists", json={"name": "大量条件", "filters": {"q": too_many}}).status_code == 400


def surfaces(page, selector):
    for width in (390, 768, 1280):
        page.set_viewport_size({"width": width, "height": 844})
        for theme in ("dark", "light"):
            page.locator("html").evaluate("(e,t) => e.dataset.theme=t", theme)
            check_surface(page, selector)
            assert page.locator(selector).evaluate("n => n.scrollWidth <= n.clientWidth")


def test_marker_wall_seek_loop_and_export(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = items(api)[0]["id"]
        marker(api, vid, "雨后", 2, end_sec=4, tag_name="街景", note="倒影")
        marker(api, vid, "长街", 8, tag_name="夜色")
        unexpected = offline_page(page, api)
        page.route(str(api.base_url.join(f"/api/videos/{vid}/sprite/meta")), lambda r: r.fulfill(json={"ready": False}))
        page.locator("#markers").click()
        cards = page.locator(".marker-card")
        expect(cards).to_have_count(2)
        expect(cards.first.locator(".marker-frame img")).to_be_visible()
        surfaces(page, "#markers-wall")
        page.locator("#marker-tag").fill("夜色")
        expect(cards).to_have_count(1)
        expect(cards).to_contain_text("长街")
        page.locator("#marker-tag").clear()
        page.locator("#marker-search").fill("倒影")
        expect(cards).to_contain_text("雨后")
        page.locator("#marker-search").clear()
        page.locator("#marker-clips").check()
        expect(cards).to_have_count(1)
        with page.expect_response("**/markers/*/export") as response:
            button(cards, "无损导出").click()
        assert response.value.ok
        cards.locator(".marker-open").click()
        player = page.locator("dialog.player")
        video = player.locator("video")
        page.wait_for_function("document.querySelector('video')?.currentTime >= 2")
        assert video.evaluate("v => {v.pause(); return v.currentTime < 4}")
        expect(player.locator(".marker-panel")).to_contain_text("本片片段与书签")
        tick = player.locator(".markers i").last
        tick.hover()
        expect(player.locator(".time-preview")).to_contain_text("长街 · #夜色")
        tick.click()
        page.wait_for_function("document.querySelector('video').currentTime === 8")
        player.locator(".marker-link").first.click()
        page.wait_for_function("document.querySelector('video').currentTime === 2")
        surfaces(page, ".player-info")
        with page.expect_response("**/markers/*/export") as response:
            button(player.locator(".marker-panel"), "无损导出 雨后").click()
        assert response.value.ok
        button(player.locator(".marker-panel"), "循环").click()
        expect(player.locator(".loop-region")).to_be_visible()
        video.evaluate("v => v.currentTime = 4.2")
        page.wait_for_function("document.querySelector('video').currentTime < 4")
        button(player, "关闭").click()
        page.locator("#quick [data-view=all]").click()
        page.keyboard.press("Control+k")
        page.locator(".palette input").fill("片段与书签")
        page.keyboard.press("Enter")
        expect(cards).to_have_count(2)
        assert not unexpected


def test_photo_wall_hover_and_static_frames(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        clip(tmp_path / "films" / "Album" / "A-1.mp4")
        ok(api.post("/api/scan", json={}))
        wait(api, media=True)
        vid = items(api)[0]["id"]
        path = f"/api/videos/{vid}/sprite/meta"
        wait_until(lambda: ok(api.get(path)), lambda s: s.get("frame_count") == 24)
        marker(api, vid, "灯光", 3.1)
        unexpected = offline_page(page, api)
        page.locator("#display").click()
        button(page.locator("#preferences"), "照片墙").click()
        page.keyboard.press("Escape")
        card = page.locator("#cards.wall article").first
        info = card.locator(".card-info")
        expect(info).to_have_css("opacity", "0")
        cover = card.locator(".cover")
        canvas = cover.locator("canvas")
        cover.hover(position={"x": 3, "y": 15})
        expect(info).to_have_css("opacity", "1")
        expect(canvas).to_have_attribute("data-frame", "1")
        page.mouse.move(1, 1)
        expect(canvas).to_have_count(0)
        page.emulate_media(reduced_motion="reduce")
        cover.hover(position={"x": 3, "y": 15})
        expect(canvas).to_have_attribute("data-frame", "0")
        page.wait_for_timeout(550)
        expect(canvas).to_have_attribute("data-frame", "0")
        page.emulate_media(reduced_motion="no-preference")
        surfaces(page, "#cards")
        page.locator("#display").click()
        surfaces(page, "#display-options")
        page.keyboard.press("Escape")
        page.locator("#markers").click()
        expect(page.locator(".marker-frame canvas")).to_have_attribute("data-frame", "6")
        page.locator("#settings").click()
        page.locator('[aria-controls="appearance"]').click()
        page.locator("#appearance [data-pref=conceal]").check()
        page.locator("#back").click()
        expect(page.locator(".marker-frame canvas")).to_be_hidden()
        assert not unexpected


def test_default_smart_layout_and_deleted_fallback(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = items(api)[0]["id"]
        ok(api.patch(f"/api/videos/{vid}/meta", json={"tags": ["黄昏"]}))
        row = ok(api.post("/api/smart-playlists", json={
            "name": "夜幕", "filters": {"any_tags": ["黄昏", "夜色"]}, "sort": "resolution_desc"}))
        unexpected = offline_page(page, api)
        page.locator("#smart-playlists button").click()
        expect(page.locator("#chips")).to_contain_text("任一标签 · 黄昏")
        expect(page.locator("#tag-picks")).to_contain_text("夜色")
        page.locator("#smart-layout").select_option("wall")
        button(page, "设为默认启动视图").click()
        expect(button(page, "取消默认视图")).to_be_visible()
        page.reload()
        expect(page.locator("#title")).to_have_text("夜幕")
        expect(page.locator("#cards.wall article")).to_have_count(1)
        expect(page.locator("#sort")).to_have_value("resolution.desc")
        surfaces(page, "#smart-view")
        button(page, "取消默认视图").click()
        button(page, "设为默认启动视图").click()
        ok(api.delete(f"/api/smart-playlists/{row['id']}"))
        page.reload()
        expect(page.locator("#cards:not(.wall) article")).to_have_count(2)
        expect(page.locator("#title")).to_have_text("全部影片")
        assert page.evaluate("localStorage.getItem('defaultView')") in (None, "all")
        for key, title in (("recent", "最近播放"), ("favorites", "我的收藏"), ("all", "全部影片")):
            page.locator("#settings").click()
            page.locator('[aria-controls="appearance"]').click()
            page.locator("#defaultViewChoice").select_option(key)
            page.reload()
            expect(page.locator(f'#quick [data-view="{key}"]')).to_have_attribute("aria-current", "true")
            expect(page.locator("#title")).to_have_text(title)
        assert not unexpected
