"""Integration tests for the V2.2-A scheduling, persistence and browser boundaries."""
import re
import time
from threading import Event, Thread
from types import SimpleNamespace

from PIL import Image, ImageDraw
from playwright.sync_api import expect

from backend import catalog, duplicate_visual, library, media, playback, scheduler, sprites
from backend.db import BASE, database, natural_key
from test_catalog import add, items, ok, wait
from test_phase10_ui import browser_library
from test_v2_1_duplicates import scan, setup_movies


def test_priority_per_root_and_global_decode_budget(client, monkeypatch):
    state = client.app.state
    budget = state.scheduler
    assert budget is state.recovery.scheduler is state.media.scheduler is state.scans.scheduler
    assert budget is state.sprites.scheduler is state.duplicates.scheduler
    assert state.sprites.low_priority is budget.low_priority
    monkeypatch.setattr(playback.activity, "active", lambda: False)
    with budget.claim(scheduler.RECOVERY, 1, 2):
        assert budget.busy(scheduler.MANUAL, 1) and budget.busy(scheduler.SCAN, 2)
        assert not budget.busy(scheduler.SCAN, 3)
    with budget.claim(scheduler.MANUAL, 2):
        assert budget.busy(scheduler.SCAN, 2)
        assert not budget.busy(scheduler.RECOVERY, 2)
    with budget.claim(scheduler.SCAN, 1):
        assert budget.busy(scheduler.COVER, 1) and budget.busy(scheduler.LOW, 1)
        assert not budget.busy(scheduler.LOW, 2)
    with budget.claim(scheduler.COVER, 1):
        assert budget.busy(scheduler.LOW, 2)
        assert not budget.busy(scheduler.SCAN, 1)
        resumed = Event()
        thread = Thread(target=lambda: (state.duplicates.pause(2), resumed.set()))
        thread.start()
        assert not resumed.wait(.1)
    thread.join(2)
    assert resumed.is_set()
    monkeypatch.setattr(playback.activity, "active", lambda: True)
    assert budget.busy(scheduler.LOW, 1)


def test_rescan_coalesces_but_keeps_tail_and_retries_false(client, monkeypatch):
    scans = client.app.state.scans
    started, resume = Event(), Event()
    calls = []

    def synchronize(rid, stop, manual):
        calls.append(rid)
        if len(calls) == 1:
            started.set()
            assert resume.wait(5)
        return len(calls) != 3

    monkeypatch.setattr(catalog, "synchronize", synchronize)
    scans.add(1)
    try:
        assert started.wait(2)
        for _ in range(8):
            scans.scheduler.rescan(scans, 1, 2)
    finally:
        resume.set()
    wait(client)
    assert calls == [1, 2, 1, 1]


def test_broadcast_before_join_and_shared_deadline(caplog, record_testsuite_property):
    workers = [SimpleNamespace(stop=Event()) for _ in range(5)]
    def drain():
        for worker in workers:
            worker.stop.wait(2)
    for worker in workers:
        worker.thread = Thread(target=drain)
        worker.thread.start()
    start = time.perf_counter()
    assert not scheduler.shutdown(workers, timeout=1)
    elapsed = time.perf_counter() - start
    record_testsuite_property("broadcast_seconds", round(elapsed, 5))
    assert elapsed < .5
    blocked = Event()
    try:
        for worker in workers:
            worker.thread = Thread(target=blocked.wait, args=(2,))
            worker.thread.start()
        start = time.perf_counter()
        assert len(scheduler.shutdown(workers, timeout=.1)) == 5
        assert time.perf_counter() - start < .4
        assert len(caplog.records) >= 5
    finally:
        blocked.set()
        for worker in workers:
            worker.thread.join(2)


