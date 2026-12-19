import logging
import os
from time import monotonic
import sqlite3
import re
from functools import lru_cache
from contextlib import contextmanager
from datetime import datetime, UTC
from pathlib import Path
from threading import RLock

from fastapi import HTTPException

BASE = Path(__file__).resolve().parents[1]
disk_lock = RLock()


@lru_cache(maxsize=32768)
def natural_key(name):
    # Encode numeric runs by significant length, digits, then padding. The
    # terminator sorts a prefix before a longer name. Filename cannot contain NUL.
    def digits(match):
        raw = match.group()
        number = str(int(raw))
        return f"0{len(number):04}{number}{len(raw):04}"

    return re.sub(r"\d+", digits, name.casefold()) + "\0" + name


def data():
    return Path(os.getenv("APP_DATA_DIR", BASE / "data")).resolve()


def now():
    return datetime.now(UTC).isoformat()


@contextmanager
def host_lock():
    """Allow one host to run file and recovery workers for this data directory."""
    import msvcrt

    directory = data()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "host.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(f"无法独占数据库目录，请检查是否已启动映库：{directory}") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


class Connection(sqlite3.Connection):
    def execute(self, sql, parameters=(), /):
        if sql != "BEGIN IMMEDIATE":
            return super().execute(sql, parameters)
        start = monotonic()
        try:
            return super().execute(sql, parameters)
        finally:
            elapsed = monotonic() - start
            if elapsed >= .1:
                logging.getLogger(__name__).warning("SQLite 写锁等待 %.3f 秒", elapsed)


_connection_gate = RLock()
_open_connections = set()


@contextmanager
def exclusive_database():
    # Never wait for a connection whose owner might be waiting for disk_lock.
    with _connection_gate:
        if _open_connections:
            raise HTTPException(409, "数据库正在使用，请稍后重试")
        with database() as conn:
            yield conn


@contextmanager
def database():
    with _connection_gate:
        conn = sqlite3.connect(data() / "app.db", timeout=20, factory=Connection)
        _open_connections.add(conn)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.create_function("natural_key", 1, natural_key, deterministic=True)
    conn.create_function("fold", 1, lambda s: (s or "").casefold(), deterministic=True)
    try:
        with conn:
            yield conn
    finally:
        conn.close()
        with _connection_gate:
            _open_connections.remove(conn)


SCHEMA_VERSION = 11

