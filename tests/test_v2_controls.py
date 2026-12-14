from playwright.sync_api import expect

from test_aesthetic_polish import check_surface, offline_page
from test_phase10_ui import browser_library, button


def test_counts_segments_and_switches(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = page.locator("article").first.get_attribute("data-id")
        api.patch(f"/api/videos/{vid}/meta", json={"tags": ["长标签" * 10]}).raise_for_status()
        api.patch("/api/roots/1", json={"name": "very_long_folder_name" * 3}).raise_for_status()
        external = offline_page(page, api)
        page.mouse.move(450, 15)
        count = page.locator("#tree .item-count").first
        count.evaluate("n => n.textContent = '101'")
        for width in (1440, 1024, 768, 390):
            page.set_viewport_size({"width": width, "height": 844})
            if width == 390:
                button(page, "目录").click()
            assert count.evaluate("""n => {
                const r = n.getBoundingClientRect(), range = document.createRange();
                range.selectNodeContents(n);
                const tag = document.querySelector('.tag-pair .item-count');
                return range.getClientRects().length === 1 && n.innerText === '101' &&
                  getComputedStyle(n).flexShrink === '0' && Math.abs(r.right-tag.getBoundingClientRect().right)<1;
            }"""), (width, count.bounding_box(), page.locator(".tag-pair .item-count").first.bounding_box())
            if width == 390:
                button(page, "关闭文件夹").click()
            page.locator("#display").click()
            display = page.locator("#display-options")
            for theme in ("light", "dark"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, "#display-options")
            button(display, "列表").click()
            expect(page.locator("#cards.compact")).to_be_visible()
            button(display, "网格").click()
            button(display, "宽松").click()
            expect(page.locator("html")).to_have_attribute("data-density", "large")
            page.locator("#conceal").check()
            page.locator("#autoResume").uncheck()
            expect(page.locator("#appearance [data-pref=conceal]")).to_be_checked()
            expect(page.locator("#playback [data-setting=autoResume]")).not_to_be_checked()
            page.keyboard.press("Escape")
        assert not external


def test_custom_menu_keyboard_nested_and_reset(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        sort = page.locator("#tools .select-trigger")
        menu = page.locator(".select-menu")
        sort.click()
        expect(menu.locator("[aria-selected=true]")).to_have_text("名称升序")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(page.locator("#sort")).to_have_value("name.desc")
        expect(page.locator("#refine-sort")).to_have_value("name.desc")
        sort.press("ArrowUp")
        page.keyboard.press("Escape")
        expect(menu).to_have_count(0)
        expect(page.locator("#sort")).to_have_value("name.desc")
        sort.click()
        page.locator(".brand").click()
        expect(menu).to_have_count(0)
        page.set_viewport_size({"width": 390, "height": 620})
        page.locator("#filter-toggle").click()
        trigger = page.locator(".filter-specs .select-trigger").first
        label = page.locator(".filter-specs label:has([name=resolution])")
        label.click(position={"x": 10, "y": 8})
        expect(trigger).to_be_focused()
        expect(trigger).to_have_attribute("aria-expanded", "true")
        expect(menu).to_be_visible()
        assert menu.evaluate("""n => {const r=n.getBoundingClientRect();
            return r.left>=8 && r.right<=innerWidth && r.top>=8 && r.bottom<=innerHeight;}""")
        page.keyboard.press("Escape")
        expect(page.locator("#refine")).to_be_visible()
        page.locator("[name=resolution]").focus()
        expect(trigger).to_be_focused()
        trigger.click()
        menu.get_by_role("option", name="720p").click()
        expect(page.locator("[name=resolution]")).to_have_value("720p")
        page.locator("#reset").click()
        expect(trigger).to_have_text("全部")
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 390, "height": 160})
        sort.evaluate("""async n => {
            await new Promise(requestAnimationFrame);
            Object.assign(n.style, {position:'fixed', top:'68px', left:'10px', width:'155px'});
            n.click();
        }""")
        expect(menu).to_be_visible()
        assert menu.evaluate("n => n.getBoundingClientRect().top >= 8 && n.style.maxHeight === '80px'")


