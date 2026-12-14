import socket
import subprocess
from pathlib import Path

import pytest

from backend import media
from live import sample
from test_catalog import add, items, ok
from test_desktop_acceptance import wait_until


def test_extended_formats_range_queue_and_organize(client, tmp_path):
    folder = tmp_path / "films"
    folder.mkdir()
    (folder / "new").mkdir()
    for name in ("A.MKV", "B.m4V", "C.mp4"):
        sample(folder / name, 3)
    rid = add(client, folder)
    wait_until(lambda: ok(client.get("/api/scan/status")), lambda s: not s["pending"])
    a, b, c = items(client)
    queue = "/api/videos/random-queue"
    assert ok(client.get(queue)) == {"ids": [c["id"]]}
    assert sorted(ok(client.get(queue + "?include_extended=true"))["ids"]) == sorted(
        v["id"] for v in [a, b, c]
    )
    assert sorted(ok(client.get(queue + "?ext_group=extended"))["ids"]) == sorted([a["id"], b["id"]])
    assert ok(client.get(queue + "?ext_group=baseline&include_extended=true")) == {"ids": [c["id"]]}
    for v, mime in [(a, "video/x-matroska"), (b, "video/x-m4v")]:
        vid = v["id"]
        url = f"/api/videos/{vid}"
        raw = (folder / v["filename"]).read_bytes()
        assert v["thumb_status"] == "ready" and v["duration_sec"] >= 3
        assert (v["video_codec"], v["audio_codec"]) == ("h264", "aac")
        response = client.get(url + "/stream", headers={"Range": "bytes=2-33"})
        assert response.status_code == 206 and response.headers["content-type"] == mime
        assert response.content == raw[2:34]
        thumb = client.get(url + "/thumb").content
        assert thumb.startswith(b"\xff\xd8")
        ok(client.patch(url + "/meta", json={"rating": 4, "notes": "keep", "tags": ["test"]}))
        ok(client.post(url + "/rename", json={"name": "changed"}))
        ok(client.post(url + "/move", json={"root_id": rid, "folder": "new"}))
        ok(client.delete(url))
        ok(client.post(f"/api/trash/{vid}/restore"))
        after = ok(client.get(url))
        assert (after["rating"], after["notes"], after["tags"]) == (4, "keep", ["test"])
        assert after["rel_path"].startswith("new/changed")
        assert (folder / after["rel_path"]).read_bytes() == raw
        assert client.get(url + "/thumb").content == thumb


def test_extension_endpoints_require_session_and_work_after_login(client, tmp_path):
    folder = tmp_path / "movies"
    folder.mkdir()
    sample(folder / "a.mp4", 3)
    add(client, folder)
    v = wait_until(lambda: items(client)[0], lambda v: v["thumb_status"] == "ready")
    vid = v["id"]
    url = f"/api/videos/{vid}"
    ok(client.patch(url + "/meta", json={"tags": ["a", "b"]}))
    first, second = [t["id"] for t in ok(client.get("/api/tags?scope=all"))]
    tag = f"/api/tags/{first}"
    ok(client.post("/api/settings/password", json={"password": "example"}))
    thumb = url + "/thumb?v=2"
    headers = {"If-None-Match": client.get(thumb).headers["etag"]}
    assert client.get(thumb, headers=headers).status_code == 304
    ok(client.post("/api/auth/logout"))
    for path in [thumb, url + "/thumb", "/api/trash/summary", "/api/tags?scope=all", tag + "/impact"]:
        assert client.get(path, headers=headers).status_code == 401
    for path in [
        "/api/maintenance/clean-thumbnails",
        "/api/videos/batch-meta",
        url + "/cover",
        "/api/tags/merge",
    ]:
        assert client.post(path, json={}).status_code == 401
    assert client.patch(tag, json={}).status_code == 401
    ok(client.post("/api/auth/login", json={"password": "example"}))
    assert client.get(thumb, headers=headers).status_code == 304
    assert ok(client.get("/api/trash/summary")) == []
    assert len(ok(client.get("/api/tags?scope=all"))) == 2
    plan = ok(client.get(tag + "/impact?name=other"))
    ok(client.patch(tag, json={"name": "other", "baseline": plan["baseline"]}))
    plan = ok(client.get(tag + f"/impact?target_id={second}"))
    ok(
        client.post(
            "/api/tags/merge", json={"source_id": first, "target_id": second, "baseline": plan["baseline"]}
        )
    )
    assert ok(client.post("/api/videos/batch-meta", json={"video_ids": [vid], "rating": 5}))["updated"] == 1
    assert client.post(url + "/cover", json={"position_sec": 1}).status_code == 202
    assert ok(client.post("/api/maintenance/clean-thumbnails")) == {"removed": 0}
    result = wait_until(lambda: ok(client.get(url)), lambda v: not v["cover_pending"])
    assert result["rating"] == 5 and result["tags"] == ["b"] and result["cover_time_sec"] == 1


def test_python_and_media_children_use_local_inputs_only(client, tmp_path, monkeypatch):
    folder = tmp_path / "local"
    folder.mkdir()
    sample(folder / "test.mkv", 3)
    attempted, calls = [], []
    popen = subprocess.Popen

    def reject(*args):
        attempted.append(repr(args))
        raise AssertionError("Unexpected network request")

    def record(argv, **kwargs):
        calls.append(argv)
        return popen(argv, **kwargs)

    for method in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, method, reject)
    for method in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        monkeypatch.setattr(socket, method, reject)
    monkeypatch.setattr(subprocess, "Popen", record)
    add(client, folder)
    v = wait_until(lambda: items(client)[0], lambda v: v["thumb_status"] == "ready")
    url = f"/api/videos/{v['id']}"
    ok(client.get("/api/network/info"))
    assert client.get("/api/network/qrcode").status_code == 200
    assert client.get(url + "/stream", headers={"Range": "bytes=1-32"}).status_code == 206
    assert client.post(url + "/cover", json={"position_sec": 1}).status_code == 202
    wait_until(lambda: ok(client.get(url)), lambda v: v["cover_time_sec"] == 1)
    assert not attempted
    assert [args[0] for args in calls] == ["ffprobe", "ffmpeg", "ffmpeg"]
    for args in calls:
        assert args[args.index("-protocol_whitelist") + 1] == "file"
        assert Path(args[args.index("-i") + 1] if "-i" in args else args[-1]).is_file()


@pytest.mark.parametrize("program", ["ffprobe", "ffmpeg"])
def test_media_protocol_blocks_nested_http_even_on_loopback(tmp_path, program):
    # Exercise the actual binaries with a local HLS playlist that tries to open HTTP.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)
        path = tmp_path / "playlist.mp4"
        path.write_text(
            "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n"
            f"http://127.0.0.1:{listener.getsockname()[1]}/clip.ts\n#EXT-X-ENDLIST\n"
        )
        args = [program, "-v", "error", *media.LOCAL_INPUT, "-i", str(path)]
        if program == "ffmpeg":
            args += ["-f", "null", "-"]
        with pytest.raises(subprocess.CalledProcessError) as error:
            subprocess.run(args, capture_output=True, check=True, timeout=5)
        assert b"not on whitelist" in error.value.stderr
        with pytest.raises(TimeoutError):
            listener.accept()
