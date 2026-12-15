"""Visual contracts across the library, dialogs, settings and locked entry point."""
from urllib.parse import urlsplit

from playwright.sync_api import expect

from test_phase10_ui import browser_library, button
from test_ui_redesign import check_layout


def offline_page(page, api):
    unexpected = []
    host = urlsplit(str(api.base_url)).netloc

    def intercept(route):
        if urlsplit(route.request.url).netloc == host:
            route.continue_()
        else:
            unexpected.append(route.request.url)
            route.abort()

    page.route("**/*", intercept)
    page.reload()
    expect(page.locator("#quick button")).to_have_count(4)
    return unexpected


def themes(page):
    for width in (390, 767, 768, 1280):
        page.set_viewport_size({"width": width, "height": 844})
        for theme in ("dark", "light"):
            page.locator("#theme").click()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            yield width, theme


def check_surface(page, selector):
    check_layout(page)
    failures = page.locator(selector).evaluate(r"""root => {
        const issues = [];
        const colors = value => value.match(/[\d.]+/g).map(Number);
        const background = node => {
            const [r,g,b,a=1] = colors(getComputedStyle(node).backgroundColor);
            if (a === 1) return [r,g,b];
            return background(node.parentElement).map((v,i) => v*(1-a) + [r,g,b][i]*a);
        };
        const lum = rgb => rgb.slice(0,3).reduce((sum, v, i) => {
            const s = v / 255;
            return sum + [.2126,.7152,.0722][i]*(s<=.04045 ? s/12.92 : ((s+.055)/1.055)**2.4);
        }, .05);
        for (const n of [root, ...root.querySelectorAll('*')]) {
            if (!n.offsetWidth || !n.offsetHeight) continue;
            const style = getComputedStyle(n);
            if (style.visibility === 'hidden') continue;
            if (style.transitionDuration !== '0s' &&
                style.transitionProperty.split(', ').some(p => !['transform','opacity','box-shadow'].includes(p)))
                issues.push([n.className, style.transitionProperty]);
            if (n.matches('dialog, .screen, .detail-card, .setting-card, .player-info, .addresses, .bar, .player-tools, #inspector, #tools, header, #health, #context-menu, form')
                && n.scrollWidth > n.clientWidth) issues.push([n.className, n.scrollWidth, n.clientWidth]);
            if (![...n.childNodes].some(c => c.nodeType === 3 && c.textContent.trim())) continue;
            const a = lum(colors(style.color)), b = lum(background(n));
            const contrast = Math.max(a,b) / Math.min(a,b);
            if (contrast < 4.5) issues.push([n.className, n.textContent.slice(0,30), contrast]);
        }
        return issues;
    }""")
    assert not failures, (page.viewport_size, selector, failures)


