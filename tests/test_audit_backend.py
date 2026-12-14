"""Regression checks for the independent V1 review."""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from backend import auth, catalog, media, network
from backend.db import database
from backend.library import natural_key
from test_catalog import add, items, ok, wait
from test_desktop_acceptance import wait_until


def test_empty_scan_changes_only_summary(client, tmp_path):
    root = tmp_path / "films"
    root.mkdir()
    rid = add(client, root)
    before = ok(client.get("/api/scan/status"))
    (root / "skip.txt").touch()
    ok(client.post("/api/scan", json={"root_id": rid}))
    wait(client)
    after = ok(client.get("/api/scan/status"))
    assert ok(client.get("/api/roots"))[0]["last_scan_summary"]["skipped"] == 1
    for key in ("revision", "structural_revision"):
        assert after[key] == before[key]
    (root / "new").mkdir()
    catalog.synchronize(rid)
    assert ok(client.get("/api/scan/status"))["structural_revision"] > after["structural_revision"]


def test_play_order_and_page_bounds(client, tmp_path):
    root = tmp_path / "films"
    root.mkdir()
    for name in ("a", "b", "c"):
        (root / (name + ".mp4")).touch()
    add(client, root)
    with database() as db:
        db.execute("UPDATE videos SET play_count=1,last_played_at='2026-01-02' WHERE filename='a.mp4'")
        db.execute("UPDATE videos SET play_count=1,last_played_at='2026-01-01' WHERE filename='b.mp4'")

    def names(**params):
        return [v["filename"] for v in items(client, sort="last_played_at", **params)]

    assert names() == names(order="desc") == ["a.mp4", "b.mp4", "c.mp4"]
    assert names(order="asc") == ["b.mp4", "a.mp4", "c.mp4"]
    assert names(page=2**62) == []
    natural_key.cache_clear()
    items(client)
    items(client)
    # V5 indexes the key at write time. Neither page may invoke the Python UDF.
    assert natural_key.cache_info().hits == natural_key.cache_info().misses == 0


def test_rename_and_stale_failure_after_trash(client, tmp_path):
    (tmp_path / "old.MP4").touch()
    add(client, tmp_path)
    vid = items(client)[0]["id"]
    url = f"/api/videos/{vid}"
    wait_until(lambda: ok(client.get("/api/scan/status")), lambda s: s["failed"] == 1)
    assert client.post(url + "/rename", json={"name": ".mp4"}).status_code == 400
    ok(client.post(url + "/rename", json={"name": "新名.mp4"}))
    assert (tmp_path / "新名.MP4").is_file()
    ok(client.delete(url))
    assert not ok(client.get("/api/scan/status"))["errors"]


def test_network_error_uses_loopback(client, monkeypatch):
    def unavailable():
        raise OSError("adapter unavailable")

    monkeypatch.setattr(network, "interfaces", unavailable)
    monkeypatch.setattr(network, "_cache", (0, []))
    info = ok(client.get("/api/network/info"))
    assert info["urls"] == [] and info["default"] == info["local"]
    assert client.get("/api/network/qrcode").status_code == 200


def test_concurrent_login_limit_and_expiry(client, monkeypatch):
    ok(client.post("/api/settings/password", json={"password": "pass"}))
    monkeypatch.setattr(auth, "LOGIN_LIMIT", 1)
    monkeypatch.setattr(auth, "_failures", {str(i): [-1000] for i in range(513)})
    entered, release = Event(), Event()
    encode = auth.encode

    def slow(value, salt):
        entered.set()
        assert release.wait(5)
        return encode(value, salt)

    monkeypatch.setattr(auth, "encode", slow)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.post, "/api/auth/login", json={"password": "wrong"})
        try:
            assert entered.wait(5)
            assert not auth._failures
            assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 429
        finally:
            release.set()
        assert pending.result().status_code == 401
    assert not auth._checking


def test_stop_scan_without_publishing_partial_walk(client, tmp_path, monkeypatch):
    root = tmp_path / "films"
    root.mkdir()
    rid = add(client, root)
    before = ok(client.get("/api/roots"))
    entered = Event()
    calls = []
    walk = catalog.os.walk
    scans = catalog.Scans()

    def delayed(path, **kwargs):
        calls.append(path)
        entered.set()
        assert scans.stop.wait(5)
        yield from walk(path, **kwargs)

    monkeypatch.setattr(catalog.os, "walk", delayed)
    try:
        scans.add(rid)
        assert entered.wait(5)
        scans.add(9999)
    finally:
        scans.close()
    assert calls == [root] and not scans.pending
    assert ok(client.get("/api/roots")) == before


def test_media_shutdown_reaps_child_and_preserves_pending(client, tmp_path, monkeypatch):
    root = tmp_path / "films"
    root.mkdir()
    (root / "sample.mp4").touch()
    worker = client.app.state.media
    popen = subprocess.Popen
    launched = Event()
    children = []

    def long_process(argv, **kwargs):
        child = popen([sys.executable, "-c", "import time; time.sleep(15)"], **kwargs)
        children.append(child)
        launched.set()
        return child

    monkeypatch.setattr(media.subprocess, "Popen", long_process)
    add(client, root)
    assert launched.wait(5)
    worker.close()
    assert children[0].returncode not in (None, 0)
    assert items(client)[0]["thumb_status"] == "pending"
    assert not list((tmp_path / "data" / "thumbnails").iterdir())
