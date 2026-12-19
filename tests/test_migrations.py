import sqlite3

import pytest

from backend import db as storage
from backend.db import database, initialize


def test_legacy_rollback_preserves_every_table_and_new_triggers(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        db.executescript(
            storage.BASE_SCHEMA
            + """
            CREATE UNIQUE INDEX livepaths ON videos(root_id,fold(rel_path)) WHERE status='active';
            CREATE TRIGGER revision_videos_UPDATE AFTER UPDATE OF notes ON videos BEGIN
                UPDATE library_revision SET value=value+1; END;
            INSERT INTO roots(name,path,storage_identity,created_at) VALUES('old','p','disk','then');
            INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,size_bytes,mtime,
                is_favorite,notes,play_count,last_position_sec)
                VALUES(1,'x.mp4','','x.mp4','.mp4','i',111,5,1,'keep',4,30);
            INSERT INTO folders VALUES(1,'');
            INSERT INTO tags VALUES(7,'Trip','trip');
            INSERT INTO video_tags VALUES(1,7);
            INSERT INTO plays VALUES(1,'session',4,1);
            INSERT INTO playing VALUES(1,'session');
            INSERT INTO moves(token,vid,src_root,src_rel,src_id,dst_root,dst_rel,phase)
                VALUES('key',1,1,'x.mp4','i',1,'y.mp4','new');
            INSERT INTO move_stage_names VALUES('key','nonce');
            INSERT INTO settings VALUES('password','hash');
        """
        )
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        before = {t: tuple(db.execute("SELECT * FROM " + t).fetchone()) for t in tables}
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "rating" not in {r[1] for r in db.execute("PRAGMA table_info(videos)")}
    migration = storage.migrate_v1

    def fail(conn):
        migration(conn)
        raise RuntimeError("inject")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v1", fail)
        with pytest.raises(RuntimeError, match="inject"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "rating" not in {r[1] for r in db.execute("PRAGMA table_info(videos)")}
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='change_state'").fetchone()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        for table, old in before.items():
            assert tuple(db.execute("SELECT * FROM " + table).fetchone())[: len(old)] == old
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert len(db.execute("PRAGMA foreign_key_list(video_tags)").fetchall()) == 2
        assert tuple(
            db.execute(
                "SELECT rating,cover_version,cover_req_version,cover_time_sec,cover_error FROM videos"
            ).fetchone()
        ) == (None, 1, 0, None, None)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,size_bytes,mtime)
                        VALUES(1,'X.mp4','','X.mp4','.mp4','i',3,2)"""
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE videos SET rating=2.5")

        def revision():
            return db.execute("SELECT value FROM library_revision").fetchone()[0]

        start = revision()
        db.execute("UPDATE videos SET last_position_sec=10")
        assert revision() == start
        for edit in [
            "UPDATE videos SET rating=5",
            "UPDATE videos SET cover_version=2",
            "UPDATE tags SET name='TRIP'",
            "DELETE FROM tags",
        ]:
            old = revision()
            db.execute(edit)
            assert revision() > old
        db.executescript(
            """DROP TRIGGER revision_videos_UPDATE;
            CREATE TRIGGER revision_videos_UPDATE AFTER UPDATE OF rating ON videos BEGIN
            UPDATE library_revision SET value=value+99; END;"""
        )
    initialize()
    with database() as db:
        assert (
            "+99"
            in db.execute("SELECT sql FROM sqlite_master WHERE name='revision_videos_UPDATE'").fetchone()[0]
        )


def test_fresh_upgrade_and_future_version(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert {"byrating", "byduration", "bycount", "livepaths"} <= {
            r[1] for r in db.execute("PRAGMA index_list(videos)")
        }
        db.execute("PRAGMA user_version=12")
    with pytest.raises(RuntimeError):
        initialize()


def test_v10_upgrade_preserves_people_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(storage, "SCHEMA_VERSION", 10)
        patch.setattr(storage, "migrate_v11", lambda db: None)
        initialize()
    with database() as db:
        db.execute("INSERT INTO people(name,hidden,created_at,updated_at) VALUES('小白',1,'t','t')")
    migrate = storage.migrate_v11

    def fail(db):
        migrate(db)
        raise RuntimeError("rollback")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v11", fail)
        with pytest.raises(RuntimeError, match="rollback"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert "starred" not in {r[1] for r in db.execute("PRAGMA table_info(people)")}
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert tuple(db.execute("SELECT name,hidden,starred FROM people").fetchone()) == ("小白", 1, 0)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE people SET starred=NULL")


def test_v1_upgrade_atomic_and_root_updates(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        storage.migrate_v1(db)
        db.execute("PRAGMA user_version=1")
        db.execute("INSERT INTO roots(path,name,storage_identity,created_at,last_scan_summary) "
                   "VALUES('p','old','disk','then','{}')")
        before = tuple(db.execute("SELECT * FROM roots").fetchone())
        original = db.execute("SELECT sql FROM sqlite_master WHERE name='revision_roots_UPDATE'").fetchone()[0]
    migrate = storage.migrate_v2

    def fail(db):
        migrate(db)
        raise RuntimeError("migration interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v2", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT sql FROM sqlite_master WHERE name='revision_roots_UPDATE'").fetchone()[0] == original
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert tuple(db.execute("SELECT * FROM roots").fetchone()) == before
        assert not db.execute("PRAGMA foreign_key_check").fetchall()

        def revisions():
            return tuple(db.execute("SELECT value,structural FROM library_revision,change_state").fetchone())

        old = revisions()
        db.execute("UPDATE roots SET name=name,last_scan_summary=NULL,last_scanned_at='now',error=NULL")
        assert revisions() == old
        for change in ["name='new'", "path='q'", "is_available=0", "is_configured=0", "error='failed'", "error=NULL"]:
            db.execute("UPDATE roots SET " + change)
            assert revisions() == tuple(v + 1 for v in old)
            old = revisions()


def test_v2_upgrade_rollback_and_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        storage.migrate_v1(db)
        storage.migrate_v2(db)
        db.execute("PRAGMA user_version=2")
        db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES('p','旧库','disk','then')")
        db.execute("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,notes,rating,cover_version,last_position_sec)
            VALUES(1,'x.mp4','','x.mp4','.mp4','i',123,456,'保留',4,5,61)""")
        db.execute("INSERT INTO tags VALUES(9,'V2','v2')")
        db.execute("INSERT INTO video_tags VALUES(1,9)")
        db.execute("INSERT INTO settings VALUES('password','hash')")
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        before = {t: [tuple(r) for r in db.execute("SELECT * FROM " + t)] for t in tables}

    migrate = storage.migrate_v3

    def fail(conn):
        migrate(conn)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v3", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('playlists','video_sprites')").fetchall()
        assert "playlist_revision" not in {r[1] for r in db.execute("PRAGMA table_info(change_state)")}
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        for table, rows in before.items():
            actual = [tuple(r) for r in db.execute("SELECT * FROM " + table)]
            if table == "videos":
                assert actual[0][-1] == storage.natural_key("x.mp4")
                actual = [r[:-1] for r in actual]
            if table == "tags":
                rows = [(*row, None) for row in rows]
            assert actual == ([(*rows[0], 0)] if table == "change_state" else rows)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        db.execute("DROP TRIGGER playlist_UPDATE")
        db.execute("CREATE TRIGGER playlist_UPDATE AFTER UPDATE ON playlists BEGIN SELECT 99; END")
    initialize()
    with database() as db:
        assert "SELECT 99" in db.execute("SELECT sql FROM sqlite_master WHERE name='playlist_UPDATE'").fetchone()[0]


