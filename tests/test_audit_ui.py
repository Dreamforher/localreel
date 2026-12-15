"""Chromium end-to-end regressions for the V1 review, on a disposable local library."""
from playwright.sync_api import expect

from backend.db import database
from test_phase10_ui import browser_library, button


def test_mobile_drawer_navigation_and_login(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.set_viewport_size({"width": 390, "height": 844})
        expect(button(page, "更多")).to_be_visible()
        assert page.locator("header").bounding_box()["height"] < 120
        button(page, "更多").click()
        button(page, "二维码").click()
        expect(page.locator(".qr-dialog img")).to_be_visible()
        expect(button(page, "复制地址")).to_be_visible()
        button(page, "关闭").click()
        page.keyboard.press("Escape")
        page.evaluate("""() => {
            window.backgroundClicks = 0;
            for (const el of document.querySelectorAll('main,header'))
                el.addEventListener('click', e => {if (!e.target.closest('#nav')) backgroundClicks++;});
        }""")
        page.locator("#directories").click()
        expect(page.locator("#scrim")).to_be_visible()
        page.mouse.click(365, 32)
        expect(page.locator("aside")).to_be_hidden()
        assert page.evaluate("window.backgroundClicks") == 0
        expect(page.locator("dialog")).to_have_count(0)
        page.locator("#directories").click()
        page.keyboard.press("Escape")
        expect(page.locator("#directories")).to_be_focused()
        page.locator("#directories").click()
        page.set_viewport_size({"width": 768, "height": 844})
        expect(page.locator("#scrim")).to_be_hidden()
        expect(page.locator("aside")).to_be_visible()
        current = page.locator('aside [aria-current="true"]')
        expect(current).to_contain_text("全部影片")
        button(page, "最近播放").click()
        expect(current).to_have_text("最近播放")
        page.get_by_label("排序", exact=True).select_option("last_played_at.asc")
        expect(current).to_contain_text("全部影片")
        expect(page.locator(".filename")).to_have_text(["A-1.mp4", "B.mp4"])
        button(page, "展开 films").click()
        button(page, "Album · 2").click()
        expect(current).to_have_accessible_name("Album · 2")
        button(page, "films · 2").click()
        api.patch("/api/roots/1", json={"name": "本地"}).raise_for_status()
        button(page, "刷新列表").click()
        expect(page.locator("#title")).to_have_text("本地")
        expect(current).to_have_accessible_name("本地 · 2")
        page.locator("#nav").click()
        expect(page.locator("aside")).to_be_hidden()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator("aside")).to_be_hidden()
        page.locator("#directories").click()
        expect(page.locator("aside")).to_be_visible()
        api.post("/api/settings/password", json={"password": "test-local"}).raise_for_status()
        page.reload()
        form = page.locator("#login")
        expect(form).to_be_visible()
        bounds = form.bounding_box()
        assert bounds["x"] == 24 and bounds["width"] == 342
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_batch_layout_tag_conflict_and_detail_draft(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        first, second = api.get("/api/videos").json()["items"]
        for video, tags in [(first, ["4K", "A", "B", "Straße"]), (second, [f"片单{i}" for i in range(35)])]:
            api.patch(f"/api/videos/{video['id']}/meta", json={"tags": tags}).raise_for_status()
        page.reload()
        page.set_viewport_size({"width": 390, "height": 844})
        chips = page.locator("article").first.locator(".card-tags button")
        expect(chips).to_have_count(5)
        expect(chips.last).to_have_text("+1")
        expect(chips.nth(3)).to_be_hidden()
        expect(chips.filter(visible=True)).to_have_count(4)
        assert chips.nth(0).bounding_box()["y"] == chips.nth(1).bounding_box()["y"]
        assert chips.filter(visible=True).evaluate_all("nodes => nodes.every(n => n.offsetHeight >= 40 && n.offsetWidth >= 40)")
        page.locator("#filter-toggle").click()
        expect(page.locator(".tags")).to_have_attribute("aria-label", "包含标签")
        expect(page.locator("#advanced label").filter(has_text="包含模式")).to_be_visible()
        expect(page.locator("#tag-results .negative").first).to_have_text("排除")
        page.locator("#filter-toggle").click()
        button(page, "批量选择").click()
        button(page, "全选已加载").click()
        button(page, "批量整理").click()
        sheet = page.locator(".batch-editor")
        expect(sheet).to_be_visible()
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            assert sheet.evaluate("""d => {
                const rows = d.querySelector('.batch-tags');
                const bounds = ['.batch-fields','input','.batch-tags','.batch-actions .btn-primary']
                    .map(sel => d.querySelector(sel).getBoundingClientRect());
                return rows.scrollHeight > rows.clientHeight && d.scrollWidth <= d.clientWidth &&
                  bounds.every((r,i) => r.top >= (i ? bounds[i-1].bottom : 0) &&
                    r.bottom <= Math.min(innerHeight, d.getBoundingClientRect().bottom));
            }""")
        page.get_by_label("4K 的操作").select_option("remove")
        page.get_by_label("新增标签（逗号分隔）").fill("4k")
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.url.endswith("batch-meta") else None)
        button(page, "应用更改").click()
        expect(page.locator("#toast")).to_contain_text("不能同时")
        assert not writes
        button(page, "取消").click()
        button(page, "退出批量选择").click()
        button(page, "播放 A-1.mp4").click()
        for name in ("4k", "STRASSE"):
            page.get_by_role("combobox", name="添加标签", exact=True).fill(name)
            button(page, "添加标签").click()
        expect(page.locator(".player button").filter(has_text="×")).to_have_count(4)
        expect(page.locator(".player .btn-primary")).to_have_text("保存标签和备注")
        expect(page.locator(".player .btn-danger")).to_have_text("移入回收站")


def test_toast_top_layer_time_and_card_reuse(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        cdp = page.context.new_cdp_session(page)
        cdp.send("DOM.enable")
        document = cdp.send("DOM.getDocument")["root"]["nodeId"]
        toast = cdp.send("DOM.querySelector", {"nodeId": document, "selector": "#toast"})["nodeId"]
        assert page.evaluate("""async () => {
            const {notify,time,dialog} = await import('/assets/js/ui.js');
            notify('previous');
            dialog('test');
            notify('latest');
            return [time(59), time(3599), time(3600), time(8105)];
        }""") == ["0:59", "59:59", "1:00:00", "2:15:05"]
        expect(page.locator("#toast")).to_have_text("latest")
        assert cdp.send("DOM.getTopLayerElements")["nodeIds"][-1] == toast
        button(page, "关闭").click()
        page.locator("article").last.locator(".filename").focus()
        page.evaluate("window.savedFocus = document.activeElement")
        with database() as db:
            db.execute("UPDATE videos SET rating=5 WHERE filename='A-1.mp4'")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("article").first).to_contain_text("5 星", timeout=10000)
        assert page.evaluate("savedFocus.isConnected && document.activeElement === savedFocus")


def test_open_settings_tracks_quiet_scan_without_list_reload(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        expect(page.locator("#stats")).to_contain_text("全库 2 部")
        button(page, "设置").click()
        expect(page.locator("#roots")).to_contain_text("跳过 0")
        (tmp_path / "films" / "skip.txt").touch()
        refreshes = []
        page.on("request", lambda r: refreshes.append(r.url) if "/api/videos?" in r.url else None)
        button(page, "扫描此目录").click()
        expect(page.locator("#roots")).to_contain_text("跳过 1", timeout=10000)
        assert not refreshes
