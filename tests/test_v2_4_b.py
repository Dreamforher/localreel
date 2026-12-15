import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from backend import batch_rename, db as storage
from backend.main import app
from backend.db import database
from test_catalog import add, items, ok
from test_desktop_acceptance import wait_until
from test_phase10_ui import browser_library, button
from test_v2_1_duplicates import setup_movies, scan

RENAME = "/api/videos/batch-rename/"
DUP = "/api/duplicates/"


def test_v8_migration_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(storage, "SCHEMA_VERSION", 8)
        patch.setattr(storage, "migrate_v9", lambda db: None)
        storage.initialize()
    with database() as db:
        db.execute("INSERT INTO tags(name,key) VALUES('旧库','旧库')")
    migrate = storage.migrate_v9

    def fail(db):
        migrate(db)
        raise RuntimeError("rollback")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "migrate_v9", fail)
        with pytest.raises(RuntimeError, match="rollback"):
            storage.initialize()
    with database() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 8
        assert not db.execute("PRAGMA table_info(tag_aliases)").fetchall()
        assert tuple(db.execute("SELECT * FROM tags").fetchone()) == (1, "旧库", "旧库")
    storage.initialize()
    storage.initialize()
    with database() as db:
        assert tuple(db.execute("SELECT * FROM tags").fetchone()) == (1, "旧库", "旧库", None)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "db"))
    options = dict(base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    with TestClient(app, **options) as client:
        _, ids = setup_movies(client, tmp_path / "movies", {"A": b"x", "B": b"x"})
        ok(client.post(DUP + "ignore", json=dict(video_ids=list(ids.values()))))
        ok(client.put("/api/watcher/config", json=dict(enabled=True, interval_sec=.1)))
    with TestClient(app, **options) as client:
        status = ok(client.get("/api/watcher/status"))
        assert status["running"] and status["interval_sec"] == .1
        assert not scan(client)[1]["groups"]
        assert len(ok(client.get(DUP + "results?include_ignored=true"))["groups"]) == 1


def test_watch(client, tmp_path):
    path = tmp_path / "films"
    path.mkdir()
    rid = add(client, path)

    def status():
        return ok(client.get("/api/watcher/status"))

    assert not status()["enabled"]
    config = "/api/watcher/config"
    ok(client.put(config, json=dict(enabled=True, interval_sec=.06, debounce_sec=.35)))
    wait_until(status, lambda s: rid in s["watched_roots"])
    for name in [".trash", ".rasbora-uploads", ".hidden"]:
        (path / name).mkdir()
        (path / name / "skip.mp4").touch()
    time.sleep(.55)
    assert not status()["last_event_at"]
    movie = path / "new.mp4"
    movie.write_bytes(b"a")
    wait_until(status, lambda s: s["last_event_at"])
    for n in range(2, 6):
        movie.write_bytes(b"x" * n)
        time.sleep(.1)
    assert not items(client)
    wait_until(lambda: items(client), lambda rows: len(rows) == 1 and rows[0]["size_bytes"] == 5)
    assert status()["last_scan_at"]
    movie.rename(path / "other.mp4")
    wait_until(lambda: items(client), lambda rows: rows and rows[0]["filename"] == "other.mp4")
    (path / "other.mp4").unlink()
    wait_until(lambda: items(client), lambda rows: not rows)
    assert not ok(client.put(config, json={"enabled": False}))["running"]
    with database() as db:
        assert db.execute("SELECT value FROM settings WHERE key='watch_enabled'").fetchone()[0] == "false"


def test_rename_guardrails(client, tmp_path):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, {"A": b"a", "B": b"b", "C": b"c"})
    rule = dict(video_ids=[ids["B"], ids["A"]], mode="template", start_index=3)
    for bad in ["NUL", "../x", "foo?", "{name.__class__}", "{index:999999999d}"]:
        assert client.post(RENAME + "preview", json=dict(rule, template=bad)).status_code == 400
    for template in ["C", "same"]:
        body = dict(rule, template=template)
        result = ok(client.post(RENAME + "preview", json=body))
        assert all(r["conflict"] for r in result["items"])
        assert client.post(RENAME + "apply", json=dict(body, digest=result["digest"])).status_code == 409
    body = dict(rule, template="{folder}_{index:03d}")
    preview = ok(client.post(RENAME + "preview", json=body))
    assert [r["new_name"] for r in preview["items"]] == ["films_003.mp4", "films_004.mp4"]
    body.update(digest=preview["digest"])
    (folder / "A.en.srt").write_text("sub")
    assert client.post(RENAME + "apply", json=body).status_code == 409
    body.update(digest=ok(client.post(RENAME + "preview", json=body))["digest"])
    result = ok(client.post(RENAME + "apply", json=body))
    assert result["renamed_count"] == 2
    assert (folder / "films_004.en.srt").read_text() == "sub"
    undo = RENAME + "undo/" + str(result["batch_id"])
    (folder / "A.mp4").touch()
    assert client.post(undo).status_code == 409
    (folder / "A.mp4").unlink()
    ok(client.post(undo))
    assert (folder / "A.en.srt").read_text() == "sub"
    assert client.post(undo).status_code == 409


