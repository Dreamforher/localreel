from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from backend.db import database
from test_catalog import items, ok


@pytest.fixture
def library(client):
    with database() as db:
        db.executemany(
            "INSERT INTO roots(id,name,path,storage_identity,created_at,is_available,is_configured) VALUES(?1,?1,?1,?1,'today',?2,?3)",
            [(1, 1, 1), (2, 0, 1), (3, 0, 0)],
        )
        db.executemany(
            """INSERT INTO videos(id,root_id,filename,rel_path,folder_rel_path,ext,file_identity,
            size_bytes,mtime,duration_sec,width,height,rating,play_count,last_position_sec,thumb_status,status)
            VALUES(?1,?2,?3,'album/'||?3,'album',?4,?1,?1*100,1,?5,?6,?7,?8,?9,?10,?11,?12)""",
            [
                (1, 1, "A-1.mp4", ".mp4", 10, 1920, 800, 4, 1, 4, "ready", "active"),
                (2, 1, "B.mov", ".mov", 0, 720, 1280, None, 0, 3, "failed", "active"),
                (3, 1, "C.mkv", ".mkv", -1, 3840, 1600, 5, 2, 0, "ready", "active"),
                (4, 2, "D.webm", ".webm", None, None, 0, None, 0, 0, "pending", "active"),
                (5, 1, "E.mp4", ".mp4", 20, 640, 360, 1, 0, 0, "ready", "active"),
                (6, 3, "F.mp4", ".mp4", 1, 1, 1, 1, 0, 0, "ready", "active"),
                (7, 1, "G.mp4", ".mp4", 1, 1, 1, 1, 0, 0, "ready", "missing"),
                (8, 1, "H.mp4", ".mp4", 1, 1, 1, 1, 0, 0, "ready", "trashed"),
            ],
        )
        db.executemany(
            "INSERT INTO tags(id,name,key) VALUES(?,?,?)", [(1, "Trip", "trip"), (2, "夜景", "夜景"), (3, "旧", "旧")]
        )
        db.executemany(
            "INSERT INTO video_tags VALUES(?,?)",
            [(1, 1), (2, 1), (1, 2), (4, 2), (6, 2), (7, 2), (8, 2), (8, 3)],
        )
    return client


def test_filter_matrix_shared_by_queue(library):
    c = library
    stats = ok(c.get("/api/stats"))

    def ids(**kw):
        return [r["id"] for r in items(c, **kw)]

    assert ids(
        min_duration=10,
        max_duration=10,
        min_size=100,
        max_size=100,
        played_state="resumable",
        rating=4,
        thumb_status="ready",
        tags=["trip", "夜景"],
        ext_group="baseline",
    ) == [1]
    assert ids(min_duration=0) == [1, 5]
    assert ids(duration_unknown=True) == [2, 3, 4]
    assert ids(q="albUM A-1") == []
    assert ids(q="albUM A-1", match_folder=True) == [1]
    assert ids(rating=0) == [2, 4]
    assert ids(min_rating=4, played_state="played") == [1, 3]
    assert ids(played_state="unplayed", online_only=True) == [2, 5]
    assert ids(thumb_status="pending") == [4]
    assert ids(thumb_status="failed") == [2]
    assert ids(ext_group="extended") == [3]
    assert set(ok(c.get("/api/videos/random-queue"))["ids"]) == {1, 2, 5}
    assert ok(c.get("/api/videos/random-queue?ext_group=extended")) == {"ids": [3]}
    assert set(ok(c.get("/api/videos/random-queue?include_extended=true"))["ids"]) == {1, 2, 3, 5}
    for key, vid in zip(["4k", "1080p", "720p", "sd", "unknown"], [3, 1, 2, 5, 4]):
        assert ids(resolution=key) == [vid]
    params = dict(tags=["Trip", "夜景"], tag_mode="or", exclude_tags=["trip"])
    assert ids(**params) == [4]
    assert ok(c.get("/api/videos/random-queue", params=params)) == {"ids": []}
    params.update(exclude_tags=["夜景"], duration_unknown=True, resolution="720p")
    assert ok(c.get("/api/videos/random-queue", params=params)) == {"ids": [2]}
    assert ok(c.get("/api/stats")) == stats


