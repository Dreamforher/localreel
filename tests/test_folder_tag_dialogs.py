"""Directory visibility, file dialogs and tag management on disposable local media."""
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from backend.db import database
from test_aesthetic_polish import check_surface
from test_catalog import add, ok
from test_context_menus import item, right_click
from test_phase10_ui import browser_library, button


def test_tree_and_stats_still_include_empty_directories(client, tmp_path):
    root = tmp_path / "root"
    (root / "Cache" / "Crashpad").mkdir(parents=True)
    (root / "Album").mkdir()
    (root / "Album" / "clip.mp4").write_bytes(b"clip")
    rid = add(client, root)
    tree, = ok(client.get("/api/folders/tree"))
    assert tree["id"] == rid and tree["path"] == "" and tree["count"] == 1
    assert tree["children"] == [
        {"path": "Album", "name": "Album", "count": 1, "children": []},
        {"path": "Cache", "name": "Cache", "count": 0, "children": [
            {"path": "Cache/Crashpad", "name": "Crashpad", "count": 0, "children": []},
        ]},
    ]
    assert ok(client.get("/api/stats")) == {
        "total": 1, "folders": 4, "bytes": 4, "favorites": 0, "played": 0,
    }


def test_sidebar_hides_empty_except_selection_and_creation(tmp_path, monkeypatch):
    (tmp_path / "films" / "Cache" / "Crashpad").mkdir(parents=True)
    with browser_library(tmp_path, monkeypatch) as (page, api):
        empty = tmp_path / "Blank"
        empty.mkdir()
        api.post("/api/roots", json={"path": str(empty)}).raise_for_status()
        page.evaluate("localStorage.setItem('showEmptyFolders', 'true')")
        page.reload()
        expect(button(page, "Blank · 0")).to_be_visible()
        expect(page.locator("#show-empty")).to_have_count(0)
        expect(page.locator("#sidebar")).not_to_contain_text("显示空目录")
        button(page, "展开 films").click()
        expect(button(page, "Album · 2")).to_be_visible()
        cache = button(page, "Cache · 0")
        expect(cache).to_have_count(0)
        # Empty the selected folder and its parent, then navigate away.
        vid = page.locator("article").first.get_attribute("data-id")
        move = f"/api/videos/{vid}/move"
        api.post(move, json={"root_id": 1, "folder": "Cache/Crashpad"}).raise_for_status()
        page.locator("#refresh").click()
        button(page, "展开 Cache").click()
        button(page, "Crashpad · 1").click()
        api.post(move, json={"root_id": 1, "folder": "Album"}).raise_for_status()
        page.locator("#refresh").click()
        selected = button(page, "Crashpad · 0")
        expect(selected).to_have_attribute("aria-current", "true")
        expect(cache).to_be_visible()
        button(page, "films · 2").click()
        expect(cache).to_have_count(0)
        button(page, "收起 films").click()
        button(page, "新建文件夹").click()
        entry = page.get_by_label("新文件夹名称")
        entry.fill("新目录")
        entry.press("Enter")
        expect(button(page, "新目录 · 0")).to_be_visible()
        assert (tmp_path / "films" / "新目录").is_dir()
        expect(cache).to_have_count(0)
        page.reload()
        button(page, "展开 films").click()
        expect(button(page, "新目录 · 0")).to_have_count(0)
        expect(cache).to_have_count(0)


