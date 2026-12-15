"""End-to-end UX checks with disposable media and a loopback-only browser."""
from playwright.sync_api import expect

from backend.db import database
from test_aesthetic_polish import check_surface, offline_page
from test_desktop_acceptance import wait_until
from test_phase10_ui import browser_library, button


def test_card_chips_tag_rows_and_sidebar_totals(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, show_scrollbars=True) as (page, api):
        vid = page.locator("article").first.get_attribute("data-id")
        api.patch(f"/api/videos/{vid}/meta", json={"tags": ["1", "2", "3", "4"], "rating": 3}).raise_for_status()
        external = offline_page(page, api)
        card = page.locator("article").first
        expect(card.locator(".cover .rating")).to_have_text("3 星")
        expect(card.locator(".cover progress")).to_have_attribute("value", "5")
        expect(card.locator(".meta")).not_to_contain_text("星")
        expect(card.locator(".meta")).not_to_contain_text("有断点")
        expect(card.locator(".meta .card-root")).to_have_text("Album")
        expect(card.locator(".meta small")).to_have_css("font-variant-numeric", "tabular-nums")
        expect(card.locator(".overflow-tags")).to_have_text("+1")
        tag = button(card, "1")
        expect(tag).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        assert tag.evaluate("""b => {
            const chip = b.firstElementChild;
            return b.offsetWidth >= 40 && b.offsetHeight >= 40 && chip.offsetWidth < 40 &&
                chip.offsetHeight >= 20 && chip.offsetHeight <= 22 && parseFloat(getComputedStyle(chip).borderRadius) <= 6;
        }""")
        title = card.locator(".filename")
        assert title.bounding_box()["height"] < 44
        assert title.evaluate("""b => {
            const text = b.firstElementChild, previous = text.textContent;
            text.textContent = previous.repeat(16);
            const wraps = b.offsetHeight > 44 && text.offsetHeight === 42;
            text.textContent = previous;
            return wraps;
        }""")
        stats = page.locator("#stats")
        expect(stats.locator("div")).to_have_count(2)
        expect(stats.locator("div").first).to_contain_text("全库 2 部")
        expect(stats.locator("div").last).to_contain_text("收藏 · 2 已播")
        for width in (1440, 1024, 768, 390):
            page.set_viewport_size({"width": width, "height": 844})
            if width == 390:
                page.locator("#directories").click()
            for theme in ("light", "dark"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, "#library")
                assert stats.evaluate("n => n.clientWidth > 0 && n.scrollWidth <= n.clientWidth")
                assert page.locator(".tag-pair").evaluate_all("""rows => rows.length === 4 &&
                    rows.every((n, i) => n.clientWidth === n.parentNode.clientWidth &&
                        (!i || n.offsetTop >= rows[i-1].offsetTop + 40))""")
            if width == 390:
                button(page, "关闭文件夹").click()
        page.set_viewport_size({"width": 1440, "height": 844})
        tags = page.locator(".tags")
        include = button(tags, "1")
        expect(include.locator(".item-count")).to_have_text("1")
        include.click()
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        expect(include).to_have_attribute("aria-pressed", "true")
        button(tags, "排除 1").click()
        expect(page.locator(".filename")).to_have_text(["B.mp4"])
        expect(button(tags, "排除 1")).to_have_attribute("aria-pressed", "true")
        assert not external


