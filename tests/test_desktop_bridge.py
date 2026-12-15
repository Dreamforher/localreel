import json
import webbrowser
from unittest.mock import MagicMock, Mock

from playwright.sync_api import expect, sync_playwright

import run
from live import live_server


def test_no_browser(monkeypatch):
    monkeypatch.setenv("RASBORA_NO_BROWSER", "1")
    monkeypatch.delenv("RASBORA_DESKTOP_PIPE", raising=False)
    monkeypatch.setenv("APP_PORT", "54321")
    opened = Mock()
    for method in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, method, opened)
    server = Mock()
    monkeypatch.setattr(run.uvicorn.Server, "run", server)
    monkeypatch.setattr(run.socket, "socket", MagicMock())
    run.main()
    server.assert_called_once()
    opened.assert_not_called()


def test_parent_pipe_error_requests_exit(monkeypatch):
    monkeypatch.setenv("RASBORA_NO_BROWSER", "1")
    monkeypatch.setenv("RASBORA_DESKTOP_PIPE", "1")
    monkeypatch.setattr(run.socket, "socket", MagicMock())
    monkeypatch.setattr(run.sys, "stdin", MagicMock())
    monkeypatch.setattr(run.os, "read", Mock(side_effect=OSError("broken pipe")))
    server = Mock(should_exit=False)
    monkeypatch.setattr(run.uvicorn, "Server", Mock(return_value=server))
    thread = Mock()
    monkeypatch.setattr(run, "Thread", thread)
    run.main()
    thread.call_args.kwargs["target"]()
    assert server.should_exit


def test_pick_folder_error_preserves_manual_input(tmp_path):
    with live_server(tmp_path / "data") as url, sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.add_init_script("""
            window.__TAURI__ = { core: { invoke: async name => {
              if (name !== 'pick_folder') return false;
              if (window.cancelled) return null;
              throw Error('picker unavailable');
            }}};
        """)
        page.goto(url)
        page.locator("#cards .empty button").click()
        expect(page.locator("#toast")).to_contain_text("picker unavailable")
        expect(page.get_by_label("主机目录绝对路径")).to_be_editable()
        assert page.evaluate("""async () => {
          window.cancelled = true;
          return (await import('/assets/js/desktop.js')).pickFolder();
        }""") is None
        browser.close()


def test_desktop_and_browser(tmp_path):
    folder = tmp_path / "电影"
    folder.mkdir()
    with live_server(tmp_path / "data") as url, sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.goto(url)
        page.locator("#cards .empty button").click()
        expect(page.get_by_label("主机目录绝对路径")).to_be_visible()
        expect(page.get_by_label("开机自启动")).to_have_count(0)
        assert page.evaluate("""async () => {
            const d = await import('/assets/js/desktop.js');
            return [await d.pickFolder(), await d.getAutostart(), await d.setAutostart(true)];
        }""") == [None, False, False]
        page.add_init_script("""
            window.enabled = true;
            window.__TAURI__ = {core: {invoke: async (name, args) => {
                if (name === 'pick_folder') return %s;
                if (name === 'get_autostart') return window.enabled;
                if (name === 'set_autostart') return window.enabled = args.enabled;
                throw Error(name);
            }}};
        """ % json.dumps(str(folder)))
        page.reload()
        page.locator("#cards .empty button").click()
        expect(page.get_by_label("主机目录绝对路径")).to_have_value(str(folder))
        alias = page.get_by_label("别名（可选）")
        expect(alias).to_be_focused()
        alias.fill("周末电影")
        page.get_by_role("dialog").get_by_role("button", name="添加根目录").click()
        expect(page.locator(".root-path")).to_have_text(str(folder))
        page.locator('[aria-controls="appearance"]').click()
        toggle = page.get_by_label("开机自启动")
        expect(toggle).to_be_checked()
        toggle.click()
        page.wait_for_function("window.enabled === false")
        expect(toggle).not_to_be_checked()
        browser.close()
