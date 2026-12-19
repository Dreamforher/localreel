"""Batch 3 integration coverage against isolated roots, the real workers and loopback UI."""
import logging
import os
from pathlib import Path
import stat
from threading import Event

from playwright.sync_api import expect

from backend import catalog, ignore, media, playback, scheduler
from backend.db import database
from test_aesthetic_polish import check_surface, offline_page
from test_catalog import add, items, ok, wait
from test_desktop_acceptance import wait_until
from test_phase10_ui import browser_library, button


def test_inherited_rules_and_watcher(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "extract", lambda worker=None: False)
    base = tmp_path / "films"
    for name in ["archive/hidden.mp4", "extras/cut.mp4", "extras/keep.mp4", "extras/clip.mov",
                 "other/cut.mp4", "other/clip.mov", "extra.mp4", "keep.mp4", "file.mp4"]:
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (base / ".stashignore").write_text("# 注释\n\narchive/\n*.mp4\n", encoding="utf-8-sig")
    (base / ".rasboraignore").write_text("!keep.mp4\n!file.mp4\nfile.mp4/\nother/*.mov\n")
    (base / "extras/.stashignore").write_text("!cut.mp4\n")
    (base / "extras/.rasboraignore").write_text("*.mov\n")
    add(client, base)
    expected = {"extras/cut.mp4", "extras/keep.mp4", "keep.mp4", "file.mp4"}
    assert {v["rel_path"] for v in items(client)} == expected
    root, = ok(client.get("/api/roots"))
    summary = root["last_scan_summary"]
    assert summary["skipped"] == 5
    assert all(s.endswith(" · 忽略规则") for s in summary["samples"])
    assert "archive · 忽略规则" in summary["samples"]
    assert set(client.app.state.watcher.snapshot(root)) == expected
    vid = next(v["id"] for v in items(client) if v["rel_path"] == "keep.mp4")
    ok(client.patch(f"/api/videos/{vid}/meta", json={"rating": 4}))
    ok(client.put("/api/watcher/config", json=dict(enabled=True, interval_sec=.06, debounce_sec=.08)))
    wait_until(lambda: ok(client.get("/api/watcher/status")), lambda s: s["watched_roots"])
    rules = base / ".rasboraignore"
    previous = rules.read_text()
    rules.write_text(previous + "/keep.mp4\n")
    wait_until(lambda: items(client), lambda rows: len(rows) == 3)
    with database() as db:
        assert db.execute("SELECT status FROM videos WHERE id=?", (vid,)).fetchone()[0] == "missing"
    assert (base / "keep.mp4").exists()
    rules.write_text(previous)
    rows = wait_until(lambda: items(client), lambda rows: len(rows) == 4)
    assert next(row for row in rows if row["id"] == vid)["rating"] == 4


def test_ignore_rejects_links_and_oversized_files(tmp_path, monkeypatch):
    base = tmp_path / "movies"
    base.mkdir()
    (base / "keep.mp4").touch()
    (base / ".rasboraignore").write_bytes(b"*.mp4\n" + b"#" * ignore.LIMIT)
    target = tmp_path / "outside"
    target.write_text("*.mp4")
    link = base / ".stashignore"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Windows without CreateSymbolicLink privilege. Model the no-follow stat.
        link.write_text(target.read_text())
        lstat = Path.lstat

        def symlink_stat(path):
            info = lstat(path)
            return os.stat_result((stat.S_IFLNK, *info[1:])) if path == link else info

        monkeypatch.setattr(Path, "lstat", symlink_stat)
    assert set(catalog.collect(base)[1]) == {"keep.mp4"}


def test_ignore_rejects_junction(tmp_path):
    import _winapi

    base = tmp_path / "films"
    base.mkdir()
    (base / "keep.mp4").touch()
    external = tmp_path / "outside"
    external.mkdir()
    (external / ".stashignore").write_text("*.mp4")
    (external / "external.mp4").touch()
    link = base / ".rasboraignore"
    _winapi.CreateJunction(str(external), str(link))
    try:
        assert link.is_junction()
        assert not list(ignore.read_rules(link))
        assert set(catalog.collect(base)[1]) == {"keep.mp4"}
    finally:
        link.rmdir()


def test_status_cancel_and_restart(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "extract", lambda worker=None: False)
    folder = tmp_path / "media"
    folder.mkdir()
    (folder / "old.mp4").touch()
    rid = add(client, folder)
    before = ok(client.get("/api/roots"))
    (folder / "old.mp4").unlink()
    (folder / "new.mp4").touch()
    entered, release = Event(), Event()
    collect = catalog.collect

    def pause(base, stop, manual):
        result = collect(base, stop, manual)
        entered.set()
        assert release.wait(6)
        return result

    def snapshot():
        data = ok(client.get("/api/tasks/status"))
        return data, {item["id"]: item for item in data["tasks"]}

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "collect", pause)
        patch.setattr(playback.activity, "active", lambda: True)
        ok(client.post("/api/scan"))
        try:
            assert entered.wait(5)
            data, tasks = snapshot()
            assert set(tasks) == {"scan", "media", "sprites", "duplicates", "faces", "face_setup", "moves", "watcher"}
            for item in tasks.values():
                assert {"id", "name", "running", "progress", "done", "total", "detail", "cancellable"} <= item.keys()
                assert 0 <= item["progress"] <= 100
            assert data["playback_active"]
            assert dict(root_id=rid, priority=scheduler.SCAN, count=1) in data["scheduler_claims"]
            assert tasks["scan"]["running"] and tasks["scan"]["cancellable"]
            ok(client.post("/api/scan"))  # Coalesced rescan must also be cancelled.
            assert ok(client.post("/api/scan/cancel"))["cancelled"]
        finally:
            release.set()
        wait(client)
        data, tasks = snapshot()
        assert not tasks["scan"]["running"] and tasks["scan"]["detail"] == "已取消"
        assert not data["scheduler_claims"] and ok(client.get("/api/scan/status"))["cancelled"]
        assert ok(client.get("/api/roots")) == before
        assert items(client)[0]["filename"] == "old.mp4"
    ok(client.post("/api/scan"))
    wait(client)
    assert items(client)[0]["filename"] == "new.mp4"
    assert not ok(client.get("/api/scan/status"))["cancelled"]


