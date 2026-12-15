"""Gallery rendering and interaction on a disposable loopback library."""
from datetime import datetime, timedelta, timezone

from playwright.sync_api import expect

from test_phase10_ui import browser_library, button


def test_gallery_skeleton_delay_and_superseded_request(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        page.clock.install(time=now)
        page.clock.pause_at(now + timedelta(seconds=1))
        held = []
        page.route("**/api/videos?*", lambda route: held.append(route))
        with page.expect_request("**/api/videos?*"):
            page.reload()
        cards = page.locator("#cards")
        skeleton = cards.locator(".skeleton-card")
        page.clock.run_for(179)
        expect(skeleton).to_have_count(0)
        page.clock.run_for(1)
        expect(skeleton.first).to_be_visible()
        expect(cards).to_have_attribute("aria-busy", "true")
        width = skeleton.first.bounding_box()["width"]
        held.pop().continue_()
        expect(cards.locator("article")).to_have_count(2)
        expect(skeleton).to_have_count(0)
        assert cards.locator("article").first.bounding_box()["width"] == width

        with page.expect_request("**/api/videos?*"):
            button(page, "最近播放").dispatch_event("click")
        page.clock.run_for(180)
        expect(skeleton.first).to_be_visible()
        expect(cards.locator("article:visible")).to_have_count(0)
        with page.expect_request("**/api/videos?*"):
            button(page, "继续观看").dispatch_event("click")
        expect(skeleton).to_have_count(0)
        held.pop().continue_()
        expect(cards.locator(".filename")).to_have_text(["A-1.mp4"])
        with page.expect_response("**/api/videos?*"):
            held.pop().continue_()
        page.clock.run_for(200)
        expect(skeleton).to_have_count(0)
        expect(cards.locator(".filename")).to_have_text(["A-1.mp4"])
        assert not cards.get_attribute("aria-busy")


def test_gallery_density_tags_and_shortcut_row(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        video = api.get("/api/videos").json()["items"][0]
        api.patch(f"/api/videos/{video['id']}/meta", json={"tags": list("ABCDE")}).raise_for_status()
        page.reload()
        card = page.locator("#cards article").first
        expect(card.locator(".cover progress")).to_have_css("height", "3px")
        expect(card.locator(".tag-strip button:visible")).to_have_count(3)
        expect(card.locator(".overflow-tags")).to_have_text("+2")
        for density, width in (("small", 176), ("normal", 224), ("large", 296)):
            page.evaluate("d => document.documentElement.dataset.density = d", density)
            for viewport in (390, 767, 768, 1280):
                page.set_viewport_size({"width": viewport, "height": 844})
                assert card.evaluate("""(node, width) => {
                    const grid = node.parentElement;
                    const style = getComputedStyle(grid);
                    const gap = parseFloat(style.columnGap);
                    const columns = Math.max(1, Math.floor((grid.clientWidth + gap) / (width + gap)));
                    const more = node.querySelector('.overflow-tags').getBoundingClientRect();
                    return style.gridTemplateColumns.split(' ').length === columns &&
                        more.right <= node.getBoundingClientRect().right &&
                        document.documentElement.scrollWidth <= innerWidth;
                }""", width), (density, viewport)
        card.click(button="right")
        shortcuts = page.get_by_role("group", name="快捷操作")
        expect(shortcuts.get_by_role("menuitem")).to_have_count(4)
        for name in ("从 00:05 继续播放", "收藏", "下载影片", "改名"):
            item = shortcuts.get_by_role("menuitem", name=name, exact=True)
            expect(item).to_have_attribute("title", name)
            expect(item).to_be_focused()
            page.keyboard.press("ArrowRight")
        expect(shortcuts.get_by_role("menuitem").first).to_be_focused()
