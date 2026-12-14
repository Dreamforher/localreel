from test_catalog import add,items,ok


def test_long_lived_session_cannot_retake_progress_after_many_plays(client, tmp_path):
    (tmp_path / "multi.mp4").touch()
    add(client, tmp_path)
    url = f"/api/videos/{items(client)[0]['id']}"

    def start(number):
        ok(client.post(url + "/progress", json={"session": str(number), "seq": 0, "started": True}))

    def report(number, position):
        ok(client.post(url + "/progress", json={"session": str(number), "seq": 1,
            "position": position, "duration": 3600, "played": 5}))

    start(0)
    report(0, 11)
    for number in range(1, 22):
        start(number)
    report(21, 1800)
    start(0)
    report(0, 11)
    current = ok(client.get(url))
    assert current["play_count"] == 2 and current["last_position_sec"] == 1800


def test_ranges(client,tmp_path):
    (tmp_path/"a.mov").write_bytes(b"0123456789")
    add(client,tmp_path)
    url=f"/api/videos/{items(client)[0]['id']}/stream"
    assert client.get(url).content==b"0123456789"
    for spec,start,end in [("2-5",2,5),("-2",8,9),("8-",8,9)]:
        res=client.get(url,headers={"Range":"bytes="+spec})
        assert res.status_code==206 and res.content==b"0123456789"[start:end+1]
        assert res.headers["content-range"]==f"bytes {start}-{end}/10"
        assert res.headers["content-length"]==str(end-start+1)
        assert res.headers["content-type"]=="video/quicktime" and res.headers["accept-ranges"]=="bytes"
    assert client.get(url,headers={"Range":"bytes=20-"}).status_code==416


def test_shared_progress(client,tmp_path):
    (tmp_path/"a.mp4").touch()
    add(client,tmp_path)
    url=f"/api/videos/{items(client)[0]['id']}"
    def send(s,seq,**data):
        return ok(client.post(url+"/progress",json={"session":s,"seq":seq,**data}))
    def record():
        r=ok(client.get(url))
        return r["last_position_sec"],r["play_count"]
    send("pc",0,started=True)
    send("pc",1,played=1,position=500,duration=3600)
    assert record()==(500,0)
    send("phone",0,started=True)
    send("phone",2,played=5,position=1800,duration=3600)
    send("pc",0,started=True)
    send("pc",2,played=6,position=3600,duration=3600,ended=True)
    send("phone",1,played=1,position=1)
    assert record()==(1800,2)
    send("phone",3,played=10,position=3420,duration=3600)
    assert record()==(0,2)
    send("short",0,started=True)
    send("short",1,ended=True,duration=3,position=3,played=3)
    assert record()==(0,3)
