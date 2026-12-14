"""Responsive and desktop coverage; mobile viewport tests run on desktop browsers."""
import httpx
import pytest
from playwright.sync_api import sync_playwright,expect
from live import live_server,sample


def test_library_retries_failed_first_refresh(tmp_path):
    with live_server(tmp_path / "data") as url, sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.route("**/api/folders/tree", lambda route: route.abort(), times=1)
        page.goto(url)
        expect(page.locator("#stats")).to_contain_text("全库 0 部", timeout=10000)
        expect(page.locator("#cards .empty")).to_be_visible()
        browser.close()


@pytest.mark.parametrize("channel,width",[("chrome",767),("msedge",768)])
def test_manage_in_browser(tmp_path,channel,width):
    root=tmp_path/"films"
    root.mkdir()
    sample(root/"first.mp4",3)
    with live_server(tmp_path/"data") as url,sync_playwright() as p:
        browser=p.chromium.launch(channel=channel)
        ctx=browser.new_context(viewport={"width":width,"height":880})
        page=ctx.new_page()
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.on("dialog",lambda d:d.accept())
        page.goto(url)
        page.locator("#extra" if width < 768 else "#share").click()
        expect(page.get_by_label("共享地址")).to_be_visible()
        page.get_by_role("button",name="二维码",exact=True).click()
        expect(page.locator("dialog img")).to_be_visible()
        page.get_by_role("button",name="关闭",exact=True).click()
        if width<768:
            expect(page.locator("aside")).to_be_hidden()
            page.locator("#directories").click()
            expect(page.locator("aside")).to_be_visible()
            page.get_by_text("关闭文件夹",exact=True).click()
        else:
            expect(page.locator("aside")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.get_by_role("button",name="设置",exact=True).click()
        page.locator("#roots h2 button").click()
        page.get_by_label("主机目录绝对路径").fill(str(root))
        page.get_by_role("button",name="添加根目录").click()
        expect(page.locator("#roots .row")).to_contain_text("films")
        page.locator('[aria-controls="security"]').click()
        page.get_by_label("设置访问密码",exact=True).fill("qa-password")
        page.get_by_role("button",name="启用密码").click()
        expect(page.get_by_role("button",name="退出登录")).to_be_visible()
        assert httpx.get(url+"/api/stats").status_code==401
        page.get_by_role("button",name="退出登录").click()
        # Wait for the login form rather than matching the previous settings pane during logout.
        page.locator("#login").get_by_label("访问密码", exact=True).fill("qa-password")
        page.get_by_role("button",name="登录",exact=True).click()
        page.get_by_role("button",name="播放 first.mp4",exact=True).click()
        page.wait_for_function("document.querySelector('video')?.videoWidth>0")
        page.get_by_role("button",name="移入回收站").click()
        page.get_by_role("button",name="设置",exact=True).click()
        page.get_by_role("button",name="移除",exact=True).click()
        expect(page.locator("#roots .row")).to_have_count(0)
        page.locator("#back").click()
        if width < 768:
            page.locator("#directories").click()
        page.get_by_role("button",name="回收站",exact=True).click()
        expect(page.get_by_text("根目录已移除",exact=False)).to_be_visible()
        page.get_by_role("button",name="一键还原").click()
        expect(page.get_by_text("回收站为空")).to_be_visible()
        assert (root/"first.mp4").is_file()
        assert not errors
        browser.close()
