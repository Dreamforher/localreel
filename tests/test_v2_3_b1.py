import hashlib

from fastapi.testclient import TestClient
from playwright.sync_api import expect

from backend import uploads
from backend.db import data, database
from backend.main import app
from test_aesthetic_polish import check_surface, offline_page
from test_catalog import items, ok, wait
from test_phase10_ui import browser_library, button
from test_v2_1_duplicates import API, setup_movies
from test_v2_2_duplicate_undo import prepare


def test_snapshot_and_restore(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", dict(a=b"x"))
    url = f"/api/videos/{ids['a']}/meta"
    ok(client.patch(url, json={"notes": "before"}))
    backup = ok(client.post("/api/backup/create"))
    assert ok(client.get("/api/backup/list")) == [backup]
    raw = client.get("/api/backup/download/" + backup["name"]).content
    assert len(raw) == backup["size_bytes"] and hashlib.sha256(raw).hexdigest() == backup["sha256"]
    ok(client.patch(url, json={"notes": "after"}))
    restore = "/api/backup/restore"
    for name in ("../app.db", "C:\\app.db", "app.txt"):
        assert client.post(restore, json=dict(name=name)).status_code == 400
    (data() / "backups" / "bad.db").write_bytes(b"invalid")
    assert client.post(restore, json=dict(name="bad.db")).status_code == 400
    result = ok(client.post(restore, json=backup))
    assert result["pre_restore"]["name"].startswith("pre-restore-")
    wait(client, media=True)
    assert items(client)[0]["notes"] == "before"
    ok(client.post(restore, json=result["pre_restore"]))
    assert items(client)[0]["notes"] == "after"


def test_metadata_preview_and_merge(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "films", dict(a=b"x", b=b"yy"))
    ok(client.patch(f"/api/videos/{ids['a']}/meta", json=dict(tags=["原有"], notes="旧")))
    response = client.get("/api/backup/export-json")
    assert "attachment" in response.headers["content-disposition"]
    doc = ok(response)
    a, b = sorted(doc["videos"], key=lambda v: v["filename"])
    a.update(filename="different", is_favorite=True, tags=["新增"], rating=5, notes="新")
    b.update(root_name="other", rating=3)
    doc["videos"].append(dict(filename="missing", size_bytes=123))
    doc["playlists"] = [dict(name="片单", video_ids=[b["id"], a["id"]])]
    doc["smart_playlists"] = [dict(name="智能", filters={"favorite_only": True})]
    url = "/api/backup/import-json"
    stats = ok(client.post(url + "?dry_run=true", json=doc))
    assert stats == dict(matched=2, updated=2, skipped=1, playlists_imported=2)
    assert not ok(client.get("/api/playlists"))
    assert not items(client)[0]["rating"]
    assert ok(client.post(url, json=dict(data=doc))) == stats
    merged = ok(client.get("/api/backup/export-json"))
    assert merged["playlists"] == doc["playlists"]
    assert merged["smart_playlists"][0]["name"] == "智能"
    a, b = sorted(merged["videos"], key=lambda v: v["filename"])
    assert set(a["tags"]) == {"原有", "新增"} and a["notes"] == "旧\n新"
    assert a["is_favorite"] and a["rating"] == 5 and b["rating"] == 3


def test_expire_undo(client, tmp_path):
    folder = tmp_path / "films"
    undo, ids, _, _ = prepare(client, folder)
    params = dict(scope="single", video_id=ids["b"])
    preview = ok(client.get("/api/trash/purge-preview", params=params))
    assert preview["affected_undo_batches"] == preview["file_count"] == 1
    body = dict(**params, token=preview["token"])
    assert client.post("/api/trash/purge", json=body).status_code == 400
    assert len(list((folder / ".trash").iterdir())) == 2
    body["confirm_text"] = "永久删除"
    result = ok(client.post("/api/trash/purge", json=body))
    assert result["expired_undo_count"] == result["deleted_count"] == 1
    assert client.post(undo).status_code == 409
    assert ok(client.get(API + "history"))[0]["state"] == "expired"
    assert len(list((folder / ".trash").iterdir())) == 1
    assert client.post("/api/trash/purge", json=body).status_code == 409


def test_missing_and_hardlink(client, tmp_path):
    folder = tmp_path / "films"
    rid, ids = setup_movies(client, folder, dict(a=b"aaa", b=b"bbb"))
    for vid in ids.values():
        ok(client.delete(f"/api/videos/{vid}"))
    first, second = list((folder / ".trash").iterdir())
    first.unlink()
    alias = folder / "alias"
    alias.hardlink_to(second)
    preview = ok(client.get("/api/trash/purge-preview?scope=missing"))
    assert preview["missing_count"] == 1 and not preview["file_count"]
    result = ok(client.post("/api/trash/purge-missing", json={"token": preview["token"]}))
    assert result["missing_count"] == 1 and second.exists()
    params = dict(scope="root", root_id=rid)
    preview = ok(client.get("/api/trash/purge-preview", params=params))
    assert preview["file_count"] == 1 and not preview["reclaim_bytes"]
    result = ok(client.post("/api/trash/purge", json=dict(**params, token=preview["token"], confirm_text="永久删除")))
    assert not result["reclaimed_bytes"] and alias.exists() and not second.exists()
    with database() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_permissions(client):
    remote = TestClient(app, base_url="http://127.0.0.1", client=("192.168.1.9", 1234))
    for path in ("trash/purge", "backup/restore", "uploads"):
        response = remote.post("/api/" + path, json={})
        assert response.status_code == 403 and "访问密码" in response.text
    ok(client.post("/api/settings/password", json={"password": "demo"}))
    assert remote.get("/api/backup/list").status_code == 401
    ok(remote.post("/api/auth/login", json={"password": "demo"}))
    assert remote.get("/api/backup/list").status_code == 200


def test_upload_resume_cancel_and_space(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    rid, _ = setup_movies(client, folder, dict(a=b"old"))
    body = dict(root_id=rid, filename="a.mp4", size_bytes=6)
    url = "/api/uploads"
    for name in ("NUL.mp4", "../x.mp4", "bad.exe"):
        assert client.post(url, json=body | dict(filename=name)).status_code == 400
    assert client.post(url, json=body | dict(conflict="reject")).status_code == 409
    path = url + "/" + ok(client.post(url, json=body))["id"]
    assert ok(client.patch(path, headers={"Upload-Offset": "0"}, content=b"abc"))["offset"] == 3
    assert client.head(path).headers["Upload-Offset"] == "3"
    assert client.patch(path, headers={"Upload-Offset": "0"}, content=b"def").status_code == 409
    assert client.patch(path, headers={"Upload-Offset": "3"}, content=b"defg").status_code == 409
    result = ok(client.patch(path, headers={"Upload-Offset": "3"}, content=b"def"))
    assert result["state"] == "completed" and (folder / result["rel_path"]).read_bytes() == b"abcdef"
    assert (folder / "a.mp4").read_bytes() == b"old"
    wait(client)
    assert len(items(client)) == 2
    path = url + "/" + ok(client.post(url, json=body))["id"]
    ok(client.delete(path))
    assert not list((folder / ".rasbora-uploads").iterdir())
    monkeypatch.setattr(uploads, "RESERVE_BYTES", 2**62)
    assert client.post(url, json=body).status_code == 507


def test_browser_transfers(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        unexpected = offline_page(page, api)
        page.locator("#share").click()
        page.locator("#upload").click()
        for width in (390, 768, 1280):
            page.set_viewport_size(dict(width=width, height=840))
            for theme in ("dark", "light"):
                page.locator("html").evaluate("(n,t) => n.dataset.theme=t", theme)
                check_surface(page, ".upload-dialog")
        page.locator(".upload-dialog input").set_input_files(
            dict(name="upload.mp4", mimeType="video/mp4", buffer=b"x" * (4 * 1024**2 + 1)))
        button(page, "开始上传").click()
        expect(page.locator(".upload-dialog")).to_contain_text("已上传")
        page.keyboard.press("Escape")
        expect(page.locator("article")).to_have_count(3)
        vid = next(v["id"] for v in items(api) if v["filename"] == "upload.mp4")
        ok(api.delete(f"/api/videos/{vid}"))
        page.locator("#trash").click()
        button(page, "永久删除").click()
        page.locator(".prompt-dialog input").fill("永久删除")
        button(page, "确认删除").click()
        expect(page.locator(".trash-empty")).to_be_visible()
        page.keyboard.press("Escape")
        button(page, "设置").click()
        page.locator('#scenes [aria-controls="maintenance"]').click()
        button(page, "立即备份").click()
        expect(page.locator(".backup-list")).to_contain_text("rasbora-")
        check_surface(page, "#center")
        assert not unexpected


def test_changed_and_offline_trash_never_removed(client, tmp_path):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, dict(a=b"aaa"))
    ok(client.delete(f"/api/videos/{ids['a']}"))
    path, = (folder / ".trash").iterdir()
    preview_url = "/api/trash/purge-preview"
    preview = ok(client.get(preview_url))
    assert preview["reclaim_bytes"] == 3
    path.rename(folder / "old")
    path.write_bytes(b"external")
    body = dict(token=preview["token"], confirm_text="永久删除")
    assert client.post("/api/trash/purge", json=body).status_code == 409
    assert ok(client.get(preview_url))["skipped_count"] == 1
    with database() as db:
        db.execute("UPDATE roots SET is_available=0")
    assert ok(client.get(preview_url))["skipped_count"] == 1
    assert path.read_bytes() == b"external" and len(ok(client.get("/api/trash"))) == 1


def test_upgrade_v6_preserves_undo(tmp_path, monkeypatch):
    from backend import db as storage
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        for step in (storage.migrate_v1, storage.migrate_v2, storage.migrate_v3,
                     storage.migrate_v4, storage.migrate_v5, storage.migrate_library_v5, storage.migrate_v6):
            step(db)
        db.execute("PRAGMA user_version=6")
        db.execute("""INSERT INTO duplicate_undo_records(keep_video_id,snapshot_json,created_at)
                    VALUES(1,'{}','t')""")
    storage.initialize()
    storage.initialize()
    with database() as db:
        assert tuple(db.execute("SELECT * FROM duplicate_undo_records").fetchone()) == (
            1, 1, "{}", "available", "t", None)
        db.execute("UPDATE duplicate_undo_records SET state='expired'")
        assert not db.execute("SELECT * FROM uploads").fetchall()


def test_upload_reserves_unwritten_bytes(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    folder = tmp_path / "films"
    rid, _ = setup_movies(client, folder, dict(a=b"a"))
    monkeypatch.setattr(uploads.shutil, "disk_usage", lambda _: SimpleNamespace(free=uploads.RESERVE_BYTES + 10))
    body = dict(root_id=rid, filename="video.mp4", size_bytes=6)
    url = "/api/uploads"
    path = url + "/" + ok(client.post(url, json=body))["id"]
    assert client.post(url, json=body).status_code == 507
    ok(client.patch(path, content=b"xx", headers={"Upload-Offset": "0"}))
    second = url + "/" + ok(client.post(url, json=body))["id"]
    ok(client.delete(path))
    ok(client.delete(second))


def test_browser_import_restore_and_missing(tmp_path, monkeypatch):
    import json

    with browser_library(tmp_path, monkeypatch) as (page, api):
        unexpected = offline_page(page, api)
        doc = ok(api.get("/api/backup/export-json"))
        doc["videos"][0]["notes"] = "迁移备注"
        button(page, "设置").click()
        page.locator('#scenes [aria-controls="maintenance"]').click()
        button(page, "立即备份").click()
        expect(page.locator(".backup-list")).to_contain_text("rasbora-")
        with page.expect_download() as download:
            page.get_by_text("导出 JSON", exact=True).click()
        assert json.loads(download.value.path().read_bytes())["version"] == 1
        with page.expect_file_chooser() as chooser:
            button(page, "导入 JSON").click()
        chooser.value.set_files(dict(name="import.json", mimeType="application/json", buffer=json.dumps(doc).encode()))
        expect(page.get_by_role("dialog", name="导入预览")).to_contain_text("匹配 2 部")
        with page.expect_response("**/api/backup/import-json") as imported:
            button(page, "确认导入").click()
        assert imported.value.ok
        assert any(v["notes"] == "迁移备注" for v in items(api))
        button(page, "恢复").click()
        page.locator(".prompt-dialog input").fill("恢复")
        with page.expect_response("**/api/backup/restore") as restored:
            button(page, "确认恢复").click()
        assert restored.value.ok, restored.value.text()
        expect(page.locator("article")).to_have_count(2)
        assert not any(v["notes"] == "迁移备注" for v in items(api))
        vid = items(api)[0]["id"]
        ok(api.delete(f"/api/videos/{vid}"))
        path, = (tmp_path / "films/.trash").iterdir()
        path.unlink()
        page.locator("#trash").click()
        button(page, "清理缺失记录").click()
        button(page, "确认清理").click()
        expect(page.locator(".trash-empty")).to_be_visible()
        assert not unexpected
