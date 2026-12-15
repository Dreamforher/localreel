"""Real browser checks against a loopback service, with temporary media and database."""

import shutil
from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright

from backend.db import BASE_SCHEMA, database
from backend.paths import stat_identity
from live import live_server, sample
from test_desktop_acceptance import wait_until


@contextmanager
def browser_library(tmp_path, monkeypatch, *, accept_dialogs=True, show_scrollbars=False):
    folder = tmp_path / "films" / "Album"
    folder.mkdir(parents=True)
    sample(folder / "A-1.mp4", 12)
    shutil.copyfile(folder / "A-1.mp4", folder / "B.mp4")
    data = tmp_path / "db"
    monkeypatch.setenv("APP_DATA_DIR", str(data))
    with live_server(data) as url, httpx.Client(base_url=url) as c, sync_playwright() as p:
        c.post("/api/roots", json={"path": str(folder.parent)}).raise_for_status()
        wait_until(lambda: c.get("/api/scan/status").json(), lambda s: not s["scanning"] and not s["pending"])
        with database() as db:
            db.execute(
                "UPDATE videos SET play_count=1,last_played_at='2025-02-01',last_position_sec=5 WHERE filename='A-1.mp4'"
            )
            db.execute("UPDATE videos SET play_count=2,last_played_at='2025-02-02' WHERE filename='B.mp4'")
        # Headless Chromium normally hides the Windows track, masking modal layout shifts.
        browser = p.chromium.launch(channel="chrome", ignore_default_args=["--hide-scrollbars"] if show_scrollbars else None)
        errors = []
        page = browser.new_context().new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        if accept_dialogs:
            page.on("dialog", lambda d: d.accept())
        page.goto(url)
        expect(page.locator("article")).to_have_count(2)
        yield page, c
        browser.close()
        assert not errors


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def test_appearance_responsive_cover_and_recent(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, c):
        button(page, "最近播放").click()
        expect(page.locator(".filename")).to_have_text(["B.mp4", "A-1.mp4"])
        expect(page.locator("article").last.locator(".cover progress")).to_have_attribute("value", "5")
        expect(page.locator("article").first.locator(".cover progress")).to_have_count(0)
        page.locator("#display").click()
        page.locator("#conceal").check()
        page.keyboard.press("Escape")
        for width in [390, 767, 768, 1280]:
            page.set_viewport_size({"width": width, "height": 880})
            if width < 768:
                page.locator("#directories").click()
                expect(page.locator("aside")).to_be_visible()
                button(page, "关闭文件夹").click()
            page.locator("#filter-toggle").click()
            expect(page.locator("#refine")).to_be_visible()
            page.keyboard.press("Escape")
            for theme in ["dark", "light"]:
                page.locator("#theme").click()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                page.locator("#display").click()
                assert page.evaluate(
                    r"""() => {
                    const luminance = c => c.match(/\d+/g).slice(0,3).reduce((sum,v,i) => {
                      let s = v/255;
                      return sum + [0.2126,0.7152,0.0722][i]*(s<=0.04045?s/12.92:((s+0.055)/1.055)**2.4);
                    },0);
                    return ['body','article','input[type=search]','#theme','#density','aside'].every(sel => {
                      const style = getComputedStyle(document.querySelector(sel));
                      const a=luminance(style.color), b=luminance(style.backgroundColor);
                      return (Math.max(a,b)+0.05)/(Math.min(a,b)+0.05)>=4.5;
                    });
                }"""
                )
                for density in ("small", "normal", "large"):
                    page.locator("#density").select_option(density)
                    expect(page.locator("html")).to_have_attribute("data-density", density)
                    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                    assert page.evaluate(
                        """[...document.querySelectorAll('button')].every(b =>
                       !b.offsetWidth || (b.offsetHeight>=40 && b.offsetWidth>=40))"""
                    )
                page.keyboard.press("Escape")
                button(page, "设置").click()
                expect(page.locator("#center")).to_contain_text("上次成功")
                assert page.locator("#center").evaluate("d=>d.scrollWidth<=d.clientWidth")
                page.locator("#back").click()
            page.locator("#display").click()
            page.locator("#conceal").uncheck()
            page.locator("#conceal").check()
            page.keyboard.press("Escape")
            expect(page.locator(".cover.masked")).to_have_count(2)
            page.locator(".cover").first.click()
            expect(page.locator(".cover.masked")).to_have_count(1)
            expect(page.locator(".cover img").first).to_be_visible()
            expect(page.locator("video")).to_have_count(0)
        page.locator("#theme").click()
        page.reload()
        expect(page.locator(".cover.masked")).to_have_count(2)
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        expect(page.locator("#density")).to_have_value("large")