def test_v3_upgrade_preserves_playlists_sprites_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        for migrate in (storage.migrate_v1, storage.migrate_v2, storage.migrate_v3):
            migrate(db)
        db.execute("PRAGMA user_version=3")
        db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES('p','旧库','disk','then')")
        db.execute("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,notes,rating) VALUES(1,'x.mp4','','x.mp4','.mp4','i',123,456,'保留',4)""")
        db.execute("INSERT INTO playlists VALUES(1,'旧片单','旧片单',3,'then','then')")
        db.execute("INSERT INTO playlist_items VALUES(1,1,0,'then')")
        db.execute("INSERT INTO video_sprites(video_id,source_size,version,status) VALUES(1,123,2,'ready')")
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        before = {t: db.execute("SELECT * FROM " + t).fetchall() for t in tables}
    migrate = storage.migrate_v4

    def fail(conn):
        migrate(conn)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v4", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert not db.execute("""SELECT 1 FROM sqlite_master WHERE name IN
            ('video_hashes','duplicate_cleanup_log','cleanup_pending','invalidate_hash')""").fetchall()
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        for table, rows in before.items():
            current = db.execute("SELECT * FROM " + table).fetchall()
            if table == "videos":
                assert [tuple(r) for r in rows] == [tuple(r)[:-1] for r in current]
            else:
                assert rows == current
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA foreign_key_list(video_hashes)").fetchone()["on_delete"] == "CASCADE"
        assert db.execute("PRAGMA index_list(duplicate_cleanup_log)").fetchone()["name"] == "cleanup_pending"


def test_v4_upgrade_keeps_pending_cleanup_and_is_atomic(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        for migrate in (storage.migrate_v1, storage.migrate_v2, storage.migrate_v3, storage.migrate_v4):
            migrate(db)
        db.execute("PRAGMA user_version=4")
        db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES('p','旧库','disk','t')")
        db.execute("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,notes,rating) VALUES(1,'a02.mp4','','a02.mp4','.mp4','i',12,4,'旧备注',5)""")
        db.execute("""INSERT INTO duplicate_cleanup_log(keep_video_id,trash_video_id,orig_path,
            trash_path,state,created_at,updated_at) VALUES(1,2,'a.mp4','.trash/b.mp4','pending','t','t')""")
    migrate = storage.migrate_library_v5

    def fail(conn):
        migrate(conn)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_library_v5", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "natural_sort_key" not in {r[1] for r in db.execute("PRAGMA table_info(videos)")}
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='video_visual_sigs'").fetchone()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('file_intents','play_generations')").fetchall()
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert tuple(db.execute("SELECT state,error FROM duplicate_cleanup_log").fetchone()) == ("pending", None)

        assert tuple(db.execute("SELECT notes,rating,natural_sort_key FROM videos").fetchone()) == (
            "旧备注", 5, storage.natural_key("a02.mp4"))
        assert db.execute("PRAGMA foreign_key_list(video_visual_sigs)").fetchone()["on_delete"] == "CASCADE"


