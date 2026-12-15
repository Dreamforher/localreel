"""Workspace acceptance on real Chromium against a disposable local library."""
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from backend.db import database
from test_phase10_ui import browser_library, button


def test_refine_sort_with_filters_and_toolbar_sync(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        with database() as db:
            db.executemany(
                """INSERT INTO videos(root_id,filename,rel_path,folder_rel_path,ext,file_identity,
                size_bytes,mtime,thumb_status,duration_sec,width,height)
                VALUES(1,?1,'Album/'||?1,'Album','.mp4',?1,?2*1048576,2,'failed',?3,1280,720)""",
                [("C.mp4", 3, 10), ("D.mp4", 2, 30), ("E.mp4", 4, 20),
                 ("F.mp4", 1, None), ("G.mp4", 5, 15)],
            )
        page.reload()
        names = page.locator(".filename")
        expect(names).to_have_count(7)
        button(page, "展开 films").click()
        button(page, "Album · 7").click()
        toolbar = page.locator("#sort")
        panel = page.locator("#refine")
        order = panel.get_by_label("排序方式")
        page.locator("#filter-toggle").click()
        expect(order).to_have_value("name.asc")
        options = "select => Array.from(select.options, option => option.value).sort()"
        assert order.evaluate(options) == toolbar.evaluate(options)
        panel.locator("[name=resolution]").select_option("720p")
        panel.locator("[name=max_size]").fill("4")
        panel.locator("[name=max_size]").press("Tab")
        expect(names).to_have_text(["C.mp4", "D.mp4", "E.mp4", "F.mp4"])
        for value, label, expected in [
            ("duration.asc", "时长：从低到高（短→长）", "CEDF"),
            ("duration.desc", "时长：从高到低（长→短）", "DECF"),
            ("size.asc", "大小：从低到高（小→大）", "FDCE"),
            ("size.desc", "大小：从高到低（大→小）", "ECDF"),
        ]:
            with page.expect_request("**/api/videos?*") as request:
                order.select_option(label=label)
            query = parse_qs(urlsplit(request.value.url).query)
            assert [query["sort"][0], query["order"][0]] == value.split(".")
            assert query["folder"] == ["Album"] and query["resolution"] == ["720p"]
            assert query["max_size"] == [str(4 * 1024**2)]
            expect(toolbar).to_have_value(value)
            expect(names).to_have_text([f"{letter}.mp4" for letter in expected])
            expect(page.locator("#filter-toggle")).to_contain_text("(2)")
        panel.locator("[name=min_duration]").fill("15")
        panel.locator("[name=min_duration]").press("Tab")
        expect(names).to_have_text(["E.mp4", "D.mp4"])
        button(panel, "完成").click()
        toolbar.select_option("duration.desc")
        expect(names).to_have_text(["D.mp4", "E.mp4"])
        page.locator("#filter-toggle").click()
        expect(order).to_have_value("duration.desc")
        panel.locator("#reset").click()
        expect(names).to_have_count(7)
        expect(order).to_have_value("duration.desc")
        expect(toolbar).to_have_value("duration.desc")
        panel.locator("[name=resolution]").select_option("720p")
        expect(names).to_have_text(["D.mp4", "E.mp4", "G.mp4", "C.mp4", "F.mp4"])
        page.keyboard.press("Escape")
        button(page, "清空筛选").click()
        expect(page.locator("#chips")).to_be_hidden()
        expect(order).to_have_value("duration.desc")
        expect(toolbar).to_have_value("duration.desc")
        toolbar.select_option("size.asc")
        expect(order).to_have_value("size.asc")
        toolbar.select_option("random.asc")
        expect(order).to_have_value("random.asc")
        expect(page.locator("#reseed")).to_be_visible()
        button(page, "最近播放").click()
        expect(order).to_have_value("last_played_at.desc")
        expect(page.locator("#reseed")).to_be_hidden()
        button(page, "全部影片 · 7").click()
        expect(order).to_have_value("name.asc")


def test_tree_disclosure_and_truncated_root_name(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        name = "LongArchiveFolderNameWithoutSpaces"
        api.patch("/api/roots/1", json={"name": name}).raise_for_status()
        page.reload()
        root = page.locator("#tree > .tree-row")
        toggle = root.locator("button.disclosure")
        icon = toggle.locator("svg")
        for width, target in [(768, 40), (390, 44)]:
            page.set_viewport_size({"width": width, "height": 844})
            if width < 768:
                button(page, "目录").click()
            expect(toggle).to_have_accessible_name("展开 " + name)
            box = toggle.bounding_box()
            assert min(box["width"], box["height"]) >= target
            assert 12 <= icon.bounding_box()["width"] <= 14
            expect(root.locator(".dot")).to_have_count(0)
            expect(root.locator('[data-icon="drive"]')).to_be_visible()
            assert root.locator(".folder-name").evaluate("""n => n.scrollWidth > n.clientWidth &&
                getComputedStyle(n).whiteSpace === 'nowrap' && getComputedStyle(n).textOverflow === 'ellipsis'""")
            expect(icon).to_have_css("transform", "none")
            toggle.click()
            expect(toggle).to_have_attribute("aria-expanded", "true")
            expect(icon).to_have_css("transform", "matrix(0, 1, -1, 0, 0, 0)")
            expect(button(page, "Album · 2")).to_be_visible()
            button(page, "收起 " + name).click()
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(button(page, "Album · 2")).to_be_hidden()


def test_header_search_popover_and_individual_chips(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        search = page.get_by_label("搜索影片")
        for key in ("Control+k", "Meta+k"):
            page.keyboard.press(key)
            expect(page.locator(".palette input")).to_be_focused()
            page.keyboard.press("Escape")
            expect(page.locator(".palette")).to_have_count(0)
        page.locator("#nav").focus()
        page.keyboard.press("/")
        expect(search).to_be_focused()
        search.fill("A-1")
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        chips = page.locator("#chips")
        panel = page.locator("#refine")
        expect(panel).to_be_hidden()
        page.locator("#filter-toggle").click()
        expect(panel).to_be_visible()
        assert panel.evaluate("p => p.matches(':popover-open') && !p.matches(':modal')")
        page.locator("[name=min_rating]").select_option("3")
        page.locator("[name=rating]").select_option("0")
        expect(page.locator("[name=min_rating]")).to_have_value("")
        page.locator("[name=resolution]").select_option("sd")
        expect(page.locator("#filter-toggle")).to_contain_text("(3)")
        page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        chips.get_by_text("分辨率 · 标清 ×").click()
        expect(page.locator("[name=resolution]")).to_have_value("")
        expect(chips).to_contain_text("未评分")
        expect(chips).to_contain_text("A-1")
        page.locator("#filter-toggle").click()
        page.locator(".brand strong").click()
        expect(panel).to_be_hidden()
        button(page, "清空筛选").click()
        expect(chips).to_be_hidden()
        expect(search).to_have_value("")
        expect(page.locator("article")).to_have_count(2)


def test_shortcuts_and_frequent_tag_inclusion_exclusion(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        first, second = api.get("/api/videos").json()["items"]
        for video, tags in [(first, ["热门", "旅行"] + [f"标签{i}" for i in range(8)]), (second, ["热门"])]:
            api.patch(f"/api/videos/{video['id']}/meta", json={
                "is_favorite": video == second, "tags": tags,
            }).raise_for_status()
        page.reload()
        names = page.locator(".filename")
        active = page.locator("#quick [aria-current=true]")
        for view, expected in [
            ("继续观看", ["A-1.mp4"]), ("最近播放", ["B.mp4", "A-1.mp4"]),
            ("我的收藏", ["B.mp4"]), ("全部影片 · 2", ["A-1.mp4", "B.mp4"]),
        ]:
            button(page, view).click()
            expect(active).to_have_text(view)
            expect(names).to_have_text(expected)
        expect(page.locator("[name=played_state]")).to_have_value("")
        expect(page.locator(".tag-pair")).to_have_count(8)
        expect(page.locator(".tag-pair").first).to_contain_text("热门")
        button(page, "展开全部 (10)").click()
        expect(page.locator(".tag-pair")).to_have_count(10)
        tags = page.locator(".tags")
        button(tags, "旅行").click()
        expect(names).to_have_text(["A-1.mp4"])
        button(tags, "排除 旅行").click()
        expect(names).to_have_text(["B.mp4"])
        expect(page.locator("#stats")).to_contain_text("全库 2 部")
        expect(button(page, "films · 2").locator(".item-count")).to_have_text("2")
        button(page, "排除 · 旅行 ×").click()
        expect(names).to_have_count(2)
        expect(page.locator("#chips")).to_be_hidden()


def test_inspector_delta_save_draft_protection_and_playback(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, accept_dialogs=False) as (page, api):
        first = api.get("/api/videos").json()["items"][0]
        detail = f"/api/videos/{first['id']}"
        inspector = page.locator("#inspector")
        expect(inspector).to_be_hidden()
        button(page, "影片资料").first.click()
        expect(inspector).to_contain_text("A-1.mp4")
        expect(inspector).to_contain_text("h264")
        expect(inspector).to_contain_text("播放 1 次")
        assert inspector.evaluate("n => n.offsetWidth") == 320
        with page.expect_response("**" + detail + "/meta"):
            button(inspector, "☆ 收藏").click()
        with page.expect_response("**" + detail + "/meta"):
            inspector.get_by_label("个人评分").select_option("5")
        entry = inspector.get_by_role("combobox", name="添加标签", exact=True)
        entry.fill("Travel")
        button(inspector, "添加标签").click()
        entry.fill("TRAVEL")
        entry.press("Enter")
        expect(inspector.locator("button").filter(has_text="×")).to_have_count(1)
        notes = inspector.get_by_label("备注")
        notes.fill("草稿")
        prompts = []

        def refuse(d):
            prompts.append(d.message)
            d.dismiss()

        page.on("dialog", refuse)
        with page.expect_response(f"**/api/videos/{api.get('/api/videos').json()['items'][1]['id']}"):
            button(page, "影片资料").last.click()
        page.evaluate("() => fetch('/api/stats')")
        button(inspector, "关闭").click()
        page.keyboard.press("Escape")
        expect(notes).to_have_value("草稿")
        expect(inspector).to_contain_text("A-1.mp4")
        assert len(prompts) == 3 and all("尚未保存" in message for message in prompts)
        page.remove_listener("dialog", refuse)
        expect(page.locator("video")).to_have_count(0)
        api.patch(detail + "/meta", json={"add_tag_names": ["并发"]}).raise_for_status()
        with page.expect_response("**" + detail + "/meta") as response:
            button(inspector, "保存标签和备注").click()
        assert response.value.request.post_data_json == {"add_tag_names": ["Travel"], "notes": "草稿"}
        saved = api.get(detail).json()
        assert saved["rating"] == 5 and saved["is_favorite"] and saved["notes"] == "草稿"
        assert set(saved["tags"]) == {"Travel", "并发"}
        expect(page.locator("#toast")).to_have_text("已保存")
        button(inspector, "关闭").click()
        button(page, "B.mp4").click()
        expect(inspector).to_contain_text("B.mp4")
        expect(page.locator("video")).to_have_count(0)
        page.keyboard.press("Escape")
        button(page, "B.mp4").dblclick()
        expect(page.locator("dialog.player")).to_have_attribute("aria-label", "B.mp4")
        page.keyboard.press("Escape")
        button(page, "播放 A-1.mp4").click()
        expect(page.locator("dialog.player")).to_have_attribute("aria-label", "A-1.mp4")


def test_settings_health_scopes_preferences_security_and_trash(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        first = api.get("/api/videos").json()["items"][0]
        api.delete(f"/api/videos/{first['id']}").raise_for_status()
        page.reload()
        expect(page.locator("#trash-count")).to_have_text("1")
        page.get_by_label("搜索影片").fill("B.mp4")
        expect(page.locator("#chips")).to_be_visible()
        button(page, "设置").click()
        expect(page.locator("#library")).to_be_hidden()
        expect(page.locator("#health")).to_contain_text("在线 1 / 离线 0")
        expect(page.locator("#health")).to_contain_text("跨盘移动 0 · 媒体待处理 0 · 失败 0")
        expect(page.locator("#scenes .scope")).to_have_text(["主机", "本机", "本机", "主机", "主机", "主机"])
        expect(page.locator("#back")).to_have_css("border-top-width", "1px")
        expect(page.locator("#roots .row")).to_contain_text("新增 2")
        expect(page.locator("#roots .row")).to_contain_text("跳过 0")
        page.locator('[aria-controls="appearance"]').click()
        expect(page.locator("#appearance h2 .scope")).to_have_text("本机")
        expect(page.locator("#appearance")).to_contain_text("非隐私加密或访问控制")
        button(page, "切换暗色模式").click()
        button(page.locator("#appearance"), "列表").click()
        page.locator('[aria-controls="security"]').click()
        expect(page.locator("#security h2 .scope")).to_have_text("主机")
        expect(page.locator("#security img")).to_be_visible()
        page.wait_for_function("document.querySelector('#security img')?.naturalWidth>0")
        expect(page.locator("#security img")).to_have_attribute("alt", "局域网访问二维码")
        expect(page.get_by_label("设置访问密码")).to_be_visible()
        expect(button(page, "复制地址")).to_be_visible()
        page.locator('[aria-controls="maintenance"]').click()
        maintenance = page.locator("#maintenance")
        expect(maintenance).to_contain_text(".trash")
        expect(maintenance).to_contain_text("1 项")
        expect(maintenance).to_contain_text(f"{first['size_bytes']} 字节")
        button(page, "打开回收站").click()
        expect(button(page, "一键还原")).to_be_visible()
        page.keyboard.press("Escape")
        expect(maintenance).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#library")).to_be_visible()
        expect(page.get_by_label("搜索影片")).to_have_value("B.mp4")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.locator("#cards")).to_have_class("compact")
        page.reload()
        expect(page.locator("#cards")).to_have_class("compact")


def test_mobile_tabs_backdrop_random_and_safe_area(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        page.set_viewport_size({"width": 390, "height": 620})
        with database() as db:
            db.executemany(
                """INSERT INTO videos(root_id,filename,rel_path,folder_rel_path,ext,file_identity,
                size_bytes,mtime,thumb_status) VALUES(1,?1,?1,'','.mp4',?1,10,2,'failed')""",
                [(f"video-{n}.mp4",) for n in range(50)],
            )
        page.reload()
        tabs = page.locator(".mobile-tabs")
        expect(tabs.locator("button")).to_have_text(["片库", "目录", "随机", "设置"])
        expect(page.locator("#more")).to_be_visible()
        page.evaluate("scrollTo(0, document.body.scrollHeight)")
        assert page.evaluate("""() => document.querySelector('#more').getBoundingClientRect().bottom <=
            document.querySelector('.mobile-tabs').getBoundingClientRect().top""")
        position = page.evaluate("scrollY")
        button(tabs, "设置").click()
        page.locator("#back").click()
        assert page.evaluate("scrollY") == position
        button(tabs, "目录").click()
        expect(page.locator("#scrim")).to_be_visible()
        assert page.evaluate("""() => ['main','header','.mobile-tabs'].every(s => document.querySelector(s).inert)
            && document.elementFromPoint(375,30).id === 'scrim'""")
        page.mouse.click(375, 30)
        expect(page.locator("#sidebar")).to_be_hidden()
        expect(page.locator("#secondary")).to_be_hidden()
        button(tabs, "目录").click()
        page.keyboard.press("Escape")
        expect(button(tabs, "目录")).to_be_focused()
        button(tabs, "目录").click()
        button(page, "继续观看").click()
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        button(page, "A-1.mp4").click()
        expect(page.locator("#inspector")).to_be_visible()
        button(tabs, "片库").click()
        expect(page.locator("#inspector")).to_be_hidden()
        with page.expect_request("**/api/videos/random-queue?*") as request:
            button(tabs, "随机").click()
        assert parse_qs(urlsplit(request.value.url).query)["played_state"] == ["resumable"]
        expect(page.get_by_role("dialog", name="A-1.mp4")).to_be_visible()
        expect(page.locator("#player-info")).to_be_hidden()
        expect(button(page, "展开资料栏")).to_have_attribute("aria-expanded", "false")
        assert page.locator(".screen").bounding_box()["width"] == page.viewport_size["width"]


def check_layout(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    violations = page.evaluate(r"""() => {
        const failures = [];
        const min = innerWidth < 768 ? 44 : 40;
        const rgb = value => value.match(/[\d.]+/g).map(Number);
        const lum = color => color.slice(0,3).reduce((sum,v,i) => {
            const s = v / 255;
            return sum + [0.2126,0.7152,0.0722][i]*(s<=0.04045?s/12.92:((s+0.055)/1.055)**2.4);
        },0);
        const bg = node => {
            if (!node) return [255,255,255];
            const color = rgb(getComputedStyle(node).backgroundColor);
            if (color.length === 3) return color;
            const under = bg(node.parentElement);
            return under.map((v,i) => v*(1-color[3])+color[i]*color[3]);
        };
        for (const n of document.querySelectorAll(
          "body,header,aside,article,button,select,input:not([type=checkbox]),small,label,h1,h2,#stats,#count,#health")) {
            const rect = n.getBoundingClientRect();
            if (!rect.width || !rect.height || getComputedStyle(n).visibility === 'hidden') continue;
            const name = n.id || n.className || n.tagName;
            if (n.matches("button") && (rect.width < min || rect.height < min)) {
                failures.push([name,rect.width,rect.height]);
            }
            const style = getComputedStyle(n);
            if (n.matches('button,article') && /background|all/.test(style.transitionProperty)
                && style.transitionDuration !== '0s') failures.push([name,'transition']);
            const a = lum(rgb(style.color)), b = lum(bg(n));
            const ratio = (Math.max(a,b)+0.05)/(Math.min(a,b)+0.05);
            if (ratio < 4.5) failures.push([name,ratio]);
        }
        return failures;
    }""")
    assert not violations, (page.viewport_size, violations)


def test_four_viewports_themes_targets_contrast_and_offline(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = []

        def local_only(route):
            if urlsplit(route.request.url).netloc != urlsplit(str(api.base_url)).netloc:
                external.append(route.request.url)
                route.abort()
            else:
                route.continue_()

        page.route("**/*", local_only)
        page.reload()
        expect(page.locator("article")).to_have_count(2)
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            expect(page.locator("#actions button:visible")).to_have_count(2 if width < 768 else 4)
            assert page.locator("header").evaluate("""h => h.offsetHeight === 52 &&
                [...h.querySelectorAll('button,input')].filter(n => n.offsetWidth).every(n => {
                    const r = n.getBoundingClientRect();
                    return r.y >= 0 && r.bottom <= 52;
                })""")
            if width >= 768:
                assert page.locator("aside").bounding_box()["width"] == (220 if width == 768 else 236)
            for theme in ("dark", "light"):
                page.locator("#theme").click()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                page.locator("#display").click()
                check_layout(page)
                page.keyboard.press("Escape")
                page.locator("#filter-toggle").click()
                check_layout(page)
                page.keyboard.press("Escape")
                if width < 768:
                    button(page, "目录").click()
                    check_layout(page)
                    page.keyboard.press("Escape")
                button(page, "设置").click()
                expect(page.locator("#roots .row")).to_be_visible()
                check_layout(page)
                page.locator('[aria-controls="security"]').click()
                expect(page.locator("#security img")).to_be_visible()
                check_layout(page)
                page.locator("#back").click()
                check_layout(page)
        assert not external