# Execute statements separately. executescript would implicitly commit a pending transaction.
BASE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS roots(
        id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT NOT NULL,name TEXT NOT NULL,
        storage_identity TEXT NOT NULL UNIQUE,is_available INTEGER DEFAULT 1,
        is_configured INTEGER DEFAULT 1,created_at TEXT NOT NULL,last_scanned_at TEXT,error TEXT);
    CREATE TABLE IF NOT EXISTS folders(root_id INTEGER REFERENCES roots,path TEXT,
        PRIMARY KEY(root_id,path));
    CREATE TABLE IF NOT EXISTS videos(
        id INTEGER PRIMARY KEY AUTOINCREMENT,root_id INTEGER NOT NULL REFERENCES roots,
        rel_path TEXT NOT NULL,folder_rel_path TEXT NOT NULL,filename TEXT NOT NULL,ext TEXT NOT NULL,
        file_identity TEXT NOT NULL,size_bytes INTEGER NOT NULL,mtime REAL NOT NULL,
        status TEXT DEFAULT 'active',trash_rel_path TEXT,deleted_at TEXT,created_at TEXT,updated_at TEXT,
        thumb_status TEXT DEFAULT 'pending',duration_sec REAL,width INTEGER,height INTEGER,
        video_codec TEXT,audio_codec TEXT,is_favorite INTEGER DEFAULT 0,notes TEXT DEFAULT '',
        play_count INTEGER DEFAULT 0,last_played_at TEXT,last_position_sec REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE IF NOT EXISTS library_revision(id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL);
    INSERT OR IGNORE INTO library_revision VALUES(1,0);
    CREATE TABLE IF NOT EXISTS moves(token TEXT PRIMARY KEY,vid INTEGER NOT NULL REFERENCES videos,
        src_root INTEGER NOT NULL REFERENCES roots,src_rel TEXT NOT NULL,src_id TEXT NOT NULL,
        size INTEGER,mtime_ns INTEGER,dst_root INTEGER NOT NULL REFERENCES roots,dst_rel TEXT NOT NULL,
        temp_id TEXT,checksum TEXT,phase TEXT NOT NULL,error TEXT);
    CREATE TABLE IF NOT EXISTS move_stage_names(token TEXT PRIMARY KEY REFERENCES moves,nonce TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS plays(vid INTEGER REFERENCES videos,session TEXT,seq INTEGER,counted INTEGER DEFAULT 0,PRIMARY KEY(vid,session));
    CREATE TABLE IF NOT EXISTS playing(vid INTEGER PRIMARY KEY REFERENCES videos,session TEXT);
    CREATE TABLE IF NOT EXISTS tags(id INTEGER PRIMARY KEY,name TEXT NOT NULL,key TEXT UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS video_tags(vid INTEGER REFERENCES videos ON DELETE CASCADE,
        tid INTEGER REFERENCES tags ON DELETE CASCADE,PRIMARY KEY(vid,tid));
    """


def migrate_v1(db):
    for statement in BASE_SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    for table, columns in {
        "roots": ["last_scan_summary TEXT"],
        "videos": [
            "rating INTEGER CHECK(rating IS NULL OR (typeof(rating)='integer' AND rating BETWEEN 1 AND 5))",
            "cover_version INTEGER DEFAULT 1",
            "cover_req_version INTEGER DEFAULT 0",
            "cover_time_sec REAL",
            "cover_error TEXT",
        ],
    }.items():
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for column in columns:
            if column.split()[0] not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
    for statement in (
        "CREATE UNIQUE INDEX IF NOT EXISTS rootpaths ON roots(fold(path)) WHERE is_configured=1",
        "CREATE UNIQUE INDEX IF NOT EXISTS livepaths ON videos(root_id,fold(rel_path)) WHERE status='active'",
        "CREATE INDEX IF NOT EXISTS byfolder ON videos(status,root_id,folder_rel_path)",
        "CREATE INDEX IF NOT EXISTS byfavorite ON videos(is_favorite)",
        "CREATE INDEX IF NOT EXISTS bymodified ON videos(mtime)",
        "CREATE INDEX IF NOT EXISTS bysize ON videos(size_bytes)",
        "CREATE INDEX IF NOT EXISTS byplayed ON videos(last_played_at)",
        "CREATE INDEX IF NOT EXISTS pending_media ON videos(thumb_status,status)",
        "CREATE INDEX IF NOT EXISTS byrating ON videos(rating)",
        "CREATE INDEX IF NOT EXISTS byduration ON videos(duration_sec)",
        "CREATE INDEX IF NOT EXISTS bycount ON videos(play_count)",
        "CREATE INDEX IF NOT EXISTS bytag ON video_tags(tid,vid)",
    ):
        db.execute(statement)
    # Keep the original single-column revision contract. Media-only updates can
    # be coalesced independently of edits that change membership or ordering.
    db.execute(
        "CREATE TABLE change_state(id INTEGER PRIMARY KEY CHECK(id=1), structural INTEGER, tag_max INTEGER)"
    )
    db.execute("INSERT INTO change_state SELECT 1,0,coalesce(max(id),0) FROM tags")
    db.execute(
        """CREATE TRIGGER remember_tag AFTER INSERT ON tags BEGIN
        UPDATE change_state SET tag_max=max(tag_max,NEW.id); END"""
    )
    structural = """root_id,rel_path,folder_rel_path,filename,ext,file_identity,
        size_bytes,mtime,status,trash_rel_path,deleted_at,is_favorite,notes,play_count,last_played_at,rating"""
    media = """thumb_status,duration_sec,width,height,video_codec,audio_codec,
        cover_version,cover_req_version,cover_time_sec,cover_error"""
    for table in ("roots", "videos", "folders", "video_tags", "tags"):
        for event in ("INSERT", "UPDATE", "DELETE"):
            name = f"revision_{table}_{event}"
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
            video_update = table == "videos" and event == "UPDATE"
            columns = f" OF {structural},{media}" if video_update else ""
            bump = "" if video_update else "UPDATE change_state SET structural=structural+1;"
            db.execute(
                f"""CREATE TRIGGER {name} AFTER {event}{columns} ON {table} BEGIN
                UPDATE library_revision SET value=value+1 WHERE id=1;
                {bump}
                END"""
            )
    db.execute(
        f"""CREATE TRIGGER structural_video_update AFTER UPDATE OF {structural} ON videos BEGIN
        UPDATE change_state SET structural=structural+1; END"""
    )


def migrate_v2(db):
    # Scan timestamps and summaries are consumed separately by the settings sheet.
    db.execute("DROP TRIGGER IF EXISTS revision_roots_UPDATE")
    db.execute(
        """CREATE TRIGGER revision_roots_UPDATE AFTER UPDATE ON roots
        WHEN OLD.name IS NOT NEW.name OR OLD.path IS NOT NEW.path
          OR OLD.storage_identity IS NOT NEW.storage_identity
          OR OLD.is_available IS NOT NEW.is_available
          OR OLD.is_configured IS NOT NEW.is_configured OR OLD.error IS NOT NEW.error
        BEGIN
            UPDATE library_revision SET value=value+1 WHERE id=1;
            UPDATE change_state SET structural=structural+1 WHERE id=1;
        END"""
    )


def migrate_v3(db):
    db.execute("ALTER TABLE change_state ADD COLUMN playlist_revision INTEGER NOT NULL DEFAULT 0")
    db.execute("""CREATE TABLE playlists(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        name_key TEXT NOT NULL UNIQUE, version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE playlist_items(
        playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        position INTEGER NOT NULL, added_at TEXT NOT NULL,
        PRIMARY KEY(playlist_id,video_id), UNIQUE(playlist_id,position))""")
    db.execute("CREATE INDEX playlist_video ON playlist_items(video_id)")
    for event in ("INSERT", "UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER playlist_{event} AFTER {event} ON playlists BEGIN
            UPDATE change_state SET playlist_revision=playlist_revision+1 WHERE id=1;
            END""")
    db.execute("""CREATE TABLE video_sprites(
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        source_size INTEGER NOT NULL DEFAULT 0, source_mtime_ns INTEGER NOT NULL DEFAULT 0,
        version INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
        cols INTEGER NOT NULL DEFAULT 6, rows INTEGER NOT NULL DEFAULT 4,
        frame_w INTEGER NOT NULL DEFAULT 192, frame_h INTEGER NOT NULL DEFAULT 108,
        frame_count INTEGER NOT NULL DEFAULT 0, pts_json TEXT NOT NULL DEFAULT '[]',
        bytes INTEGER NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX sprite_status ON video_sprites(status,updated_at)")
    db.execute("""CREATE TRIGGER invalidate_sprite AFTER UPDATE OF size_bytes,mtime,file_identity ON videos
        WHEN OLD.size_bytes IS NOT NEW.size_bytes OR OLD.mtime IS NOT NEW.mtime
            OR OLD.file_identity IS NOT NEW.file_identity
        BEGIN
            UPDATE video_sprites SET status='pending',retries=0,error='' WHERE video_id=NEW.id;
        END""")


def migrate_v4(db):
    db.execute("""CREATE TABLE video_hashes(
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        algo_version INTEGER NOT NULL, file_identity TEXT NOT NULL, source_size INTEGER NOT NULL,
        source_mtime_ns INTEGER NOT NULL, partial_sha256 TEXT NOT NULL DEFAULT '',
        full_sha256 TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)""")
    db.execute("""CREATE TRIGGER invalidate_hash AFTER UPDATE OF size_bytes,mtime,file_identity ON videos
        WHEN OLD.size_bytes IS NOT NEW.size_bytes OR OLD.mtime IS NOT NEW.mtime
            OR OLD.file_identity IS NOT NEW.file_identity
        BEGIN DELETE FROM video_hashes WHERE video_id=NEW.id; END""")
    db.execute("""CREATE TABLE duplicate_cleanup_log(
        id INTEGER PRIMARY KEY, keep_video_id INTEGER NOT NULL, trash_video_id INTEGER NOT NULL,
        orig_path TEXT NOT NULL, trash_path TEXT NOT NULL, state TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        root_id INTEGER, file_identity TEXT, source_size INTEGER, source_mtime_ns INTEGER)""")
    db.execute("CREATE INDEX cleanup_pending ON duplicate_cleanup_log(state,root_id)")


def migrate_v5(db):
    db.execute("""CREATE TABLE file_intents(
        vid INTEGER PRIMARY KEY REFERENCES videos, action TEXT NOT NULL,
        src_root INTEGER NOT NULL REFERENCES roots, src_rel TEXT NOT NULL,
        dst_root INTEGER NOT NULL REFERENCES roots, dst_rel TEXT NOT NULL,
        file_identity TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
        error TEXT)""")
    db.execute("ALTER TABLE duplicate_cleanup_log ADD COLUMN error TEXT")
    db.execute("""CREATE TABLE play_generations(
        vid INTEGER PRIMARY KEY REFERENCES videos ON DELETE CASCADE, generation INTEGER NOT NULL)""")


def migrate_library_v5(db):
    # V2.1.1 already shipped user_version 5 with only the recovery tables.
    # Maintain the key for ALL writers, including replay, restore and bulk imports.
    if "natural_sort_key" not in {r[1] for r in db.execute("PRAGMA table_info(videos)")}:
        db.execute("ALTER TABLE videos ADD COLUMN natural_sort_key TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE videos SET natural_sort_key=natural_key(filename)")
    for event in ("INSERT", "UPDATE OF filename"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS sort_key_{event.split()[0]} AFTER {event} ON videos
            BEGIN UPDATE videos SET natural_sort_key=natural_key(NEW.filename) WHERE id=NEW.id; END""")
    for name, key in {
        "natsort": "natural_sort_key", "natsort_desc": "natural_sort_key DESC",
        "size": "size_bytes", "mtime": "mtime",
        "duration": "CASE WHEN duration_sec>0 THEN duration_sec END",
    }.items():
        db.execute(f"CREATE INDEX IF NOT EXISTS idx_videos_active_{name} ON videos(status,{key},id)")
    db.execute("""CREATE TABLE IF NOT EXISTS video_visual_sigs(
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        sprite_version INTEGER NOT NULL, source_size INTEGER NOT NULL, source_mtime_ns INTEGER NOT NULL,
        algo_version INTEGER NOT NULL, valid_frames INTEGER NOT NULL, sig_json TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    # A cache clear resets sheet version numbers, so a version alone is insufficient.
    for event in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS visual_sig_{event} AFTER {event} ON video_sprites
            BEGIN DELETE FROM video_visual_sigs WHERE video_id=OLD.video_id; END""")


def migrate_v6(db):
    db.execute("""CREATE TABLE smart_playlists(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
        filters_json TEXT NOT NULL, sort TEXT NOT NULL DEFAULT 'name_asc',
        version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    for event in ("INSERT", "UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER smart_playlist_{event} AFTER {event} ON smart_playlists BEGIN
            UPDATE change_state SET playlist_revision=playlist_revision+1 WHERE id=1;
            END""")
    db.execute("""CREATE TABLE duplicate_undo_records(
        batch_id INTEGER PRIMARY KEY AUTOINCREMENT, keep_video_id INTEGER NOT NULL,
        snapshot_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'available'
            CHECK(state IN ('available','undone')), created_at TEXT NOT NULL, undone_at TEXT)""")
    db.execute("CREATE INDEX undo_recent ON duplicate_undo_records(created_at DESC,batch_id DESC)")


def migrate_v7(db):
    db.execute("""CREATE TABLE uploads(
        id TEXT PRIMARY KEY, root_id INTEGER REFERENCES roots, folder TEXT NOT NULL,
        filename TEXT NOT NULL, size_bytes INTEGER NOT NULL, conflict TEXT NOT NULL,
        offset INTEGER NOT NULL DEFAULT 0, part_identity TEXT NOT NULL,
        state TEXT DEFAULT 'uploading', rel_path TEXT)""")
    db.execute("ALTER TABLE duplicate_undo_records RENAME TO old_undo")
    db.execute("""CREATE TABLE duplicate_undo_records(
        batch_id INTEGER PRIMARY KEY AUTOINCREMENT, keep_video_id INTEGER NOT NULL,
        snapshot_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'available'
            CHECK(state IN ('available','undone','expired')), created_at TEXT NOT NULL, undone_at TEXT)""")
    if db.execute("SELECT 1 FROM old_undo LIMIT 1").fetchone():
        db.execute("INSERT INTO duplicate_undo_records SELECT * FROM old_undo")
    db.execute("DROP TABLE old_undo")
    db.execute("CREATE INDEX undo_recent ON duplicate_undo_records(created_at DESC,batch_id DESC)")


_aggregates = {}
_aggregate_lock = RLock()


def cached_aggregate(db, name, build, *, media=False):
    """Call inside a read transaction. Keep just the last snapshot per aggregate."""
    sql = "SELECT value FROM library_revision" if media else "SELECT structural FROM change_state"
    key = (db.execute("PRAGMA database_list").fetchone()[2], db.execute(sql).fetchone()[0])
    with _aggregate_lock:
        if name not in _aggregates or _aggregates[name][0] != key:
            _aggregates[name] = (key, build(db))
        return _aggregates[name][1]


def migrate_v8(db):
    db.execute("""CREATE TABLE IF NOT EXISTS video_markers(
        id INTEGER PRIMARY KEY,
        video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        start_sec REAL NOT NULL CHECK(start_sec>=0),
        end_sec REAL CHECK(end_sec>start_sec),
        title TEXT NOT NULL CHECK(trim(title)!=''),
        note TEXT NOT NULL DEFAULT '',
        tag_id INTEGER REFERENCES tags(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS markers_by_video ON video_markers(video_id,start_sec)")


def migrate_v9(db):
    if "parent_id" not in {r[1] for r in db.execute("PRAGMA table_info(tags)")}:
        db.execute("ALTER TABLE tags ADD COLUMN parent_id INTEGER REFERENCES tags(id) ON DELETE SET NULL")
    db.execute("CREATE INDEX IF NOT EXISTS tag_children ON tags(parent_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS tag_aliases(
        id INTEGER PRIMARY KEY, tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
        alias TEXT NOT NULL UNIQUE COLLATE NOCASE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS duplicate_ignores(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        video_a INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        video_b INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
        CHECK(video_a < video_b), UNIQUE(video_a,video_b,kind))""")
    db.execute("""CREATE TABLE IF NOT EXISTS rename_batches(
        id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot TEXT NOT NULL,
        created_at TEXT NOT NULL, undone_at TEXT)""")


def migrate_v10(db):
    db.execute("""CREATE TABLE IF NOT EXISTS face_runs(
        video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
        source_sig TEXT NOT NULL, model_version TEXT NOT NULL, status TEXT NOT NULL,
        face_count INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS people(
        id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', cover_face_id INTEGER,
        hidden INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS faces(
        id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
        person_id INTEGER REFERENCES people(id) ON DELETE SET NULL, timestamp_sec REAL NOT NULL,
        box_json TEXT NOT NULL, quality REAL NOT NULL DEFAULT 0, embedding BLOB NOT NULL,
        thumb_rel TEXT NOT NULL DEFAULT '', excluded INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, manual INTEGER NOT NULL DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS faces_video ON faces(video_id)")
    db.execute("CREATE INDEX IF NOT EXISTS faces_person ON faces(person_id)")


def migrate_v11(db):
    if "starred" not in {r[1] for r in db.execute("PRAGMA table_info(people)")}:
        db.execute("ALTER TABLE people ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")


def initialize():
    (data() / "thumbnails").mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"Unsupported database version: {version}")
        if version == 0:
            migrate_v1(db)
        if version < 2:
            migrate_v2(db)
        if version < 3:
            migrate_v3(db)
        if version < 4:
            migrate_v4(db)
        if version < 5:
            migrate_v5(db)
        migrate_library_v5(db)
        if version < 6:
            migrate_v6(db)
        if version < 7:
            migrate_v7(db)
        if version < 8:
            migrate_v8(db)
        if version < 9:
            migrate_v9(db)
        if version < 10:
            migrate_v10(db)
        if version < 11:
            migrate_v11(db)
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    with _aggregate_lock:
        _aggregates.clear()


def one(db, sql, args):
    row = db.execute(sql, args).fetchone()
    if row is None:
        raise HTTPException(404, "记录不存在")
    return dict(row)


def root(db, rid):
    return one(db, "SELECT * FROM roots WHERE id=?", (rid,))


def video(db, vid):
    return one(db, "SELECT * FROM videos WHERE id=?", (vid,))
