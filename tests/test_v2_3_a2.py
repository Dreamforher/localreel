from unittest.mock import Mock
from urllib.parse import quote

from playwright.sync_api import expect

from backend import playback
from backend.db import database
from test_catalog import add, items
from test_phase10_ui import browser_library, button


def test_download_identity_headers_ranges_and_no_heartbeat(client, tmp_path, monkeypatch):
    path = tmp_path / "影片 01 (试映) #100%!.mp4"
    path.write_bytes(b"0123456789")
    add(client, tmp_path)
    vid = items(client)[0]["id"]
    url = f"/api/videos/{vid}/download"
    touch = Mock()
    monkeypatch.setattr(playback.activity, "touch", touch)
    head = client.head(url)
    assert head.status_code == 200 and not head.content
    assert head.headers["content-disposition"] == (
        f'attachment; filename="video-{vid}.mp4"; ' + "filename*=UTF-8''" + quote(path.name, safe="")
    )
    assert head.headers["last-modified"] and head.headers["accept-ranges"] == "bytes"
    assert client.get(url).content == path.read_bytes()
    part = client.get(url, headers={"Range": "bytes=3-5", "If-Range": head.headers["etag"]})
    assert part.status_code == 206 and part.content == b"345"
    assert client.get(url, headers={"Range": "bytes=10-"}).status_code == 416
    touch.assert_not_called()
    path.rename(tmp_path / "original.mp4")
    path.write_bytes(b"replacement")
    assert client.get(url).status_code == 409


