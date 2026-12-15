import time
from backend.db import database
from test_catalog import add,items,ok


def test_three_thousand_rows(client,tmp_path):
    base=tmp_path/"root"
    base.mkdir()
    rid=add(client,base)
    with database() as db:
        db.executemany("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,thumb_status) VALUES(?,?,'',?,'.mp4',?,1,2,'failed')""",
            [(rid,f"movie{i}.mp4",f"movie{i}.mp4",str(i)) for i in range(3000)])
    start=time.perf_counter()
    first=items(client,sort="random",seed="x")
    second=items(client,sort="random",seed="x",page=2)
    assert len(first)==len(second)==48
    assert {v["id"] for v in first}.isdisjoint(v["id"] for v in second)
    assert ok(client.get("/api/stats"))["total"]==3000
    print("3000 rows, two random pages + stats, elapsed seconds",round(time.perf_counter()-start,3))

def test_ten_thousand_deep_pages_filters_and_polls(client, tmp_path, record_testsuite_property):
    from concurrent.futures import ThreadPoolExecutor
    import tracemalloc
    from backend.db import natural_key
    from backend.library import JOIN

    folder = tmp_path / "films"
    folder.mkdir()
    rid = add(client, folder)
    ok(client.put("/api/settings/sprites", json={"enabled": False}))
    with database() as db:
        db.executemany("""INSERT INTO videos(root_id,rel_path,folder_rel_path,filename,ext,file_identity,
            size_bytes,mtime,thumb_status,duration_sec,rating,width,height,is_favorite)
            VALUES(?1,?2,'',?2,'.mp4',?2,?3,?3,'ready',120,?4,1920,1080,?5)""",
            ((rid, f"片段{i}.mp4", i, i % 5 + 1, i % 2) for i in range(10000, 0, -1)))
        db.execute("INSERT INTO tags(id,name,key) VALUES(1,'片段','片段')")
        db.execute("INSERT INTO video_tags SELECT id,1 FROM videos WHERE size_bytes%3=0")
        for name, key in (("natsort", "natural_sort_key"), ("natsort_desc", "natural_sort_key DESC"),
                          ("size", "size_bytes"), ("mtime", "mtime"),
                          ("duration", "CASE WHEN duration_sec>0 THEN duration_sec END")):
            plan = " ".join(row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT v.*" + JOIN + " WHERE r.is_configured=1 AND v.status='active'"
                + f" ORDER BY {key} NULLS LAST,v.id LIMIT 48 OFFSET 9600"))
            assert "idx_videos_active_" + name in plan and "TEMP B-TREE" not in plan, plan
    natural_key.cache_clear()
    tracemalloc.start()
    try:
        start = time.perf_counter()
        for order in ("asc", "desc"):
            params = dict(sort="name", order=order, page=205, page_size=48)
            page = ok(client.get("/api/videos", params=params))
            assert page["total"] == 10000
            expected = list(range(1, 10001)) if order == "asc" else list(range(10000, 0, -1))
            assert [v["size_bytes"] for v in page["items"]] == expected[9792:9840]
            params.pop("page")
            next_page = items(client, **params, cursor=page["next_cursor"])
            assert [v["size_bytes"] for v in next_page] == expected[9840:9888]
        record_testsuite_property("10k_deep_page_seconds", round(time.perf_counter() - start, 4))
        assert not natural_key.cache_info().misses
        filtered = items(client, tags=["片段"], resolution="1080p", min_rating=4,
                         favorite_only=True, min_duration=90, min_size=5000)
        expected = [i for i in range(5000, 10001) if i % 3 == 0 and i % 5 >= 3 and i % 2]
        assert [v["size_bytes"] for v in filtered] == expected[:48]
        elapsed = time.perf_counter() - start
        record_testsuite_property("10k_deep_and_filtered_seconds", round(elapsed, 4))
        assert elapsed < 8
        def poll(_):
            assert ok(client.get("/api/scan/status"))["pending"] == 0
            assert ok(client.get("/api/stats"))["total"] == 10000
            assert ok(client.get("/api/folders/tree"))[0]["count"] == 10000
        start = time.perf_counter()
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(poll, range(16)))
        elapsed = time.perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1]
        record_testsuite_property("10k_48_poll_seconds", round(elapsed, 4))
        record_testsuite_property("10k_query_peak_python_bytes", peak)
        assert elapsed < 10 and peak < 64 * 1024**2
    finally:
        tracemalloc.stop()


def test_ten_thousand_same_duration_bounded_visual(monkeypatch, record_testsuite_property):
    import random
    import tracemalloc
    from backend import duplicate_visual as visual
    from backend.duplicates import Source

    # Isolate the comparison phase from JPEG and disk performance. Each record
    # has a distinct cached first-frame dHash and the same duration.
    rng = random.Random(22)
    def signature(source, db):
        frame = (rng.getrandbits(64), source.vid, bytes(64), (0.,) * 24)
        return [(0., frame), (1., frame)]
    monkeypatch.setattr(visual, "signature", signature)
    progress = {}
    tracemalloc.start()
    try:
        start = time.perf_counter()
        sources = [Source(dict(id=i, duration_sec=60, root_id=1), {}, (i, 42, 1)) for i in range(10000)]
        matches = list(visual.pairs(sources, lambda rid: None, progress.update))
        elapsed = time.perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    record_testsuite_property("10k_visual_seconds", round(elapsed, 4))
    record_testsuite_property("10k_visual_peak_python_bytes", peak)
    record_testsuite_property("10k_visual_checked", progress["candidates_checked"])
    record_testsuite_property("10k_visual_compared", progress["comparisons"])
    assert progress["truncated"] and progress["candidates_checked"] <= visual.MAX_CANDIDATES
    assert progress["comparisons"] <= visual.MAX_COMPARISONS
    assert progress["candidates_checked"] > 10 * progress["comparisons"] > 0
    assert len(matches) <= visual.MAX_MATCHES
    assert elapsed < 15 and peak < 96 * 1024**2