@pytest.mark.parametrize("swap", [True, False])
def test_regex_swap_and_case(client, tmp_path, swap):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, {"AB": b"1", "BA": b"2"})
    for name in ids:
        (folder / (name + ".zh.vtt")).write_text(name)
    rule = dict(video_ids=list(ids.values()), mode="regex", pattern="(.)(.)" if swap else "^AB$",
                replacement=r"\2\1" if swap else "ab")
    rule["digest"] = ok(client.post(RENAME + "preview", json=rule))["digest"]
    result = ok(client.post(RENAME + "apply", json=rule))
    new = "BA" if swap else "ab"
    assert new + ".mp4" in {p.name for p in folder.iterdir()}
    assert (folder / (new + ".zh.vtt")).read_text() == "AB"
    assert (folder / (new + ".mp4")).read_bytes() == b"1"
    assert {v["id"]: v["filename"] for v in items(client)}[ids["AB"]] == new + ".mp4"
    ok(client.post(RENAME + "undo/" + str(result["batch_id"])))
    assert (folder / "AB.mp4").read_bytes() == b"1"


def test_rename_rollback(client, tmp_path, monkeypatch):
    folder = tmp_path / "films"
    _, ids = setup_movies(client, folder, {"A": b"1", "B": b"2"})
    rule = dict(video_ids=list(ids.values()), mode="template")
    rule["digest"] = ok(client.post(RENAME + "preview", json=rule))["digest"]
    rename = batch_rename.rename_unique

    def fail(src, dst):
        if dst.name.endswith("_02.mp4"):
            raise PermissionError
        rename(src, dst)

    monkeypatch.setattr(batch_rename, "rename_unique", fail)
    assert client.post(RENAME + "apply", json=rule).status_code == 409
    assert {p.name for p in folder.iterdir() if p.is_file()} == {"A.mp4", "B.mp4"}
    assert {v["filename"] for v in items(client)} == {"A.mp4", "B.mp4"}


def test_ignore(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "movies", dict.fromkeys("ABC", b"same"))
    assert scan(client)[1]["groups"]
    body = dict(video_ids=[ids["B"], ids["A"]], reason="different_version", kind="exact")
    ok(client.post(DUP + "ignore", json=body))
    assert ok(client.get(DUP + "results"))["groups"]
    ok(client.post(DUP + "ignore", json=dict(body, video_ids=list(ids.values()), reason="not_duplicate")))
    assert not scan(client)[1]["groups"]
    assert ok(client.get(DUP + "results?include_ignored=true"))["groups"]
    records = ok(client.get(DUP + "ignores"))
    assert len(records) == 3 and all(r["video_a"] < r["video_b"] for r in records)
    ok(client.delete(DUP + "ignores/" + str(records[0]["id"])))
    assert ok(client.get(DUP + "results"))["groups"]


