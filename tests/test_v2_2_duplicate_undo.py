import json

import pytest
from playwright.sync_api import expect

from backend import files, moves
from backend.db import database
from test_aesthetic_polish import check_surface
from test_catalog import items, ok
from test_phase10_ui import browser_library, button
from test_v2_1_duplicates import API, resolve, scan, setup_movies


def prepare(client, folder):
    _, ids = setup_movies(client, folder, dict(a=b"x", b=b"x", c=b"x", d=b"z"))
    for i, name in enumerate("abc", 1):
        ok(client.patch(f"/api/videos/{ids[name]}/meta", json=dict(
            notes=name, rating=i, is_favorite=i == 2, tags=[name, "共同"])))
    path = "/api/playlists/" + str(ok(client.post("/api/playlists", json={"name": "原片单"}))["id"])
    ok(client.post(path + "/items", json={"video_ids": [ids[k] for k in "bdca"]}))
    before = metadata(client, path)
    scan(client)
    result = ok(resolve(client, ids["a"], ids["b"], ids["c"], rating_choice="max", note_choice="merge"))
    return API + "undo/" + str(result["undo_batch_id"]), ids, path, before


def metadata(client, path):
    return ([(v["id"], v["tags"], v["is_favorite"], v["rating"], v["notes"]) for v in items(client)],
            [(v["id"], v["position"], v["added_at"]) for v in ok(client.get(path))["items"]])


def test_undo_batch_restores_every_file_and_metadata(client, tmp_path):
    folder = tmp_path / "films"
    undo, ids, path, before = prepare(client, folder)
    record, = ok(client.get(API + "history"))
    assert record["state"] == "available" and record["trash_count"] == 2
    assert record["trash_filenames"] == ["b.mp4", "c.mp4"] and record["keep_filename"] == "a.mp4"
    assert undo.endswith(str(record["batch_id"])) and record["keep_video_id"] == ids["a"]
    with database() as db:
        snapshot = json.loads(db.execute("SELECT snapshot_json FROM duplicate_undo_records").fetchone()[0])
        assert len(snapshot["videos"]) == 3 and snapshot["playlists"][0]["version"] == 2
    assert len(list((folder / ".trash").iterdir())) == 2
    assert metadata(client, path) != before
    status = ok(client.get("/api/scan/status"))
    ok(client.post(undo))
    after = ok(client.get("/api/scan/status"))
    assert all(after[k] > status[k] for k in ("revision", "structural_revision", "playlist_revision"))
    assert metadata(client, path) == before
    assert ok(client.get(path))["version"] == 4
    assert not ok(client.get("/api/trash"))
    assert not list((folder / ".trash").iterdir())
    assert all((folder / f"{k}.mp4").read_bytes() == b"x" for k in "abc")
    record, = ok(client.get(API + "history"))
    assert record["state"] == "undone" and record["undone_at"]
    assert client.post(undo).status_code == 409
    assert client.post(API + "undo/999").status_code == 404
    ok(client.post("/api/settings/password", json={"password": "test"}))
    ok(client.post("/api/auth/logout"))
    assert client.get(API + "history").status_code == client.post(undo).status_code == 401


@pytest.mark.parametrize("reason", ["原路径", "保留", "片单", "回收站", "索引"])
def test_undo_rejects_conflicts_before_any_rename(client, tmp_path, reason):
    folder = tmp_path / "films"
    undo, ids, path, _ = prepare(client, folder)
    if reason == "原路径":
        (folder / "c.mp4").write_bytes(b"external")
    elif reason == "保留":
        ok(client.patch(f"/api/videos/{ids['a']}/meta", json={"add_tag_names": ["新标签"]}))
    elif reason == "片单":
        ok(client.patch(path, json={"name": "其他修改", "version": 3}))
    elif reason == "回收站":
        with database() as db:
            rel = db.execute("SELECT trash_rel_path FROM videos WHERE id=?", (ids["c"],)).fetchone()[0]
        (folder / rel).rename(folder / "outside")
        (folder / rel).write_bytes(b"x")
    else:
        with database() as db:
            db.execute("UPDATE videos SET rel_path='C.mp4' WHERE id=?", (ids["d"],))
    before = metadata(client, path)
    response = client.post(undo)
    assert response.status_code == 409 and reason in response.json()["detail"]
    assert metadata(client, path) == before
    assert not (folder / "b.mp4").exists() and len(list((folder / ".trash").iterdir())) == 2
    if reason == "原路径":
        assert (folder / "c.mp4").read_bytes() == b"external"
    assert ok(client.get(API + "history"))[0]["state"] == "available"


