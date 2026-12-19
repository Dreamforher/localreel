import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import expect

from backend import db as storage, markers
from backend.db import database
from live import sample
from test_aesthetic_polish import offline_page
from test_catalog import add, items, ok, wait
from test_phase10_ui import browser_library, button
from test_v2_player import open_paused


def movie(client, tmp_path):
    folder = tmp_path / "films"
    folder.mkdir()
    sample(folder / "影片.mp4", 6)
    add(client, folder)
    return items(client)[0]["id"]


def test_v7_marker_migration(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    storage.initialize()
    with database() as db:
        db.execute("DROP TABLE video_markers")
        db.execute("PRAGMA user_version=7")
        db.execute("INSERT INTO settings VALUES('example','preserved')")

    def fail(db):
        migrate(db)
        raise RuntimeError("rollback")

    migrate = storage.migrate_v8
    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v8", fail)
        with pytest.raises(RuntimeError, match="rollback"):
            storage.initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert not db.execute("PRAGMA table_info(video_markers)").fetchall()
    storage.initialize()
    storage.initialize()
    with database() as db:
        assert db.execute("SELECT value FROM settings WHERE key='example'").fetchone()[0] == "preserved"
        assert db.execute("PRAGMA index_list(video_markers)").fetchall()


def test_markers(client, tmp_path):
    vid = movie(client, tmp_path)
    path = f"/api/videos/{vid}/markers"
    for payload in (dict(start_sec=-1), dict(title=" "), dict(end_sec=2), dict(end_sec=1)):
        assert client.post(path, json=dict(start_sec=2, title="测试") | payload).status_code == 422
    assert client.post("/api/videos/999/markers", json=dict(start_sec=1, title="X")).status_code == 404
    clip = ok(client.post(path, json=dict(start_sec=2, end_sec=4, title="Scene", note="开头", tag_name="Blue")))
    point = ok(client.post(path, json=dict(start_sec=1, title="点", tag_id=clip["tag_id"])))
    assert ok(client.get(path)) == [point, clip]
    wait(client, media=True)
    video = ok(client.get(f"/api/videos/{vid}"))
    fields = ("duration_sec", "cover_version", "thumb_status", "is_available", "root_name")
    for query in ("开头", "scene", "影片"):
        rows = ok(client.get("/api/markers", params=dict(q=query, tag="blue")))
        assert rows[-1] == dict(clip, filename="影片.mp4", **{key: video[key] for key in fields})
    assert not ok(client.get("/api/markers?tag=red"))
    url = f"/api/markers/{clip['id']}"
    assert client.patch(url, json=dict(start_sec=4)).status_code == 422
    updated = ok(client.patch(url, json=dict(title="新", note="说明", end_sec=None, tag_name="Red")))
    assert updated["tag_name"] == "Red" and updated["end_sec"] is None
    assert client.post(url + "/export").status_code == 422
    doc = ok(client.get("/api/backup/export-json"))
    old = ok(client.get("/api/backup/export-json?include_markers=false"))
    assert "markers" not in old["videos"][0]
    ok(client.delete(url))
    assert client.delete(url).status_code == 404
    ok(client.post("/api/backup/import-json", json=old))
    assert ok(client.get(path)) == [point]
    for _ in range(2):
        ok(client.post("/api/backup/import-json", json=doc))
    assert [m["title"] for m in ok(client.get(path))] == ["点", "新"]
    with database() as db:
        db.execute("DELETE FROM tags WHERE id=?", (point["tag_id"],))
        assert db.execute("SELECT tag_id FROM video_markers WHERE id=?", (point["id"],)).fetchone()[0] is None
        db.execute("DELETE FROM videos WHERE id=?", (vid,))
        assert not db.execute("SELECT * FROM video_markers").fetchall()


def test_stream_copy(client, tmp_path, monkeypatch):
    vid = movie(client, tmp_path)
    path = f"/api/videos/{vid}"
    body = dict(start_sec=1, end_sec=4, title="片段?")
    mid = ok(client.post(path + "/markers", json=body))["id"]
    first = ok(client.post(f"/api/markers/{mid}/export"))
    second = ok(client.post(path + "/export-clip", json=body))
    assert first["filename"] == "影片_0001-0004_片段_.mp4"
    assert second["filename"] != first["filename"]
    assert "关键帧" in first["keyframe_note"]
    assert len(ok(client.get("/api/exports"))) == 2
    for item in (first, second):
        file = tmp_path / "data" / "exports" / item["filename"]
        response = client.get(item["download_url"])
        assert response.content == file.read_bytes() and len(response.content) == item["size_bytes"] > 0
        assert "filename*=utf-8''" in response.headers["content-disposition"].lower()
        ok(client.delete(item["download_url"]))
        assert not file.exists()
    for bad in ("..%5C影片.mp4", "%2e%2e%2f影片.mp4", "CON.mp4"):
        for method in (client.get, client.delete):
            assert method("/api/exports/" + bad).status_code in (400, 404)
    for title in ("../x", "CON"):
        assert client.post(path + "/export-clip", json=dict(body, title=title)).status_code == 400

    def fail(cmd):
        assert cmd[cmd.index("-c") + 1] == "copy"
        Path(cmd[-1]).touch()
        raise subprocess.TimeoutExpired(cmd, 90)

    monkeypatch.setattr(markers.media, "tool", fail)
    assert client.post(path + "/export-clip", json=body).status_code == 504
    assert not list((tmp_path / "data/exports").iterdir())
    (tmp_path / "films/影片.mp4").unlink()
    assert client.post(path + "/export-clip", json=body).status_code == 409


def test_player_markers(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = offline_page(page, api)
        vid = next(v["id"] for v in items(api) if v["filename"] == "B.mp4")
        key = f"bookmarks:{vid}"
        page.evaluate("k => localStorage.setItem(k, '[1,1]')", key)
        open_paused(page)
        player = page.locator("dialog.player")
        dots = player.locator(".markers i")
        expect(dots).to_have_count(1)
        assert page.evaluate("k => localStorage.getItem(k)", key) is None
        button(player, "播放工具").click()
        form = player.locator(".marker-editor")
        button(player, "添加时间书签").click()
        form.get_by_label("标题").fill("命名点")
        form.get_by_label("备注").fill("旁白")
        form.get_by_label("标签").fill("收藏")
        button(form, "保存标记").click()
        expect(dots).to_have_count(2)
        button(player, "设 A 点").click()
        page.locator("video").evaluate("v => v.currentTime = 5")
        button(player, "设 B 点").click()
        button(player, "保存 A-B 片段").click()
        form.get_by_label("标题").fill("精彩片段")
        button(form, "保存标记").click()
        expect(dots).to_have_count(3)
        page.reload()
        open_paused(page)
        expect(dots).to_have_count(3)
        rows = ok(api.get(f"/api/videos/{vid}/markers"))
        assert rows[1]["tag_name"] == "收藏" and rows[2]["end_sec"] == 5
        for width in (390, 768, 1280):
            page.set_viewport_size(dict(width=width, height=844))
            page.wait_for_timeout(100)
            button(player, "播放工具").click()
            panel = player.locator('.player-menu[aria-label="播放工具"]')
            expect(panel).to_contain_text("精彩片段")
            assert panel.evaluate("p => p.scrollWidth <= p.clientWidth && document.body.scrollWidth <= innerWidth")
            if width != 1280:
                button(player, "播放工具").click()
        button(player, "编辑").last.click()
        form.get_by_label("开始秒").fill("3")
        form.get_by_label("结束秒").fill("6")
        with page.expect_response("**/api/videos/*/markers"):
            button(form, "保存标记").click()
        jump = player.locator(".marker-jump").last
        expect(jump).to_contain_text("0:03 – 0:06")
        jump.click()
        page.wait_for_function("!document.querySelector('video').paused && document.querySelector('video').currentTime >= 3")
        button(player, "无损导出").click()
        link = player.locator(".clip-files a")
        expect(link).to_contain_text("精彩片段")
        with page.expect_download() as download:
            link.click()
        assert download.value.path().stat().st_size > 0
        button(player, "删除切片").click()
        expect(link).to_have_count(0)
        assert not external
