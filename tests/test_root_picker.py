import subprocess

import pytest
from playwright.sync_api import expect, sync_playwright

from live import live_server
from test_catalog import items, ok, wait


def browse(client, path=""):
    return client.post("/api/roots/browse", json={"path": str(path)})


def test_browse_and_add(client, tmp_path):
    base = tmp_path / "browse"
    selected = base / "电影 合集"
    selected.mkdir(parents=True)
    (selected / "演示.mp4").touch()
    (base / ".trash").mkdir()
    (base / "file.txt").touch()
    drives = ok(browse(client))
    assert tmp_path.anchor in {entry["path"] for entry in drives["folders"]}
    current = ok(browse(client, base))
    assert current["parent"] == str(base.parent)
    assert current["folders"] == [{"name": selected.name, "path": str(selected)}]
    chosen = ok(browse(client, selected))
    assert not chosen["folders"]
    assert not ok(client.get("/api/roots"))
    body = {"path": chosen["path"], "storage_identity": chosen["storage_identity"]}
    selected.rename(tmp_path / "old")
    selected.mkdir()
    assert client.post("/api/roots", json=body).status_code == 409
    assert not ok(client.get("/api/roots"))
    selected.rmdir()
    (tmp_path / "old").rename(selected)
    ok(client.post("/api/roots", json=body))
    wait(client)
    assert [v["filename"] for v in items(client)] == ["演示.mp4"]


def test_picker_boundaries_and_auth(client, tmp_path):
    films = tmp_path / "films"
    films.mkdir()
    link = films / "shortcut"
    (films / ".trash").mkdir()
    subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(tmp_path)], check=True)
    assert not ok(browse(client, films))["folders"]
    for path in [link, films / ".trash", "relative", str(films) + "/../films", r"\\server\share", r"\\.\C:"]:
        assert browse(client, path).status_code == 400
        assert client.post("/api/roots", json={"path": str(path)}).status_code == 400
    assert browse(client, films / "gone").status_code == 404
    ok(client.post("/api/settings/password", json={"password": "qa-password"}))
    ok(client.post("/api/auth/logout"))
    assert browse(client).status_code == 401
    assert browse(client, tmp_path).status_code == 401


@pytest.mark.parametrize("width", [390, 1280])
def test_picker_in_browser(tmp_path, width):
    base = tmp_path / "媒体"
    target = base / "旅行 2026"
    target.mkdir(parents=True)
    (base / "其他").mkdir()
    (target / "样片.mp4").touch()
    with live_server(tmp_path / "data") as url, sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": width, "height": 844})
        page.goto(url)
        dialog = page.get_by_role("dialog", name="添加影片目录")
        page.locator("#cards .empty button").click()
        expect(dialog).to_be_visible()
        expect(dialog.get_by_label("主机目录绝对路径")).to_be_focused()
        dialog.get_by_role("button", name="取消", exact=True).click()
        expect(dialog).to_have_count(0)
        page.locator("#back").click()
        page.get_by_role("button", name="设置", exact=True).click()
        page.get_by_role("button", name="选择第一个主机影片文件夹").click()
        assert dialog.evaluate("d => d.matches(':modal') && d.scrollWidth <= d.clientWidth")
        path = dialog.get_by_label("主机目录绝对路径")
        choose = dialog.get_by_role("button", name="选择文件夹", exact=True)
        path.fill("relative")
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/roots")) as response:
            path.press("Enter")
        assert response.value.status == 400
        expect(path).to_have_value("relative")
        path.clear()
        choose.click(timeout=5000)
        picker = page.get_by_role("dialog", name="选择主机文件夹")
        expect(picker.get_by_role("button", name=tmp_path.anchor, exact=True)).to_be_visible()
        picker.get_by_role("button", name="取消", exact=True).click()
        expect(path).to_have_value("")
        if width == 390:
            choose.click()
            for part in reversed([base, *base.parents]):
                picker.get_by_role("button", name=part.name or part.anchor, exact=True).click()
        else:
            path.fill(str(base))
            choose.click()
        picker.get_by_role("button", name="旅行 2026").click()
        expect(picker.get_by_text("此文件夹下没有可选的子文件夹")).to_be_visible()
        picker.get_by_role("button", name="上一级").click()
        picker.get_by_label("筛选文件夹").fill("旅行")
        expect(picker.get_by_role("button", name="其他")).to_have_count(0)
        picker.get_by_role("button", name="旅行 2026").click()
        expect(picker.get_by_text(str(target), exact=True)).to_be_visible()
        assert picker.evaluate("el => el.scrollWidth <= el.clientWidth")
        picker.get_by_role("button", name="选择此文件夹").click()
        expect(path).to_have_value(str(target))
        dialog.get_by_label("别名（可选）").fill("假期")
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/roots")) as submitted:
            dialog.get_by_role("button", name="添加根目录").click()
        assert submitted.value.post_data_json["storage_identity"]
        expect(dialog).to_have_count(0)
        expect(page.locator("#roots").get_by_text("假期", exact=True)).to_be_visible()
        page.get_by_role("button", name="添加影片目录").click()
        expect(path).to_have_value("")
        path.fill(str(target))
        choose.click()
        picker.get_by_role("button", name="选择此文件夹").click()
        manual = tmp_path / "manual"
        manual.mkdir()
        path.fill(str(manual))
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/roots")) as edited:
            dialog.get_by_role("button", name="添加根目录").click()
        assert edited.value.post_data_json == {"path": str(manual), "name": ""}
        expect(dialog).to_have_count(0)
        expect(page.locator("#roots .root-card")).to_have_count(2)
        page.locator("#back").click()
        expect(page.get_by_role("button", name="样片.mp4", exact=True)).to_be_visible()
        browser.close()
