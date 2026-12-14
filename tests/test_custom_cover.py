from pathlib import Path
from threading import Event

import pytest

from backend import catalog, media
from backend.db import data, database, disk_lock
from live import sample
from test_catalog import add, items, ok
from test_desktop_acceptance import wait_until


@pytest.fixture
def film(client, tmp_path):
    folder = tmp_path / "movies"
    folder.mkdir()
    file = folder / "film.mp4"
    sample(file, 5)
    rid = add(client, folder)
    v = wait_until(lambda: items(client)[0], lambda v: v["thumb_status"] == "ready")
    assert v["cover_version"] == 2
    return file, rid, f"/api/videos/{v['id']}", data() / "thumbnails" / f"{v['id']}.jpg"


def request_cover(client, url, body):
    response = client.post(url + "/cover", json=body)
    assert response.status_code == 202
    return response.json()["cover_req_version"]


def finished(client, url):
    return wait_until(lambda: ok(client.get(url)), lambda v: not v["cover_pending"])


def test_custom_rebuild_reset_and_etag(client, film, monkeypatch):
    _, _, url, image = film
    thumb = url + "/thumb"
    old = client.get(thumb)
    assert client.get(thumb + "?v=2", headers={"If-None-Match": old.headers["etag"]}).status_code == 304
    for body in [
        {},
        {"reset": False},
        {"reset": True, "position_sec": 1},
        *({"position_sec": n} for n in (-1, 6, None, True, "1")),
    ]:
        assert client.post(url + "/cover", json=body).status_code == 400
    assert request_cover(client, url, {"position_sec": 2.5}) == 1
    assert finished(client, url)["cover_time_sec"] == 2.5
    current = client.get(thumb + "?v=3", headers={"If-None-Match": old.headers["etag"]})
    assert current.status_code == 200 and current.headers["etag"] != old.headers["etag"]
    assert current.content == client.get(thumb).content == image.read_bytes()
    tool = media.tool
    seeks = []

    def record(args):
        if "-ss" in args:
            seeks.append(float(args[args.index("-ss") + 1]))
        return tool(args)

    monkeypatch.setattr(media, "tool", record)
    for version, position in [(4, 2.5), (6, None)]:
        image.unlink()
        assert client.get(thumb).status_code == 404
        v = wait_until(lambda: ok(client.get(url)), lambda v: v["thumb_status"] == "ready")
        assert v["cover_version"] == version and v["cover_time_sec"] == position
        assert image.read_bytes().startswith(b"\xff\xd8")
        if version == 4:
            assert request_cover(client, url, {"reset": True}) == 2
            assert finished(client, url)["cover_time_sec"] is None
    assert seeks == [2.5, 0.75, 0.75]
    for duration in (0, None):
        with database() as db:
            db.execute("UPDATE videos SET duration_sec=?", (duration,))
        assert client.post(url + "/cover", json={"position_sec": 0}).status_code == 400
        request_cover(client, url, {"reset": True})
        assert finished(client, url)["duration_sec"] == 5
    request_cover(client, url, {"position_sec": 0})
    assert finished(client, url)["cover_time_sec"] == 0


def test_failed_frame_never_falls_back_or_loses_previous(client, film, monkeypatch):
    _, _, url, image = film
    request_cover(client, url, {"position_sec": 1})
    before = finished(client, url)
    original = image.read_bytes()
    seeks = []
    real = media.tool
    monkeypatch.setattr(media, "tool", lambda args: seeks.append(args[args.index("-ss") + 1]))
    for body in ({"position_sec": before["duration_sec"]}, {"reset": True}):
        request_cover(client, url, body)
        after = finished(client, url)
        assert after["cover_error"]
        for key in ("thumb_status", "cover_time_sec", "cover_version"):
            assert after[key] == before[key]
        assert client.get(url + "/thumb").content == original
    assert list(map(float, seeks)) == [5, 0.75, 0]
    monkeypatch.setattr(media, "tool", real)
    request_cover(client, url, {"reset": True})
    after = finished(client, url)
    assert after["cover_error"] is None and after["cover_time_sec"] is None


@pytest.mark.parametrize("change", ["newer", "replace", "detach", "size", "mtime", "rename"])
def test_stale_frame_cannot_publish(client, film, monkeypatch, change):
    file, rid, url, image = film
    initial = image.read_bytes()
    captured, proceed = Event(), Event()
    real = media.tool

    def hold_first(args):
        out = real(args)
        if "-ss" in args and not captured.is_set():
            Path(args[-1]).write_bytes(b"obsolete")
            captured.set()
            assert proceed.wait(10)
        return out

    monkeypatch.setattr(media, "tool", hold_first)
    assert request_cover(client, url, {"position_sec": 1}) == 1
    try:
        assert captured.wait(5)
        assert disk_lock.acquire(timeout=1)
        disk_lock.release()
        if change == "newer":
            assert request_cover(client, url, {"position_sec": 2}) == 2
            assert finished(client, url)["cover_time_sec"] == 2
        elif change == "detach":
            catalog.detach(rid)
        elif change == "replace":
            copy = file.with_suffix(".tmp")
            copy.write_bytes(file.read_bytes())
            copy.replace(file)
        elif change == "size":
            with file.open("ab") as stream:
                stream.write(b"!")
        elif change == "mtime":
            import os

            os.utime(file, (1, 1))
        else:
            ok(client.post(url + "/rename", json={"name": "renamed"}))
    finally:
        proceed.set()
    client.app.state.media.jobs.join()
    with database() as db:
        v = db.execute("SELECT * FROM videos").fetchone()
        assert v["cover_version"] == (3 if change == "newer" else 2)
        assert v["cover_time_sec"] == (2 if change == "newer" else None)
    assert image.read_bytes() == initial


def test_clean_only_unowned_numeric_files(client, tmp_path):
    cache = data() / "thumbnails"
    keep = {"tmp.jpg", "3.jpg.tmp", "-999.jpg", "997.JPG", "999.png", "７.jpg"}
    for i, state in enumerate(["missing", "trashed", "offline", "detached"]):
        folder = tmp_path / str(i)
        folder.mkdir()
        (folder / "a.mp4").touch()
        rid = add(client, folder)
        v = wait_until(lambda: items(client, root_id=rid)[0], lambda v: v["thumb_status"] == "failed")
        vid = v["id"]
        keep.add(f"{vid}.jpg")
        if state == "detached":
            catalog.detach(rid)
        elif state == "offline":
            folder.rename(tmp_path / "gone")
            catalog.synchronize(rid)
        else:
            with database() as db:
                db.execute("UPDATE videos SET status=? WHERE id=?", (state, vid))
        assert client.post(f"/api/videos/{vid}/cover", json={"reset": True}).status_code == 409
    for name in keep | {"999.jpg"}:
        (cache / name).write_bytes(b"keep")
    (cache / "998.jpg").mkdir()
    assert ok(client.post("/api/maintenance/clean-thumbnails")) == {"removed": 1}
    assert {p.name for p in cache.iterdir()} == keep | {"998.jpg"}