def test_rename_preserves_invalid_input_and_extension(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        card = page.locator("article").first
        box = page.get_by_role("dialog", name="重命名影片")
        entry = box.get_by_label("片名", exact=True)
        for width in (1280, 390):
            page.set_viewport_size({"width": width, "height": 844})
            item(right_click(card), "改名").click()
            expect(entry).to_be_focused()
            expect(entry).to_have_value("A-1")
            assert entry.evaluate("n => [n.selectionStart,n.selectionEnd]") == [0, 3]
            expect(box.get_by_text(".mp4", exact=True)).to_be_visible()
            expect(box).to_have_css("border-radius", "14px")
            check_surface(page, ".prompt-dialog")
            if width == 1280:
                page.keyboard.press("Escape")
                expect(box).to_be_hidden()
                page.locator("#theme").click()
        for name, error in [("B", "同名"), ("a/b", "名称无效")]:
            entry.fill(name)
            entry.press("Enter")
            expect(box.get_by_role("alert")).to_contain_text(error)
            expect(entry).to_have_value(name)
            expect(entry).to_be_focused()
            check_surface(page, ".prompt-dialog")
        entry.fill("A-2")
        button(box, "重命名").click()
        expect(box).to_be_hidden()
        expect(card.locator(".filename")).to_have_text("A-2.mp4")
        assert (tmp_path / "films" / "Album" / "A-2.mp4").is_file()
        assert api.get("/api/videos").json()["total"] == 2


def test_search_create_and_move_to_empty_destination(tmp_path, monkeypatch):
    (tmp_path / "films" / "Archive").mkdir(parents=True)
    with browser_library(tmp_path, monkeypatch) as (page, api):
        with database() as db:
            db.executemany(
                """INSERT INTO roots(name,path,storage_identity,created_at,is_available)
                   VALUES(?1,?1,?1,'today',?2)""",
                [("Online", 1), ("Offline", 0)],
            )
        card = page.locator("article").first
        vid = card.get_attribute("data-id")
        item(right_click(card), "移动到文件夹…").click()
        box = page.get_by_role("dialog", name="移动影片")
        expect(box.locator("select")).to_have_count(0)
        expect(box).to_contain_text("A-1.mp4")
        targets = box.get_by_role("group", name="目标文件夹")
        expect(button(targets, "Online")).to_be_visible()
        expect(button(targets, "Offline")).to_have_count(0)
        expect(targets.locator('[aria-pressed=true]')).to_contain_text("当前位置")
        expect(targets.locator('[data-icon=drive]').first).to_have_attribute("stroke-width", "1.75")
        expect(targets.locator('[data-icon=folder]').first).to_have_attribute("stroke-width", "1.75")
        check_surface(page, ".move-picker")
        page.set_viewport_size({"width": 390, "height": 844})
        check_surface(page, ".move-picker")
        search = box.get_by_label("搜索目标目录")
        search.fill("absent")
        expect(targets.get_by_role("status")).to_contain_text("没有匹配")
        expect(button(box, "新建目标文件夹")).to_be_disabled()
        search.fill("arCH")
        expect(targets.get_by_role("button")).to_have_count(1)
        button(targets, "films/Archive").click()
        expect(targets.locator('[aria-pressed=true]')).to_contain_text("Archive")
        button(box, "新建目标文件夹").click()
        page.get_by_label("新文件夹名称").fill("Trip")
        button(page, "创建").click()
        expect(search).to_have_value("")
        chosen = targets.locator('[aria-pressed=true]')
        expect(chosen).to_have_attribute("title", "films/Archive/Trip")
        expect(chosen).to_be_in_viewport()
        expect(chosen).to_have_css("background-color", "rgba(37, 99, 235, 0.1)")
        expect(chosen.locator('[data-icon=check]')).to_be_visible()
        check_surface(page, ".move-picker")
        page.evaluate("document.documentElement.dataset.theme = 'dark'")
        check_surface(page, ".move-picker")
        button(box, "移动到这里").click()
        expect(box).to_be_hidden()
        assert api.get(f"/api/videos/{vid}").json()["rel_path"] == "Archive/Trip/A-1.mp4"
        assert (tmp_path / "films" / "Archive" / "Trip" / "A-1.mp4").is_file()
        assert not (tmp_path / "films" / "Album" / "A-1.mp4").exists()


def test_manage_tags_create_preview_cancel_delete_and_refresh(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        first = page.locator("article").first
        vid = first.get_attribute("data-id")
        api.patch(f"/api/videos/{vid}/meta", json={"tags": ["旅行"]}).raise_for_status()
        page.reload()
        sidebar = button(page.locator(".tags"), "旅行")
        sidebar.click()
        expect(page.locator("article")).to_have_count(1)
        expect(first.locator(".card-tags")).to_contain_text("旅行")
        button(page, "标签管理").click()
        box = page.get_by_role("dialog", name="标签管理")
        entry = box.get_by_label("新建标签")
        entry.fill("  Mood  ")
        entry.press("Enter")
        expect(box).to_contain_text("Mood · 0 部")
        entry.fill("MOOD")
        button(box, "添加标签").click()
        expect(page.locator("#toast")).to_have_text("标签已存在")
        expect(entry).to_have_value("MOOD")
        check_surface(page, ".tag-manager")
        page.set_viewport_size({"width": 390, "height": 844})
        check_surface(page, ".tag-manager")
        row = box.locator(".row").filter(has_text="旅行")
        # A fast impact response may open confirm() before click() returns.
        # Dismiss in the event callback so the browser can finish that click.
        page.once("dialog", lambda d: d.dismiss())
        with page.expect_response("**/api/tags/*/impact"), page.expect_event("dialog") as confirmation:
            button(row, "删除").click()
        assert all(s in confirmation.value.message for s in ["旅行", "1 部", "离线", "已移除", "缺失", "回收站"])
        expect(row).to_be_visible()
        page.once("dialog", lambda d: d.accept())
        with page.expect_response("**/api/tags/*/impact") as preview, page.expect_request(
            lambda req: req.method == "DELETE" and "/api/tags/" in req.url
        ) as deletion:
            button(row, "删除").click()
        assert parse_qs(urlsplit(deletion.value.url).query) == {"baseline": [preview.value.json()["baseline"]]}
        expect(row).to_have_count(0)
        expect(box).to_contain_text("Mood · 0 部")
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 1280, "height": 844})
        expect(sidebar).to_have_count(0)
        expect(page.locator("article")).to_have_count(2)
        expect(first.locator(".card-tags")).to_have_count(0)
        assert api.get(f"/api/videos/{vid}").json()["tags"] == []
