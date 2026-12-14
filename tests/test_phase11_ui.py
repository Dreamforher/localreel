import shutil
import subprocess
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from backend.db import database
from live import sample
from test_desktop_acceptance import launch, library, open_movie, seek_and_pause, wait_until
from test_phase10_ui import button


@contextmanager
def player(tmp_path, names):
    folder = tmp_path / "films"
    folder.mkdir()
    first = folder / names[0]
    sample(first)
    for name in names[1:]:
        if name.endswith(".mkv"):
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(first),
                    "-an",
                    "-c:v",
                    "ffv1",
                    "-t",
                    "3",
                    str(folder / name),
                ],
                check=True,
            )
        else:
            shutil.copyfile(first, folder / name)
    with library(tmp_path, folder) as (url, api, ids), sync_playwright() as pw:
        browser = launch(pw, "chrome")
        page = browser.new_page(service_workers="block")
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "request",
            lambda r: errors.append(r.url) if urlsplit(r.url).netloc != urlsplit(url).netloc else None,
        )
        page.goto(url)
        expect(page.locator(".filename")).to_have_count(len(names))
        yield page, api, ids
        browser.close()
        assert not errors


def test_snapshot_draft_and_delayed_progress(tmp_path):
    with player(tmp_path, ["a.mp4", "b.mp4", "c.mp4", "d.mp4"]) as (page, api, ids):
        first = f"/api/videos/{ids['a.mp4']}"
        with page.expect_response("**" + first + "/progress"):
            dialog = open_movie(page, "a.mp4")
        expect(button(dialog, "上一部")).to_be_disabled()
        seek_and_pause(page, 7)
        wait_until(lambda: api.get(first).json()["last_position_sec"], lambda n: n >= 7)
        # Reorder the loaded cards and remove the next candidate after opening.
        api.patch(first + "/meta", json={"rating": 5}).raise_for_status()
        page.evaluate("document.querySelector('#cards').append(document.querySelector('article'))")
        api.delete(f"/api/videos/{ids['b.mp4']}").raise_for_status()
        prompts = []

        def cancel(d):
            prompts.append(d.message)
            d.dismiss()

        page.on("dialog", cancel)
        dialog.get_by_role("combobox", name="添加标签", exact=True).fill("未提交")
        button(page, "下一部").click()
        page.keyboard.press("Escape")
        button(page, "添加标签").click()
        button(page, "关闭").click()
        dialog.get_by_label("备注", exact=True).fill("草稿")
        for name in ("改名", "移动", "移入回收站"):
            button(page, name).click()
        assert len(prompts) == 6 and all("尚未保存" in p for p in prompts)
        expect(dialog).to_be_visible()
        assert page.locator("video").evaluate("v=>v.currentTime") >= 7
        page.remove_listener("dialog", cancel)
        page.on("dialog", lambda d: d.accept())
        held = []
        page.route("**" + first + "/progress", lambda route: held.append(route))
        page.evaluate("window.oldMovie = document.querySelector('video')")
        with page.expect_request("**" + first + "/progress"):
            button(page, "下一部").click()
        page.evaluate("fetch('/api/stats')")
        assert page.evaluate("!oldMovie.hasAttribute('src') && !document.querySelector('dialog[open]')")
        assert len(held) == 1
        held[0].continue_()
        expect(page.get_by_role("dialog", name="c.mp4")).to_be_visible()
        button(page, "下一部").click()
        expect(page.get_by_role("dialog", name="d.mp4")).to_be_visible()
        expect(button(page, "下一部")).to_be_disabled()
        button(page, "上一部").click()
        expect(page.get_by_role("dialog", name="c.mp4")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("video")).to_have_count(0)