def test_cancel_during_publish_rolls_back_and_keeps_new_request(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "extract", lambda worker=None: False)
    folder = tmp_path / "films"
    folder.mkdir()
    add(client, folder)
    (folder / "new.mp4").touch()
    publish = catalog.publish
    written, release = Event(), Event()

    def pause(*args):
        publish(*args)
        if not written.is_set():
            written.set()
            assert release.wait(6)

    monkeypatch.setattr(catalog, "publish", pause)
    ok(client.post("/api/scan"))
    try:
        assert written.wait(5)
        assert ok(client.post("/api/scan/cancel"))["cancelled"]
        ok(client.post("/api/scan"))
    finally:
        release.set()
    wait(client)
    assert items(client)[0]["filename"] == "new.mp4"
    # A committed first pass would make the second report zero additions.
    assert ok(client.get("/api/roots"))[0]["last_scan_summary"]["added"] == 1


def test_logs_cursor_filter_redaction_and_access(client, monkeypatch):
    def read(**params):
        return ok(client.get("/api/logs", params=params))

    start = read()["next_after"]
    log = logging.getLogger("backend.batch3")
    log.warning("连接 %s", "HTTPS://alice:p@ss@host.local/path?token=secret")
    log.error("第二条")
    first = read(after=start, limit=1)
    entry, = first["items"]
    assert set(entry) == {"seq", "ts", "level", "logger", "message"}
    assert entry["message"] == "连接 HTTPS://***@host.local/path?token=***"
    assert entry["seq"] == first["next_after"] > start
    second = read(after=first["next_after"])
    assert [item["message"] for item in second["items"]] == ["第二条"]
    assert read(after=start, level="error")["items"] == second["items"]
    assert not read(after=second["next_after"])["items"]
    assert not read(after=second["next_after"] + 100)["items"]
    for i in range(305):
        log.info("ring %s", i)
    tail = read(limit=300)["items"]
    assert len(tail) == 300 and tail[0]["message"] == "ring 5" and tail[-1]["message"] == "ring 304"
    monkeypatch.setattr(client._transport, "client", ("192.168.1.10", 1234))
    assert client.get("/api/logs").status_code == 403
    ok(client.post("/api/settings/password", json={"password": "local-only"}))
    assert read(limit=1)["items"]
    ok(client.post("/api/auth/logout"))
    assert client.get("/api/logs").status_code == 401


def test_queue_and_live_logs_browser(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        unexpected = offline_page(page, api)
        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/api/logs?" in r.url else None)
        button(page, "设置").click()
        page.locator('[aria-controls="maintenance"]').click()
        expect(page.get_by_text("后台任务队列监控", exact=True)).to_be_visible()
        expect(page.locator(".task-row")).to_have_count(8)
        progress = f"/api/videos/{items(api)[0]['id']}/progress"
        ok(api.post(progress, json=dict(session="monitor", seq=0, started=True)))
        ok(api.post("/api/duplicates/scan"))
        duplicate = page.locator('[data-task="duplicates"]')
        expect(duplicate).to_contain_text("播放让步中")
        logs = page.locator(".host-logs")
        assert not logs.evaluate("el => el.open")
        page.wait_for_timeout(1600)
        assert not requests
        logs.locator("summary").click()
        output = logs.locator("pre")
        expect(output).to_contain_text("主机后台服务已启动")
        for width in (390, 768, 1280):
            page.set_viewport_size(dict(width=width, height=844))
            for theme in ("dark", "light"):
                page.locator("html").evaluate("(el, theme) => el.dataset.theme = theme", theme)
                check_surface(page, "#center")
                assert output.evaluate("el => el.scrollWidth <= el.clientWidth")
        with page.expect_response("**/api/duplicates/cancel") as stopped:
            button(duplicate, "停止查重检测").click()
        assert stopped.value.ok
        expect(duplicate).to_contain_text("已取消")
        ok(api.post(progress, json=dict(session="monitor", seq=1, ended=True)))
        logs.locator("select").select_option("ERROR", force=True)
        expect(output).not_to_contain_text("主机后台服务已启动")
        logs.locator("select").select_option("", force=True)
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        button(logs, "复制日志").click()
        assert "主机后台服务已启动" in page.evaluate("navigator.clipboard.readText()")
        button(logs, "清空视图").click()
        expect(output).to_contain_text("暂无符合条件的日志")
        ok(api.post("/api/scan"))
        expect(output).to_contain_text("扫描结束")
        assert "after=0&" not in requests[-1]
        logs.locator("summary").click()
        count = len(requests)
        page.wait_for_timeout(1650)
        assert len(requests) == count and not unexpected
