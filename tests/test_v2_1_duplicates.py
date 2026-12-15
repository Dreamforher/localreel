"""Real files, Windows handles, cache invalidation and end-to-end duplicate review."""
import json
import os
from threading import Event
from urllib.parse import urlsplit

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import expect

from backend import catalog, duplicates, moves, playback, sprites
from backend.db import database, now
from test_catalog import add, items, ok, wait
from test_desktop_acceptance import wait_until
from test_aesthetic_polish import check_surface
from test_phase10_ui import browser_library, button

API = "/api/duplicates/"


def setup_movies(client, folder, contents):
    ok(client.put("/api/settings/sprites", json={"enabled": False}))
    folder.mkdir()
    for name, content in contents.items():
        (folder / f"{name}.mp4").write_bytes(content)
    rid = add(client, folder)
    wait(client, media=True)
    return rid, {v["filename"][:-4]: v["id"] for v in items(client)}


def scan(client, **kwargs):
    ok(client.post(API + "scan", json=kwargs))
    status = wait_until(lambda: ok(client.get(API + "status")), lambda s: not s["running"])
    assert status["stage"] == "done" and not status["error"], status
    return status, ok(client.get(API + "results"))


def resolve(client, keep, *trash, **kwargs):
    if "baseline" not in kwargs:
        groups = ok(client.get(API + "results"))["groups"]
        kwargs["baseline"] = next((g["baseline"] for g in groups if str(keep) in g["baseline"]), {})
    return client.post(API + "resolve", json=dict(keep_id=keep, trash_ids=trash, **kwargs))


def test_exact_pipeline_links_cross_root_and_cache(client, tmp_path, monkeypatch):
    data = b"z" * (1024 * 1024 + 20)
    collision = data[:90000] + b"x" + data[90001:]
    folder = tmp_path / "first"
    rid, _ = setup_movies(client, folder, dict(a=data, b=collision, c=b"y" * len(data),
                                              empty=b"", empty2=b"", short=b"123", unique=b"u"))
    (folder / "linked.mp4").hardlink_to(folder / "short.mp4")
    catalog.synchronize(rid)
    second, ids = setup_movies(client, tmp_path / "second", dict(copy=data))
    status, result = scan(client)
    assert status["exact_groups"] == 2 and status["hardlink_groups"] == 1
    assert result["redundant_bytes"] == len(data)
    links = next(g for g in result["groups"] if g["hardlink_groups"])
    assert {v["id"] for v in links["copies"]} == {ids["short"], ids["linked"]}
    assert links["redundant_bytes"] == 0
    assert resolve(client, ids["short"], ids["linked"]).status_code == 409
    cross, = ok(client.get(API + "results?cross_root_only=true"))["groups"]
    assert {v["id"] for v in cross["copies"]} == {ids["a"], ids["copy"]}
    preferred, = ok(client.get(API + f"results?cross_root_only=true&preferred_root_id={second}"))["groups"]
    assert preferred["recommended_keep_id"] == ids["copy"]
    with database() as db:
        hashes = {r["video_id"]: r for r in db.execute("SELECT * FROM video_hashes")}
        assert set(hashes) == {ids[n] for n in ("a", "b", "c", "copy")}
        assert hashes[ids["a"]]["partial_sha256"] == hashes[ids["b"]]["partial_sha256"]
        assert hashes[ids["a"]]["full_sha256"] != hashes[ids["b"]]["full_sha256"]
        assert not hashes[ids["c"]]["full_sha256"]
    with monkeypatch.context() as patch:
        patch.setattr(duplicates, "hash_file", lambda *a: pytest.fail("expected cache hit"))
        status, result = scan(client, cross_root_only=True)
        assert status["exact_groups"] == 1 and result["groups"] == [cross]
        assert len(ok(client.get(API + "results?cross_root_only=false"))["groups"]) == 2
    with database() as db:
        db.execute("UPDATE video_hashes SET algo_version=0,full_sha256='bad'")
        db.execute("""INSERT INTO moves(token,vid,src_root,src_rel,src_id,dst_root,dst_rel,phase)
                      VALUES('held',? ,?,'a.mp4','x',?,'missing.mp4','copy')""", (ids["a"], rid, rid))
    assert scan(client, cross_root_only=True)[1]["groups"] == []
    with database() as db:
        db.execute("DELETE FROM moves WHERE token='held'")
    assert scan(client, cross_root_only=True)[1]["groups"] == [cross]