def test_autoplay_rejection_cover_buttons_and_rename_order(tmp_path):
    with player(tmp_path, ["demo.m4v"]) as (page, api, ids):
        url = f"/api/videos/{ids['demo.m4v']}"
        page.evaluate(
            """() => {
            const original = HTMLMediaElement.prototype.play;
            HTMLMediaElement.prototype.play = function() {
              HTMLMediaElement.prototype.play = original;
              return Promise.reject(new DOMException('blocked','NotAllowedError'));
            };
        }"""
        )
        with page.expect_response(lambda r: r.url.endswith("/stream") and r.status == 206):
            dialog = open_movie(page, "demo.m4v")
        expect(button(page, "点击播放继续")).to_be_visible()
        assert api.get(url).json()["play_count"] == 0
        with page.expect_response("**" + url + "/progress"):
            button(page, "点击播放继续").click()
        page.wait_for_function("document.querySelector('video').currentTime>0.1")
        seek_and_pause(page, 7)
        wait_until(lambda: api.get(url).json()["last_position_sec"], lambda n: n >= 7)
        button(page, "播放工具").click()
        button(page, "将当前画面设为封面").click()
        expect(dialog).to_contain_text("封面已更新")
        assert api.get(url).json()["cover_time_sec"] >= 7
        button(page, "恢复默认封面").click()
        expect(page.locator(".cover img")).to_have_attribute("src", url + "/thumb?v=4")
        assert api.get(url).json()["cover_time_sec"] is None
        dialog.get_by_label("备注", exact=True).fill("草稿")
        held = []
        page.route("**" + url + "/progress", lambda r: held.append(r))
        page.on("dialog", lambda d: d.accept())
        button(page, "改名").click()
        page.get_by_label("片名", exact=True).fill("new")
        with page.expect_request("**" + url + "/progress"):
            button(page, "重命名").click()
        page.evaluate("fetch('/api/stats')")
        assert api.get(url).json()["filename"] == "demo.m4v"
        with page.expect_response("**" + url + "/rename"):
            held[0].continue_()
        assert api.get(url).json()["filename"] == "new.m4v"
        button(page, "设置").click()
        page.locator('[aria-controls="maintenance"]').click()
        with page.expect_response("**/api/maintenance/clean-thumbnails"):
            button(page, "清理无主封面缓存").click()


def test_random_async_offline_and_unsupported_skip_once(tmp_path):
    with player(tmp_path, ["a.mp4", "b.mp4", "c.mkv", "d.mp4"]) as (page, api, ids):
        queue = [ids[name] for name in ["a.mp4", "b.mp4", "c.mkv", "d.mp4"]]
        page.route("**/api/videos/random-queue?*", lambda r: r.fulfill(json={"ids": queue}))
        page.route(f"**/api/videos/{queue[1]}/stream", lambda r: r.fulfill(status=409))
        page.get_by_role("button", name="随机播放").click()
        page.wait_for_function("document.querySelector('video')?.currentTime>0.1")
        expect(page.locator("#player-info")).to_be_hidden()
        button(page, "展开资料栏").click()
        page.get_by_label("备注", exact=True).fill("未保存")
        page.once("dialog", lambda d: d.dismiss())
        page.locator("video").evaluate("v=>v.dispatchEvent(new Event('ended'))")
        expect(page.get_by_role("dialog", name="a.mp4")).to_be_visible()
        expect(button(page, "上一个随机")).to_be_disabled()
        page.on("dialog", lambda d: d.accept())
        page.locator("video").evaluate(
            """v=>{
            v.dispatchEvent(new Event('ended'));
            v.dispatchEvent(new Event('ended'));
        }"""
        )
        expect(page.get_by_role("dialog", name="b.mp4")).to_contain_text("当前浏览器无法播放")
        button(page, "跳过失效影片").click()
        warning = page.get_by_text("当前浏览器无法播放", exact=False)
        expect(warning).to_contain_text("ffv1")
        expect(warning).to_contain_text("c.mkv")
        page.get_by_label("备注", exact=True).fill("不兼容")
        with page.expect_response(f"**/api/videos/{queue[2]}/meta"):
            button(page, "保存标签和备注").click()
        assert api.get(f"/api/videos/{queue[2]}").json()["notes"] == "不兼容"
        button(page, "跳过失效影片").click()
        expect(page.get_by_role("dialog", name="d.mp4")).to_be_visible()
        button(page, "上一个随机").click()
        expect(page.get_by_role("dialog", name="a.mp4")).to_be_visible()


