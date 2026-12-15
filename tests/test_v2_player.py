"""Offline subtitle and cinema acceptance with disposable media."""
from pathlib import Path

from playwright.sync_api import expect

from test_aesthetic_polish import check_surface, offline_page
from test_catalog import add, items
from test_phase10_ui import browser_library, button


SRT = "1\r\n00:00:01,000 --> 00:00:04,500\r\n电影, 字幕\r\n"
VTT = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:04.500\n电影, 字幕\n"


def test_subtitle_listing_conversion_and_auth(client, tmp_path):
    folder = tmp_path / "movies"
    folder.mkdir()
    (folder / "Movie.mp4").touch()
    for name, encoding in [("movie.srt", "utf-8-sig"), ("Movie.中文.SRT", "gb18030"), ("movie.zh.srt", "utf8")]:
        (folder / name).write_bytes(SRT.encode(encoding))
    (folder / "movie.en.vtt").write_bytes(VTT.encode())
    (folder / "Movie..en.srt").write_bytes(SRT.encode())
    for bad in ("movie2.srt", "movie.ass", "other.vtt"):
        (folder / bad).touch()
    (folder / "movie.folder.srt").mkdir()
    with (folder / "movie.large.srt").open("wb") as f:
        f.truncate(5 * 1024**2 + 1)
    add(client, folder)
    path = f"/api/videos/{items(client)[0]['id']}/subtitles"
    tracks = client.get(path).json()
    assert tracks[0]["name"] == "movie.srt"
    assert {(t["label"], t["format"]) for t in tracks} == {
        ("默认", "srt"), ("中文", "srt"), ("zh", "srt"), ("en", "vtt"), (".en", "srt")}
    for track in tracks:
        response = client.get(track["url"])
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/vtt; charset=utf-8"
        assert response.headers["cache-control"] == "private, no-cache, max-age=0"
        assert "Cookie" in response.headers["vary"]
        assert response.content == VTT.encode()
    for name in ("other.vtt", "movie2.srt", "movie..srt", "movie.large.srt",
                 "%2e%2e%2fmovie.srt", "movie.%5Coutside.srt", "movie.%2Foutside.srt"):
        assert client.get(path + "/" + name).status_code in (400, 404)
    client.post("/api/settings/password", json={"password": "local-test"}).raise_for_status()
    client.cookies.clear()
    assert client.get(path).status_code == client.get(tracks[0]["url"]).status_code == 401


def test_utf16_loose_timing_and_casefolded_subtitle_labels(client, tmp_path):
    folder = tmp_path / "movies"
    folder.mkdir()
    srt = "1\r\n \t0:01:23,5-->0:01:25.78\r\n第一行, 字幕\r\n\r\n2\r\n100:01:01.120 --> 100:01:02,1\r\n第二行\r\n"
    vtt = "WEBVTT\n\n1\n00:01:23.500 --> 00:01:25.780\n第一行, 字幕\n\n2\n100:01:01.120 --> 100:01:02.100\n第二行\n"
    cases = {
        "Wait..What.mp4": ("Wait..What.srt", "默认", "utf-16-le"),
        "Straße.mp4": ("STRASSE.简中.zh.srt", "简中.zh", "utf-16-be"),
        "Ab.STRASSE.mp4": ("Ab.Straße.EN.vtt", "EN", "utf-16-le"),
    }
    for movie, (name, _, encoding) in cases.items():
        (folder / movie).touch()
        content = vtt if name.endswith(".vtt") else srt
        (folder / name).write_bytes(("\ufeff" + content).encode(encoding))
    add(client, folder)
    videos = items(client)
    assert len(videos) == len(cases)
    for video in videos:
        name, label, _ = cases[video["filename"]]
        track, = client.get(f"/api/videos/{video['id']}/subtitles").json()
        assert (track["name"], track["label"]) == (name, label)
        assert client.get(track["url"]).content == vtt.encode()


