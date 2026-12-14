import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

from backend.db import database, initialize
from backend.paths import checked, component, identity
import run


def test_start_and_init(client):
    assert "映库" in client.get("/").text
    with database() as db:
        assert db.execute("pragma journal_mode").fetchone()[0] == "wal"
        assert db.execute("pragma foreign_keys").fetchone()[0] == 1
        rid = db.execute("insert into roots(name,path,storage_identity,created_at) values('a','a','a','today')").lastrowid
        sql = """insert into videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,size_bytes,mtime,status)
                 values(?,'a.mp4','','a.mp4','.mp4','file',123,1,?)"""
        db.execute(sql, (rid,'active'))
        db.execute(sql, (rid,'trashed'))
    initialize()
    with pytest.raises(sqlite3.IntegrityError), database() as db:
        db.execute("update roots set name='wrong'")
        db.execute(sql, (rid,'active'))
    with database() as db:
        assert tuple(db.execute("select id,name from roots").fetchone()) == (rid,"a")


def test_missing_tool(monkeypatch):
    monkeypatch.setattr(run.shutil,"which",lambda name: None if name=="ffprobe" else name)
    with pytest.raises(SystemExit,match="ffprobe"):
        run.main()


def test_second_host_cannot_start_workers_on_same_library(client):
    from backend.db import BASE
    command = [
        sys.executable, "-c",
        "from backend.db import host_lock\nwith host_lock(): print('acquired')",
    ]
    result = subprocess.run(command, cwd=BASE, capture_output=True)
    assert result.returncode != 0
    assert b"RuntimeError" in result.stderr
    assert b"acquired" not in result.stdout
    assert client.get("/api/stats").json()["total"] == 0


@pytest.mark.parametrize("name",["..","", ".trash","x:y","NUL.txt","a/b","bad.","bad "])
def test_reject_names(name):
    with pytest.raises(HTTPException):
        component(name)


def test_volume_and_directory_identity(tmp_path):
    locations = [Path(p) for p in os.listdrives() if Path(p).is_dir()]
    volumes = {identity(p).split("/")[0] for p in locations}
    print("actual volumes:", [(str(p),identity(p)) for p in locations])
    assert len(volumes) >= 2
    base = tmp_path / "root"
    base.mkdir()
    known = {"path":str(base),"storage_identity":identity(base),"is_configured":1}
    origin = tmp_path / "original"
    base.rename(origin)
    with pytest.raises(HTTPException):
        checked(known)
    base.mkdir()
    with pytest.raises(HTTPException):
        checked(known)
    base.rmdir()
    origin.rename(base)
    assert checked(known)==base
    other = next(p for p in locations if p.stat().st_dev != base.stat().st_dev)
    with pytest.raises(HTTPException):
        checked({**known,"path":str(other)})


def test_junction(tmp_path):
    base, other = tmp_path/"root",tmp_path/"other"
    base.mkdir()
    other.mkdir()
    subprocess.run(["cmd","/d","/c","mklink","/J",str(base/"link"),str(other)],check=True)
    with pytest.raises(HTTPException):
        checked({"path":str(base),"storage_identity":identity(base),"is_configured":1},"link")