def test_cinema_hud_idle_wake_and_custom_controls(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        button(page, "播放 B.mp4").click()
        player = page.locator("dialog.player")
        page.wait_for_function("document.querySelector('video')?.currentTime > .1")
        assert player.evaluate("""d => {
            const style = n => getComputedStyle(n);
            return [d, ...d.querySelectorAll('.bar, .screen, .video-stage, .player-tools')].every(n =>
                style(n).backgroundColor.match(/[0-9]+/g).slice(0,3).every(c => Number(c) < 60)) &&
                style(d.querySelector('.player-info')).backgroundColor === 'rgb(238, 240, 246)' &&
                getComputedStyle(d, '::backdrop').backdropFilter === 'none' &&
                [...d.querySelectorAll('.bar, video, .player-tools')].every(n => style(n).backdropFilter === 'none');
        }""")
        video = player.locator("video:not([controls])")
        expect(video).to_be_visible()
        expect(player.get_by_role("slider", name="播放进度")).to_be_visible()
        bar, tools = player.locator(".bar"), player.locator(".player-tools")
        page.mouse.move(410, 300)
        page.wait_for_timeout(2100)
        expect(bar).to_have_css("opacity", "1")
        for hud in (bar, tools):
            expect(hud).to_have_css("opacity", "0", timeout=1600)
            expect(hud).to_have_css("pointer-events", "none")
        page.mouse.move(490, 310)
        expect(bar).to_have_css("opacity", "1")
        expect(tools).to_have_css("opacity", "1")
        expect(bar).to_have_css("opacity", "0", timeout=3600)
        video.evaluate("v => v.pause()")
        expect(bar).to_have_css("opacity", "1")
        button(player, "关闭").click()
        assert not external


def test_auto_resume_off_keeps_bookmark_and_counts_play(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        vid = page.locator("article").first.get_attribute("data-id")
        endpoint = f"/api/videos/{vid}"
        expect(page.locator("#autoResume")).to_be_checked()
        button(page, "播放 A-1.mp4").click()
        page.wait_for_function("document.querySelector('video')?.currentTime > 5")
        with page.expect_response("**/api/stats"):
            button(page, "关闭").click()
        original = api.get(endpoint).json()
        assert original["last_position_sec"] >= 5
        page.locator("#settings").click()
        page.locator('#scenes [aria-controls="appearance"]').click()
        switch = page.locator("#appearance").get_by_label("自动从上次断点续播")
        expect(switch).to_be_checked()
        switch.uncheck()
        # Keep this fixture on the same title when simulating completion.
        page.locator('#scenes [aria-controls="playback"]').click()
        page.locator('[data-setting="endAction"]').select_option("stop")
        page.locator("#back").click()
        page.reload()
        expect(page.locator("#autoResume")).not_to_be_checked()
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator("#extra").click()
        mobile = page.locator("#mobile-tools").get_by_label("自动从上次断点续播")
        expect(mobile).not_to_be_checked()
        mobile.check()
        expect(switch).to_be_checked()
        mobile.uncheck()
        page.keyboard.press("Escape")
        button(page, "播放 A-1.mp4").click()
        page.wait_for_function("document.querySelector('video')?.currentTime > .05")
        video = page.locator("video")
        assert video.evaluate("v => v.currentTime") < 2
        page.wait_for_function("document.querySelector('video').currentTime > 5.3")
        # Keep Playwright dispatching the loopback-only route while the pause POST completes.
        def counted_sample(response):
            return response.url.endswith("/progress") and response.request.post_data_json.get("played", 0) >= 5

        with page.expect_response(counted_sample):
            video.evaluate("v => v.pause()")
        assert api.get(endpoint).json()["play_count"] == original["play_count"] + 1
        video.evaluate("v => {v.currentTime = v.duration - .3; return v.play()}")
        page.wait_for_function("document.querySelector('video').ended")
        with page.expect_response("**/api/stats"):
            button(page, "关闭").click()
        assert api.get(endpoint).json()["last_position_sec"] == original["last_position_sec"]
        assert not external


def test_tree_paths_guides_and_persistent_resize(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        api.patch("/api/roots/1", json={"name": "LongArchiveFolderNameWithoutAnySpaces"}).raise_for_status()
        external = offline_page(page, api)
        root = page.locator("#tree > .tree-row")
        expect(root.locator(".disclosure path")).to_have_attribute("fill", "none")
        expect(root.locator(".disclosure svg")).to_have_css("width", "14px")
        expect(root.locator(".folder-name")).to_have_css("text-overflow", "ellipsis")
        expect(root.locator(".folder-name")).to_have_css("white-space", "nowrap")
        assert root.evaluate("""n => n.querySelector('.item-count').getBoundingClientRect().right >
            n.getBoundingClientRect().right - 10""")
        root.locator(".disclosure").click()
        expect(page.locator("#tree .children")).to_have_css("border-left-width", "1px")
        child = button(page, "Album · 2")
        expect(child.locator('[data-icon="folder"]')).to_be_visible()
        expect(child).to_have_attribute("title", str(tmp_path / "films" / "Album"))
        sidebar, handle = page.locator("#sidebar"), page.locator("#sidebar-resize")
        initial = sidebar.bounding_box()["width"]
        handle.hover()
        page.mouse.down()
        page.mouse.move(initial + 75, 300, steps=6)
        page.mouse.up()
        width = sidebar.bounding_box()["width"]
        assert initial + 70 <= width <= initial + 80
        page.reload()
        expect(sidebar).to_have_css("width", f"{int(width)}px")
        handle.dblclick()
        expect(sidebar).to_have_css("width", f"{int(initial)}px")
        assert page.evaluate("localStorage.getItem('sidebarWidth')") is None
        page.set_viewport_size({"width": 768, "height": 844})
        expect(handle).to_be_hidden()
        assert not external


def test_drop_expand_rejections_draft_and_move(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        other = tmp_path / "offline"
        other.mkdir()
        api.post("/api/roots", json={"path": str(other)}).raise_for_status()
        wait_until(lambda: api.get("/api/scan/status").json(), lambda s: not s["scanning"])
        with database() as db:
            db.execute("UPDATE roots SET is_available=0 WHERE name='offline'")
        external = offline_page(page, api)
        card = page.locator("article").first
        vid = card.get_attribute("data-id")
        source = card.locator(".cover")
        target = button(page, "films · 2")
        offline = page.locator("#tree > .offline")
        expect(offline.locator(".offline-label")).to_have_text("离线")
        expect(card).to_have_attribute("draggable", "true")
        page.locator("#batch").click()
        expect(card).to_have_attribute("draggable", "false")
        page.locator("#batch").click()
        requests = []
        page.on("request", lambda r: requests.append(r) if r.url.endswith("/move") else None)
        source.drag_to(offline)
        expect(page.locator("#tree .children")).to_have_count(0)
        source.hover()
        page.mouse.down()
        target.hover()
        target.hover()
        expect(page.locator('[data-drop="移入此处"]')).to_have_css("outline-style", "dashed")
        page.wait_for_timeout(240)
        expect(page.locator("#tree .children")).to_have_count(0)
        current = button(page, "Album · 2")
        expect(current).to_be_visible(timeout=1200)
        current.hover()
        expect(page.locator('[data-drop="不可移入"]')).to_be_visible()
        page.mouse.up()
        assert not requests
        card.locator(".inspect-button").click()
        notes = page.locator("#inspector textarea")
        notes.fill("草稿")
        page.once("dialog", lambda d: d.dismiss())
        source.drag_to(target)
        expect(notes).to_have_value("草稿")
        assert not requests
        page.once("dialog", lambda d: d.accept())
        with page.expect_response(f"**/api/videos/{vid}/move") as response:
            source.drag_to(target)
        assert response.value.ok and len(requests) == 1
        assert requests[0].method == "POST" and requests[0].post_data_json == {"root_id": 1, "folder": ""}
        expect(notes).to_have_count(0)
        album = button(page, "Album · 1")
        expect(album).to_be_visible()
        expect(card.locator(".card-root")).to_have_text("films")
        assert (tmp_path / "films" / "A-1.mp4").is_file()
        with page.expect_response(f"**/api/videos/{vid}/move"):
            source.drag_to(album)
        expect(current).to_be_visible()
        assert (tmp_path / "films" / "Album" / "A-1.mp4").is_file()
        assert not external


def test_trash_summary_restore_and_empty_state(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = page.locator("article").first.get_attribute("data-id")
        other = page.locator("article").last.get_attribute("data-id")
        api.delete(f"/api/videos/{other}").raise_for_status()
        api.delete(f"/api/videos/{vid}").raise_for_status()
        external = offline_page(page, api)
        page.locator("#trash").click()
        box = page.locator(".trash-dialog")
        expect(box.locator(".trash-item")).to_have_count(2)
        assert box.evaluate("""box => {
            const blocks = [...box.querySelectorAll(':scope > .purge-actions, .trash-summary, .trash-item')]
                .map(node => node.getBoundingClientRect());
            return blocks.length === 4 && blocks.slice(1).every((node,i) =>
                node.top - blocks[i].bottom >= 14 && node.top - blocks[i].bottom <= 16);
        }""")
        box.locator(".trash-item").filter(has_text="B.mp4").locator(".restore").click()
        expect(box.locator(".trash-summary strong")).to_contain_text("共 1 项")
        expect(box.locator(".trash-roots code")).to_have_text(str(tmp_path / "films"))
        expect(box.locator(".trash-summary small")).to_contain_text("不会永久删除磁盘文件")
        expect(box.locator(".trash-icon")).to_have_css("width", "38px")
        expect(box.locator(".trash-item code")).to_contain_text("Album/A-1.mp4")
        restore = button(box, "一键还原")
        expect(restore.locator('svg[data-icon="restore"]')).to_be_visible()
        for width in (1440, 1024, 768, 390):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("light", "dark"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, ".trash-dialog")
        with page.expect_response(f"**/api/trash/{vid}/restore"):
            restore.click()
        expect(box.locator(".trash-empty")).to_have_text("回收站为空")
        expect(box.locator(".trash-summary strong")).to_have_text("共 0 项 · 0 B")
        assert (tmp_path / "films" / "Album" / "A-1.mp4").is_file()
        assert not external
