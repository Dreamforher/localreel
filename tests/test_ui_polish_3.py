"""Offline browser regressions for the inspector, playback and library roots."""
from playwright.sync_api import expect

from test_aesthetic_polish import check_surface, offline_page, themes
from test_phase10_ui import browser_library, button


def test_inspector_rename_keeps_library_stationary(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, show_scrollbars=True) as (page, api):
        external = offline_page(page, api)
        inspector = page.locator("#inspector")
        rename = button(inspector, "改名")
        dialog = page.get_by_role("dialog", name="重命名影片")
        page.locator("main").evaluate("n => n.style.minHeight = '200vh'")
        expect(page.locator("html")).to_have_css("scrollbar-gutter", "stable")
        for width in (1280, 768, 767, 390):
            page.set_viewport_size({"width": width, "height": 844})
            page.evaluate("window.scrollTo(0, 0)")
            button(page, "影片资料").first.click()
            expect(rename).to_be_visible()
            inspector.evaluate("n => Promise.all(n.getAnimations().map(a => a.finished))")
            rename.scroll_into_view_if_needed()
            page.evaluate("window.scrollTo(0, 127)")
            check_surface(page, "#inspector")
            for close in ("取消", "Escape"):
                # Include intermediate animation frames as well as the settled layouts.
                before = page.evaluate("""() => {
                    window.positionOfLibrary = () => [
                        ...['main', '#inspector'].map(s => document.querySelector(s).getBoundingClientRect().left),
                        scrollX, scrollY
                    ];
                    window.positions = [];
                    const sample = () => {
                        positions.push(positionOfLibrary());
                        window.frame = requestAnimationFrame(sample);
                    };
                    sample();
                    return positions[0];
                }""")
                assert before[-2:] == [0, 127]
                rename.click()
                expect(dialog.get_by_label("片名", exact=True)).to_be_focused()
                assert page.evaluate("positionOfLibrary()") == before
                check_surface(page, ".prompt-dialog")
                if close == "Escape":
                    page.keyboard.press(close)
                else:
                    button(dialog, close).click()
                expect(dialog).to_have_count(0)
                expect(rename).to_be_focused()
                frames = page.evaluate("""() => {
                    cancelAnimationFrame(frame);
                    return [...positions, positionOfLibrary()];
                }""")
                assert all(frame == before for frame in frames), (width, before, frames)
            button(inspector, "关闭").click()
        assert not external


def check_badge(badge):
    expect(badge).to_have_css("opacity", "1")
    expect(badge).to_have_css("border-radius", "50%")
    expect(badge).to_have_css("border", "1px solid rgba(255, 255, 255, 0.34)")
    expect(badge).to_have_css("background-color", "rgba(11, 13, 18, 0.72)")
    expect(badge).to_have_css("backdrop-filter", "none")
    expect(badge).not_to_have_css("box-shadow", "none")
    expect(badge.locator("svg[data-icon=play]")).to_have_css("fill", "rgb(255, 255, 255)")
    assert badge.locator("svg").bounding_box()["width"] >= 24
    assert badge.evaluate("n => n.offsetHeight === n.offsetWidth && n.offsetHeight >= 44")


def test_play_badges_and_score_alignment(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        cover = button(page, "播放 A-1.mp4")
        cover.hover()
        check_badge(cover.locator(".play-badge"))
        player = page.locator("dialog.player")
        page.evaluate("""() => {
            const play = HTMLMediaElement.prototype.play;
            HTMLMediaElement.prototype.play = function() {
                HTMLMediaElement.prototype.play = play;
                return Promise.reject(new DOMException('blocked', 'NotAllowedError'));
            };
        }""")
        cover.click()
        resume = button(player, "点击播放继续")
        expect(resume).to_be_visible()
        check_badge(resume)
        expect(player.locator("video:not([controls])")).to_be_visible()
        score = player.get_by_role("group", name="收藏与评分")
        expect(player.get_by_label("个人评分")).to_have_count(1)
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("dark", "light"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, "dialog.player")
                assert score.evaluate("""n => {
                    const [favorite, label, select, clear] = [...n.querySelectorAll('button,label,select')]
                        .map(x => x.getBoundingClientRect());
                    return favorite.right < label.left && select.right < clear.left &&
                        favorite.top === label.top && favorite.bottom === clear.bottom &&
                        label.top === select.top && select.width >= 60 &&
                        select.top === clear.top && select.bottom === clear.bottom;
                }""")
                assert resume.evaluate("""n => {
                    const video = n.parentElement.querySelector('video').getBoundingClientRect();
                    const badge = n.getBoundingClientRect();
                    return Math.abs(video.left + video.right - badge.left - badge.right) < 1 &&
                        Math.abs(video.top + video.bottom - badge.top - badge.bottom) < 1;
                }""")
        resume.click()
        expect(resume).to_be_hidden()
        page.wait_for_function("!document.querySelector('video').paused")
        button(player, "关闭").click()
        assert not external


def test_compact_root_cards_and_scan_details(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        root, = api.get("/api/roots").json()
        error = "跳过文件 " + "a" * 140 + ".mp4"
        failed = dict(root["last_scan_summary"], status="failed", moved=1, reappeared=2, samples=[error])
        roots = [root, dict(root, id=2, is_available=False, last_scan_summary=failed),
                 dict(root, id=3, is_available=False, last_scan_summary=None)]
        page.route("**/api/roots", lambda route: route.fulfill(json=roots))
        cards = page.locator("#roots .root-card")
        for width, _ in themes(page):
            button(page, "设置").click()
            expect(cards.locator(".status-pill")).to_have_text(["在线", "扫描失败", "离线"])
            expect(cards.first.locator(".root-icon")).to_have_css("width", "38px")
            expect(cards.first.locator(".root-icon")).to_have_css("height", "38px")
            expect(cards.first.locator(".scan-metrics span")).to_have_text(["新增 2", "更新 0", "新缺失 0", "跳过 0"])
            expect(cards.first.locator(".scan-history")).to_contain_text("扫描成功")
            expect(cards.last.locator(".scan-summary")).to_contain_text("上次成功 · 尚无")
            failure = cards.nth(1)
            strip = failure.locator("summary")
            expect(strip).to_contain_text("扫描失败，沿用旧索引")
            expect(strip).to_contain_text("跳过或错误样例")
            assert strip.locator(".scan-more").evaluate("n => n.offsetHeight < 24")
            expect(failure.get_by_text(error)).to_be_hidden()
            check_surface(page, "#center")
            if width == 1280:
                for card in (cards.first, failure):
                    assert card.evaluate("""n => {
                        const aligned = selector => new Set([...n.querySelectorAll(selector)].map(x => {
                            const r = x.getBoundingClientRect();
                            return r.top + r.height / 2;
                        })).size === 1;
                        return aligned('.root-icon, .row-controls button') &&
                            aligned('.scan-history span, .scan-metrics span, .scan-more');
                    }""")
            strip.click()
            expect(failure.get_by_text(error)).to_be_visible()
            expect(failure.locator(".scan-details")).to_contain_text("唯一移动 1、重新出现 2")
            check_surface(page, "#center")
            strip.press("Enter")
            expect(failure.get_by_text(error)).to_be_hidden()
            page.locator("#back").click()
        assert not external