def test_subtitle_link_offline_and_media_identity(client, tmp_path, monkeypatch):
    folder = tmp_path / "movies"
    folder.mkdir()
    film = folder / "a.mp4"
    film.touch()
    add(client, folder)
    path = f"/api/videos/{items(client)[0]['id']}/subtitles"
    outside = tmp_path / "outside.srt"
    outside.write_text("private", encoding="utf8")
    link = folder / "a.srt"
    with monkeypatch.context() as patch:
        try:
            link.symlink_to(outside)
        except OSError:
            # Windows may require developer mode to create a symlink.
            link.touch()
            original = Path.is_symlink
            patch.setattr(Path, "is_symlink", lambda p: p == link or original(p))
        assert client.get(path).json() == []
        assert client.get(path + "/a.srt").status_code in (400, 404)
    link.unlink()
    link.write_bytes(SRT.encode())
    assert len(client.get(path).json()) == 1
    film.rename(folder / "old.mp4")
    film.touch()
    assert client.get(path).json() == []
    assert client.get(path + "/a.srt").status_code == 409
    folder.rename(tmp_path / "gone")
    assert client.get(path).json() == []


def open_paused(page, name="B.mp4"):
    button(page, "播放 " + name).click()
    page.wait_for_function("document.querySelector('video')?.currentTime > .05")
    movie = page.locator("video")
    movie.evaluate("v => {v.pause(); v.currentTime = 2}")
    page.wait_for_function("!document.querySelector('video').seeking")
    return movie