def test_existing_recovery_v5_upgrades_to_v6(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        for migration in (storage.migrate_v1, storage.migrate_v2, storage.migrate_v3,
                          storage.migrate_v4, storage.migrate_v5):
            migration(db)
        db.execute("PRAGMA user_version=5")
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert "natural_sort_key" in {r[1] for r in db.execute("PRAGMA table_info(videos)")}
        assert db.execute("SELECT COUNT(*) FROM video_visual_sigs").fetchone()[0] == 0


def test_v5_to_v6_preserves_library_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with database() as db:
        for migration in (storage.migrate_v1, storage.migrate_v2, storage.migrate_v3,
                          storage.migrate_v4, storage.migrate_v5, storage.migrate_library_v5):
            migration(db)
        db.execute("PRAGMA user_version=5")
        db.execute("INSERT INTO roots(path,name,storage_identity,created_at) VALUES('p','旧库','disk','t')")
        db.execute("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,notes,rating) VALUES(1,'a02.mp4','','a02.mp4','.mp4','i',12,4,'旧备注',5)""")
        db.execute("INSERT INTO playlists VALUES(1,'收藏','收藏',3,'t','t')")
        db.execute("INSERT INTO playlist_items VALUES(1,1,0,'t')")
        db.execute("""INSERT INTO duplicate_cleanup_log(keep_video_id,trash_video_id,orig_path,
            trash_path,state,created_at,updated_at) VALUES(1,2,'a.mp4','.trash/b.mp4','done','t','t')""")
        before = {t: db.execute("SELECT * FROM " + t).fetchall()
                  for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    migration = storage.migrate_v6

    def fail(conn):
        migration(conn)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v6", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN "
                              "('smart_playlists','duplicate_undo_records')").fetchall()
    initialize()
    initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        for table, rows in before.items():
            assert db.execute("SELECT * FROM " + table).fetchall() == rows
        for table in ("smart_playlists", "duplicate_undo_records"):
            assert not db.execute("SELECT * FROM " + table).fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
