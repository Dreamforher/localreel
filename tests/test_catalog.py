import time
import os
from backend import catalog
from backend.db import database


def test_unreadable_subfolder_preserves_previous_scan(client, tmp_path, monkeypatch):
    library = tmp_path / "media"
    sub = library / "protected"
    sub.mkdir(parents=True)
    (sub / "keep.mp4").write_bytes(b"keep")
    rid = add(client, library)
    vid = items(client)[0]["id"]
    ok(client.patch(f"/api/videos/{vid}/meta", json={"notes": "original"}))
    (library / "new.mp4").touch()
    scan = os.scandir

    def deny_one(path):
        if os.fspath(path) == str(sub):
            raise PermissionError("cannot read protected")
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny_one)
        catalog.synchronize(rid)
    retained, = items(client)
    assert retained["id"] == vid and retained["notes"] == "original"
    assert not retained["is_available"]
    assert ok(client.get("/api/scan/status"))["errors"]
    catalog.synchronize(rid)
    assert len(items(client)) == 2
    assert ok(client.get(f"/api/videos/{vid}"))["is_available"]


def test_external_move_to_previously_missing_path_keeps_current_id(client, tmp_path):
    base = tmp_path / "library"
    past = base / "archive"
    past.mkdir(parents=True)
    target = past / "film.mp4"
    target.write_bytes(b"old")
    rid = add(client, base)
    old_id = items(client)[0]["id"]
    target.unlink()
    catalog.synchronize(rid)
    source = base / "film.mp4"
    source.write_bytes(b"new copy")
    catalog.synchronize(rid)
    current_id = items(client)[0]["id"]
    assert current_id != old_id
    ok(client.patch(f"/api/videos/{current_id}/meta", json={"notes": "latest"}))
    source.rename(target)
    catalog.synchronize(rid)
    moved, = items(client)
    assert moved["id"] == current_id and moved["notes"] == "latest"
    assert moved["rel_path"] == "archive/film.mp4"


def ok(response):
    assert response.is_success,response.text
    return response.json()


def wait(c, *, media=False):
    for _ in range(200):
        status = ok(c.get("/api/scan/status"))
        if not status["scanning"] and (not media or not status["pending"]):
            return
        time.sleep(.02)
    raise AssertionError("scan timeout")


def add(c,path):
    rid=ok(c.post("/api/roots",json={"path":str(path)}))["id"]
    wait(c)
    return rid


def items(c,**params):
    return ok(c.get("/api/videos",params=params))["items"]


def test_index(client,tmp_path,monkeypatch):
    base=tmp_path/"media"
    sub=base/"sub"
    sub.mkdir(parents=True)
    for name in [".hidden",".trash","empty"]:
        (base/name).mkdir()
    (base/".trash/no.mp4").touch()
    f=base/"a.MP4"
    f.write_bytes(b"abc")
    (sub/"b.mov").touch()
    rid=add(client,base)
    assert client.post("/api/roots",json={"path":str(sub)}).status_code==409
    assert client.post("/api/roots",json={"path":str(tmp_path)}).status_code==409
    a,b=items(client)
    ok(client.patch("/api/roots/"+str(rid),json={"name":"movies"}))
    tree,=ok(client.get("/api/folders/tree"))
    assert tree["name"]=="movies" and tree["count"]==2 and len(tree["children"])==2
    assert [v["id"] for v in items(client,root_id=rid,include_subfolders=False)]==[a["id"]]
    # On Windows ffprobe may still hold a.MP4 open after the index scan ends.
    wait(client, media=True)
    f.rename(sub/f.name)
    catalog.synchronize(rid)
    assert items(client)[0]["id"]==a["id"] and items(client)[0]["rel_path"]=="sub/a.MP4"
    (sub/f.name).write_bytes(b"larger")
    catalog.synchronize(rid)
    assert items(client)[0]["size_bytes"]==6
    (sub/"b.mov").unlink()
    with monkeypatch.context() as m:
        def fail(base):
            raise PermissionError("sub unreadable")
        m.setattr(catalog,"collect",fail)
        catalog.synchronize(rid)
    assert len(items(client))==2 and not items(client)[0]["is_available"]
    catalog.synchronize(rid)
    assert len(items(client))==1
    ok(client.delete("/api/roots/"+str(rid)))
    assert items(client)==[] and (sub/f.name).exists()
    assert add(client,base)==rid and items(client)[0]["id"]==a["id"]


def test_ambiguous_and_offline(client,tmp_path):
    base=tmp_path/"root"
    for name in ("a","b","c","d"):
        (base/name).mkdir(parents=True)
    for name in ("a","b"):
        (base/name/"x.webm").touch()
    rid=add(client,base)
    original={v["id"] for v in items(client)}
    for old,new in [("a","c"),("b","d")]:
        (base/old/"x.webm").rename(base/new/"x.webm")
    catalog.synchronize(rid)
    assert original.isdisjoint(v["id"] for v in items(client))
    second=tmp_path/"second"
    second.mkdir()
    add(client,second)
    base.rename(tmp_path/"detached")
    (second/"new.mp4").touch()
    ok(client.post("/api/scan",json={}))
    wait(client)
    assert len(items(client))==3 and sum(v["is_available"] for v in items(client))==1
