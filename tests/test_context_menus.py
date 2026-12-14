"""Exercise the library menus against a real loopback server and disposable media."""
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from backend.db import database
from test_phase10_ui import browser_library, button
from test_ui_redesign import check_layout


def right_click(target):
    target.click(button="right")
    menu = target.page.get_by_role("menu")
    expect(menu).to_be_visible()
    return menu


def item(menu, name):
    return menu.get_by_role("menuitem", name=name, exact=True)


def test_direct_theme_and_settings_in_both_directions(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        toggle = page.locator("#actions #theme")
        settings = page.locator('#appearance [data-pref="theme"]')
        expect(page.locator("#display-options #theme")).to_have_count(0)
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for theme, label, other in (("dark", "切换浅色模式", "light"), ("light", "切换暗色模式", "dark")):
                expect(page.locator("#display-options")).to_be_hidden()
                toggle.click()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                expect(toggle).to_have_accessible_name(label)
                assert page.locator("header").evaluate("""header => {
                    const controls = [...header.querySelectorAll('button,input')].filter(n => n.offsetWidth);
                    return header.scrollWidth <= header.clientWidth && controls.every(n => {
                        const r = n.getBoundingClientRect();
                        return r.left >= 0 && r.right <= innerWidth && Math.abs(r.y + r.height/2 - 26) <= 1;
                    });
                }""")
                check_layout(page)
                menu = right_click(page.locator("article").first)
                check_layout(page)
                page.keyboard.press("Escape")
                expect(menu).to_be_hidden()
                button(page, "设置").click()
                page.locator('[aria-controls="appearance"]').click()
                expect(settings).to_have_text(label)
                settings.click()
                expect(page.locator("html")).to_have_attribute("data-theme", other)
                expect(toggle).not_to_have_attribute("aria-label", label)
                settings.click()
                page.locator("#back").click()
                expect(toggle).to_have_accessible_name(label)


def test_card_play_inspect_keyboard_and_viewport(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        first, second = page.locator("article").all()
        menu = right_click(second.locator(".filename"))
        expect(item(menu, "播放影片")).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(menu.locator(".btn-danger:last-child")).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(item(menu, "播放影片")).to_be_focused()
        page.keyboard.press("End")
        expect(item(menu, "移入回收站")).to_be_focused()
        page.keyboard.press("Home")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        inspector = page.locator("#inspector")
        expect(inspector).to_contain_text("B.mp4")
        item(right_click(second), "编辑标签与备注").click()
        expect(inspector.locator(".tag-entry input")).to_be_focused()
        menu = right_click(first.locator(".filename"))
        expect(item(menu, "从 00:05 继续播放")).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(first.locator(".filename")).to_be_focused()
        expect(inspector).to_be_visible()
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 390, "height": 360})
        first.dispatch_event("contextmenu", {"clientX": 388, "clientY": 358})
        assert menu.evaluate("""n => {
            const r = n.getBoundingClientRect();
            return n.matches(':popover-open') && r.x >= 0 && r.y >= 0 &&
                r.right < innerWidth && r.bottom < innerHeight && n.scrollHeight > n.clientHeight;
        }""")
        page.keyboard.press("End")
        expect(item(menu, "移入回收站")).to_be_in_viewport()
        page.mouse.click(2, 2)
        expect(menu).to_be_hidden()
        expect(first.locator(".filename")).to_be_focused()
        right_click(first)
        page.set_viewport_size({"width": 1280, "height": 800})
        expect(menu).to_be_hidden()
        right_click(first.locator(".filename"))
        page.evaluate("window.dispatchEvent(new Event('scroll'))")
        expect(menu).to_be_hidden()
        expect(first.locator(".filename")).to_be_focused()
        item(right_click(first), "从 00:05 继续播放").click()
        expect(page.get_by_role("dialog", name="A-1.mp4")).to_be_visible()
        expect(page.get_by_text("已从 0:05 继续播放")).to_be_visible()