def test_native_downloads(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.locator(".filename").first.click(button="right")
        with page.expect_download(timeout=5000) as download:
            page.get_by_role("menuitem", name="下载影片").click(timeout=5000)
        assert download.value.suggested_filename == "A-1.mp4"
        page.locator(".cover").first.click()
        player = page.locator("dialog.player")
        expect(player.locator(".file-actions")).to_contain_text("下载影片")
        page.set_viewport_size({"width": 375, "height": 740})
        button(player, "播放工具").click(timeout=5000)
        with page.expect_download(timeout=5000) as download:
            button(player.locator(".player-menu:visible"), "下载影片").click(timeout=5000)
        assert download.value.suggested_filename == "A-1.mp4"
        assert player.locator(".file-actions").evaluate("n => n.scrollWidth <= n.clientWidth")


def test_selection_tree_and_marquee(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        root = button(page, "films · 2")
        root.dblclick(timeout=5000)
        expect(button(page, "Album · 2")).to_be_visible()
        root.dblclick()
        expect(button(page, "Album · 2")).to_have_count(0)
        covers = page.locator(".cover")
        covers.first.click(modifiers=["Control"])
        picked = page.locator(".pick:checked")
        expect(picked).to_have_count(1)
        page.locator(".filename").last.click(modifiers=["Shift"])
        expect(picked).to_have_count(2)
        covers.first.click()
        button(page, "反选").click()
        expect(page.locator(".pick").first).to_be_checked()
        expect(page.locator("dialog.player")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(page.locator("#selection")).to_be_hidden()
        page.keyboard.press("Control+a")
        expect(picked).to_have_count(2)
        page.keyboard.press("Escape")
        first, second = page.locator("#cards article").all()
        a, b = first.bounding_box(), second.bounding_box()
        page.mouse.move((a["x"] + a["width"] + b["x"]) / 2, a["y"] + 30)
        page.mouse.down()
        page.mouse.move(b["x"] + 30, b["y"] + 45, steps=5)
        expect(page.locator(".marquee")).to_be_visible()
        expect(picked).to_have_count(1)
        expect(second.locator(".pick")).to_be_checked()
        page.mouse.up()
        expect(page.locator(".marquee")).to_have_count(0)


def test_palette_navigation_and_global_movie_search(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.keyboard.press("Control+k")
        field = page.locator(".palette[open] input")
        expect(field).to_be_focused()
        field.fill("收藏")
        field.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
        expect(field).to_be_focused()
        field.press("ArrowDown")
        field.press("ArrowUp")
        field.press("Enter")
        expect(page.locator("#title")).to_have_text("我的收藏")
        expect(page.locator("article")).to_have_count(0)
        page.keyboard.press("Meta+k")
        field.fill("A-1")
        expect(page.locator(".palette[open] .command-results")).to_contain_text("A-1.mp4")
        field.press("Enter")
        expect(page.locator("dialog.player")).to_contain_text("A-1.mp4")


def test_desktop_window_buttons(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        controls = page.locator("#window-controls")
        expect(controls).to_be_hidden()
        page.add_init_script("""
            window.__RASBORA_DESKTOP__ = true;
            window.calls = [];
            window.__TAURI__ = {window: {getCurrentWindow: () => ({
              isMaximized: async () => calls.includes("toggle"),
              toggleMaximize: async () => calls.push("toggle"),
              minimize: async () => calls.push("minimize"),
              close: async () => calls.push("close")
            })}};
        """)
        page.reload()
        expect(page.locator("header[data-tauri-drag-region]")).to_be_visible()
        page.set_viewport_size({"width": 900, "height": 660})
        assert page.locator("header").evaluate("h => h.scrollWidth <= h.clientWidth")
        for name in ("最小化", "最大化", "关闭窗口"):
            button(controls, name).click(timeout=5000)
        expect(button(controls, "还原")).to_be_visible()
        page.locator("header").dispatch_event("mousedown", {"button": 0, "detail": 2})
        assert page.evaluate("calls") == ["minimize", "toggle", "close", "toggle"]
        page.locator("#settings").click()
        expect(page.locator(".center-bar #window-controls")).to_be_visible()


def test_palette_playlists_and_tag(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = api.get("/api/videos").json()["items"][0]["id"]
        api.patch(f"/api/videos/{vid}/meta", json={"add_tag_names": ["旅行"]}).raise_for_status()
        api.post("/api/playlists", json={"name": "夏天"}).raise_for_status()
        api.post("/api/smart-playlists", json={"name": "冬天", "sort": "random"}).raise_for_status()
        page.reload()
        expect(page.locator("#smart-playlists button")).to_have_count(1)
        expect(page.locator("#playlists button")).to_have_count(1)
        for query, target in [("夏天", "#playlist-view"), ("冬天", "#smart-view"), ("旅行", "#chips")]:
            page.keyboard.press("Control+k")
            field = page.locator(".palette[open] input")
            field.fill(query)
            expect(page.locator(".palette[open] .command-results")).to_contain_text(query)
            field.press("Enter")
            expect(page.locator(target)).to_be_visible()
        expect(page.locator("#chips")).to_contain_text("旅行")
        expect(page.locator("article")).to_have_count(1)


def test_selection_cap_and_input_guard(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        with database() as db:
            db.executemany(
                """INSERT INTO videos(root_id,filename,rel_path,folder_rel_path,ext,file_identity,
                size_bytes,mtime,thumb_status,duration_sec,width,height)
                VALUES(1,?1,'Album/'||?1,'Album','.mp4',?1,1,2,'failed',10,1280,720)""",
                [(f"C{i}.mp4",) for i in range(201)],
            )
        page.reload()
        for count in (48, 96, 144, 192):
            expect(page.locator("article")).to_have_count(count)
            page.locator("#more").click()
        expect(page.locator("article")).to_have_count(203)
        page.locator("#filters input").press("Control+a")
        expect(page.locator("#selection")).to_be_hidden()
        page.locator("#nav").press("Control+a")
        expect(page.locator(".pick:checked")).to_have_count(200)
        expect(page.locator("#toast")).to_contain_text("200")
        button(page, "反选").click()
        expect(page.locator(".pick:checked")).to_have_count(3)
        button(page, "取消选择").click()
        page.locator(".pick").first.click()
        page.locator(".cover").last.click(modifiers=["Shift"])
        expect(page.locator(".pick:checked")).to_have_count(200)
