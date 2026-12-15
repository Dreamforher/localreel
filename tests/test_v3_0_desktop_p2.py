import json
from pathlib import Path

from playwright.sync_api import expect

from test_aesthetic_polish import offline_page, themes
from test_phase10_ui import browser_library, button


def test_bundle_and_loopback():
    root = Path(__file__).resolve().parents[1] / "src-tauri"
    config = json.loads((root / "tauri.conf.json").read_text("utf8"))
    assert config["version"] == "3.0.0"
    assert config["bundle"]["active"] is True
    assert config["bundle"]["targets"] == ["nsis"]
    for icon in config["bundle"]["icon"]:
        assert (root / icon).is_file()
    acl = json.loads((root / "capabilities/default.json").read_text("utf8"))
    assert set(acl["remote"]["urls"]) == {"http://127.0.0.1:*/*", "http://localhost:*/*"}
    assert "native-mpv" in acl["permissions"]


BRIDGE = """
window.__RASBORA_DESKTOP__ = true;
window.calls = [];
window.__TAURI__ = {core: {invoke: async (name, args) => {
  if (name === 'desktop_mpv_status') return {available: !!window.installed};
  if (name === 'desktop_mpv_play') window.calls.push(args);
  return false;
}}};
"""


def check_geometry(page):
    assert page.evaluate("""() => document.documentElement.scrollWidth <= innerWidth &&
      [...document.querySelectorAll('*')].every(n => getComputedStyle(n).backdropFilter === 'none') &&
      [...document.querySelectorAll('.setting-card, dialog, .screen')].every(n => n.scrollWidth <= n.clientWidth)
    """)


def test_desktop_preferences_and_handoff(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        assert page.evaluate("""async () => {
            const bridge = await import('/assets/js/desktop.js');
            return [await bridge.mpvStatus(), await bridge.mpvPlay({})];
        }""") == [{"available": False}] * 2
        page.set_default_timeout(6000)
        page.add_init_script(BRIDGE)
        external = offline_page(page, api)
        player = page.locator("dialog.player")
        toggle = page.get_by_label("首选原生 mpv 播放")
        for width, theme in themes(page):
            button(page, "设置").click()
            page.locator('[aria-controls="playback"]').click()
            expect(page.locator("#playback")).to_contain_text("MPV_PATH")
            expect(toggle).to_be_disabled()
            page.evaluate("window.installed = true")
            page.locator('[aria-controls="playback"]').click()
            expect(page.locator("#playback")).to_contain_text("mpv 可用")
            expect(toggle).to_be_enabled()
            check_geometry(page)
            page.locator("#back").click()
            button(page, "播放 A-1.mp4").click()
            page.wait_for_function("document.querySelector('video')?.readyState >= 2")
            player.locator("video").evaluate("v => { v.pause(); v.currentTime = 3.5; v.playbackRate = 1.5; }")
            button(player, "播放工具").click()
            check_geometry(page)
            playing = width == 1280 and theme == "light"
            if playing:
                player.locator("video").evaluate("v => v.play()")
            button(player, "用原生 mpv 播放").click()
            call = page.evaluate("calls.at(-1)")
            position = player.locator("video").evaluate("v => v.currentTime")
            assert call["start_sec"] == position and call["rate"] == 1.5
            assert position >= 3.5 if playing else position == 3.5
            assert Path(call["path"]) == tmp_path / "films" / "Album" / "A-1.mp4"
            assert call["title"] == "A-1.mp4"
            assert player.locator("video").evaluate("v => v.paused")
            button(player, "关闭").click()
            page.evaluate("window.installed = false")
        assert not external


def test_preferred_native_and_decode_failure(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.set_default_timeout(6000)
        page.add_init_script(BRIDGE + "window.installed = true;")
        external = offline_page(page, api)
        button(page, "设置").click()
        page.locator('[aria-controls="playback"]').click()
        page.get_by_label("首选原生 mpv 播放").check()
        page.locator("#back").click()
        button(page, "播放 A-1.mp4").click()
        page.wait_for_function("calls.length === 1")
        assert page.evaluate("calls[0].start_sec") == 5
        expect(page.locator("dialog.player")).to_have_count(0)
        page.evaluate("localStorage.removeItem('preferMpv')")
        page.route("**/stream", lambda route: route.fulfill(status=415))
        button(page, "播放 A-1.mp4").click()
        button(page.locator(".screen > p"), "用原生 mpv 播放").click()
        page.wait_for_function("calls.length === 2")
        assert not external
