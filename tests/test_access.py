from fastapi.testclient import TestClient
from backend.main import app
from backend.network import ranked
from test_catalog import ok


def test_password_rotation_invalidates_inflight_login(client, monkeypatch):
    from backend import auth
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ok(client.post("/api/settings/password", json={"password": "old"}))
    checking, resume = Event(), Event()
    encode = auth.encode

    def delayed(value, salt=None):
        if value == "old":
            checking.set()
            assert resume.wait(10)
        return encode(value, salt)

    monkeypatch.setattr(auth, "encode", delayed)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(client.post, "/api/auth/login", json={"password": "old"})
        try:
            assert checking.wait(5)
            ok(client.post("/api/settings/password", json={"password": "new"}))
        finally:
            resume.set()
        response = future.result()
    assert response.status_code == 401
    assert "set-cookie" not in response.headers


def test_password_sources(client,monkeypatch):
    c=client
    assert not ok(c.get("/api/auth/status"))["enabled"]
    ok(c.post("/api/settings/password",json={"password":"first"}))
    prior=c.cookies.get("rasbora_session")
    result=c.post("/api/settings/password",json={"password":"second"})
    assert "httponly" in result.headers["set-cookie"].lower() and "samesite=lax" in result.headers["set-cookie"].lower()
    ok(c.post("/api/auth/logout"))
    c.cookies.set("rasbora_session",prior)
    assert "登录映库" in c.get("/").text
    for path in ["/assets/index.html","/api/roots","/api/videos/2/stream","/api/videos/2/thumb","/api/network/qrcode"]:
        assert c.get(path,headers={"Range":"bytes=0-20"}).status_code==401
    c.cookies.clear()
    assert c.post("/api/auth/login",json={"password":"first"}).status_code==401
    ok(c.post("/api/auth/login",json={"password":"second"}))
    assert ok(c.get("/api/stats"))["total"]==0
    assert c.post("/api/settings/password",json={"password":""},headers={"Origin":"http://other.invalid"}).status_code==403


def test_override(tmp_path,monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR",str(tmp_path/"db"))
    monkeypatch.delenv("APP_PASSWORD",raising=False)
    def session():
        return TestClient(app,base_url="http://127.0.0.1")
    with session() as c:
        ok(c.post("/api/settings/password",json={"password":"page"}))
        old=dict(c.cookies)
    monkeypatch.setenv("APP_PASSWORD","ENV")
    with session() as c:
        assert ok(c.get("/api/auth/status"))["environment"]
        ok(c.post("/api/auth/login",json={"password":"ENV"}))
        assert c.post("/api/settings/password",json={"password":""}).status_code==409
    monkeypatch.delenv("APP_PASSWORD")
    with session() as c:
        c.cookies.update(old)
        assert c.get("/api/stats").status_code==401
        ok(c.post("/api/auth/login",json={"password":"page"}))
        ok(c.post("/api/settings/password",json={"password":""}))
        assert not ok(c.get("/api/auth/status"))["enabled"]


def test_lan(client,monkeypatch):
    monkeypatch.setenv("APP_PORT","8123")
    assert ranked([("169.254.1.1",True,True),("127.0.0.1",True,True),("10.0.0.1",False,False),
                   ("192.168.2.2",True,True)])==["192.168.2.2","10.0.0.1"]
    net=ok(client.get("/api/network/info"))
    assert net["local"].endswith(":8123")
    assert b"<svg" in client.get("/api/network/qrcode",params={"url":net["default"]}).content
    assert client.get("/api/network/qrcode?url=other").status_code==400
    assert client.get("/api/stats",headers={"Host":"elsewhere.invalid"}).status_code==400