def test_during_and_after_scan_mutation(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    data = b"z" * (duplicates.BLOCK + 1)
    rid, ids = setup_movies(client, folder, dict(a=data, b=data))
    original = duplicates.hash_file
    path = folder / "a.mp4"
    old = path.stat().st_mtime_ns

    def mutate(file, size, partial, pause):
        value = original(file, size, partial, pause)
        if not partial and str(path) == file.name:
            path.write_bytes(b"x" * size)
            os.utime(path, ns=(old, old + 2_000_000_000))
        return value

    with monkeypatch.context() as patch:
        patch.setattr(duplicates, "hash_file", mutate)
        status, result = scan(client)
        assert status["changed_count"] == 1 and not result["groups"]
    with database() as db:
        assert not db.execute("SELECT * FROM video_hashes WHERE video_id=?", (ids["a"],)).fetchall()
    path.write_bytes(data)
    catalog.synchronize(rid)
    assert scan(client)[0]["exact_groups"] == 1
    # Evade all cheap checks. Cleanup must still re-read both files.
    old = path.stat().st_mtime_ns
    path.write_bytes(b"w" * len(data))
    os.utime(path, ns=(old, old))
    assert resolve(client, ids["b"], ids["a"]).status_code == 409
    assert not scan(client)[1]["groups"]
    assert path.exists() and not ok(client.get("/api/trash"))


def test_merge_playlist_restore_and_policies(client, tmp_path):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, dict(a=b"x", b=b"x", c=b"x", d=b"other"))
    a, b, c, d = (ids[n] for n in "abcd")
    for i, vid in enumerate([a, b, c]):
        ok(client.patch(f"/api/videos/{vid}/meta", json=dict(
            rating=i + 2, notes=["甲", "乙", "甲"][i], tags=["共享", str(i)], is_favorite=i == 1)))
    paths = []
    for i, members in enumerate(([b, d, a, c], [d, c])):
        pid = ok(client.post("/api/playlists", json={"name": str(i)}))["id"]
        path = f"/api/playlists/{pid}"
        ok(client.post(path + "/items", json={"video_ids": members}))
        paths.append(path)
    group, = scan(client)[1]["groups"]
    assert group["recommended_keep_id"] == b
    assert resolve(client, a, a).status_code == 400
    assert resolve(client, a, b, note_choice=d).status_code == 400
    result = ok(resolve(client, a, b, c, note_choice="merge", rating_choice="max"))
    assert result["playlists_updated"] == 2 and ".trash" in result["message"]
    v = ok(client.get(f"/api/videos/{a}"))
    assert v["rating"] == 4 and v["notes"].split() == ["甲", "乙"] and v["is_favorite"]
    assert set(v["tags"]) == {"共享", "0", "1", "2"}
    for path, order in zip(paths, ([a, d], [d, a])):
        playlist = ok(client.get(path))
        assert playlist["version"] == 3
        assert [(v["position"], v["id"]) for v in playlist["items"]] == list(enumerate(order))
    assert not ok(client.get(API + "results"))["groups"]
    assert not (folder / "b.mp4").exists()
    rows = ok(client.get("/api/trash"))
    assert {v["id"] for v in rows} == {b, c}
    for v in rows:
        assert (folder / v["trash_rel_path"]).read_bytes() == b"x"
        ok(client.post(f"/api/trash/{v['id']}/restore"))
        assert (folder / v["rel_path"]).read_bytes() == b"x"
    scan(client)
    ok(resolve(client, a, b, note_choice=b, rating_choice=b))
    v = ok(client.get(f"/api/videos/{a}"))
    assert (v["notes"], v["rating"]) == ("乙", 3)