def test_tag_combobox_in_player_and_inspector(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, show_scrollbars=True) as (page, api):
        first, second = api.get("/api/videos").json()["items"]
        tags = ["Straße", "旅行", "旅拍", *[f"风景{i}" for i in range(12)]]
        api.patch(f"/api/videos/{first['id']}/meta", json={"tags": tags}).raise_for_status()
        external = offline_page(page, api)
        for owner in ("#inspector", "dialog.player"):
            if owner == "#inspector":
                button(page, "影片资料").last.click()
            else:
                button(page, "播放 B.mp4").click()
                page.wait_for_function("document.querySelector('video')?.currentTime > .05")
                page.locator("video").evaluate("v => v.pause()")
            editor = page.locator(owner)
            entry = editor.get_by_role("combobox", name="添加标签", exact=True)
            expect(editor.locator(".tag-suggestions button")).to_have_count(12)
            expect(page.locator("datalist, .tag-entry input[list]")).to_have_count(0)
            options = editor.get_by_role("listbox", name="标签建议")
            for width, height in ((390, 844), (768, 844), (1024, 844), (1440, 900), (390, 410)):
                page.set_viewport_size({"width": width, "height": height})
                entry.click()
                expect(entry).to_have_attribute("aria-expanded", "true")
                expect(options).to_have_id(entry.get_attribute("aria-controls"))
                expect(options.get_by_role("option")).to_have_count(len(tags))
                for theme in ("light", "dark"):
                    page.evaluate("t => document.documentElement.dataset.theme=t", theme)
                    check_surface(page, owner)
                    assert options.evaluate("""n => {
                        const r = n.getBoundingClientRect();
                        return r.left >= 0 && r.right <= document.documentElement.clientWidth &&
                          r.top >= 0 && r.bottom <= innerHeight && getComputedStyle(n).backdropFilter === 'none' &&
                          [...n.children].every(row => row.offsetHeight >= (innerWidth < 768 ? 44 : 40));
                    }"""), (owner, width, height)
                entry.press("Escape")
                expect(entry).to_have_attribute("aria-expanded", "false")
                expect(options).to_have_count(0)
                expect(editor).to_be_visible()
            entry.fill("旅")
            rows = options.get_by_role("option")
            expect(rows).to_have_count(3)
            expect(rows.last).to_have_text('＋ 新建并添加 "旅"')
            entry.press("ArrowDown")
            entry.press("ArrowDown")
            entry.press("ArrowUp")
            expect(rows.first).to_have_attribute("aria-selected", "true")
            expect(entry).to_have_attribute("aria-activedescendant", rows.first.get_attribute("id"))
            chosen = rows.first.locator("span").inner_text().removeprefix("# ")
            expect(rows.first.locator("small")).to_have_text("1 部")
            entry.press("Enter")
            chips = editor.locator(".edit-tags button")
            expect(chips).to_have_text([chosen + " ×"])
            entry.dispatch_event("compositionstart")
            entry.fill("新标签")
            entry.press("Enter")
            expect(chips).to_have_count(1)
            expect(entry).to_have_value("新标签")
            entry.dispatch_event("compositionend")
            rows.last.click()
            expect(chips).to_have_text([chosen + " ×", "新标签 ×"])
            entry.fill("STRASSE")
            expect(rows).to_have_count(1)
            rows.first.click()
            entry.fill("Straße")
            entry.press("Enter")
            expect(chips).to_have_count(3)
            entry.fill("标签")
            entry.press("Tab")
            expect(button(editor, "添加标签")).to_be_focused()
            expect(options).to_have_count(0)
            assert not api.get(f"/api/videos/{second['id']}").json()["tags"]
            button(editor, "关闭").click()
            expect(editor).to_be_hidden()
            page.set_viewport_size({"width": 1280, "height": 800})
        assert not external


def test_search_many_tags_and_mutual_exclusion(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = page.locator("article").first.get_attribute("data-id")
        tags = [f"Trip{i:03}" for i in range(210)]
        api.patch(f"/api/videos/{vid}/meta", json={"tags": tags}).raise_for_status()
        page.reload()
        page.locator("#filter-toggle").click()
        rows = page.locator(".tag-result")
        expect(rows).to_have_count(len(tags))
        assert page.locator("#tag-results").evaluate("n => n.scrollHeight > n.clientHeight")
        search = page.locator("#tag-search")
        search.fill("rIP20")
        expect(rows).to_have_count(10)
        button(page, "任一符合 (OR)").click()
        expect(page.locator("[name=tag_mode]")).to_have_value("or")
        results = page.locator("#tag-results")
        button(results, "包含 Trip202").click()
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        picks = page.locator("#tag-picks")
        expect(picks).to_have_text("# Trip202 ×")
        button(results, "排除 Trip202").click()
        expect(picks).to_have_text("− Trip202 ×")
        expect(page.locator(".filename")).to_have_text(["B.mp4"])
        picks.locator("button").click()
        expect(picks).to_be_empty()
        button(results, "排除 Trip203").click()
        button(results, "排除 Trip203").click()
        expect(picks).to_be_empty()
        button(results, "包含 Trip204").click()
        page.locator("#reset").click()
        expect(search).to_have_value("")
        expect(rows).to_have_count(len(tags))
        expect(picks).to_be_empty()
        expect(page.locator("#chips")).to_be_hidden()