def test_undo_cross_root_and_history_order(client, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    setup_movies(client, first, {"a": b"x", "b": b"x"})
    _, ids = setup_movies(client, second, {"c": b"x", "d": b"x"})
    scan(client)
    older = ok(resolve(client, ids["a"], ids["c"], merge_metadata=False))["undo_batch_id"]
    newer = ok(resolve(client, ids["b"], ids["d"]))["undo_batch_id"]
    assert [r["batch_id"] for r in ok(client.get(API + "history"))] == [newer, older]
    assert len(list((second / ".trash").iterdir())) == 2
    ok(client.post(API + f"undo/{older}"))
    assert (second / "c.mp4").read_bytes() == b"x" and not (second / "d.mp4").exists()
    assert [r["state"] for r in ok(client.get(API + "history"))] == ["available", "undone"]


def test_undo_rechecks_concurrent_writer_and_rolls_back(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    undo, ids, path, _ = prepare(client, folder)
    publish = moves.publish

    def race(file, dst):
        publish(file, dst)
        if dst.name == "c.mp4":
            with database() as db:
                db.execute("PRAGMA busy_timeout=100")
                assert "b.mp4" in moves.reserved_paths(db, 1)
                db.execute("UPDATE videos SET notes='并发修改' WHERE id=?", (ids["a"],))

    monkeypatch.setattr(moves, "publish", race)
    assert client.post(undo).status_code == 409
    assert items(client)[0]["notes"] == "并发修改"
    assert not (folder / "b.mp4").exists() and not (folder / "c.mp4").exists()
    assert len(list((folder / ".trash").iterdir())) == 2
    with database() as db:
        assert not moves.reserved_paths(db, 1)


def test_undo_interrupted_publish_recovery(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    undo, *_ = prepare(client, folder)
    publish = moves.publish

    def interrupted(file, dst):
        publish(file, dst)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(moves, "publish", interrupted)
        patch.setattr(files, "recover", lambda: None)
        assert client.post(undo).status_code == 409
    files.recover()
    assert not (folder / "b.mp4").exists() and len(list((folder / ".trash").iterdir())) == 2
    ok(client.post(undo))


def test_browser_duplicate_history_undo(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.locator("#duplicates").click()
        box = page.locator(".dup-dialog")
        button(box, "开始检测").click()
        box.get_by_role("radio", name="保留 A-1.mp4").check()
        box.get_by_role("checkbox", name="移入回收站 B.mp4").check()
        button(box, "合并元数据并移入回收站").click()
        expect(page.locator("#trash-count")).to_have_text("1")
        button(box, "最近清理记录").click()
        expect(box.locator(".dup-history")).to_contain_text("A-1.mp4")
        expect(box.locator(".dup-history")).to_contain_text("B.mp4")
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 880})
            for theme in ("dark", "light"):
                page.locator("html").evaluate("(e,t) => e.dataset.theme=t", theme)
                assert box.evaluate("d => d.scrollWidth <= d.clientWidth")
                check_surface(page, ".dup-history")
        original = tmp_path / "films/Album/B.mp4"
        original.write_bytes(b"external")
        button(box, "撤销本次合并").click()
        expect(box.get_by_role("alert")).to_contain_text("原路径")
        original.rename(tmp_path / "external")
        button(box, "撤销本次合并").click()
        expect(box.locator(".dup-history")).to_contain_text("已撤销")
        expect(button(box, "撤销本次合并")).to_have_count(0)
        expect(page.locator("#trash-count")).to_have_text("0")
        expect(page.locator("#cards article")).to_have_count(2)
        assert len(items(api)) == 2 and original.is_file()