def test_natural_key_equivalence_rename_restore_and_cursor(client, tmp_path):
    folder = tmp_path / "root"
    folder.mkdir()
    names = ["zz02", "ZZ2", "zz002", "zz20", "雪００2", "雪2", "雪١٠", "雪02", "6", "06", "Ä4", "中a2B3"]
    for name in names:
        (folder / (name + ".mp4")).touch()
    add(client, folder)
    wait(client, media=True)

    def legacy(name):
        def digits(match):
            raw = match.group()
            number = str(int(raw))
            return f"0{len(number):04}{number}{len(raw):04}"
        return re.sub(r"\d+", digits, name.casefold()) + chr(0) + name

    for order in ("asc", "desc"):
        rows = []
        params = dict(page_size=3, order=order)
        while True:
            page = ok(client.get("/api/videos", params=params))
            rows.extend(page["items"])
            if not page["next_cursor"]:
                break
            params["cursor"] = page["next_cursor"]
        assert [r["filename"] for r in rows] == sorted(
            [n + ".mp4" for n in names], key=legacy, reverse=order == "desc")
    vid = rows[0]["id"]
    url = f"/api/videos/{vid}"
    ok(client.post(url + "/rename", json={"name": "新名0005.mp4"}))
    assert client.get("/api/videos", params=params).status_code == 409
    ok(client.delete(url))
    ok(client.post(f"/api/trash/{vid}/restore"))
    with database() as db:
        assert db.execute("SELECT natural_sort_key FROM videos WHERE id=?", (vid,)).fetchone()[0] == legacy("新名0005.mp4")
        for name, key in db.execute("SELECT filename,natural_sort_key FROM videos"):
            assert legacy(name) == key == natural_key(name)