def test_three_thousand_natural_and_numeric_pages(client):
    names = ["ep10", "ep02", "ep2", "第10集", "第2集", "Ep2"] + [f"片段{i}" for i in reversed(range(2994))]
    with database() as db:
        db.execute("INSERT INTO roots(name,path,storage_identity,created_at) VALUES('r','r','r','t')")
        db.executemany(
            """INSERT INTO videos(id,root_id,filename,rel_path,folder_rel_path,ext,file_identity,
            size_bytes,mtime,thumb_status,duration_sec,rating,play_count,width,height) VALUES
            (?1,1,?2,?1||'/'||?2,?1,'.mp4',?1,?1,1,'ready',?3,?4,?5,1920,800)""",
            [
                (i, name + ".mp4", [None, -1, 0, 10, 20][i % 5], i % 6 or None, i % 3)
                for i, name in enumerate(names, 1)
            ],
        )
    for sort in ("name", "duration", "rating", "play_count"):
        for order in ("asc", "desc"):
            rows = [
                v
                for page in range(1, 26)
                for v in items(client, sort=sort, order=order, page=page, page_size=120)
            ]
            assert len(rows) == len({v["id"] for v in rows}) == 3000
            if sort == "name":
                expected = ["Ep2", "ep2", "ep02", "ep10", "片段0", "片段1"]
                if order == "desc":
                    assert [r["filename"] for r in rows[:2]] == ["第10集.mp4", "第2集.mp4"]
                    rows.reverse()
                assert [r["filename"][:-4] for r in rows] == expected[:4] + [
                    f"片段{i}" for i in range(2994)
                ] + ["第2集", "第10集"]
            else:
                key = "duration_sec" if sort == "duration" else sort
                values = [v[key] for v in rows]
                known = [n for n in values if n is not None and (sort != "duration" or n > 0)]
                assert values[: len(known)] == sorted(known, reverse=order == "desc")
    found = ok(
        client.get(
            "/api/videos",
            params=dict(
                min_size=1001,
                max_size=2000,
                resolution="1080p",
                min_rating=3,
                played_state="played",
                min_duration=10,
            ),
        )
    )
    assert found["total"] == sum(i % 6 >= 3 and i % 3 > 0 and i % 5 >= 3 for i in range(1001, 2001))


def test_ratings_delta_batch_and_concurrent_clients(library):
    c = library
    url = "/api/videos/1/meta"

    def patch(**kw):
        return ok(c.patch(url, json=kw))

    assert patch(is_favorite=True)["rating"] == 4
    assert patch(rating=None)["is_favorite"] == 1
    assert patch(notes="n")["rating"] is None
    for bad in [0, 6, True, 1.5, "4"]:
        assert c.patch(url, json={"rating": bad}).status_code == 422
    assert c.patch(url, json={"tags": [], "add_tag_ids": []}).status_code == 400
    gate = Barrier(2)

    def send(data):
        gate.wait(5)
        return patch(**data)

    with ThreadPoolExecutor(2) as pool:
        list(
            pool.map(send, [dict(add_tag_names=[" 新 "], rating=3), dict(remove_tag_ids=[1], notes="edited")])
        )
    result = ok(c.get("/api/videos/1"))
    assert set(result["tags"]) == {"夜景", "新"} and result["rating"] == 3 and result["notes"] == "edited"
    batch = "/api/videos/batch-meta"
    assert c.post(batch, json={"video_ids": [1] * 201, "rating": 2}).status_code == 400
    ids = [1, 1, 4, 6, 7, 8, 99]
    assert ok(
        c.post(
            batch,
            json=dict(
                video_ids=ids, is_favorite=False, add_tag_ids=[1], remove_tag_ids=[2], add_tag_names=["new"]
            ),
        )
    ) == {"updated": 2, "skipped_ids": [6, 7, 8, 99]}
    assert ok(c.get("/api/videos/1"))["rating"] == 3
    assert set(ok(c.get("/api/videos/4"))["tags"]) == {"Trip", "new"}
    for value in (5, None):
        ok(c.post(batch, json=dict(video_ids=[1, 4], rating=value)))
        assert ok(c.get("/api/videos/4"))["rating"] == value


def test_tag_impact_and_stale_baselines(library):
    c = library

    def all_tags():
        return ok(c.get("/api/tags?scope=all&sort=count"))

    extra = dict(parent_id=None, parent_name=None, aliases=[])
    assert all_tags()[0] == {**extra, "id": 2, "name": "夜景", "count": 5}
    assert ok(c.get("/api/tags")) == [{**extra, "id": 1, "name": "Trip", "count": 2},
                                      {**extra, "id": 2, "name": "夜景", "count": 2}]
    impact = "/api/tags/2/impact?target_id=1"
    plan = ok(c.get(impact))
    assert plan["count"] == 5 and plan["merged_count"] == 6
    body = dict(source_id=2, target_id=1, baseline=plan["baseline"])
    with database() as db:
        db.execute("UPDATE video_tags SET vid=5 WHERE vid=2 AND tid=1")
    assert c.post("/api/tags/merge", json=body).status_code == 409
    body["baseline"] = ok(c.get(impact))["baseline"]
    ok(c.post("/api/tags/merge", json=body))
    assert c.post("/api/tags/merge", json=body).status_code == 409
    assert all_tags()[0]["count"] == 6

    def rename(tid, name):
        path = f"/api/tags/{tid}"
        baseline = ok(c.get(path + "/impact", params={"name": name}))["baseline"]
        assert c.patch(path, json=dict(name="different", baseline=baseline)).status_code == 409
        ok(c.patch(path, json=dict(name=name, baseline=baseline)))

    rename(1, " Straße ")
    rename(3, "STRASSE")
    assert all_tags() == [{**extra, "id": 1, "name": "Straße", "count": 6}]
    ok(c.patch("/api/videos/1/meta", json={"add_tag_names": ["new"]}))
    assert all_tags()[1]["id"] > 3
    assert c.patch("/api/videos/1/meta", json={"add_tag_ids": [3]}).status_code == 409


