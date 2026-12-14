from test_catalog import add, items, ok
from backend.catalog import synchronize


def test_combined(client,tmp_path):
    roots=[]
    for i in range(2):
        p=tmp_path/str(i)
        (p/"empty").mkdir(parents=True)
        (p/"a.mp4").write_bytes(b"abc")
        roots.append(add(client,p))
    (tmp_path/"1"/"z.mov").write_bytes(b"z")
    synchronize(roots[1])
    for i,v in enumerate(items(client)):
        tags=[" TRip ","trip","夜景"] if i<2 else ["Trip"]
        ok(client.patch(f"/api/videos/{v['id']}/meta",json={"tags":tags,"notes":"晴天\n旅行","is_favorite":i==0}))
    (tmp_path/"0").rename(tmp_path/"offline")
    synchronize(roots[0])
    found=items(client,tags=["trip","夜景"],q="晴天 TRIp")
    assert len(found)==2 and sum(v["is_available"] for v in found)==1
    assert len(items(client,favorite_only=True))==1
    assert len(ok(client.get("/api/tags")))==2
    assert ok(client.get("/api/stats"))=={"total":3,"bytes":7,"folders":4,"favorites":1,"played":0}
    assert items(client,sort="size",order="asc")[0]["filename"]=="z.mov"


def test_seed_paging(client,tmp_path):
    for n in range(103):
        (tmp_path/f"{n}.webm").touch()
    add(client,tmp_path)
    def ids(seed):
        return [r["id"] for p in (1,2,3) for r in items(client,page=p,sort="random",seed=seed)]
    first=ids("one")
    assert len(set(first))==len(first)==103
    assert first==ids("one") and first!=ids("two")