def test_aggregate_cache_versions(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    folder.mkdir()
    (folder / "a.mp4").touch()
    add(client, folder)
    wait(client, media=True)
    hits = []
    def track(fn):
        def call(db):
            hits.append(fn.__name__)
            return fn(db)
        return call
    for module, name in ((catalog, "_trees"), (library, "_stats"), (media, "_counts")):
        monkeypatch.setattr(module, name, track(getattr(module, name)))
    with database() as db:
        db.execute("UPDATE videos SET is_favorite=1")
    def check():
        assert ok(client.get("/api/stats"))["favorites"] == 1
        assert ok(client.get("/api/folders/tree"))[0]["count"] == 1
        ok(client.get("/api/scan/status"))
    check()
    check()
    assert hits == ["_stats", "_trees", "_counts"]
    with database() as db:
        db.execute("UPDATE videos SET cover_version=cover_version+1")
    check()
    assert hits[3:] == ["_counts"]
    with database() as db:
        db.execute("UPDATE videos SET rating=4")
    check()
    assert hits[4:] == hits[:3]


def test_visual_cache_reuse_invalidation_and_cap(client, tmp_path, monkeypatch):
    folder = tmp_path / "movies"
    _, ids = setup_movies(client, folder, {"a": b"a", "b": b"bb", "c": b"ccc"})
    with database() as db:
        db.execute("UPDATE videos SET duration_sec=100")
        for name, vid in ids.items():
            path = sprites.cache() / f"{vid}.jpg"
            sheet = Image.new("RGB", (1152, 432), "red")
            ImageDraw.Draw(sheet).rectangle((192, 0, 383, 107), fill="white")
            sheet.save(path)
            source = (folder / (name + ".mp4")).stat()
            db.execute("""INSERT INTO video_sprites(video_id,source_size,source_mtime_ns,version,status,
                frame_count,pts_json,bytes) VALUES(?,?,?,1,'ready',2,'[0,80]',?)""",
                (vid, source.st_size, source.st_mtime_ns, path.stat().st_size))
    calls = []
    extract = duplicate_visual.extract_frames
    def counted(raw, sheet, duration):
        calls.append(sheet["video_id"])
        return extract(raw, sheet, duration)
    monkeypatch.setattr(duplicate_visual, "extract_frames", counted)
    assert scan(client, mode="visual")[0]["visual_groups"] == 3
    with database() as db:
        assert db.execute("SELECT count(*) FROM video_visual_sigs WHERE valid_frames=2").fetchone()[0] == 3
    assert scan(client, mode="visual")[0]["visual_groups"] == 3 and len(calls) == 3
    with database() as db:
        db.execute("UPDATE video_sprites SET version=2 WHERE video_id=?", (ids["b"],))
    monkeypatch.setattr(duplicate_visual, "MAX_COMPARISONS", 1)
    status, result = scan(client, mode="visual")
    assert len(calls) == 4 and calls[-1] == ids["b"]
    assert status["comparisons"] == 1 and status["truncated"] and result["truncated"]
    monkeypatch.setattr(duplicate_visual, "ALGO_VERSION", 2)
    scan(client, mode="visual")
    assert len(calls) == 7


def test_playlist_ids_and_pages(client, tmp_path):
    folder = tmp_path / "films"
    folder.mkdir()
    for n in range(5):
        (folder / f"{n}.mp4").touch()
    add(client, folder)
    ids = [v["id"] for v in items(client)][::-1]
    pid = ok(client.post("/api/playlists", json={"name": "片单"}))["id"]
    path = f"/api/playlists/{pid}"
    ok(client.post(path + "/items", json={"video_ids": ids}))
    with database() as db:
        db.execute("UPDATE videos SET status='missing' WHERE id=?", (ids[0],))
    assert ok(client.get(path + "?ids_only=true"))["ids"] == ids[1:]
    assert [v["id"] for v in ok(client.get(path + "?page=2&page_size=2"))["items"]] == ids[2:4]


def test_browser_store_local_update_and_engine(tmp_path, monkeypatch):
    js = BASE / "frontend" / "js"
    assert "./app.js" not in (js / "queue.js").read_text(encoding="utf8")
    assert "document." not in (js / "store.js").read_text(encoding="utf8")
    with browser_library(tmp_path, monkeypatch) as (page, api):
        page.wait_for_function("document.querySelector('#stats').textContent.includes('2 部')")
        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/api/videos?" in r.url else None)
        page.evaluate("""() => {
            const cards = document.querySelectorAll('article');
            window.savedCards = [...cards];
            cards[1].removeAttribute('data-online');
        }""")
        page.locator("article .favorite").first.click()
        page.wait_for_function("!savedCards[0].isConnected")
        expect(page.locator("#stats")).to_contain_text("1 收藏")
        assert page.evaluate("savedCards[1].isConnected")
        assert not requests
        assert page.evaluate("""async () => {
            const store = await import('/assets/js/store.js');
            const ids = store.onlineSnapshot();
            const frozen = store.startQueue(ids);
            ids.pop();
            return frozen.length === 2 && !!store.state.videos.get(frozen[0]).is_favorite;
        }""")
        result = page.evaluate("""async () => {
            const { createPlayerEngine, registerPlayerEngine, describeSource } =
                await import('/assets/js/player-engine.js');
            const v = document.createElement('video');
            document.createElement('div').append(v);
            Object.defineProperty(v, 'buffered', {value: {length: 2, start: i => i*5, end: i => i*5+3}});
            const engine = createPlayerEngine(undefined, v, {session: 'test'});
            const {buffered, capabilities} = structuredClone(engine.getState());
            let session;
            engine.on('pause', e => session = e.session);
            v.dispatchEvent(new Event('pause'));
            const done = engine.destroy();
            await done;
            registerPlayerEngine('mock', () => ({value: 42}));
            const ui = await import('/assets/js/ui.js');
            ui.setTransport(async (path, method) => method + ' ' + path);
            const request = await ui.api('demo');
            ui.setTransport();
            return {buffered, capabilities, session, asyncClose: done instanceof Promise,
                value: createPlayerEngine('mock').value, src: describeSource({id: 42}), request};
        }""")
        assert result["buffered"] == [{"start": 0, "end": 3}, {"start": 5, "end": 8}]
        assert set(result["capabilities"]) == {"audioTracks", "embeddedSubtitles", "exactFrameStep", "pip"}
        assert result["session"] == "test" and result["asyncClose"] and result["value"] == 42
        assert result["src"] == {"videoId": 42, "url": "/api/videos/42/stream"}
        assert result["request"] == "GET demo"