def test_create_and_delete_tag_without_recycling_ids(library):
    c = library
    assert c.post("/api/tags", json={"name": "  \t"}).status_code == 400
    created = c.post("/api/tags", json={"name": " Straße "})
    assert created.status_code == 201
    assert created.json() == {"id": 4, "name": "Straße", "count": 0}
    assert c.post("/api/tags", json={"name": "STRASSE"}).status_code == 409
    assert dict(created.json(), parent_id=None, parent_name=None, aliases=[]) in ok(c.get("/api/tags?scope=all"))
    assert not any(t["name"] == "Straße" for t in ok(c.get("/api/tags")))
    params = {"baseline": ok(c.get("/api/tags/4/impact"))["baseline"]}
    assert ok(c.delete("/api/tags/4", params=params)) == {"deleted": created.json(), "affected": 0}
    assert c.delete("/api/tags/4", params=params).status_code == 409
    assert ok(c.post("/api/tags", json={"name": "Straße"}))["id"] == 5


def test_delete_tag_rechecks_memberships_and_cascades(library):
    c = library
    path = "/api/tags/2"
    assert c.delete(path).status_code == 422
    plan = ok(c.get(path + "/impact"))
    assert plan["source"] == {"id": 2, "name": "夜景", "count": 5}
    with database() as db:
        db.execute("UPDATE video_tags SET vid=5 WHERE vid=1 AND tid=2")
    assert c.delete(path, params={"baseline": plan["baseline"]}).status_code == 409
    fresh = ok(c.get(path + "/impact"))
    assert fresh["count"] == 5
    before = ok(c.get("/api/scan/status"))
    assert ok(c.delete(path, params={"baseline": fresh["baseline"]})) == {
        "deleted": fresh["source"], "affected": 5,
    }
    after = ok(c.get("/api/scan/status"))
    for field in ("revision", "structural_revision"):
        assert after[field] > before[field]
    with database() as db:
        # Offline, removed, missing and trashed videos survive with unrelated tags intact.
        assert db.execute("SELECT count(*) FROM videos").fetchone()[0] == 8
        assert not db.execute("SELECT 1 FROM video_tags WHERE tid=2").fetchone()
        assert db.execute("SELECT 1 FROM video_tags WHERE vid=8 AND tid=3").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_new_endpoints_require_authentication(library):
    c = library
    ok(c.post("/api/settings/password", json={"password": "abc"}))
    ok(c.post("/api/auth/logout"))
    for method, path in [
        ("GET", "tags?scope=all"),
        ("POST", "tags"),
        ("DELETE", "tags/2?baseline=anonymous"),
        ("GET", "tags/1/impact"),
        ("PATCH", "tags/1"),
        ("POST", "tags/merge"),
        ("POST", "videos/batch-meta"),
        ("GET", "trash/summary"),
        ("PATCH", "videos/1/meta"),
        ("GET", "videos?rating=0"),
        ("GET", "videos/random-queue"),
    ]:
        assert c.request(method, "/api/" + path).status_code == 401
    ok(c.post("/api/auth/login", json={"password": "abc"}))
    ok(c.get("/api/trash/summary"))
    ok(c.post("/api/videos/batch-meta", json=dict(video_ids=[1], rating=4)))
    ok(c.patch("/api/videos/1/meta", json=dict(rating=None)))
    plan = ok(c.get("/api/tags/2/impact?name=evening"))
    ok(c.patch("/api/tags/2", json=dict(name="evening", baseline=plan["baseline"])))
    plan = ok(c.get("/api/tags/2/impact?target_id=1"))
    ok(c.post("/api/tags/merge", json=dict(source_id=2, target_id=1, baseline=plan["baseline"])))
    ok(c.get("/api/tags?scope=all"))