def test_filter_batch_delta_and_multi_client_tag_sync(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, c):
        names = page.locator(".filename")
        button(page, "批量选择").click()
        button(page, "全选已加载").click()
        bar = page.locator("#selection")
        expect(bar).to_contain_text("已选 2 / 200 部")
        assert "移动" not in bar.inner_text() and "删除" not in bar.inner_text()
        page.get_by_label("搜索影片").fill("Album A-1")
        expect(bar).to_contain_text("已选 0 / 200 部")
        expect(names).to_have_count(0)
        page.locator("#filter-toggle").click()
        page.get_by_label("同时匹配目录名").check()
        button(page, "完成").click()
        expect(names).to_have_text(["A-1.mp4"])
        expect(page.locator("#stats")).to_contain_text("全库 2 部")
        expect(page.locator("#quick")).to_contain_text("全部影片 · 2")
        button(page, "清空筛选").click()
        expect(names).to_have_count(2)
        button(page, "全选已加载").click()
        page.get_by_label("排序", exact=True).select_option("rating.desc")
        expect(bar).to_contain_text("已选 0 / 200 部")
        button(page, "全选已加载").click()
        button(page, "全部影片 · 2").click()
        expect(bar).to_contain_text("已选 0 / 200 部")
        button(page, "全选已加载").click()
        button(page, "批量整理").click()
        page.get_by_label("新增标签（逗号分隔）").fill("旅行,夜景")
        page.get_by_label("批量收藏").select_option("yes")
        page.get_by_label("批量评分").select_option("4")
        button(page, "应用更改").click()
        expect(page.locator("article").first).to_contain_text("4 星")
        expect(bar).to_contain_text("已选 0 / 200 部")
        button(page, "全选已加载").click()
        button(page, "批量整理").click()
        page.get_by_label("夜景 的操作").select_option("remove")
        page.get_by_label("批量评分").select_option("0")
        button(page, "应用更改").click()
        expect(page.locator("article").first.locator(".rating")).to_have_count(0)
        badge = page.locator("article").first.locator('.favorite[aria-pressed="true"]')
        expect(badge).to_have_text("")
        expect(badge.locator('svg[data-icon="heart"]')).to_have_count(1)
        assert all(v["rating"] is None for v in c.get("/api/videos").json()["items"])
        items = c.get("/api/videos").json()["items"]
        assert all(v["tags"] == ["旅行"] and v["is_favorite"] for v in items)
        second = page.context.new_page()
        second.goto(str(c.base_url))
        expect(second.locator(".tags")).to_contain_text("旅行")
        button(page, "标签管理").click()
        button(page.locator(".row").filter(has_text="旅行"), "改名或合并").click()
        page.get_by_label("新名称").fill("城市")
        button(page, "预览影响").click()
        expect(second.locator(".tags")).to_contain_text("城市", timeout=10000)
        second.close()
        button(page, "关闭").click()
        button(page, "退出批量选择").click()
        button(page, "播放 A-1.mp4").click()
        page.get_by_label("个人评分").select_option("5")
        first = next(r for r in items if r["filename"] == "A-1.mp4")
        endpoint = f"/api/videos/{first['id']}/meta"
        wait_until(lambda: c.get(endpoint[:-5]).json()["rating"], lambda n: n == 5)
        c.patch(endpoint, json={"add_tag_names": ["并发"]}).raise_for_status()
        page.get_by_label("备注", exact=True).fill("note")
        with page.expect_request(
            lambda r: r.method == "PATCH" and urlsplit(r.url).path == endpoint
        ) as request:
            button(page, "保存标签和备注").click()
        assert request.value.post_data_json == {"notes": "note"}
        button(page, "关闭").click()
        expect(page.locator("#cards")).to_contain_text("并发")
        button(page, "批量选择").click()
        button(page, "全选已加载").click()
        c.delete(endpoint[:-5]).raise_for_status()
        button(page, "刷新列表").click()
        expect(bar).to_contain_text("已选 1 / 200 部")
        button(page, "回收站").click()
        expect(page.locator("dialog")).to_contain_text("1 项")
        with page.expect_response("**/api/trash/*/restore") as restored:
            button(page, "一键还原").click()
        assert restored.value.ok and restored.value.json()["rel_path"] == first["rel_path"]
        assert (tmp_path / "films" / first["rel_path"]).is_file()


