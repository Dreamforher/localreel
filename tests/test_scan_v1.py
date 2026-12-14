from concurrent.futures import ThreadPoolExecutor
from threading import Event

from backend import catalog, media
from backend.db import database
from test_catalog import add, items, ok


def test_summary_counts_and_changed_source(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "extract", lambda worker=None: False)
    folder = tmp_path / "film"
    sub = folder / "new"
    sub.mkdir(parents=True)
    source = folder / "a.mp4"
    source.write_bytes(b"x")
    rid = add(client, folder)

    def summary():
        return ok(client.get("/api/roots"))[0]["last_scan_summary"]

    assert summary()["added"] == 1 and summary()["skipped"] == 0
    with database() as db:
        db.execute(
            """UPDATE videos SET duration_sec=123,width=1920,height=1080,video_codec='v',audio_codec='a',
            cover_time_sec=2,thumb_status='ready',rating=4"""
        )
    target = sub / source.name
    source.rename(target)
    for i in range(25):
        (folder / f"{i}.txt").touch()
    catalog.synchronize(rid)
    s = summary()
    assert s["updated"] == s["moved"] == 1 and s["skipped"] == 25 and len(s["samples"]) == 20
    assert items(client, resolution="1080p", min_duration=120)
    target.rename(tmp_path / "outside")
    catalog.synchronize(rid)
    assert summary()["missing"] == 1
    catalog.synchronize(rid)
    assert summary()["missing"] == 0
    (tmp_path / "outside").rename(target)
    catalog.synchronize(rid)
    assert summary()["reappeared"] == summary()["updated"] == 1
    target.write_bytes(b"new movie")
    catalog.synchronize(rid)
    (v,) = items(client, duration_unknown=True, resolution="unknown")
    assert v["rating"] == 4 and v["thumb_status"] == "pending"
    assert all(
        v[k] is None
        for k in ["duration_sec", "width", "height", "video_codec", "audio_codec", "cover_time_sec"]
    )
    assert not items(client, min_duration=1) and not items(client, resolution="1080p")
    last = summary()["last_success"]
    folder.rename(tmp_path / "offline")
    catalog.synchronize(rid)
    failed = summary()
    assert failed["status"] == "failed" and failed["last_success"] == last and failed["samples"]
    assert items(client)[0]["is_available"] == 0


def test_scan_discard_concurrent_rename_and_reservations(client, tmp_path, monkeypatch):
    folder = tmp_path / "movies"
    folder.mkdir()
    (folder / "a.mp4").touch()
    rid = add(client, folder)
    vid = items(client)[0]["id"]
    collected, release = Event(), Event()
    real = catalog.collect
    passes = []

    def blocked(base):
        snapshot = real(base)
        passes.append(1)
        collected.set()
        assert release.wait(8)
        return snapshot

    monkeypatch.setattr(catalog, "collect", blocked)
    with ThreadPoolExecutor(2) as executor:
        scanning = executor.submit(catalog.synchronize, rid)
        try:
            assert collected.wait(5)
            changed = executor.submit(client.post, f"/api/videos/{vid}/rename", json={"name": "b"})
            ok(changed.result(timeout=4))
        finally:
            release.set()
        assert scanning.result(timeout=8)
    (v,) = items(client)
    assert len(passes) == 2 and v["id"] == vid and v["filename"] == "b.mp4"
    reservations = set()

    def reserve(base):
        result = real(base)
        reservations.add("dest.mp4")
        return result

    (folder / "dest.mp4").touch()
    monkeypatch.setattr(catalog, "collect", reserve)
    monkeypatch.setattr(catalog, "reserved_paths", lambda db, rid: reservations.copy())
    assert catalog.synchronize(rid)
    assert len(items(client)) == 1


def test_accounting_includes_detached_and_manually_removed(client, tmp_path):
    expected = {}
    for i in [3, 5]:
        folder = tmp_path / str(i)
        folder.mkdir()
        for name in ["x", "y"]:
            (folder / (name + ".mp4")).write_bytes(b"a" * i)
        rid = add(client, folder)
        expected[rid] = (str(folder), 2, i * 2)
        for v in items(client, root_id=rid):
            ok(client.delete(f"/api/videos/{v['id']}"))
        if i == 3:
            ok(client.delete(f"/api/roots/{rid}"))
            next((folder / ".trash").iterdir()).unlink()
    assert len(ok(client.get("/api/trash"))) == 4
    totals = ok(client.get("/api/trash/summary"))
    assert {r["root_id"]: (r["root_path"], r["count"], r["bytes"]) for r in totals} == expected
    assert set(ok(client.get("/api/stats"))) == {"total", "bytes", "favorites", "folders", "played"}
    assert {"scanning", "pending", "failed", "errors", "moves", "revision"} <= ok(
        client.get("/api/scan/status")
    ).keys()


def test_external_change_between_walk_and_publish(client, tmp_path, monkeypatch):
    root = tmp_path / "movies"
    root.mkdir()
    file = root / "first.mp4"
    file.write_bytes(b"old")
    rid = add(client, root)
    real = catalog.collect
    calls = []

    def collect(base):
        result = real(base)
        if not calls:
            file.write_bytes(b"updated outside")
        calls.append(1)
        return result

    monkeypatch.setattr(catalog, "collect", collect)
    assert catalog.synchronize(rid)
    assert len(calls) == 2
    assert items(client)[0]["size_bytes"] == len(b"updated outside")