def test_favorite_rating_and_batch_selection(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        first, second = page.locator("article").all()
        vid = first.get_attribute("data-id")
        for name, count in (("收藏", 1), ("取消收藏", 0)):
            with page.expect_request(f"**/videos/{vid}/meta") as req:
                item(right_click(first), name).click()
            assert req.value.method == "PATCH" and req.value.post_data_json == {"is_favorite": bool(count)}
            expect(page.locator("#stats")).to_contain_text(f"{count} 收藏")
            expect(first.locator(".favorite")).to_have_attribute("aria-pressed", str(bool(count)).lower())
        for n in (1, 2, 3, 4, 5, None):
            menu = right_click(first)
            row = menu.get_by_role("group", name="快捷评分")
            assert row.evaluate("n => new Set([...n.children].map(c => c.offsetTop)).size === 1")
            with page.expect_response(f"**/videos/{vid}/meta") as saved:
                item(menu, f"{n} 星" if n else "清除评分").click()
            assert saved.value.json()["rating"] == n
            if n:
                expect(first.locator(".rating")).to_have_text(f"{n} 星")
                expect(item(right_click(first), f"{n} 星")).to_have_attribute("aria-pressed", "true")
                page.keyboard.press("Escape")
            else:
                expect(first.locator(".rating")).to_have_count(0)
        assert api.get(f"/api/videos/{vid}").json()["rating"] is None
        for card in (first, second):
            item(right_click(card), "加入批量选择").click()
            expect(card.locator(".pick")).to_be_checked()
        menu = right_click(first)
        expect(menu).to_contain_text("已选 2 部影片")
        expect(menu.get_by_role("menuitem")).to_have_count(3)
        expect(item(menu, "移入回收站")).to_have_count(0)
        item(menu, "批量整理（2 部）").click()
        expect(page.locator(".batch-editor")).to_be_visible()
        page.keyboard.press("Escape")
        item(right_click(first), "取消勾选此影片").click()
        expect(first.locator(".pick")).not_to_be_checked()
        expect(right_click(second)).to_contain_text("已选 1 部影片")
        item(menu, "清空已选").click()
        expect(page.locator("#selection")).to_contain_text("已选 0")


def test_paths_move_rename_and_soft_delete(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        root = tmp_path / "films"
        page.evaluate("""() => {
            Object.defineProperty(navigator, 'clipboard', {value: undefined});
            document.execCommand = cmd => {
                if (cmd !== 'copy') return false;
                window.copied = document.activeElement.value;
                return true;
            };
        }""")
        first = page.locator("article").first
        tree = page.locator("#tree > .tree-row")
        item(right_click(tree), "展开子目录").click()
        for target, label, path in [
            (tree, "复制目录路径", root),
            (page.locator("#tree .children .tree-row"), "复制目录路径", root / "Album"),
            (first, "复制完整路径", root / "Album" / "A-1.mp4"),
        ]:
            item(right_click(target), label).click()
            page.wait_for_function("path => window.copied === path", arg=str(path))
            expect(page.locator("#toast")).to_have_text("已复制")
        item(right_click(first), "改名").click()
        page.get_by_label("片名", exact=True).fill("A-new")
        button(page, "重命名").click()
        expect(first.locator(".filename")).to_have_text("A-new.mp4")
        assert (root / "Album" / "A-new.mp4").is_file()
        item(right_click(first), "移动到文件夹…").click()
        button(page.get_by_role("group", name="目标文件夹"), "films").click()
        button(page, "移动到这里").click()
        expect(page.locator("#toast")).to_have_text("已移动至 A-new.mp4")
        assert (root / "A-new.mp4").is_file()
        page.once("dialog", lambda d: d.dismiss())
        item(right_click(first), "移入回收站").click()
        assert not api.get("/api/trash").json()
        page.once("dialog", lambda d: d.accept())
        item(right_click(first), "移入回收站").click()
        expect(page.locator("#trash-count")).to_have_text("1")
        assert api.get("/api/trash").json()[0]["filename"] == "A-new.mp4"
        assert len(list((root / ".trash").glob("*.mp4"))) == 1
        assert not (root / "A-new.mp4").exists()


def test_offline_card_and_root(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        with database() as db:
            db.execute("UPDATE roots SET is_available=0")
        page.reload()
        menu = right_click(page.locator("article").first)
        expect(item(menu, "播放影片（离线）")).to_be_disabled()
        expect(item(menu, "查看 / 编辑资料")).to_be_focused()
        page.keyboard.press("Escape")
        menu = right_click(page.locator("#tree .tree-row"))
        expect(item(menu, "在此文件夹随机播放")).to_be_disabled()
        expect(item(menu, "复制目录路径")).to_be_enabled()


def test_root_actions_and_folder_scoped_random_play(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        root = page.locator("#tree > .tree-row")
        rid = api.get("/api/roots").json()[0]["id"]
        with page.expect_request("**/api/scan") as scan:
            item(right_click(root), "扫描此目录").click()
        assert scan.value.method == "POST" and scan.value.post_data_json == {"root_id": rid}
        item(right_click(root), "修改显示别名").click()
        page.get_by_label("显示别名", exact=True).fill("我的影片")
        button(page, "保存").click()
        expect(root).to_contain_text("我的影片")
        item(right_click(root), "在此新建子文件夹").click()
        page.get_by_label("新文件夹名称").fill("New")
        button(page, "创建").click()
        expect(page.locator("#tree")).to_contain_text("New")
        assert (tmp_path / "films" / "New").is_dir()
        expect(page.locator("#title")).to_have_text("全部影片")
        page.get_by_label("搜索影片").fill("unrelated")
        expect(page.locator("article")).to_have_count(0)
        for target, folder in [(root, ""), (page.locator(".tree-row").filter(has_text="Album"), "Album")]:
            with page.expect_request("**/api/videos/random-queue?*") as random:
                item(right_click(target), "在此文件夹随机播放").click()
            assert parse_qs(urlsplit(random.value.url).query, keep_blank_values=True) == {
                "root_id": [str(rid)], "folder": [folder], "include_subfolders": ["true"],
            }
            expect(page.locator("dialog.player")).to_be_visible()
            expect(page.locator("#player-info")).to_be_hidden()
            expect(button(page, "展开资料栏")).to_have_attribute("aria-expanded", "false")
            page.keyboard.press("Escape")
            expect(page.locator("dialog.player")).to_have_count(0)
        prompts = []
        page.once("dialog", lambda d: (prompts.append(d.message), d.dismiss()))
        item(right_click(root), "从影片库移除此目录").click()
        assert "磁盘文件" in prompts[0] and "回收站还原记录" in prompts[0]
        expect(root).to_be_visible()
        page.once("dialog", lambda d: d.accept())
        item(right_click(root), "从影片库移除此目录").click()
        expect(root).to_have_count(0)
        assert not api.get("/api/roots").json()
        assert (tmp_path / "films" / "Album" / "A-1.mp4").is_file()


def test_subfolder_creation_expansion_and_layer(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, _):
        root = page.locator("#tree > .tree-row")
        item(right_click(root), "展开子目录").click()
        album = page.locator(".tree-row").filter(has_text="Album")
        menu = right_click(album)
        for label in ("扫描此目录", "修改显示别名", "从影片库移除此目录", "展开子目录"):
            expect(item(menu, label)).to_have_count(0)
        item(menu, "在此新建子文件夹").click()
        page.get_by_label("新文件夹名称").fill("Child")
        button(page, "创建").click()
        child = page.locator(".tree-row").filter(has_text="Child")
        expect(child).to_be_visible()
        assert (tmp_path / "films" / "Album" / "Child").is_dir()
        expect(page.locator("#title")).to_have_text("全部影片")
        item(right_click(album), "收起子目录").click()
        expect(child).to_have_count(0)
        item(right_click(album), "展开子目录").click()
        expect(child).to_be_visible()
        with page.expect_request("**/api/videos?*") as request:
            item(right_click(album), "仅看当前层").click()
        params = parse_qs(urlsplit(request.value.url).query)
        assert params["folder"] == ["Album"] and params["include_subfolders"] == ["false"]
        expect(page.locator("#layer")).to_be_checked()
        expect(page.locator("#title")).to_have_text("Album")
        item(right_click(album), "包含子目录").click()
        expect(page.locator("#layer")).not_to_be_checked()
        item(right_click(child), "打开此文件夹").click()
        expect(page.locator("#title")).to_have_text("Child")
        expect(page.locator("article")).to_have_count(0)
