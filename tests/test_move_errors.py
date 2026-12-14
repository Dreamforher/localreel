import errno
from pathlib import Path

from backend import moves
from backend.db import database, initialize,root,video
from backend.paths import identity
from backend.catalog import synchronize


def test_copy_fails_preserving_original(tmp_path,monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR",str(tmp_path/"data"))
    initialize()
    srcdir,dstdir=tmp_path/"src",tmp_path/"dst"
    srcdir.mkdir()
    dstdir.mkdir()
    src=srcdir/"demo.mp4"
    src.write_bytes(b"original")
    dst=dstdir/src.name
    with database() as db:
        for p in (srcdir,dstdir):
            db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES(?,?,?,'now')",(str(p),p.name,identity(p)))
    synchronize(1)
    with database() as db:
        key=moves.schedule(db,video(db,1),root(db,2),src.name,src,dst)["operation"]
    def full(_):
        raise OSError(errno.ENOSPC,"disk full")
    with monkeypatch.context() as patch:
        patch.setattr(moves.os,"fsync",full)
        moves.recover(key)
    assert src.read_bytes()==b"original" and not dst.exists()
    with database() as db:
        assert "disk full" in db.execute("SELECT error FROM moves").fetchone()[0]
        assert video(db,1)["root_id"]==1
    moves.recover(key)
    assert not src.exists() and dst.read_bytes()==b"original"
