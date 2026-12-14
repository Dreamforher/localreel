"""Card and shared tag editor contracts on an isolated loopback port."""
from playwright.sync_api import expect

from test_aesthetic_polish import check_surface, offline_page, themes
from test_phase10_ui import browser_library, button


def test_brand_and_two_row_card(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        first, second = api.get("/api/videos").json()["items"]
        tags = ["4K", "HDR", "旅行", "风景", "夜景"]
        api.patch(f"/api/videos/{first['id']}/meta", json={"tags": tags, "rating": 5}).raise_for_status()
        api.patch(f"/api/videos/{second['id']}/meta", json={"is_favorite": True}).raise_for_status()
        external = offline_page(page, api)
        card = page.locator("article").first
        inspect = card.locator(".inspect-button")
        heart = card.locator(".favorite")
        saved = page.locator("article").last.locator(".favorite")
        expect(inspect).to_have_accessible_name("影片资料")
        expect(inspect).to_have_attribute("title", "查看或编辑资料")
        expect(inspect.locator('svg[data-icon="info"]')).to_have_count(1)
        expect(card.get_by_text("资料", exact=True)).to_have_count(0)
        expect(card.locator(".card-info > *")).to_have_count(2)
        expect(card.locator(".meta .overflow-tags")).to_have_text("+2")
        expect(card.locator(".filename span")).to_have_css("-webkit-line-clamp", "2")
        expect(saved).to_have_attribute("aria-pressed", "true")
        expect(saved.locator("svg")).to_have_css("fill", saved.evaluate("n => getComputedStyle(n).color"))
        for width, _ in themes(page):
            mark = page.locator(".brand strong")
            expect(mark).to_be_visible()
            assert mark.evaluate("""brand => {
                const rect = s => brand.querySelector(s).getBoundingClientRect();
                const a = rect('svg'), b = rect('span');
                return a.width === 18 && a.height === 18 && b.left - a.right === 7 &&
                    Math.abs(a.top + a.height / 2 - b.top - b.height / 2) <= 1.5;
            }""")
            expect(inspect).to_have_css("opacity", "0")
            expect(heart).to_have_css("opacity", "0")
            expect(saved).to_have_css("opacity", "1")
            card.hover()
            expect(inspect).to_have_css("opacity", "1")
            expect(heart).to_have_css("opacity", "1")
            check_surface(page, "#library")
            assert card.evaluate("""article => {
                const rect = s => article.querySelector(s).getBoundingClientRect();
                const info = rect('.inspect-button'), cover = rect('.cover');
                const data = rect('.meta small'), tag = rect('.card-tags button');
                const text = article.querySelector('.meta small');
                return Math.abs(cover.width / cover.height - 16/9) < .01 &&
                    info.right <= cover.right && cover.right - info.right <= 6 &&
                    info.top >= cover.top && info.top - cover.top <= 6 &&
                    Math.abs(data.top + data.height / 2 - tag.top - tag.height / 2) < 1 &&
                    data.right <= tag.left && tag.right <= cover.right &&
                    text.scrollWidth <= text.clientWidth;
            }"""), width
        page.locator(".brand").hover()
        inspect.focus()
        expect(inspect).to_have_css("opacity", "1")
        inspect.press("Enter")
        inspector = page.locator("#inspector")
        expect(inspector).to_contain_text("A-1.mp4")
        button(inspector, "关闭").click()
        page.locator("#display").click()
        button(page.locator("#display-options"), "列表").click()
        page.keyboard.press("Escape")
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            visible = card.locator(".card-tags button:visible")
            expect(visible).to_have_count(len(tags))
            assert set(visible.all_text_contents()) == set(tags)
            check_surface(page, "#cards")
        assert not external


def test_frequent_tag_drafts_and_delta_in_both_editors(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        first, second = api.get("/api/videos").json()["items"]
        path = f"/api/videos/{first['id']}"
        api.patch(path + "/meta", json={"tags": ["原有"]}).raise_for_status()
        api.patch(f"/api/videos/{second['id']}/meta", json={"tags": ["Straße", "风景"]}).raise_for_status()
        # An unused tag sorts first alphabetically, but behind both frequent suggestions.
        api.post("/api/tags", json={"name": "AAA"}).raise_for_status()
        ids = {t["name"]: t["id"] for t in api.get("/api/tags?scope=all").json()}
        external = offline_page(page, api)
        page.locator("article").first.hover()
        page.locator(".inspect-button").first.click()
        editor = page.locator("#inspector")
        slot = editor.locator(".tag-entry")
        entry = slot.locator("input")
        expect(slot).to_have_css("border-radius", "10px")
        expect(slot.locator('svg[data-icon="hash"]')).to_be_visible()
        expect(button(slot, "添加标签")).to_have_text("添加")
        expect(entry).to_have_accessible_name("添加标签")
        entry.focus()
        expect(slot).not_to_have_css("box-shadow", "none")
        quick = editor.locator(".tag-suggestions")
        expect(quick.locator("button")).to_have_text(["Straße", "风景", "AAA"])
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("dark", "light"):
                page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                check_surface(page, "#inspector")
        button(quick, "Straße").click()
        expect(button(quick, "Straße")).to_have_count(0)
        expect(button(editor, "Straße ×")).to_be_visible()
        assert api.get(path).json()["tags"] == ["原有"]
        prompts = []

        def dismiss(dialog):
            prompts.append(dialog.message)
            dialog.dismiss()

        page.once("dialog", dismiss)
        button(editor, "关闭").click()
        assert len(prompts) == 1 and "尚未保存" in prompts[0]
        button(editor, "原有 ×").click()
        expect(button(quick, "原有")).to_be_visible()
        entry.fill("STRASSE")
        entry.press("Enter")
        expect(editor.locator(".edit-tags button")).to_have_count(1)
        entry.fill("新建")
        entry.press("Enter")
        with page.expect_response("**" + path + "/meta") as response:
            button(editor, "保存标签和备注").click()
        assert response.value.request.post_data_json == {
            "remove_tag_ids": [ids["原有"]], "add_tag_ids": [ids["Straße"]], "add_tag_names": ["新建"],
        }
        expect(page.locator("#toast")).to_have_text("已保存")
        button(editor, "关闭").click()
        button(page, "播放 A-1.mp4").click()
        player = page.locator(".player-info")
        expect(player.locator(".tag-entry input")).to_be_visible()
        expect(button(player.locator(".tag-suggestions"), "Straße")).to_have_count(0)
        button(player.locator(".tag-suggestions"), "风景").click()
        expect(button(player, "风景 ×")).to_be_visible()
        with page.expect_response("**" + path + "/meta") as response:
            button(player, "保存标签和备注").click()
        assert response.value.request.post_data_json == {"add_tag_ids": [ids["风景"]]}
        assert set(api.get(path).json()["tags"]) == {"Straße", "新建", "风景"}
        assert not external


def test_pending_save_rebases_new_tags_removals_and_notes(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        vid = page.locator("article").first.get_attribute("data-id")
        path = f"/api/videos/{vid}"
        api.patch(path + "/meta", json={"tags": ["旧标签"]}).raise_for_status()
        page.locator("article").first.locator(".inspect-button").click()
        editor = page.locator("#inspector")
        entry = editor.locator(".tag-entry input")
        notes = editor.locator("textarea")
        page.evaluate("""() => {
          const send = window.fetch;
          window.patches = [];
          window.fetch = async (url, options) => {
            if (options?.method !== 'PATCH') return send(url, options);
            window.patches.push(JSON.parse(options.body));
            if (window.patches.length === 1) await new Promise(r => window.resumeSave = r);
            return send(url, options);
          };
        }""")
        entry.fill("第一版")
        notes.fill("第一次保存")
        save = button(editor, "保存标签和备注")
        save.click()
        page.wait_for_function("window.patches.length === 1")
        api.patch(path + "/meta", json={"add_tag_names": ["另一端"]}).raise_for_status()
        button(editor, "旧标签 ×").click()
        entry.fill("第二版")
        notes.fill("已排队")
        save.click()
        button(editor, "第一版 ×").click()
        entry.fill("尚未保存")
        entry.press("Enter")
        notes.fill("新草稿")
        assert page.evaluate("window.patches.length") == 1
        page.evaluate("window.resumeSave()")
        page.wait_for_function("window.patches.length === 2")
        expect(button(editor, "另一端 ×")).to_be_visible()
        expect(button(editor, "尚未保存 ×")).to_be_visible()
        expect(button(editor, "第一版 ×")).to_have_count(0)
        expect(notes).to_have_value("新草稿")
        with page.expect_response("**" + path + "/meta"):
            save.click()
        expect(page.locator("#toast")).to_have_text("已保存")
        saved = api.get(path).json()
        assert saved["notes"] == "新草稿"
        assert set(saved["tags"]) == {"第二版", "另一端", "尚未保存"}
