import errno
import time

from backend import auth, catalog, moves
from backend.db import database, root, video
from live import sample
from test_catalog import add, items, ok


def test_progress_does_not_bump_revision_but_favorite_does(client, tmp_path):
    (tmp_path / "a.mp4").write_bytes(b"0123456789")
    add(client, tmp_path)
    vid = items(client)[0]["id"]
    ok(client.post(f"/api/videos/{vid}/progress", json={"session": "s1", "seq": 0, "started": True}))
    # Completing the initial thumbnail probe also bumps revision, independently of playback.
    for _ in range(100):
        if ok(client.get("/api/scan/status"))["pending"] == 0:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("Initial media processing did not finish")
    rev_before = ok(client.get("/api/scan/status"))["revision"]
    # Position-only update (played < 5, no play_count bump) should not trigger list refresh storm.
    ok(client.post(f"/api/videos/{vid}/progress", json={"session": "s1", "seq": 1, "position": 12, "duration": 100, "played": 2}))
    assert ok(client.get("/api/scan/status"))["revision"] == rev_before
    # Favorite update must still bump revision for cross-client sync.
    ok(client.patch(f"/api/videos/{vid}/meta", json={"is_favorite": True}))
    assert ok(client.get("/api/scan/status"))["revision"] > rev_before


def test_cache_control_headers(client, tmp_path):
    sample(tmp_path / "clip.mp4", 1)
    add(client, tmp_path)
    vid = items(client)[0]["id"]
    for _ in range(100):
        if ok(client.get("/api/scan/status"))["pending"] == 0:
            break
        time.sleep(0.05)
    assert "max-age=" in client.get("/assets/styles.css").headers["cache-control"]
    assert "max-age=" in client.get(f"/api/videos/{vid}/thumb").headers["cache-control"]
    assert "no-store" not in client.get(f"/api/videos/{vid}/stream").headers["cache-control"]
    assert "no-store" in client.get("/api/stats").headers["cache-control"]
    ok(client.post("/api/settings/password", json={"password": "local-password"}))
    for kind in ("thumb", "stream"):
        response = client.get(f"/api/videos/{vid}/{kind}")
        assert response.status_code == 200
        assert "no-cache" in response.headers["cache-control"]
    thumb = f"/api/videos/{vid}/thumb"
    etag = client.get(thumb).headers["etag"]
    cached = client.get(thumb, headers={"If-None-Match": etag})
    assert cached.status_code == 304 and not cached.content
    ok(client.post("/api/auth/logout"))
    assert client.get(thumb, headers={"If-None-Match": etag}).status_code == 401


def test_collect_skips_windows_system_dirs(client, tmp_path):
    (tmp_path / "$RECYCLE.BIN").mkdir()
    (tmp_path / "$RECYCLE.BIN" / "deleted.mp4").write_bytes(b"x")
    (tmp_path / "System Volume Information").mkdir()
    (tmp_path / "System Volume Information" / "sys.mp4").write_bytes(b"y")
    (tmp_path / "ok.mp4").write_bytes(b"ok")
    add(client, tmp_path)
    found = items(client)
    assert [v["filename"] for v in found] == ["ok.mp4"]
    assert found[0]["is_available"] == 1


def test_invalid_windows_chars_rejected_with_400(client, tmp_path):
    (tmp_path / "a.mp4").write_bytes(b"abc")
    rid = add(client, tmp_path)
    vid = items(client)[0]["id"]
    for bad in ("a*b", "a?b", 'a"b', "a<b", "a>b", "a|b", "bad\x01name"):
        assert client.post("/api/folders", json={"root_id": rid, "name": bad}).status_code == 400
        assert client.post(f"/api/videos/{vid}/rename", json={"name": bad}).status_code == 400


def test_media_error_clears_after_recovery(client, tmp_path):
    (tmp_path / "broken.mov").write_bytes(b"not-a-video")
    rid = add(client, tmp_path)
    for _ in range(100):
        status = ok(client.get("/api/scan/status"))
        if status["pending"] == 0:
            break
        time.sleep(0.05)
    assert status["failed"] == 1 and status["errors"]
    sample(tmp_path / "good.mp4", 1)
    (tmp_path / "good.mp4").replace(tmp_path / "broken.mov")
    catalog.synchronize(rid)
    for _ in range(100):
        status = ok(client.get("/api/scan/status"))
        if status["pending"] == 0 and status["failed"] == 0:
            break
        time.sleep(0.05)
    assert status["failed"] == 0 and not status["errors"]


def test_cancel_failed_move_releases_reservation(client, tmp_path, monkeypatch):
    srcdir, dstdir = tmp_path / "src", tmp_path / "dst"
    srcdir.mkdir()
    dstdir.mkdir()
    src = srcdir / "demo.mp4"
    src.write_bytes(b"original")
    r1 = add(client, srcdir)
    r2 = add(client, dstdir)
    vid = items(client)[0]["id"]
    dst = dstdir / src.name
    with database() as db:
        token = moves.schedule(db, video(db, vid), root(db, r2), src.name, src, dst)["operation"]

    def full(_):
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(moves.os, "fsync", full)
        assert not moves.recover(token)

    status = ok(client.get("/api/scan/status"))
    assert any(m["token"] == token and m["error"] for m in status["moves"])
    assert client.delete(f"/api/roots/{r1}").status_code == 409

    ok(client.delete(f"/api/moves/{token}"))
    assert not ok(client.get("/api/scan/status"))["moves"]
    assert not list(dstdir.glob("*.part"))
    assert src.read_bytes() == b"original"
    ok(client.delete(f"/api/roots/{r1}"))


def test_login_rate_limit(client, monkeypatch):
    monkeypatch.setattr(auth, "LOGIN_LIMIT", 3)
    auth._failures.clear()
    ok(client.post("/api/settings/password", json={"password": "secret"}))
    ok(client.post("/api/auth/logout"))
    for _ in range(3):
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
    assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 429
    auth._failures.clear()
    ok(client.post("/api/auth/login", json={"password": "secret"}))
