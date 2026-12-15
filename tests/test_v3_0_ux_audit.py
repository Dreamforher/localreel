import shutil
from playwright.sync_api import expect
from test_catalog import items
from test_aesthetic_polish import check_surface
from test_phase10_ui import browser_library, button, wait_until


def test_preferred(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        for video in items(api):
            api.patch(f"/api/videos/{video['id']}/meta", json={"notes": video["filename"]}).raise_for_status()
        other = tmp_path / "other"
        other.mkdir()
        shutil.copyfile(tmp_path / "films/Album/B.mp4", other / "C.mp4")
        api.post("/api/roots", json={"path": str(other)}).raise_for_status()
        wait_until(lambda: api.get("/api/scan/status").json(), lambda s: not s["scanning"] and not s["pending"])
        page.reload()
        page.locator("#duplicates").click()
        box = page.locator(".dup-dialog")
        button(box, "开始检测").click()
        expect(box.locator(".dup-card")).to_have_count(3)
        trigger = box.locator(".dup-info .select-trigger")
        expect(trigger).to_have_text("按已有资料推荐")
        expect(box.locator(".dup-keep")).not_to_contain_text("C.mp4")
        trigger.click()
        expect(box.get_by_role("option")).to_have_count(3)
        box.get_by_role("option", name="优先保留 · other").click(timeout=2500)
        expect(trigger).to_have_text("优先保留 · other")
        expect(box.locator(".dup-keep")).to_contain_text("C.mp4")
        conflict = box.locator('.select-trigger[title="备注冲突"]')
        conflict.click()
        # A delayed scroll event from revealing the trigger must not dismiss the menu.
        box.locator(".dup-detail").dispatch_event("scroll")
        box.get_by_role("option", name="B.mp4 · B.mp4").click()
        expect(conflict).to_have_text("B.mp4 · B.mp4")


def test_desktop_layout_and_return(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, show_scrollbars=True) as (page, _):
        page.add_init_script("""
            window.__RASBORA_DESKTOP__ = true;
            window.__TAURI__ = {window: {getCurrentWindow: () => ({isMaximized: async () => false})}};
        """)
        page.reload()
        header = page.locator("header[data-tauri-drag-region]")
        for width in (1440, 1280, 1024, 768, 390):
            page.set_viewport_size({"width": width, "height": 480})
            rects = header.evaluate("""h => [h, ...h.children, h.querySelector('input')].map(e => {
              const {left,right,top,bottom,width} = e.getBoundingClientRect();
              return {left,right,top,bottom,width,overflow:e.scrollWidth-e.clientWidth};
            })""")
            bar, brand, search, actions, controls, field = rects
            assert all(r["overflow"] <= 1 for r in rects[:-1]), rects
            assert field["width"] > 20, rects
            assert brand["right"] <= search["left"] < search["right"] <= actions["left"]
            assert actions["right"] <= controls["left"] and controls["right"] == bar["right"]
            if width >= 1280:
                assert abs(search["left"] + search["right"] - bar["width"]) < 2
        page.set_viewport_size({"width": 1280, "height": 350})
        page.locator("#settings").click()
        expect(page.locator(".center-bar #window-controls")).to_be_visible()
        page.evaluate("window.scrollTo(0,document.body.scrollHeight)")
        assert page.evaluate("scrollY > 0")
        expect(page.locator("#back")).to_be_in_viewport(ratio=1)
        expect(page.locator("#window-controls")).to_be_in_viewport(ratio=1)
        page.locator("#back").click()
        expect(page.locator("#library")).to_be_visible()


def test_player_desktop_controls(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        player = page.locator("dialog.player")
        button(page, "播放 A-1.mp4").click()
        expect(player.locator("#window-controls, [data-tauri-drag-region]")).to_have_count(0)
        button(player, "关闭").click()
        page.add_init_script("""
            window.__RASBORA_DESKTOP__ = true;
            window.actions = [];
            let maximized = false;
            window.__TAURI__ = {window: {getCurrentWindow: () => ({
              isMaximized: async () => maximized,
              toggleMaximize: async () => { maximized = !maximized; },
              minimize: () => actions.push('min'),
              close: () => actions.push('close')
            })}};
        """)
        page.reload()
        button(page, "播放 A-1.mp4").click()
        bar = player.locator(".bar[data-tauri-drag-region]")
        controls = bar.locator("#window-controls")
        expect(controls.locator("button")).to_have_count(3)
        for width in (390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            expect(controls).to_be_in_viewport(ratio=1)
            assert abs(controls.bounding_box()["x"] + controls.bounding_box()["width"] - width) <= 1
        button(controls, "最小化").click()
        button(controls, "最大化").click()
        button(controls, "还原").click()
        button(controls, "关闭窗口").click()
        assert page.evaluate("actions") == ["min", "close"]
        button(player, "全屏").click()
        expect(player.locator("#window-controls")).to_be_hidden()
        expect(bar).to_have_count(0)
        page.keyboard.press("Escape")
        expect(controls).to_be_visible()
        button(player, "下一部").click()
        expect(player).to_have_attribute("aria-label", "B.mp4")
        expect(controls).to_be_visible()
        button(player, "关闭").click()
        expect(page.locator("header #window-controls")).to_be_visible()
        page.locator("#settings").click()
        expect(page.locator(".center-bar #window-controls")).to_be_visible()
        vid = items(api)[0]["id"]
        page.evaluate("async id => (await import('/assets/js/queue.js')).playAppearance(id, 1)", vid)
        expect(controls).to_be_visible()
        button(player, "关闭").click()
        expect(page.locator(".center-bar #window-controls")).to_be_visible()


def test_insights_close(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.set_viewport_size({"width": 1024, "height": 420})
        page.locator("#stats").click()
        sheet = page.locator("dialog.insights")
        expect(sheet.locator(".metrics")).to_be_visible()
        expect(sheet.locator(".metrics strong")).to_have_count(3)
        expect(sheet.locator(".metrics strong").first).to_have_css("font-size", "22px")
        expect(sheet.locator(".metrics .meter").first).to_have_css("height", "6px")
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 840})
            for theme in ("dark", "light"):
                page.evaluate("t => document.documentElement.dataset.theme=t", theme)
                check_surface(page, ".insights")
        page.set_viewport_size({"width": 1024, "height": 420})
        assert sheet.evaluate("d => {d.scrollTop=d.scrollHeight; return d.scrollTop > 100}")
        close = button(sheet, "关闭")
        expect(close).to_be_in_viewport(ratio=1)
        assert close.bounding_box()["y"] < 100
        close.click()
        expect(sheet).to_have_count(0)


def test_queue_coverage(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        button(page, "播放 A-1.mp4").click()
        player = page.locator("dialog.player")
        expect(player).to_be_visible()
        page.evaluate("""() => {
          const fetch = window.fetch;
          window.fetch = async (...args) => {
            await new Promise(resolve => setTimeout(resolve, 150));
            return fetch(...args);
          };
          window.framesChecked = 0;
          window.gaps = 0;
          function sample() {
            if (!document.querySelector('dialog.player[open]')) {
              framesChecked++;
              for (const x of [1, innerWidth/2, innerWidth-2]) {
                const stage = document.elementFromPoint(x, innerHeight/2);
                if (!stage || getComputedStyle(stage).backgroundColor !== 'rgb(0, 0, 0)') gaps++;
              }
            }
            window.frame = requestAnimationFrame(sample);
          }
          sample();
        }""")
        for action, name in [("下一部", "B.mp4"), ("上一部", "A-1.mp4"), ("随机下一部", "B.mp4")]:
            button(player, action).click()
            expect(player).to_have_attribute("aria-label", name)
            expect(page.locator(".player-transition")).to_have_count(0)
        page.evaluate("cancelAnimationFrame(frame)")
        assert page.evaluate("framesChecked > 0 && gaps === 0")


def test_nested_and_labelled_menus(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        def choose(title, option):
            trigger = page.locator(f'.select-trigger[title="{title}"]')
            trigger.click()
            page.locator(".select-menu").get_by_role("option", name=option, exact=True).click()
            expect(trigger).to_have_text(option)

        page.locator("#share").click()
        page.locator("#upload").click()
        choose("目标目录", "Album")
        page.keyboard.press("Escape")
        for name in ("父", "子"):
            api.post("/api/tags", json={"name": name}).raise_for_status()
        page.locator("#manage").click()
        choose("标签排序", "按名称")
        page.locator(".tag-manager .row").filter(has_text="子").get_by_text("层级与别名").click()
        choose("父标签", "父")
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.locator("#batch").click()
        button(page, "全选已加载").click()
        button(page, "批量改名").click()
        choose("改名模式", "正则替换")
        expect(page.get_by_label("正则表达式")).to_be_visible()