def test_progress_only_and_media_burst_do_not_reload_all_pages(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, c):
        with database() as db:
            db.executemany(
                """INSERT INTO videos(root_id,filename,rel_path,folder_rel_path,ext,file_identity,
                size_bytes,mtime,thumb_status) VALUES(1,?1,?1,'','.mp4',?1,10,2,'failed')""",
                [(str(i) + ".mp4",) for i in range(60)],
            )
        page.reload()
        expect(page.locator("article")).to_have_count(48)
        button(page, "加载更多").click()
        expect(page.locator("article")).to_have_count(62)
        requests = []
        page.on("request", lambda req: requests.append(urlsplit(req.url).path))

        def poll():
            with page.expect_response("**/api/scan/status"):
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            page.wait_for_timeout(80)

        before = c.get("/api/scan/status").json()
        page.route("**/api/scan/status", lambda route: route.fulfill(json={**before, "pending": 32}))
        poll()
        page.unroute("**/api/scan/status")
        for i in range(5):
            with database() as db:
                db.execute("UPDATE videos SET thumb_status='ready',duration_sec=10 WHERE id=?", (i + 3,))
            poll()
        after = c.get("/api/scan/status").json()
        assert (
            before["structural_revision"] == after["structural_revision"]
            and after["revision"] > before["revision"]
        )
        assert requests.count("/api/videos") == 2 and "/api/folders/tree" not in requests
        assert requests.count("/api/scan/status") >= 6
        page.locator("#filter-toggle").click()
        page.locator("[name=played_state]").select_option("resumable")
        button(page, "完成").click()
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        with database() as db:
            db.execute("UPDATE videos SET last_position_sec=0")
        button(page, "刷新列表").click()
        expect(page.locator(".filename")).to_have_count(0)
        with database() as db:
            db.execute("UPDATE videos SET last_position_sec=5 WHERE filename='A-1.mp4'")
        button(page, "刷新列表").click()
        expect(page.locator(".filename")).to_have_text(["A-1.mp4"])
        with page.expect_response(
            lambda r: r.url.endswith("/progress") and r.ok and r.request.post_data_json.get("started")
        ):
            button(page, "播放 A-1.mp4").click()
        page.wait_for_function("document.querySelector('video')?.currentTime>5.1")
        page.locator("video").evaluate("v=>{v.pause(); v.currentTime=1;}")
        page.wait_for_function("!document.querySelector('video').seeking")
        button(page, "关闭").click()
        expect(page.locator(".filename")).to_have_count(0)


def test_phase10_legacy_library_at_scale(tmp_path, monkeypatch):
    # Keep media status failed so the live server can verify a complete scan
    # without scheduling 3,000 unrelated FFmpeg jobs.
    root = tmp_path / "old"
    data = tmp_path / "data"
    data.mkdir()
    root.mkdir()
    monkeypatch.setenv("APP_DATA_DIR", str(data))
    with database() as db:
        db.executescript(BASE_SCHEMA)
        db.execute("INSERT INTO settings VALUES('auto_scan_on_start','true')")
        db.execute(
            "INSERT INTO roots(path,name,storage_identity,created_at) VALUES(?,'旧库',?,'then')",
            (str(root), stat_identity(root.stat())),
        )

        def films():
            for n in range(3000, 0, -1):
                path = root / f"第{n}集.mp4"
                path.touch()
                st = path.stat()
                yield path.name, stat_identity(st), st.st_mtime, n % 60

        db.executemany(
            """INSERT INTO videos(root_id,filename,rel_path,folder_rel_path,ext,file_identity,
            size_bytes,mtime,thumb_status,duration_sec,width,height)
            VALUES(1,?1,?1,'','.mp4',?2,0,?3,'failed',?4,1920,1080)""",
            films(),
        )
        db.executemany("INSERT INTO tags VALUES(?,?,?)", [(1, "旧", "旧"), (2, "新", "新")])
        db.execute("INSERT INTO video_tags SELECT id,1 FROM videos")
        db.execute("INSERT INTO video_tags VALUES(1,2)")
    with live_server(data) as url, httpx.Client(base_url=url) as c, sync_playwright() as pw:
        wait_until(lambda: c.get("/api/scan/status").json(), lambda s: not s["scanning"])
        summary = c.get("/api/roots").json()[0]["last_scan_summary"]
        assert (
            summary["status"] == "success"
            and summary["added"] == summary["updated"] == summary["missing"] == 0
        )
        plan = c.get("/api/tags/1/impact?target_id=2").json()
        assert plan["count"] == plan["merged_count"] == 3000
        c.post(
            "/api/tags/merge", json={"source_id": 1, "target_id": 2, "baseline": plan["baseline"]}
        ).raise_for_status()
        assert (
            c.post("/api/videos/batch-meta", json={"video_ids": list(range(1, 201)), "rating": 5}).json()[
                "updated"
            ]
            == 200
        )
        query = dict(tags="新", resolution="1080p", rating=5, min_duration=1)
        assert c.get("/api/videos", params=query).json()["total"] == 196
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.goto(url)
        expect(page.locator("#stats")).to_contain_text("全库 3000 部")
        expect(page.locator(".filename").nth(1)).to_have_text("第2集.mp4")
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 850})
            for theme in ("dark", "light"):
                page.locator("#theme").click()
                expect(page.locator("html")).to_have_attribute("data-theme", theme)
                page.keyboard.press("Escape")
                assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        browser.close()
