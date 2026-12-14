import time
from pathlib import Path
import pytest
from backend import catalog, media
from backend.db import database, initialize
from backend.paths import identity
from live import sample
from test_catalog import add,items,ok,wait


def test_extract_and_retry(client,tmp_path):
    root=tmp_path/"films"
    root.mkdir()
    (root/"a.mov").write_bytes(b"broken")
    sample(root/"b.mp4",1)
    add(client,root)
    for _ in range(100):
        status=ok(client.get("/api/scan/status"))
        if status["pending"]==0:
            break
        time.sleep(.1)
    a,b=items(client)
    assert a["thumb_status"]=="failed" and b["thumb_status"]=="ready"
    assert b["video_codec"]=="h264" and b["audio_codec"]=="aac" and b["width"]==160
    assert client.get(f"/api/videos/{b['id']}/thumb").content.startswith(bytes.fromhex("ffd8"))
    assert status["failed"]==1 and status["errors"]
    assert ok(client.post("/api/scan/retry-failed"))["scheduled"]==1
    # Windows denies replacement while the retrying ffprobe still holds a.mov.
    wait(client, media=True)
    sample(root/"fixed.mp4",1)
    (root/"fixed.mp4").replace(root/"a.mov")
    catalog.synchronize(a["root_id"])
    for _ in range(100):
        fixed=ok(client.get(f"/api/videos/{a['id']}"))
        if fixed["thumb_status"]=="ready":
            break
        time.sleep(.1)
    assert fixed["thumb_status"]=="ready" and fixed["video_codec"]=="h264"


@pytest.mark.parametrize("change", ["replace", "detach"])
def test_outdated_extraction_cannot_publish_cover(tmp_path, monkeypatch, change):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    initialize()
    films = tmp_path / "movies"
    films.mkdir()
    source = films / "first.mp4"
    sample(source, 1)
    with database() as db:
        rid = db.execute(
            "INSERT INTO roots(path,name,storage_identity,created_at) VALUES(?,?,?,?)",
            (str(films), "movies", identity(films), "now"),
        ).lastrowid
    catalog.synchronize(rid)
    extract_tool = media.tool

    def finish_after_change(args):
        result = extract_tool(args)
        if args[0] == "ffmpeg":
            assert Path(args[-1]).stat().st_size > 0
            if change == "replace":
                replacement = films / "replacement.tmp"
                replacement.write_bytes(b"replacement")
                replacement.replace(source)
                catalog.synchronize(rid)
            else:
                catalog.detach(rid)
        return result

    monkeypatch.setattr(media, "tool", finish_after_change)
    assert media.extract()
    with database() as db:
        vid, status = db.execute("SELECT id,thumb_status FROM videos").fetchone()
    assert status == "pending"
    assert not (tmp_path / "data" / "thumbnails" / f"{vid}.jpg").exists()


def test_queue(client,tmp_path):
    from backend.catalog import synchronize
    for n in ("one","two"):
        p=tmp_path/n
        p.mkdir()
        (p/"film.mp4").touch()
        rid=add(client,p)
    for v in items(client):
        ok(client.patch(f"/api/videos/{v['id']}/meta",json={"tags":["旅行","夜景"]}))
    ids=ok(client.get("/api/videos/random-queue?tags=旅行&tags=夜景"))["ids"]
    assert len(set(ids))==len(ids)==2
    # Windows also blocks a directory rename while ffprobe holds a child file.
    wait(client, media=True)
    (tmp_path/"two").rename(tmp_path/"off")
    synchronize(rid)
    assert len(ok(client.get("/api/videos/random-queue?tags=旅行"))["ids"])==1
    assert not ok(client.get("/api/videos/random-queue?tags=缺失"))["ids"]