def test_native_fullscreen_hit_target_and_escape(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        open_paused(page)
        player = page.locator("dialog.player[open]")
        expect(player).to_have_attribute("aria-modal", "true")
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            button(player, "全屏").click()
            expect(page.locator("html:fullscreen")).to_have_count(1)
            assert player.evaluate("d => d.contains(document.elementFromPoint(innerWidth/2, innerHeight/2))")
            page.keyboard.press("Escape")
            expect(page.locator("html:fullscreen")).to_have_count(0)
            expect(player).to_be_visible()
        button(player, "关闭").click()
        expect(page.locator("body > [inert]")).to_have_count(0)


def test_fullscreen_geometry_layers_and_draft(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch, show_scrollbars=True) as (page, api):
        external = offline_page(page, api)
        movie = open_paused(page)
        player = page.locator("dialog.player")
        notes = player.get_by_label("备注", exact=True)
        notes.fill("保留草稿")
        button(player, "影院宽屏").click()
        expect(player.locator(".player-info")).to_be_hidden()
        close = player.locator(".close")
        prompts = []
        page.on("dialog", lambda dialog: prompts.append(dialog.message))
        for mode in ("网页全屏", "全屏"):
            button(player, mode).click()
            expect(close).to_have_text("退出全屏")
            expect(close).to_have_accessible_name("退出全屏")
            assert page.evaluate("document.fullscreenElement === document.documentElement") == (mode == "全屏")
            for width, height in ((390, 844), (768, 844), (1024, 844), (1440, 900), (390, 360), (1024, 400)):
                page.set_viewport_size({"width": width, "height": height})
                for theme in ("light", "dark"):
                    page.evaluate("t => document.documentElement.dataset.theme=t", theme)
                    check_surface(page, "dialog.player")
                    assert player.evaluate("""d => {
                        const style = n => getComputedStyle(n);
                        return innerWidth === document.documentElement.clientWidth &&
                          style(document.documentElement).scrollbarGutter === 'auto' &&
                          [d, ...d.querySelectorAll('.screen,.video-stage')].every(n => {
                            const r = n.getBoundingClientRect();
                            return r.x === 0 && r.y === 0 && r.width === innerWidth && r.height === innerHeight &&
                              n.offsetWidth === n.clientWidth && n.offsetHeight === n.clientHeight &&
                              n.scrollHeight <= n.clientHeight && n.scrollWidth <= n.clientWidth;
                          }) &&
                          [...d.querySelectorAll('.bar,.player-tools')].every(n =>
                            style(n).position === 'absolute' && style(n).borderTopWidth === '0px' &&
                            style(n).backgroundImage.includes('linear-gradient')) &&
                          [d, ...d.querySelectorAll('*')].every(n => style(n).backdropFilter === 'none');
                    }"""), (mode, width, height)
                    expect(movie).to_have_css("border-radius", "0px")
            button(player, "字幕").click()
            close.click()
            expect(player.locator(".player-menu:visible")).to_have_count(0)
            expect(close).to_have_text("退出全屏")
            page.keyboard.press("?")
            expect(player.locator(".player-menu:visible")).to_have_count(1)
            page.keyboard.press("Escape")
            expect(close).to_have_text("退出全屏")
            close.click()
            expect(close).to_have_text("关闭")
            expect(button(player, "展开资料栏")).to_be_visible()
            expect(notes).to_have_value("保留草稿")
            expect(movie).to_have_css("border-radius", "6px")
            expect(page.locator("html")).to_have_css("scrollbar-gutter", "auto")
            button(player, mode).click()
            expect(close).to_have_text("退出全屏")
            page.keyboard.press("Escape")
            expect(close).to_have_text("关闭")
            expect(button(player, "展开资料栏")).to_be_visible()
            assert movie.evaluate("v => v.paused && v.currentTime === 2")
            expect(notes).to_have_value("保留草稿")
        assert not prompts
        page.keyboard.press("Escape")
        expect(player).to_have_count(0)
        assert len(prompts) == 1 and "尚未保存" in prompts[0]
        assert not external


def test_fullscreen_idle_wake_queue_and_denied_permission(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        player = page.locator("dialog.player")
        movie = open_paused(page, "A-1.mp4")
        button(player, "全屏").click()
        expect(page.locator("html:fullscreen")).to_have_count(1)
        button(player, "下一部").click()
        expect(player).to_have_attribute("aria-label", "B.mp4")
        expect(page.locator("html:fullscreen")).to_have_count(1)
        expect(player.locator(".close")).to_have_accessible_name("退出全屏")
        page.wait_for_function("document.querySelector('video')?.currentTime > .05")
        bar = player.locator(".bar")
        tools = player.locator(".player-tools")
        for mode in ("true-full", "web-full"):
            if mode == "web-full":
                # Simulate a browser-owned Escape followed by a cancel from the same gesture.
                page.evaluate("document.exitFullscreen()")
                expect(player.locator(".close")).to_have_text("关闭")
                player.dispatch_event("cancel", {"cancelable": True})
                expect(player).to_be_visible()
                page.evaluate("""() => {
                    document.documentElement.requestFullscreen = async () => {
                        throw new DOMException('denied', 'NotAllowedError');
                    };
                }""")
                button(player, "全屏").click()
                movie.evaluate("v => { v.currentTime = 1; return v.play(); }")
            expect(page.locator("dialog." + mode)).to_be_visible()
            page.mouse.move(480, 300)
            page.wait_for_timeout(2150)
            expect(bar).to_have_css("opacity", "1")
            for hud in (bar, tools):
                expect(hud).to_have_css("opacity", "0", timeout=1500)
                expect(hud).to_have_css("pointer-events", "none")
            expect(movie).to_have_css("cursor", "none")
            page.mouse.move(490, 310)
            for hud in (bar, tools):
                expect(hud).to_have_css("opacity", "1")
            movie.evaluate("v => v.pause()")
        assert not external


def test_progress_retries_registration_after_failed_start(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        reports = []

        def intercept(route):
            reports.append(route.request.post_data_json)
            if len(reports) == 1:
                route.fulfill(status=503, json={"detail": "首次上报失败"})
            else:
                route.continue_()

        page.route("**/api/videos/*/progress", intercept)
        button(page, "播放 B.mp4").click()
        expect(page.locator("#toast")).to_have_text("首次上报失败")
        with page.expect_response(lambda response: response.url.endswith("/progress") and
                                  not response.request.post_data_json.get("started")) as saved:
            page.locator("video").evaluate("v => v.pause()")
        assert saved.value.ok
        assert len(reports) == 3 and reports[0] == reports[1]
        assert reports[0]["play_generation"] == 0
        assert reports[0]["started"] and reports[2]["session"] == reports[0]["session"]
        assert reports[2]["seq"] > 0


def test_random_end_action_and_mobile_player_menu(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        player = page.locator("dialog.player")
        for action, reason in (("loop", "单曲循环"), ("stop", "停在结尾"), ("next", None)):
            page.evaluate("value => localStorage.setItem('endAction', value)", action)
            page.locator("#random").click()
            check = player.locator(".queue-tools input[type=checkbox]")
            if reason:
                expect(check).to_be_disabled()
                expect(check).not_to_be_checked()
                expect(player.locator(".queue-tools label")).to_contain_text(reason)
            else:
                expect(check).to_be_enabled()
                expect(check).to_be_checked()
            button(player, "关闭").click()
            expect(player).to_have_count(0)
        page.set_viewport_size({"width": 390, "height": 520})
        open_paused(page)
        button(player, "播放工具").click()
        button(player, "画面调节").click()
        menu = player.locator(".player-menu:visible")
        expect(menu).to_be_visible()
        assert menu.bounding_box()["y"] >= 8
        menu.evaluate("n => {n.scrollTop = 20; n.dispatchEvent(new Event('scroll', {bubbles: true}))}")
        expect(menu).to_be_visible()
        player.evaluate("d => {d.scrollTop += d.scrollTop ? -10 : 10}")
        expect(menu).to_have_count(0)


def test_controls_settings_timeline_and_keys(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        button(page, "设置").click()
        page.locator('[aria-controls="playback"]').click()
        settings = page.locator("#playback")
        settings.locator('[data-setting=seekStep]').select_option("3")
        settings.locator('[data-setting=volumeStep]').select_option("10")
        settings.locator('[data-setting=rememberRate]').check()
        settings.locator('[data-setting=autoResume]').uncheck()
        expect(page.locator("#autoResume")).not_to_be_checked()
        for width in (390, 768, 1024, 1440):
            page.set_viewport_size({"width": width, "height": 844})
            check_surface(page, "#center")
            heights = settings.locator(".setting-row label:has(.switch)").evaluate_all(
                "labels => labels.map(label => label.getBoundingClientRect().height)")
            assert heights and min(heights) >= (44 if width == 390 else 40)
        page.locator("#back").click()
        movie = open_paused(page)
        player = page.locator("dialog.player")
        osd = player.locator(".player-osd")
        assert not movie.evaluate("v => v.controls")
        button(player, "+3s").click()
        expect(osd).to_contain_text("快进 3 秒")
        assert movie.evaluate("v => v.currentTime") == 5
        page.keyboard.press("ArrowLeft")
        assert movie.evaluate("v => v.currentTime") == 2
        page.keyboard.press("ArrowRight")
        assert movie.evaluate("v => v.currentTime") == 5
        page.keyboard.press("Shift+ArrowLeft")
        assert movie.evaluate("v => v.currentTime") == 0
        page.keyboard.press("5")
        assert movie.evaluate("v => Math.abs(v.currentTime - v.duration/2) < .01")
        page.keyboard.press(".")
        assert movie.evaluate("v => v.currentTime > v.duration/2")
        button(player, "播放倍速").click()
        button(player, "1.5x").click()
        page.keyboard.press("Escape")
        page.keyboard.press("c")
        assert movie.evaluate("v => v.playbackRate") == 1.6
        page.keyboard.press("2")
        before = movie.evaluate("v => v.currentTime")
        page.keyboard.down("ArrowRight")
        page.wait_for_timeout(450)
        page.keyboard.down("ArrowRight")
        assert movie.evaluate("v => v.paused && v.playbackRate === 1.6")
        expect(osd).to_contain_text("快进 3 秒")
        page.keyboard.up("ArrowRight")
        assert abs(movie.evaluate("v => v.currentTime") - before - 3) < .01
        movie.evaluate("v => v.play()")
        page.keyboard.down("ArrowRight")
        page.wait_for_function("document.querySelector('video').playbackRate === 2", timeout=2500)
        page.keyboard.up("ArrowRight")
        assert movie.evaluate("v => v.playbackRate") == 1.6
        movie.evaluate("v => v.pause()")
        page.keyboard.press("2")
        page.keyboard.press("[")
        page.keyboard.press("4")
        page.keyboard.press("]")
        expect(osd).to_contain_text("循环中")
        expect(player.locator(".loop-region")).to_be_visible()
        assert movie.evaluate("v => Math.abs(v.currentTime - v.duration*.2)<.01")
        page.keyboard.press("\\")
        expect(player.locator(".loop-region")).to_be_hidden()
        page.keyboard.press("p")
        expect(player.locator(".markers i")).to_have_count(1)
        expect(osd).to_contain_text("已添加书签")
        movie.hover()
        page.mouse.wheel(0, 100)
        expect(osd).to_have_text("音量 90%")
        page.keyboard.press("?")
        expect(player.locator('.player-menu[aria-label="快捷键速查"]')).to_be_visible()
        page.keyboard.press("?")
        button(player, "关闭").click()
        button(page, "设置").click()
        page.locator('[aria-controls="playback"]').click()
        settings.locator('[data-setting=wheel]').select_option("seek")
        page.locator("#back").click()
        page.reload()
        movie = open_paused(page)
        assert movie.evaluate("v => v.playbackRate === 1.6 && v.volume === .9")
        movie.hover()
        page.mouse.wheel(0, -100)
        expect(osd).to_contain_text("快进 3 秒")
        button(player, "播放工具").click()
        player.locator(".bookmarks button").first.click()
        assert movie.evaluate("v => Math.abs(v.currentTime - v.duration*.2) < .01")
        player.locator(".bookmarks button").last.click()
        expect(player.locator(".markers i")).to_have_count(0)
        assert not external


def test_local_utf16_captions_refresh_while_paused(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        movie = open_paused(page)
        player = page.locator("dialog.player")
        button(player, "字幕").click()
        caption = player.locator(".captions")
        upload = player.locator('input[type=file]')
        for encoding in ("utf-16-le", "utf-16-be"):
            text = f"\ufeff1\r\n \t0:00:00,1-->0:00:00.25\r\n开头\r\n\r\n2\r\n 0:00:01.8-->0:00:02,25\r\n本地 {encoding}\r\n"
            upload.set_input_files({"name": encoding + ".srt", "mimeType": "text/plain", "buffer": text.encode(encoding)})
            expect(caption).to_have_text("本地 " + encoding)
            assert movie.evaluate("v => v.paused && v.textTracks[0].cues[1].startTime === 1.8")
            # Inspect in the same task, before any async cuechange event.
            assert button(player, "−0.5s").evaluate("""b => {
                b.click();
                const [first, second] = document.querySelector('video').textTracks[0].cues;
                return first.startTime === 0 && first.endTime === 0 && second.endTime === 1.75 &&
                  document.querySelector('.captions').textContent === '';
            }""")
            assert button(player, "归零").evaluate("""b => {
                b.click();
                return document.querySelector('.captions').textContent;
            }""") == "本地 " + encoding
        movie.evaluate("""v => {
            const track = v.querySelector('track');
            Object.defineProperty(track.track, 'cues', {value: null});
            track.onload();
        }""")
        expect(caption).to_be_empty()


def test_captions_picture_and_offline_hud(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        (tmp_path / "films/Album/B.zh.srt").write_bytes(SRT.encode("gb18030"))
        external = offline_page(page, api)
        movie = open_paused(page)
        player = page.locator("dialog.player")
        caption = player.locator(".captions")
        expect(caption).to_have_text("电影, 字幕")
        button(player, "字幕").click()
        button(player, "+0.5s").click()
        assert movie.evaluate("v => v.textTracks[0].cues[0].startTime") == 1.5
        button(player, "归零").click()
        button(player, "高").click()
        button(player, "大").click()
        expect(caption).to_have_attribute("data-position", "high")
        expect(caption).to_have_attribute("data-size", "large")
        page.keyboard.press("v")
        expect(caption).to_be_empty()
        player.locator('input[type=file]').set_input_files({
            "name": "local.srt", "mimeType": "text/plain", "buffer": SRT.replace("电影", "本地").encode(),
        })
        expect(caption).to_have_text("本地, 字幕")
        page.keyboard.press("Escape")
        button(player, "播放工具").click()
        button(player, "画面调节").click()
        button(player, "4:3").click()
        assert movie.evaluate("v => Math.abs(v.clientWidth/v.clientHeight - 4/3)<.01")
        page.keyboard.press("r")
        button(player, "水平镜像").click()
        assert movie.evaluate("v => v.style.transform.includes('rotate(90deg)') && v.style.transform.includes('scaleX(-1)')")
        player.get_by_role("slider", name="亮度").press("ArrowRight")
        assert movie.evaluate("v => v.style.filter.includes('brightness(101%)')")
        button(player, "复位滤镜").click()
        expect(caption).to_have_text("本地, 字幕")
        page.keyboard.press("Escape")
        for width in (1440, 1024, 768, 390):
            page.set_viewport_size({"width": width, "height": 844})
            for theme in ("light", "dark"):
                page.evaluate("t => document.documentElement.dataset.theme=t", theme)
                check_surface(page, "dialog.player")
                assert player.evaluate("d => getComputedStyle(d, '::backdrop').backdropFilter") == "none"
                issues = player.evaluate("""d => [d,...d.querySelectorAll(':not(track)')]
                    .filter(n => getComputedStyle(n).backdropFilter !== 'none')
                    .map(n => [n.nodeName,n.className,getComputedStyle(n).backdropFilter])""")
                assert not issues, issues
        button(player, "播放工具").click()
        page.evaluate("""() => {
            const original = window.setTimeout;
            window.timerDelays = [];
            window.setTimeout = (fn, delay, ...args) => {
                window.timerDelays.push(delay);
                return original(fn, delay, ...args);
            };
        }""")
        with page.expect_download() as download:
            button(player, "当前帧截图 PNG").click()
        assert download.value.path().read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        assert 15000 in page.evaluate("window.timerDelays")
        page.evaluate("HTMLCanvasElement.prototype.getContext = () => null")
        button(player, "当前帧截图 PNG").click()
        expect(page.locator("#toast")).to_have_text("当前帧截图失败")
        assert not external


def test_seek_gestures_editor_shortcuts_and_queue(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, _):
        movie = open_paused(page, "A-1.mp4")
        dialog = page.locator("dialog.player")
        seek = dialog.get_by_role("slider", name="播放进度")
        for x in (1, seek.bounding_box()["width"] - 1):
            seek.hover(position={"x": x, "y": 12})
            assert dialog.locator(".time-preview").evaluate("""preview => {
                const r = preview.getBoundingClientRect(), rail = preview.parentNode.getBoundingClientRect();
                return r.left >= rail.left && r.right <= rail.right;
            }""")
        seek.hover(position={"x": seek.bounding_box()["width"] * .6, "y": 12})
        expect(dialog.locator(".time-preview")).to_have_text("0:07")
        seek.click()
        assert movie.evaluate("v => Math.abs(v.currentTime - v.duration/2) < .1")
        movie.evaluate("""v => {
            const tap = () => v.dispatchEvent(new PointerEvent('click', {
                pointerType:'touch', clientX:v.getBoundingClientRect().left+10, bubbles:true
            }));
            tap(); tap();
        }""")
        assert movie.evaluate("v => Math.abs(v.currentTime - 1) < .1")
        movie.evaluate("""v => {
            for (let i = 0; i < 2; i++) {
                v.dispatchEvent(new PointerEvent('pointerdown', {pointerType: 'touch', bubbles: true}));
                v.dispatchEvent(new MouseEvent('click', {clientX: v.getBoundingClientRect().right - 5, bubbles: true}));
            }
        }""")
        assert movie.evaluate("v => v.paused && Math.abs(v.currentTime - 6) < .1")
        notes = dialog.get_by_label("备注", exact=True)
        notes.fill("test")
        notes.press("k")
        assert movie.evaluate("v => v.paused")
        notes.fill("")
        button(dialog, "网页全屏").click()
        expect(dialog.locator(".player-info")).to_be_hidden()
        page.keyboard.press("Escape")
        expect(dialog.locator(".player-info")).to_be_visible()
        button(dialog, "网页全屏").press("Space")
        expect(dialog.locator(".player-info")).to_be_hidden()
        assert movie.evaluate("v => v.paused")
        page.keyboard.press("Escape")
        dialog.evaluate("d => d.focus()")
        page.keyboard.press("Space")
        page.wait_for_function("!document.querySelector('video').paused", timeout=3000)
        movie.evaluate("v => { v.currentTime = v.duration - .2; }")
        expect(dialog).to_have_attribute("aria-label", "B.mp4")
        button(dialog, "关闭").click()
        button(page, "设置").click()
        page.locator('[aria-controls=playback]').click()
        page.locator('[data-setting=endAction]').select_option("loop")
        page.locator("#back").click()
        movie = open_paused(page)
        movie.evaluate("v => {v.currentTime=v.duration-.2; return v.play()}")
        page.wait_for_function("document.querySelector('video').currentTime < 1", timeout=3000)
        assert movie.evaluate("v => !v.paused")


def test_delayed_first_registration_cannot_claim_newer_bookmark(client, tmp_path):
    films = tmp_path / "films"
    films.mkdir()
    (films / "sample.mp4").touch()
    add(client, films)
    path = f"/api/videos/{items(client)[0]['id']}"
    old = client.get(path).json()["play_generation"]
    for name, position in [("new", 71), ("late", 9)]:
        start = dict(session=name, started=True, seq=0, play_generation=old)
        client.post(path + "/progress", json=start).raise_for_status()
        client.post(path + "/progress", json=start).raise_for_status()
        report = dict(session=name, seq=1, position=position, duration=100, played=6)
        assert client.post(path + "/progress", json=report).json()["counted"]
    item = client.get(path).json()
    assert item["last_position_sec"] == 71 and item["play_count"] == 2
    assert item["play_generation"] == old + 1


def test_normal_geometry_transport_and_versioned_subtitles(tmp_path, monkeypatch):
    from backend.db import database

    with browser_library(tmp_path, monkeypatch, show_scrollbars=True) as (page, api):
        for language in ("en", "zh"):
            (tmp_path / f"films/Album/B.{language}.srt").write_text(SRT, encoding="utf-8")
        open_paused(page)
        player = page.locator("dialog.player")
        tools = player.locator(".player-tools")
        for theme, color in [("dark", "rgb(17, 20, 28)"), ("light", "rgb(238, 240, 246)")]:
            page.evaluate("t => document.documentElement.dataset.theme=t", theme)
            expect(player.locator(".player-info")).to_have_css("background-color", color)
            for selector in (".screen", ".video-stage"):
                expect(player.locator(selector)).to_have_css("background-color", "rgb(7, 9, 13)")
            for width in (390, 768, 1280):
                page.set_viewport_size({"width": width, "height": 820})
                assert player.evaluate("""d => {
                    const r = d.getBoundingClientRect();
                    return r.left === 0 && r.top === 0 && r.right === innerWidth && r.bottom === innerHeight;
                }""")
                for name in ("上一部", "下一部", "随机下一部"):
                    expect(button(tools, name)).to_be_visible()
                expect(button(tools, "单曲循环")).to_have_count(0)
        button(player, "播放工具").click()
        expect(button(player, "单曲循环")).to_be_visible()
        expect(button(player, "开关循环")).to_be_visible()
        page.keyboard.press("Escape")
        button(player, "字幕").click()
        button(player, "B.zh.srt").click()
        button(player, "+0.5s").click()
        page.keyboard.press("Escape")
        button(player, "关闭").click()
        open_paused(page)
        button(player, "字幕").click()
        expect(button(player, "B.zh.srt")).to_have_attribute("aria-pressed", "true")
        expect(player.locator(".player-menu:visible")).to_contain_text("+0.5s")
        page.wait_for_function("document.querySelector('video').textTracks[0]?.cues?.[0]?.startTime === 1.5")
        page.keyboard.press("Escape")
        button(player, "关闭").click()
        with database() as db:
            db.execute("UPDATE videos SET mtime=mtime+1 WHERE filename='B.mp4'")
        open_paused(page)
        button(player, "字幕").click()
        expect(button(player, "B.en.srt")).to_have_attribute("aria-pressed", "true")
        expect(player.locator(".player-menu:visible")).to_contain_text("0.0s")
        page.keyboard.press("Escape")
        button(tools, "随机下一部").click()
        expect(player).to_have_accessible_name("A-1.mp4")