def test_cinema_width_restores_editor_without_reloading_video(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        unexpected = offline_page(page, api)
        player = page.locator("dialog.player")
        panel = player.locator(".player-info")
        screen = player.locator(".screen")
        movie = player.locator("video")
        for width, theme in themes(page):
            button(page, "播放 A-1.mp4").click()
            expect(panel).to_be_visible()
            expect(panel.locator(".detail-card")).to_have_count(4)
            expect(panel.locator(".detail-card > h3")).to_have_text(["媒体规格", "收藏与评分", "标签与备注", "文件操作"])
            assert panel.locator(".detail-card").evaluate_all("""cards => cards.every((card, i) => {
                const style = getComputedStyle(card);
                return style.backgroundColor === 'rgba(0, 0, 0, 0)' && style.boxShadow === 'none' &&
                  (!i || (style.borderTopWidth === '1px' && style.paddingTop === '18px'));
            })""")
            expect(panel.locator(".spec-chips span")).to_have_count(5)
            expect(panel).to_have_css("scrollbar-gutter", "stable")
            expect(panel.locator(".spec-chips span").first).to_have_css("font-variant-numeric", "tabular-nums")
            assert panel.evaluate("p => p.scrollWidth <= p.clientWidth")
            expect(screen).to_have_css("background-color", "rgb(7, 9, 13)")
            expect(movie).to_have_css("box-shadow", "none")
            expect(movie).to_have_css("border-radius", "6px")
            page.wait_for_function("document.querySelector('video')?.currentTime > 5")
            movie.evaluate("v => {v.pause(); window.playingNode = v; window.position = v.currentTime;}")
            notes = panel.get_by_label("备注", exact=True)
            notes.fill(theme)
            expect(panel.locator(".draft-status")).to_have_text("有未保存的修改")
            check_surface(page, "dialog.player")
            original = screen.bounding_box()
            button(player, "影院宽屏").click()
            expect(panel).to_be_hidden()
            expect(button(player, "展开资料栏")).to_have_attribute("aria-expanded", "false")
            wide = screen.bounding_box()
            assert wide["width"] == width
            assert wide["width" if width >= 768 else "height"] > original["width" if width >= 768 else "height"]
            check_surface(page, "dialog.player")
            button(player, "展开资料栏").press("Enter")
            expect(panel).to_be_visible()
            expect(notes).to_have_value(theme)
            assert screen.bounding_box()["width"] == original["width"]
            assert movie.evaluate("v => v === playingNode && v.paused && v.currentTime === position")
            button(player, "关闭").click()
            expect(player).to_have_count(0)
        assert not unexpected


def test_offline_icons_drawer_cards_and_menus(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        unexpected = offline_page(page, api)
        cover = page.locator(".cover").first
        cover.hover()
        expect(cover).to_have_css("transform", "matrix(1, 0, 0, 1, 0, -2)")
        expect(cover.locator(".play-float")).to_have_css("opacity", "1")
        expect(cover.locator(".play-float")).to_have_css("backdrop-filter", "none")
        assert "inset" in cover.evaluate("n => getComputedStyle(n,'::before').boxShadow")
        expect(page.locator(".brand svg.brand-mark path")).to_have_attribute("fill", "currentColor")
        expect(page.locator(".brand .brand-mark linearGradient")).to_have_count(0)
        expect(page.locator(".close-nav")).to_be_hidden()
        for width, _ in themes(page):
            check_surface(page, "#library")
            cover.click(button="right")
            menu = page.locator("#context-menu")
            expect(menu).to_be_visible()
            expect(menu).to_have_css("border-radius", "14px")
            check_surface(page, "#context-menu")
            assert page.evaluate(r"""() => {
                const controls = document.querySelectorAll(
                  'header button:not(#extra), #quick button, #trash, #mkdir, #tools button, #scenes button, #context-menu button, .mobile-tabs button');
                return [...controls].every(b => b.querySelector('svg.icon') &&
                  !/[◧☰⤨▦↻◷♡♲▷▾★☆＋]/.test(b.textContent)) &&
                  [...document.querySelectorAll('svg.icon')].every(svg =>
                    svg.getAttribute('viewBox') === '0 0 24 24' && svg.getAttribute('stroke-width') === '1.75' &&
                    svg.getAttribute('stroke-linecap') === 'round' && svg.getAttribute('stroke-linejoin') === 'round' &&
                    svg.querySelector('path').getTotalLength() > 0);
            }""")
            menu.get_by_role("menuitem", name="查看 / 编辑资料").click()
            expect(page.locator("#inspector .detail-card")).to_have_count(4)
            check_surface(page, "#inspector")
            button(page.locator("#inspector"), "关闭").click()
            if width < 768:
                button(page, "目录").click()
            page.locator("#trash").click()
            expect(page.locator("dialog")).to_have_css("border-radius", "14px")
            check_surface(page, "dialog")
            page.keyboard.press("Escape")
            if width < 768:
                page.keyboard.press("Escape")
        assert not unexpected


def test_settings_cards_health_and_locked_login(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        unexpected = offline_page(page, api)
        for width, _ in themes(page):
            button(page, "设置").click()
            expect(page.locator("#health .status-pill")).to_have_text("主机在线")
            expect(page.locator("#roots .root-top .root-path")).to_contain_text("films")
            expect(page.locator("#roots .scan-summary")).to_contain_text("上次成功")
            check_surface(page, "#center")
            expect(page.locator("#health .dot")).to_be_visible()
            page.locator("#roots").evaluate("n => n.style.minHeight = '110vh'")
            expect(page.locator("html")).to_have_css("scrollbar-gutter", "stable")
            center = page.locator("#center")
            left = center.evaluate("n => n.getBoundingClientRect().left")
            button(page, "添加影片目录").click()
            check_surface(page, "dialog.add-root")
            assert center.evaluate("n => n.getBoundingClientRect().left") == left
            page.keyboard.press("Escape")
            expect(page.locator("dialog.add-root")).to_have_count(0)
            expect(button(page, "添加影片目录")).to_be_focused()
            for scene in ("appearance", "security", "maintenance", "roots"):
                page.locator(f'#scenes [aria-controls="{scene}"]').click()
                if scene != "roots":
                    expect(page.locator(f"#{scene} .setting-row").first).to_be_visible()
                assert center.evaluate("n => n.getBoundingClientRect().left") == left
                if scene == "security":
                    qr = page.locator("#security .qr img")
                    expect(qr).to_be_visible()
                    assert qr.bounding_box()["x"] < page.locator(".address-tools").bounding_box()["x"]
                check_surface(page, "#center")
            page.locator("#back").click()
        button(page, "设置").click()
        page.evaluate("""async () => {
            const status = await (await fetch('/api/scan/status')).json();
            for (const [patch, text, retry] of [
                [{scanning:[1], scanning_names:['films']}, '扫描中', false],
                [{failed:2}, '有失败项', true],
            ]) {
                document.dispatchEvent(new CustomEvent('status', {detail: {...status, ...patch}}));
                const health = document.querySelector('#health');
                if (health.querySelector('.status-pill').textContent !== text ||
                    health.querySelector('button').hidden === retry) throw Error(text);
            }
        }""")
        api.post("/api/settings/password", json={"password": "test-local"}).raise_for_status()
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("dark", "light"):
                page.evaluate("theme => localStorage.setItem('theme', theme)", theme)
                page.reload()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                expect(page.locator("#login .brand-mark")).to_be_visible()
                expect(page.locator("#login .subtitle")).to_have_text("纯离线局域网本地影片库")
                bounds = page.locator("#login").bounding_box()
                assert bounds["width"] == min(390, width - 48)
                assert 2 * bounds["x"] + bounds["width"] == width
                check_surface(page, "#login")
        assert not unexpected


def test_idle_and_alert_indicators(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        status = api.get("/api/scan/status").json()
        for width, selector in [(1280, "#share"), (390, "#extra")]:
            page.set_viewport_size({"width": width, "height": 844})
            lamp = page.locator(selector + " .dot")
            expect(page.locator(selector)).to_be_visible()
            expect(lamp).to_be_hidden()
            for patch, state in [
                ({"scanning": [1], "scanning_names": ["films"]}, "busy"),
                ({"failed": 1}, "failed"),
                ({"errors": ["扫描失败"]}, "failed"),
                (None, "failed"),
                ({}, ""),
            ]:
                # Measure in the event handler's task, before a real poll can reset the indicator.
                assert lamp.evaluate("""(lamp, [detail, state]) => {
                    document.dispatchEvent(detail ?
                        new CustomEvent('status', {detail}) : new Event('sync-failed'));
                    return state ? lamp.classList.contains(state) && lamp.offsetWidth > 0 : !lamp.offsetWidth;
                }""", [None if patch is None else {**status, **patch}, state])


def test_filter_groups_and_batch_toolbar(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        video = api.get("/api/videos").json()["items"][0]
        api.patch(f"/api/videos/{video['id']}/meta", json={"add_tag_names": ["旅行", "夜景"]}).raise_for_status()
        unexpected = offline_page(page, api)
        panel = page.locator("#refine")
        bar = page.locator("#selection")
        for width, _ in themes(page):
            page.locator("#filter-toggle").click()
            expect(panel.locator("#tag-results .negative")).to_have_count(2)
            check_surface(page, "#refine")
            assert panel.evaluate("""p => {
                const boxes = selector => [...p.querySelectorAll(selector)].map(n => n.getBoundingClientRect());
                const [a,b,c,d] = boxes('input[type=number]');
                const switches = boxes('input[type=checkbox]');
                const specs = boxes('.filter-specs select');
                const columns = innerWidth < 560 ? 2 : 3;
                return p.scrollWidth <= p.clientWidth &&
                    a.top === b.top && c.top === d.top && a.bottom < c.top &&
                    a.left === c.left && b.left === d.left && a.right < b.left &&
                    (innerWidth < 600 || switches.every(r => r.top === switches[0].top)) &&
                    specs.length === 6 && specs.every((r,i) => r.left === specs[i%columns].left &&
                        r.top === specs[i-i%columns].top);
            }""")
            button(panel, "完成").click()
            button(page, "批量选择").click()
            expect(page.locator("#batch")).to_have_attribute("aria-pressed", "true")
            expect(button(bar, "批量整理")).to_be_disabled()
            button(bar, "全选已加载").click()
            expect(bar.locator("strong")).to_have_text("已选 2 / 200 部")
            check_surface(page, "#library")
            assert bar.evaluate("""bar => {
                const style = getComputedStyle(bar);
                const [count,group,apply] = [...bar.children].map(n => n.getBoundingClientRect());
                return style.position === 'sticky' && style.boxShadow !== 'none' &&
                    bar.scrollWidth <= bar.clientWidth && bar.offsetWidth < 510 &&
                    count.right <= group.left && group.right <= apply.left &&
                    group.top === apply.top && getComputedStyle(bar.lastChild).backgroundImage.includes('gradient');
            }""")
            button(bar, "取消选择").click()
            expect(bar.locator("strong")).to_have_text("已选 0 / 200 部")
            button(page, "退出批量选择").click()
            expect(bar).to_be_hidden()
        assert not unexpected