def test_tag_tree(client, tmp_path):
    _, ids = setup_movies(client, tmp_path / "movies", {"A": b"a", "B": b"b"})
    tags = "/api/tags"
    a, b, c = [ok(client.post(tags, json=dict(name=n)))["id"] for n in ("旅行", "亚洲", "东京")]
    ok(client.patch(f"/api/videos/{ids['A']}/meta", json={"tags": ["东京"]}))
    for child, parent in [(c, b), (b, a), (a, c), (a, a)]:
        result = client.patch(f"{tags}/{child}/hierarchy", json=dict(parent_id=parent))
        assert result.status_code == (400 if child == a else 200)
    path = f"{tags}/{c}/aliases"
    alias = ok(client.post(path, json={"alias": "Tokyo"}))
    for name in ("旅行", "TOKYO"):
        assert client.post(path, json={"alias": name}).status_code == 409
    assert client.post(tags, json={"name": "tokyo"}).status_code == 409
    for params in [dict(q="tok"), dict(tags="TOKYO"), dict(tags="旅行"), dict(tags="亚洲")]:
        assert [v["id"] for v in items(client, **params)] == [ids["A"]]
    row = next(t for t in ok(client.get(tags)) if t["id"] == c)
    assert row["parent_name"] == "亚洲" and row["aliases"] == [alias]
    ok(client.delete(path + "/" + str(alias["id"])))
    ok(client.patch(f"{tags}/{c}/hierarchy", json=dict(parent_id=None)))
    assert not items(client, q="Tokyo") and not items(client, tags="旅行")


def check_layout(page):
    for width in (390, 768, 1280):
        page.set_viewport_size(dict(width=width, height=850))
        for theme in ("light", "dark"):
            page.evaluate("t => document.documentElement.dataset.theme = t", theme)
            overflow = page.evaluate("""() => [...document.querySelectorAll('html,dialog[open],#selection:not([hidden])')]
                .filter(e => e.scrollWidth > e.clientWidth + 1).map(e => [e.className,e.scrollWidth,e.clientWidth])""")
            assert not overflow, (width, theme, overflow)


def test_browser_workflows(tmp_path, monkeypatch):
    with browser_library(tmp_path, monkeypatch) as (page, api):
        external = []
        page.on("request", lambda r: external.append(r.url) if urlsplit(r.url).hostname not in
                (None, "127.0.0.1", "localhost") else None)
        page.set_default_timeout(6000)
        page.locator("#settings").click()
        page.locator('[aria-controls="maintenance"]').click()
        page.get_by_label("目录自动监听").check()
        expect(page.get_by_text("监听中 ·", exact=False)).to_be_visible()
        check_layout(page)
        page.get_by_label("目录自动监听").uncheck()
        page.keyboard.press("Escape")
        for name in ["父", "子"]:
            ok(api.post("/api/tags", json=dict(name=name)))
        vid = items(api)[0]["id"]
        ok(api.patch(f"/api/videos/{vid}/meta", json={"tags": ["子"]}))
        page.locator("#manage").click()
        page.locator(".tag-manager .row").filter(has_text="子").get_by_text("层级与别名").click()
        page.locator('select[aria-label="父标签"]').select_option(label="父", force=True)
        with page.expect_response("**/hierarchy"):
            button(page, "保存父标签").click()
        page.get_by_label("新别名").fill("child")
        button(page, "添加别名").click()
        button(page, "移除别名 · child").click()
        page.get_by_label("新别名").fill("alias")
        button(page, "添加别名").click()
        expect(button(page, "移除别名 · alias")).to_be_visible()
        check_layout(page)
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.locator("#filter-toggle").click()
        page.locator("#tag-search").fill("alias")
        expect(button(page, "包含 子")).to_be_visible()
        button(page, "完成").click()
        page.locator("#duplicates").click()
        button(page, "开始检测").click()
        button(page, "标记为非重复").click()
        expect(page.locator(".dup-empty")).to_be_visible()
        button(page, "已忽略列表").click()
        expect(button(page, "取消忽略")).to_be_visible()
        check_layout(page)
        button(page, "取消忽略").click()
        expect(page.locator(".dup-card")).to_have_count(2)
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.locator("#batch").click()
        button(page, "全选已加载").click()
        button(page, "批量改名").click()
        mode = page.locator('select[aria-label="改名模式"]')
        mode.select_option("regex", force=True)
        page.get_by_label("正则表达式").fill(".+")
        page.get_by_label("替换为").fill("same")
        expect(page.locator(".rename-conflict")).to_have_count(2)
        expect(button(page, "确认改名")).to_be_disabled()
        mode.select_option("template", force=True)
        page.get_by_label("命名模板").fill("movie_{index:02d}")
        expect(page.locator(".rename-dialog section")).to_contain_text("movie_02.mp4")
        check_layout(page)
        button(page, "确认改名").click()
        button(page, "撤销批量改名").click()
        expect(page.locator(".rename-dialog")).to_have_count(0)
        assert {v["filename"] for v in items(api)} == {"A-1.mp4", "B.mp4"}
        assert not external
