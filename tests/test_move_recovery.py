import hashlib
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from backend import moves
from backend.db import BASE, database, root, video
from test_disk_edges import staged_move
from live import live_server, start_server, stop_server


def wait_for(fn):
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        try:
            value=fn()
            if value:
                return value
        except httpx.TransportError:
            pass
        time.sleep(.1)
    raise AssertionError("operation timed out")


@pytest.mark.parametrize("stage,variant",[("copying","normal"),("published","normal"),("indexed","normal"),
    ("cleaned","normal"),("copying","offline"),("published","target-conflict"),("indexed","source-conflict")])
def test_crash_recovery(tmp_path,stage,variant):
    second=Path(os.getenv("APP_TEST_SECOND_VOLUME","E:/"))
    assert second.stat().st_dev!=tmp_path.stat().st_dev,"需要两个不同的实际卷"
    with TemporaryDirectory(prefix="rasbora-test-",dir=second) as target:
        src=tmp_path/"movies"
        src.mkdir()
        original=src/"sample.mp4"
        original.write_bytes(os.urandom(2_000_000))
        expected=hashlib.sha256(original.read_bytes()).digest()
        final=Path(target)/original.name
        data=tmp_path/"data"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        env={**os.environ,"TEST_STOP_STAGE":stage,"APP_PORT":str(port),"APP_DATA_DIR":str(data)}
        env.pop("APP_PASSWORD",None)
        proc = start_server([sys.executable, "tests/crash_server.py"], cwd=BASE, env=env)
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}") as c:
                wait_for(lambda:c.get("/").status_code==200)
                for p in (src,target):
                    res=c.post("/api/roots",json={"path":str(p)})
                    res.raise_for_status()
                    rid=res.json()["id"]
                wait_for(lambda:not c.get("/api/scan/status").json()["scanning"])
                vid=c.get("/api/videos").json()["items"][0]["id"]
                path=f"/api/videos/{vid}"
                c.patch(path+"/meta",json={"is_favorite":True,"notes":"note","tags":["tag"]}).raise_for_status()
                c.post(path+"/progress",json={"session":"pc","seq":0,"started":True}).raise_for_status()
                c.post(path+"/progress",json={"session":"pc","seq":1,"position":20,"duration":100,"played":5}).raise_for_status()
                c.post(path+"/move",json={"root_id":rid}).raise_for_status()
                assert proc.wait(20)==71
        finally:
            stop_server(proc, port)
        if variant=="offline":
            src.rename(tmp_path/"disconnected")
        if variant=="target-conflict":
            final.write_bytes(b"external")
        if variant=="source-conflict":
            original.write_bytes(b"external")
        with live_server(data) as url,httpx.Client(base_url=url) as c:
            def pending():
                return c.get("/api/scan/status").json()["moves"]
            if variant!="normal":
                wait_for(lambda:any(m["error"] for m in pending()))
                if variant=="offline":
                    (tmp_path/"disconnected").rename(src)
                else:
                    assert original.exists() and final.exists()
                    assert (final if variant=="target-conflict" else original).read_bytes()==b"external"
                    return
            wait_for(lambda:not pending())
            assert not original.exists() and hashlib.sha256(final.read_bytes()).digest()==expected
            item=c.get(path).json()
            assert (item["root_id"],item["id"],item["notes"],item["tags"],item["is_favorite"],item["play_count"],item["last_position_sec"])==(rid,vid,"note",["tag"],1,1,20)
            assert not list(Path(target).glob("*.part"))
        with live_server(data) as url,httpx.Client(base_url=url) as c:
            wait_for(lambda:not c.get("/api/scan/status").json()["scanning"])
            assert [v["id"] for v in c.get("/api/videos").json()["items"]]==[vid]
            assert hashlib.sha256(final.read_bytes()).digest()==expected


def test_stale_active_destination_rejected_and_legacy_job_replayed(staged_move):
    from fastapi import HTTPException
    key, src, part, dst = staged_move
    with database() as db:
        db.execute("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,notes) VALUES(2,?,'',?,'.mp4','old',123,456,'保留')""", (dst.name, dst.name))
        with pytest.raises(HTTPException, match="重新扫描"):
            moves.schedule(db, video(db, 1), root(db, 2), dst.name, src, dst)
    part.rename(dst)
    assert moves.recover(key)
    assert dst.read_bytes() == b"original content" and not src.exists()
    with database() as db:
        assert video(db, 1)["root_id"] == 2
        assert video(db, 2)["status"] == "missing" and video(db, 2)["notes"] == "保留"


@pytest.mark.parametrize("published", [True, False])
def test_stop_during_digest_preserves_job(staged_move, monkeypatch, published):
    from threading import Event
    key, src, part, dst = staged_move
    payload = b"abc" * 1_000_000
    src.write_bytes(payload)
    part.write_bytes(payload)
    if published:
        part.rename(dst)
    with database() as db:
        db.execute("UPDATE moves SET checksum=?,size=?,mtime_ns=? WHERE token=?",
                   (hashlib.sha256(payload).hexdigest(), len(payload), src.stat().st_mtime_ns, key))
    stop = Event()
    chunks = []

    def interrupt(stage):
        if stage == "digesting":
            chunks.append(stage)
            stop.set()

    with monkeypatch.context() as patch:
        patch.setattr(moves, "checkpoint", interrupt)
        assert not moves.recover(key, stop)
    assert chunks == ["digesting"]
    assert src.exists() and (dst if published else part).exists()
    with database() as db:
        assert tuple(db.execute("SELECT phase,error FROM moves").fetchone()) == ("verified", None)
    assert moves.recover(key) and dst.read_bytes() == payload and not src.exists()