def test_publish_failure_and_crash_replay(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, dict(a=b"x", b=b"x", c=b"x"))
    ok(client.patch(f"/api/videos/{ids['b']}/meta", json={"notes": "仅副本"}))
    scan(client)
    publish = moves.publish
    calls = 0

    def interrupt(file, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("injected")
        publish(file, target)

    with monkeypatch.context() as patch:
        patch.setattr(moves, "publish", interrupt)
        # Simulate process death before in-process compensation.
        patch.setattr(duplicates, "recover", lambda: None)
        assert resolve(client, ids["a"], ids["b"], ids["c"]).status_code == 409
    assert not (folder / "b.mp4").exists()
    assert not ok(client.get(f"/api/videos/{ids['a']}"))["notes"]
    with database() as db:
        assert db.execute("SELECT count(*) FROM duplicate_cleanup_log WHERE state='pending'").fetchone()[0] == 2
    # A replacement occupying the old name is never overwritten.
    (folder / "b.mp4").write_bytes(b"external")
    duplicates.recover()
    assert (folder / "b.mp4").read_bytes() == b"external"
    (folder / "b.mp4").rename(folder / "external")
    duplicates.recover()
    duplicates.recover()
    assert (folder / "b.mp4").read_bytes() == b"x"
    with database() as db:
        assert db.execute("SELECT count(*) FROM duplicate_cleanup_log WHERE state='rolled_back'").fetchone()[0] == 2
    assert not ok(client.get("/api/trash"))
    scan(client)
    ok(resolve(client, ids["a"], ids["b"]))
    assert ok(client.get(f"/api/videos/{ids['a']}"))["notes"] == "仅副本"


def test_verify_without_writer_lock_and_recheck_after_hash(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    rid, ids = setup_movies(client, folder, dict(a=b"x", b=b"x"))
    scan(client)
    original = moves.digest

    def detach(file):
        value = original(file)
        with database() as db:
            db.execute("PRAGMA busy_timeout=50")
            db.execute("UPDATE roots SET is_configured=0 WHERE id=?", (rid,))
        return value

    with monkeypatch.context() as patch:
        patch.setattr(moves, "digest", detach)
        assert resolve(client, ids["a"], ids["b"]).status_code == 409
    assert (folder / "a.mp4").exists() and (folder / "b.mp4").exists()
    assert not ok(client.get(API + "results"))["groups"]
    with database() as db:
        assert not db.execute("SELECT * FROM duplicate_cleanup_log").fetchall()
        db.execute("UPDATE roots SET is_configured=1 WHERE id=?", (rid,))
    scan(client)
    ok(client.patch(f"/api/videos/{ids['b']}/meta", json={"notes": "仅副本", "rating": 4}))
    ok(resolve(client, ids["a"], ids["b"], merge_metadata=False))
    kept, = items(client)
    assert not kept["notes"] and not kept["rating"]


def test_visual_root_before_resolution():
    rows = {i: dict(id=i, root_id=i, filename=str(i), root_name=str(i), rel_path=str(i),
                    size_bytes=100, file_identity=str(i), mtime=0, duration_sec=10, width=640*i,
                    height=360*i, is_favorite=False, rating=None, notes="", tags=[], play_count=0,
                    thumb_status="missing", cover_version=0, baseline={}) for i in (1, 2)}
    match = duplicates.Match("visual", [duplicates.Source(row, {}, ()) for row in rows.values()])
    assert match.result(rows, "1")["recommended_keep_id"] == 1
    assert match.result(rows, "3")["recommended_keep_id"] == 2


def test_poll_and_group_defaults(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        status = ok(api.get(API + "status"))
        running = dict(status, running=True, stage="size")
        page.route("**/duplicates/status", lambda route: route.fulfill(json=running))
        page.route("**/duplicates/cancel", lambda route: route.fulfill(json=status))
        video = dict(items(api)[0], thumb_status="missing", tags=[], size=100)
        copies = [dict(video, id=i, hardlink_group=str(i // 2)) for i in range(4)]
        exact = dict(type="exact", recommended_keep_id=0, copies=copies, hardlink_groups=2, redundant_bytes=100)
        visual = dict(exact, type="visual", copies=copies[1:3], recommended_keep_id=1, similarity=.9)
        page.route("**/duplicates/results?*", lambda route: route.fulfill(
            json=dict(groups=[exact, visual], redundant_bytes=100)))
        page.locator("#duplicates").click()
        box = page.locator(".dup-dialog")
        stop = button(box, "停止")
        expect(stop).to_be_enabled()
        stop.evaluate("""b => {
            window.flicker = false;
            new MutationObserver(records => {
              if (b.disabled || records.some(r => r.oldValue !== null)) window.flicker = true;
            }).observe(b, {attributes:true, attributeOldValue:true, attributeFilter:['disabled']});
        }""")
        with page.expect_response("**/duplicates/status"):
            pass
        assert not page.evaluate("window.flicker")
        stop.click()
        trash = box.locator(".dup-pick input[type=checkbox]")
        expect(trash).to_have_count(4)
        expect(trash.nth(1)).to_be_disabled()
        expect(trash.nth(2)).to_be_checked()
        expect(trash.nth(3)).not_to_be_checked()
        box.locator(".dup-pick input[type=radio]").last.check()
        expect(trash.first).to_be_checked()
        expect(trash.nth(2)).to_be_disabled()
        height = box.bounding_box()["height"]
        box.locator(".dup-list button").last.click()
        expect(trash).to_have_count(2)
        expect(box.locator(".dup-pick input[type=checkbox]:checked")).to_have_count(0)
        assert box.bounding_box()["height"] == height


def test_visual_existing_sheets_only(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, {n: n.encode() for n in ("a", "bb", "ccc", "dddd", "eeeee")})
    with database() as db:
        db.execute("UPDATE videos SET duration_sec=100,width=640,height=360")
        db.execute("UPDATE videos SET width=1920,height=1080 WHERE id=?", (ids["bb"],))
        db.execute("UPDATE videos SET duration_sec=120 WHERE id=?", (ids["ccc"],))
        for n in ["a", "bb", "ccc", "dddd"]:
            sheet = Image.new("RGB", (1152, 432))
            draw = ImageDraw.Draw(sheet)
            for i in range(1, 24):
                x, y = i % 6 * 192, i // 6 * 108
                draw.rectangle((x, y, x + 191, y + 107), fill="yellow" if n == "dddd" else "navy")
                draw.ellipse((x + i * 4, y + 5, x + i * 4 + 75, y + 95), fill="green")
            path = sprites.cache() / f"{ids[n]}.jpg"
            sheet.save(path, quality=90 if n == "a" else 85)
            stat = (folder / f"{n}.mp4").stat()
            db.execute("""INSERT INTO video_sprites(video_id,source_size,source_mtime_ns,status,
                frame_count,pts_json,bytes,updated_at) VALUES(?,?,?,'ready',24,?,?,?)""",
                       (ids[n], stat.st_size, stat.st_mtime_ns, json.dumps(list(range(0,96,4))), path.stat().st_size, now()))
    monkeypatch.setattr(sprites, "render", lambda *a: pytest.fail("no ffmpeg"))
    status, results = scan(client, mode="visual")
    assert status["uncovered_count"] == 1 and status["visual_groups"] == 1
    group, = results["groups"]
    assert group["type"] == "visual" and group["recommended_keep_id"] == ids["bb"]
    assert group["similarity"] >= .86 and group["redundant_bytes"] == 0
    assert resolve(client, ids["bb"], ids["a"], ids["ccc"], mode="visual").status_code == 400
    assert resolve(client, ids["bb"], ids["ccc"], mode="visual").status_code == 409
    assert resolve(client, ids["bb"], ids["a"], mode="exact").status_code == 409
    ok(resolve(client, ids["bb"], ids["a"], mode="visual"))
    assert (folder / "bb.mp4").exists() and not (folder / "a.mp4").exists()


def test_single_task_yields_cancel_and_auth(client, tmp_path, monkeypatch):
    data = b"1" * (duplicates.BLOCK * 4)
    setup_movies(client, tmp_path / "films", dict(a=data, b=data))
    active = Event()

    def playing():
        active.set()
        return True

    monkeypatch.setattr(playback.activity, "active", playing)
    ok(client.post(API + "scan"))
    assert active.wait(3)
    assert client.post(API + "scan").status_code == 409
    assert client.app.state.sprites.scanning.is_set()
    ok(client.post(API + "cancel"))
    status = wait_until(lambda: ok(client.get(API + "status")), lambda s: not s["running"])
    assert status["stage"] == "cancelled"
    ok(client.post("/api/settings/password", json={"password": "test"}))
    ok(client.post("/api/auth/logout"))
    for method, name in [("GET", "results"), ("GET", "status"), ("POST", "scan"), ("POST", "resolve"),
                         ("POST", "cancel")]:
        assert client.request(method, API + name).status_code == 401


def test_cleanup_preempts_sprite_reader(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, dict(a=b"x", b=b"x"))
    scan(client)
    reading = Event()
    released = Event()

    def render(path, duration, target, interrupted):
        with path.open("rb"):
            reading.set()
            for _ in range(200):
                if released.wait(.02) or interrupted():
                    break
        raise sprites.YieldWork

    monkeypatch.setattr(sprites, "render", render)
    monkeypatch.setattr(playback.activity, "active", lambda: False)
    with database() as db:
        db.execute("UPDATE videos SET duration_sec=10 WHERE id=?", (ids["b"],))
    ok(client.put("/api/settings/sprites", json={"enabled": True}))
    try:
        assert reading.wait(5)
        ok(resolve(client, ids["a"], ids["b"]))
    finally:
        released.set()
    assert not (folder / "b.mp4").exists()


def test_review_and_publication_without_writer_lock(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, dict(a=b"x", b=b"x"))
    a, b = ids["a"], ids["b"]
    group, = scan(client)[1]["groups"]
    ok(client.patch(f"/api/videos/{a}/meta", json={"notes": "新备注"}))
    stale = resolve(client, a, b, baseline=group["baseline"])
    assert stale.status_code == 409 and "复核" in stale.json()["detail"]
    group, = ok(client.get(API + "results"))["groups"]
    pid = ok(client.post("/api/playlists", json={"name": "变动"}))["id"]
    ok(client.post(f"/api/playlists/{pid}/items", json={"video_ids": [b]}))
    assert resolve(client, a, b, baseline=group["baseline"]).status_code == 409
    publish = moves.publish

    def concurrent_writer(file, dst):
        if dst.parent.name == ".trash":
            with database() as db:
                db.execute("PRAGMA busy_timeout=100")
                db.execute("UPDATE videos SET last_position_sec=42,rating=5 WHERE id=?", (a,))
                assert db.execute("SELECT state FROM duplicate_cleanup_log").fetchone()[0] == "pending"
        publish(file, dst)

    monkeypatch.setattr(moves, "publish", concurrent_writer)
    assert resolve(client, a, b).status_code == 409
    kept = ok(client.get(f"/api/videos/{a}"))
    assert kept["last_position_sec"] == 42 and kept["rating"] == 5
    assert (folder / "b.mp4").read_bytes() == b"x" and not ok(client.get("/api/trash"))


def test_recovery_queue_reconnect_conflict_and_retry(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    rid, ids = setup_movies(client, folder, dict(a=b"x", b=b"x"))
    scan(client)
    publish = moves.publish

    def interrupted(file, dst):
        publish(file, dst)
        raise OSError("模拟断盘")

    with monkeypatch.context() as patch:
        patch.setattr(moves, "publish", interrupted)
        patch.setattr(duplicates, "recover", lambda: None)
        assert resolve(client, ids["a"], ids["b"]).status_code == 409
        folder.rename(tmp_path / "offline")
    status = lambda: ok(client.get("/api/scan/status"))["errors"]
    wait_until(status, lambda errors: any("查重回滚" in e and "离线" in e for e in errors))
    (tmp_path / "offline/b.mp4").write_bytes(b"external")
    (tmp_path / "offline").rename(folder)
    catalog.synchronize(rid)
    wait_until(status, lambda errors: any("原路径冲突" in e for e in errors))
    assert (folder / "b.mp4").read_bytes() == b"external"
    (folder / "b.mp4").rename(folder / "other")
    wait_until(status, lambda errors: not any("查重回滚" in e for e in errors))
    assert (folder / "b.mp4").read_bytes() == b"x"
    with database() as db:
        assert not moves.reserved_paths(db, rid)


def test_static_intro_or_clustered_pts_do_not_match(client, tmp_path):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, dict(a=b"x", b=b"yy"))
    with database() as db:
        db.execute("UPDATE videos SET duration_sec=100")
        for name in ("a", "b"):
            sheet = Image.new("RGB", (1152, 432))
            ImageDraw.Draw(sheet).rectangle((0, 0, 191, 107), fill="white")
            path = sprites.cache() / f"{ids[name]}.jpg"
            sheet.save(path)
            stat = (folder / f"{name}.mp4").stat()
            db.execute("""INSERT INTO video_sprites(video_id,source_size,source_mtime_ns,status,
                frame_count,pts_json,bytes,updated_at) VALUES(?,?,?,'ready',3,'[0,40,80]',?,?)""",
                       (ids[name], stat.st_size, stat.st_mtime_ns, path.stat().st_size, now()))
    assert not scan(client, mode="visual")[1]["groups"]
    with database() as db:
        for name in ("a", "b"):
            ImageDraw.Draw(sheet).rectangle((192, 0, 383, 107), fill="green")
            path = sprites.cache() / f"{ids[name]}.jpg"
            sheet.save(path)
            db.execute("UPDATE video_sprites SET bytes=?,pts_json='[0,1,2]' WHERE video_id=?",
                       (path.stat().st_size, ids[name]))
    assert not scan(client, mode="visual")[1]["groups"]


def test_linked_sprite_hover_conceal_and_single_preview(tmp_path, monkeypatch):
    import shutil
    from test_v2_1_sprites import clip

    with browser_library(tmp_path, monkeypatch) as (page, api):
        ok(api.put("/api/settings/sprites", json={"enabled": False}))
        album = tmp_path / "films/Album"
        clip(album / "A-1.mp4")
        shutil.copyfile(album / "A-1.mp4", album / "B.mp4")
        ok(api.post("/api/scan", json={}))
        wait(api, media=True)
        ok(api.put("/api/settings/sprites", json={"enabled": True}))
        for v in items(api):
            wait_until(lambda: ok(api.get(f"/api/videos/{v['id']}/sprite/meta")), lambda m: m["ready"])
        page.locator("#duplicates").click()
        box = page.locator(".dup-dialog")
        button(box, "开始检测").click()
        cards = box.locator(".dup-preview")
        expect(cards).to_have_count(2)
        cards.first.hover(position={"x": 3, "y": 10})
        canvases = cards.locator("canvas")
        expect(canvases).to_have_count(2)
        assert canvases.evaluate_all("nodes => nodes.every(n => n.dataset.frame === '0')")
        cards.first.hover(position={"x": cards.first.bounding_box()["width"] - 4, "y": 20})
        assert canvases.evaluate_all("nodes => nodes.every(n => Number(n.dataset.frame) > 0)")
        button(box, "播放 A-1.mp4").click()
        player = page.locator("dialog.player")
        expect(button(player, "下一部")).to_be_disabled()
        expect(button(player, "随机下一部")).to_be_disabled()
        page.wait_for_function("document.querySelector('video')?.currentTime > 0")
        page.locator("video").evaluate("v => v.dispatchEvent(new Event('ended'))")
        expect(player).to_have_accessible_name("A-1.mp4")
        button(player, "关闭").click()
        button(box, "关闭").click()
        page.locator("#display").click()
        page.locator("#conceal").check()
        page.keyboard.press("Escape")
        page.locator("#duplicates").click()
        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/sprite" in r.url else None)
        cards.first.hover()
        expect(cards.locator("img,canvas")).to_have_count(0)
        assert not requests


def test_browser_review_merge_refresh_and_no_external_requests(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        outside = []
        page.on("request", lambda request: outside.append(request.url)
                if urlsplit(request.url).hostname not in {None, "127.0.0.1"} else None)
        a, b = [v["id"] for v in items(api)]
        for vid, note, stars in [(a, "第一份", 5), (b, "第二份", 2)]:
            ok(api.patch(f"/api/videos/{vid}/meta", json={
                "notes": note, "rating": stars, "tags": [note], "is_favorite": vid == b}))
        page.reload()
        page.locator("#duplicates").click()
        box = page.get_by_role("dialog", name="重复影片")
        expect(box).to_be_visible()
        button(box, "开始检测").click()
        cards = box.locator(".dup-card")
        expect(cards).to_have_count(2)
        expect(box.locator(".dup-preview img")).to_have_count(2)
        expect(box.locator(".dup-keep")).to_contain_text("B.mp4")
        expect(box.locator(".dup-pick input[type=checkbox]:checked")).to_have_count(1)
        preferred = box.locator('select[aria-label="偏好保留目录"]')
        preferred.evaluate("s => { s.selectedIndex = 1; s.dispatchEvent(new Event('change')) }")
        expect(page.locator("#toast")).to_contain_text("命中 1 组")
        for width in (390, 767, 768, 1280):
            page.set_viewport_size({"width": width, "height": 880})
            for theme in ("dark", "light"):
                page.locator("html").evaluate("(e,t) => e.dataset.theme=t", theme)
                assert box.evaluate("""d => d.scrollWidth <= d.clientWidth &&
                    [...d.querySelectorAll('*')].every(e => getComputedStyle(e).backdropFilter==='none')""")
                check_surface(page, ".dup-dialog")
                assert cards.evaluate_all("""cards => {
                    const rows = cards.map(c => Array.from(c.querySelectorAll('.dup-specs > div'),
                        row => row.getBoundingClientRect().top));
                    return rows[0].length === 8 && rows[0].every((y, i) => y === rows[1][i]);
                }""")
        expect(box.locator(".dup-better").filter(has_text="已收藏")).to_have_count(1)
        assert cards.first.bounding_box()["x"] < cards.last.bounding_box()["x"]
        box.get_by_role("radio", name="保留 A-1.mp4").check()
        box.get_by_role("checkbox", name="移入回收站 B.mp4").check()
        expect(box.locator(".dup-conflicts")).to_contain_text("备注冲突")
        expect(box.locator(".dup-conflicts")).to_contain_text("评分冲突")
        with page.expect_response("**/duplicates/resolve") as resolved:
            button(box, "合并元数据并移入回收站").click()
        assert resolved.value.ok, resolved.value.text()
        expect(cards).to_have_count(0)
        expect(box).to_contain_text("软删不立即释放磁盘空间")
        button(box, "关闭").click()
        expect(page.locator("#trash-count")).to_have_text("1")
        expect(page.locator("#cards article")).to_have_count(1)
        kept, = items(api)
        assert kept["id"] == a and kept["rating"] == 5 and kept["is_favorite"]
        assert set(kept["tags"]) == set(kept["notes"].split()) == {"第一份", "第二份"}
        page.locator("#trash").click()
        expect(page.locator(".trash-item")).to_contain_text("B.mp4")
        page.keyboard.press("Escape")
        button(page, "设置").click()
        page.locator('[aria-controls="maintenance"]').click()
        page.locator("#maintenance").get_by_role("button", name="重复影片").click()
        expect(box).to_be_visible()
        assert not outside


def test_preserve_valid_conflict_choices_and_reject_stale_review(tmp_path, monkeypatch):
    import shutil

    with browser_library(tmp_path, monkeypatch) as (page, api):
        album = tmp_path / "films/Album"
        shutil.copyfile(album / "A-1.mp4", album / "C.mp4")
        ok(api.post("/api/scan", json={}))
        wait(api, media=True)
        a, b, c = [v["id"] for v in items(api)]
        for i, vid in enumerate((a, b, c), 1):
            ok(api.patch(f"/api/videos/{vid}/meta", json={"notes": str(i), "rating": i}))
        page.locator("#duplicates").click()
        box = page.locator(".dup-dialog")
        button(box, "开始检测").click()
        box.get_by_role("radio", name="保留 A-1.mp4").check()
        box.get_by_role("checkbox", name="移入回收站 B.mp4").check()
        third = box.get_by_role("checkbox", name="移入回收站 C.mp4")
        expect(third).to_be_checked()
        third.uncheck()
        expect(third).not_to_be_checked()
        notes = box.locator('select[name="notes"]')
        rating = box.locator('select[name="rating"]')
        notes.select_option(str(b))
        rating.select_option(str(a))
        box.get_by_role("checkbox", name="移入回收站 C.mp4").check()
        expect(notes).to_have_value(str(b))
        expect(rating).to_have_value(str(a))
        ok(api.patch(f"/api/videos/{b}/meta", json={"notes": "新值"}))
        with page.expect_response("**/duplicates/resolve") as response:
            button(box, "合并元数据并移入回收站").click()
        assert response.value.status == 409
        expect(page.locator("#toast")).to_contain_text("重新复核")
        expect(box.locator(".dup-notes").filter(has_text="新值")).to_be_visible()
        assert not ok(api.get("/api/trash"))
