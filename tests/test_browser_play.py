import httpx
from playwright.sync_api import sync_playwright, expect
from live import live_server,sample


def test_desktop_player(tmp_path):
    root=tmp_path/"films"
    root.mkdir()
    sample(root/"demo.mp4")
    with live_server(tmp_path/"data") as url,sync_playwright() as p:
        browser=p.chromium.launch(channel="chrome",args=["--autoplay-policy=no-user-gesture-required"])
        page=browser.new_page()
        errors=[]
        page.on("pageerror",lambda e:errors.append(str(e)))
        page.goto(url)
        page.get_by_role("button",name="设置",exact=True).click()
        page.locator("#roots h2 button").click()
        page.get_by_label("主机目录绝对路径").fill(str(root))
        page.get_by_role("button",name="添加根目录").click()
        expect(page.locator("#roots .row")).to_be_visible()
        page.locator("#back").click()
        page.get_by_role("button",name="播放 demo.mp4",exact=True).click()
        page.wait_for_function("document.querySelector('video')?.currentTime>0.1")
        page.locator("video").evaluate("v=>{v.currentTime=8;}")
        page.wait_for_function("document.querySelector('video').currentTime>8.2")
        page.locator("video").evaluate("v=>v.pause()")
        page.get_by_role("button",name="关闭",exact=True).click()
        page.get_by_role("button",name="播放 demo.mp4",exact=True).click()
        expect(page.get_by_text("已从",exact=False)).to_be_visible()
        page.get_by_role("button",name="关闭",exact=True).click()
        assert httpx.get(url+"/api/stats").json()["total"]==1
        assert not errors
        browser.close()