def test_offline_details_remain_editable(tmp_path):
    with player(tmp_path, ["a.mp4"]) as (page, api, ids):
        (tmp_path / "films").rename(tmp_path / "gone")
        api.post("/api/scan", json={}).raise_for_status()
        wait_until(lambda: api.get("/api/scan/status").json(), lambda s: not s["scanning"])
        page.reload()
        dialog = open_movie(page, "a.mp4")
        expect(dialog).to_contain_text("根目录离线")
        expect(button(page, "下一部")).to_be_disabled()
        dialog.get_by_label("备注", exact=True).fill("offline")
        url = f"/api/videos/{ids['a.mp4']}"
        with page.expect_response("**" + url + "/meta"):
            button(page, "保存标签和备注").click()
        assert api.get(url).json()["notes"] == "offline"


def test_filtered_natural_three_page_poll_at_3000(tmp_path, monkeypatch, record_testsuite_property):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    with player(tmp_path, ["base.mp4"]) as (page, api, ids):
        with database() as db:
            db.executemany(
                """INSERT INTO videos(root_id,filename,rel_path,folder_rel_path,ext,file_identity,
                   size_bytes,mtime,thumb_status,rating,duration_sec,width,height)
                   VALUES(1,?1,?1,'','.mp4',?1,100,2,'failed',?2,?3,1920,1080)""",
                [(f"第{n}集.mp4", n % 5 + 1, n % 60) for n in range(2999, 0, -1)],
            )
            db.execute("INSERT INTO tags(name,key) VALUES('剧集','剧集')")
            db.execute("INSERT INTO video_tags SELECT id,1 FROM videos WHERE rating IS NOT NULL")
        query = dict(tags="剧集", min_rating=4, resolution="1080p", min_duration=10, sort="name")
        expected = [f"第{n}集.mp4" for n in range(1, 3000) if n % 5 >= 3 and n % 60 >= 10]
        start = time.perf_counter()
        pages = [api.get("/api/videos", params={**query, "page": i}).json() for i in (1, 2, 3)]
        record_testsuite_property("filtered_three_pages_seconds", round(time.perf_counter() - start, 4))
        assert all(p["total"] == len(expected) for p in pages)
        assert [v["filename"] for p in pages for v in p["items"]] == expected[:144]
        page.reload()
        button(page, "剧集").first.click()
        page.locator("#filter-toggle").click()
        page.locator("[name=min_rating]").select_option("4")
        page.locator("[name=resolution]").select_option("1080p")
        page.locator("[name=min_duration]").fill("10")
        page.locator("[name=min_duration]").blur()
        button(page, "完成").click()
        expect(page.locator("#count")).to_have_text(f"{len(expected)} 部影片")
        for n in (96, 144):
            button(page, "加载更多").click()
            expect(page.locator(".filename")).to_have_count(n)
        assert page.locator(".filename").all_text_contents() == expected[:144]
        # A second client changes membership. Trigger a real status poll and time
        # the three-page refresh up to publication of the replacement last card.
        start = time.perf_counter()
        api.patch(f"/api/videos/{pages[0]['items'][0]['id']}/meta", json={"rating": 1}).raise_for_status()
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function(
            "s=>document.querySelectorAll('.filename')[143]?.textContent===s", arg=expected[144]
        )
        record_testsuite_property("three_page_poll_seconds", round(time.perf_counter() - start, 4))
        assert page.locator(".filename").all_text_contents() == expected[1:145]
        expect(page.locator("#stats")).to_contain_text("全库 3000 部")
