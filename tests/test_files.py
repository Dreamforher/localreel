import sqlite3
from unittest.mock import patch
import pytest
from backend.db import database
from test_catalog import add,items,ok


def test_detached_restore(client,tmp_path):
    a=tmp_path/"first"
    b=tmp_path/"second"
    a.mkdir()
    b.mkdir()
    (a/"Demo.MP4").write_bytes(b"original")
    add(client,a)
    rid=add(client,b)
    vid=items(client)[0]["id"]
    url=f"/api/videos/{vid}"
    ok(client.patch(url+"/meta",json={"notes":"keep","tags":["Au"],"is_favorite":True}))
    ok(client.post(url+"/rename",json={"name":"B"}))
    ok(client.post("/api/folders",json={"root_id":rid,"name":"dir"}))
    ok(client.post(url+"/move",json={"root_id":rid,"folder":"dir"}))
    ok(client.delete(url))
    target=b/"dir/B.MP4"
    target.parent.rmdir()
    ok(client.delete("/api/roots/"+str(rid)))
    b.rename(tmp_path/"old")
    b.mkdir()
    assert client.post(f"/api/trash/{vid}/restore").status_code==409
    b.rmdir()
    (tmp_path/"old").rename(b)
    target.parent.mkdir()
    target.write_bytes(b"new")
    row,=ok(client.get("/api/trash"))
    assert row["is_configured"]==0
    restored=ok(client.post(f"/api/trash/{vid}/restore"))
    assert target.read_bytes()==b"new" and (b/restored["rel_path"]).read_bytes()==b"original"
    assert items(client)==[]
    assert add(client,b)==rid
    v=ok(client.get(url))
    assert (v["notes"],v["tags"],v["is_favorite"])==("keep",["Au"],1)
    assert client.post(f"/api/trash/{vid}/restore").status_code==409


def test_conflicts(client,tmp_path):
    f=tmp_path/"one.mp4"
    f.touch()
    (tmp_path/"two.mp4").touch()
    add(client,tmp_path)
    url="/api/videos/"+str(items(client)[0]["id"])
    assert client.post(url+"/rename",json={"name":"TWO"}).status_code==409
    with patch("pathlib.Path.rename",side_effect=PermissionError) as locked:
        assert client.post(url+"/rename",json={"name":"other"}).status_code==409
        assert locked.call_count==3
    with database() as db:
        db.execute("CREATE TRIGGER bad BEFORE UPDATE OF filename ON videos BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        client.post(url+"/rename",json={"name":"rollback"})
    assert f.exists() and not (tmp_path/"rollback.mp4").exists()


def test_restart_and_restore_two_originals_with_same_name(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.main import app

    films = tmp_path / "library"
    for name in ("north", "south"):
        folder = films / name
        folder.mkdir(parents=True)
        (folder / "same.mp4").write_bytes(name.encode())
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "db"))
    monkeypatch.delenv("APP_PASSWORD", raising=False)

    with TestClient(app, base_url="http://127.0.0.1") as c:
        rid = add(c, films)
        original_ids = {v["folder_rel_path"]: v["id"] for v in items(c)}
        for name, vid in original_ids.items():
            path = f"/api/videos/{vid}"
            ok(c.patch(path + "/meta", json={"notes": name, "tags": ["旅行"], "is_favorite": True}))
            ok(c.post(path + "/progress", json={"started": True, "session": "pc", "seq": 0}))
            ok(c.post(path + "/progress", json={"session": "pc", "seq": 1, "duration": 100, "played": 8, "position": 30}))
            ok(c.delete(path))
        ok(c.delete(f"/api/roots/{rid}"))
        assert len({row["trash_rel_path"] for row in ok(c.get("/api/trash"))}) == 2

    (films / "south").rmdir()
    occupied = films / "north" / "same.mp4"
    occupied.write_bytes(b"third-party")
    with TestClient(app, base_url="http://127.0.0.1") as c:
        for name, vid in original_ids.items():
            restored = ok(c.post(f"/api/trash/{vid}/restore"))
            assert (films / restored["rel_path"]).read_bytes() == name.encode()
        assert occupied.read_bytes() == b"third-party"
        assert items(c) == [] and ok(c.get("/api/trash")) == []
        assert add(c, films) == rid
        assert len(items(c)) == 3
        for name, vid in original_ids.items():
            item = ok(c.get(f"/api/videos/{vid}"))
            assert item["notes"] == name and item["tags"] == ["旅行"]
            assert (item["is_favorite"], item["play_count"], item["last_position_sec"]) == (1, 1, 30)
        vid = original_ids["south"]
        ok(c.delete(f"/api/videos/{vid}"))
        row, = ok(c.get("/api/trash"))
        (films / row["trash_rel_path"]).unlink()
        assert c.post(f"/api/trash/{vid}/restore").status_code == 404
        assert ok(c.get("/api/trash"))[0]["id"] == vid


@pytest.mark.parametrize("action", ["trash", "restore", "rename", "move"])
def test_replay_local_intent_after_rename(tmp_path, monkeypatch, action):
    from backend import files, catalog
    from backend.db import initialize, video
    from backend.paths import identity
    from backend.moves import reserved_paths
    from backend.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    films = tmp_path / "films"
    films.mkdir()
    (films / "sub").mkdir()
    (films / "sample.mp4").write_bytes(b"only copy")
    initialize()
    with database() as db:
        db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES(?,?,?,'now')",
                   (str(films), "films", identity(films)))
    catalog.synchronize(1)
    if action == "restore":
        files.relocate(1, "trash")
    dest = files.Destination(root_id=1, folder="sub") if action == "move" else None
    with patch.object(files, "finish", side_effect=SystemExit), pytest.raises(SystemExit):
        files.relocate(1, action, dest=dest, stem="renamed")
    with database() as db:
        job = db.execute("SELECT * FROM file_intents").fetchone()
        assert reserved_paths(db, 1) == {job["src_rel"], job["dst_rel"]}
        assert (films / job["dst_rel"]).read_bytes() == b"only copy"
    catalog.synchronize(1)
    with TestClient(app, base_url="http://127.0.0.1"):
        files.recover()
        with database() as db:
            row = video(db, 1)
            assert row["status"] == ("trashed" if action == "trash" else "active")
            assert row["trash_rel_path" if action == "trash" else "rel_path"] == job["dst_rel"]
            assert not reserved_paths(db, 1)
            assert db.execute("SELECT count(*) FROM videos").fetchone()[0] == 1
