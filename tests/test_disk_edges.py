import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from backend import catalog, moves
from backend.catalog import synchronize
from backend.db import database, initialize, root, video
from backend.paths import identity
from fastapi import HTTPException


def test_cancel_cannot_lose_published_move(staged_move):
    key, src, part, dst = staged_move
    part.rename(dst)
    with pytest.raises(HTTPException) as error:
        moves.cancel(key)
    assert error.value.status_code == 409
    assert moves.recover(key)
    assert not src.exists() and dst.read_bytes() == b"original content"


def test_cancellation_cannot_discard_only_complete_copy(staged_move):
    key, src, part, dst = staged_move
    src.rename(src.with_suffix(".offline"))
    with pytest.raises(HTTPException) as error:
        moves.cancel(key)
    assert error.value.status_code == 409
    assert part.read_bytes() == b"original content"


def test_late_retry_after_cancel_is_harmless(staged_move):
    key, src, part, dst = staged_move
    assert moves.cancel(key)["ok"]
    assert moves.recover(key)
    assert src.read_bytes() == b"original content"
    assert not dst.exists() and not part.exists()


def test_cancel_during_copy_stops_before_publication(staged_move, monkeypatch):
    key, src, part, dst = staged_move
    with database() as db:
        db.execute("UPDATE moves SET phase='copy', checksum=NULL WHERE token=?", (key,))
    copying = Event()
    resume = Event()

    def pause(stage):
        if stage == "copying":
            copying.set()
            assert resume.wait(8)

    monkeypatch.setattr(moves, "checkpoint", pause)
    with ThreadPoolExecutor(2) as executor:
        worker = executor.submit(moves.recover, key)
        assert copying.wait(5)
        cancel = executor.submit(moves.cancel, key)
        try:
            with moves._claims:
                assert moves._claims.wait_for(
                    lambda: moves._active_moves[key].is_set(), timeout=3
                )
        finally:
            resume.set()
        assert cancel.result()["ok"]
        worker.result()
    assert not part.exists() and not dst.exists()
    assert src.read_bytes() == b"original content"
    with database() as db:
        assert not db.execute("SELECT token FROM moves WHERE token=?", (key,)).fetchone()


@pytest.fixture
def staged_move(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    initialize()
    source = tmp_path / "movies"
    source.mkdir()
    src = source / "旅行🎬.mp4"
    src.write_bytes(b"original content")
    second = Path(os.getenv("APP_TEST_SECOND_VOLUME", "E:/"))
    assert second.stat().st_dev != source.stat().st_dev, "需要两个不同的实际卷"
    with TemporaryDirectory(prefix="rasbora-edge-", dir=second) as target:
        dst = Path(target) / src.name
        with database() as db:
            for p in (source, dst.parent):
                db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES(?,?,?,'now')",
                           (str(p), p.name, identity(p)))
        synchronize(1)
        with database() as db:
            key = moves.schedule(db, video(db, 1), root(db, 2), src.name, src, dst)["operation"]
            for phase in ("new", "copy"):
                job = db.execute("SELECT * FROM moves WHERE token=?", (key,)).fetchone()
                assert job["phase"] == phase
                moves.advance(db, job)
        part, = dst.parent.glob("*.part")
        yield key, src, part, dst


def test_recovery_close_interrupts_copy_and_allows_replay(staged_move, monkeypatch):
    key, src, part, dst = staged_move
    content = b"x" * (3 * 1024**2)
    src.write_bytes(content)
    with database() as db:
        db.execute("UPDATE moves SET phase='copy', checksum=NULL, size=?, mtime_ns=? WHERE token=?",
                   (len(content), src.stat().st_mtime_ns, key))
    copying = Event()
    ready = Event()

    def pause(stage):
        if stage == "copying":
            assert ready.wait(5)
            copying.set()
            assert worker.stop.wait(5)

    with monkeypatch.context() as patch:
        patch.setattr(moves, "checkpoint", pause)
        worker = moves.Recovery()
        ready.set()
        try:
            assert copying.wait(5)
        finally:
            worker.close()
    assert not worker.thread.is_alive()
    assert src.read_bytes() == content and not dst.exists()
    assert 0 < part.stat().st_size < len(content)
    with database() as db:
        assert tuple(db.execute("SELECT phase,error FROM moves WHERE token=?", (key,)).fetchone()) == ("copy", None)
    assert moves.recover(key)
    assert dst.read_bytes() == content and not src.exists() and not part.exists()


def test_recovery_stop_before_publish_and_during_scan(staged_move, monkeypatch):
    key, src, part, dst = staged_move
    stop = Event()
    digest = moves.digest

    def stop_after_digest(file, *signals):
        result = digest(file, *signals)
        stop.set()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(moves, "digest", stop_after_digest)
        assert not moves.recover(key, stop=stop)
    assert src.read_bytes() == part.read_bytes() and not dst.exists()
    stop.clear()
    scans = []

    def interrupt_scan(rid, signal):
        scans.append((rid, signal))
        stop.set()
        catalog.check_stop(signal)

    monkeypatch.setattr(catalog, "synchronize", interrupt_scan)
    assert not moves.recover(key, stop=stop)
    assert scans == [(1, stop)]
    assert dst.read_bytes() == b"original content" and not src.exists()


def test_publish_collision_after_verification(staged_move, monkeypatch):
    key, src, part, dst = staged_move
    original_publish = moves.publish

    def another_file_wins(file, destination):
        destination.write_bytes(b"someone else's file")
        original_publish(file, destination)

    with monkeypatch.context() as patch:
        patch.setattr(moves, "publish", another_file_wins)
        assert not moves.recover(key)
    assert dst.read_bytes() == b"someone else's file"
    assert src.read_bytes() == part.read_bytes() == b"original content"
    with database() as db:
        assert video(db, 1)["root_id"] == 1
    dst.unlink()
    assert moves.recover(key)
    assert list(dst.parent.iterdir()) == [dst]
    assert dst.read_bytes() == b"original content" and not src.exists()


def test_modified_staging_copy_is_never_published(staged_move):
    key, src, part, dst = staged_move
    part.write_bytes(b"externally changed")
    assert not moves.recover(key)
    assert not dst.exists() and src.read_bytes() == b"original content"
    assert part.read_bytes() == b"externally changed"
    with database() as db:
        assert video(db, 1)["root_id"] == 1
        job = db.execute("SELECT phase,error FROM moves WHERE token=?", (key,)).fetchone()
        assert job["phase"] == "verified" and "临时副本已改变" in job["error"]


def test_reader_blocks_cleanup_until_release(staged_move):
    key, src, part, dst = staged_move
    with moves.held(src):
        assert not moves.recover(key)
        assert not part.exists() and src.read_bytes() == dst.read_bytes() == b"original content"
        with database() as db:
            assert video(db, 1)["root_id"] == 2
            job = db.execute("SELECT phase,error FROM moves WHERE token=?", (key,)).fetchone()
            assert job["phase"] == "indexed" and job["error"]
    assert moves.recover(key)
    assert not src.exists() and list(dst.parent.iterdir()) == [dst]


def test_verified_handle_reused_only_during_continuous_cleanup(staged_move, monkeypatch):
    key, src, part, dst = staged_move
    calls = []
    digest = moves.digest

    def record(file, *signals):
        calls.append(moves.handle_id(file))
        return digest(file, *signals)

    monkeypatch.setattr(moves, "digest", record)
    assert moves.recover(key)
    assert calls.count(identity(dst)) == 1 and len(calls) == 2
    assert not src.exists() and dst.read_bytes() == b"original content"
