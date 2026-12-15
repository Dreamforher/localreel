import hashlib
import hmac
import os
import secrets
import time
from threading import RLock
from time import monotonic

from fastapi import APIRouter,HTTPException,Request,Response
from fastapi.responses import FileResponse,JSONResponse
from itsdangerous import BadSignature,URLSafeTimedSerializer
from pydantic import BaseModel,Field
from starlette.concurrency import run_in_threadpool

from .db import BASE,database

router=APIRouter(prefix="/api")
COOKIE="rasbora_session"
AGE=7*86400
lock=RLock()
_failures={}
_checking={}
LOGIN_WINDOW=60
LOGIN_LIMIT=10


def encode(password,salt=None):
    salt=salt or secrets.token_hex(16)
    return salt+"."+hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),600000).hex()


def get(db,key,default=""):
    row=db.execute("SELECT value FROM settings WHERE key=?",(key,)).fetchone()
    return row[0] if row else default


def put(db,key,value):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",(key,value))


class Access:
    def __init__(self):
        with database() as db:
            secret=get(db,"session_secret") or secrets.token_hex(32)
            put(db,"session_secret",secret)
            env=os.environ.get("APP_PASSWORD","")
            self.environment=bool(env)
            self.value=encode(env,secret[:32]) if env else get(db,"password")
            fingerprint=hashlib.sha256(self.value.encode()).hexdigest()
            self.epoch=get(db,"auth_epoch")
            if not self.epoch or get(db,"credential_fingerprint")!=fingerprint:
                self.epoch=secrets.token_hex(16)
                put(db,"auth_epoch",self.epoch)
                put(db,"credential_fingerprint",fingerprint)
            db.execute("DELETE FROM settings WHERE key GLOB 'revoked:*' AND CAST(value AS INTEGER)<=?",
                       (int(time.time()),))
            self.revoked = {key for (key,) in db.execute("SELECT key FROM settings WHERE key GLOB 'revoked:*'")}
        self.signer=URLSafeTimedSerializer(secret,salt="video-library")

    def valid(self,request):
        if not self.value:
            return True
        try:
            token = request.cookies.get(COOKIE, "")
            payload = self.signer.loads(token, max_age=AGE)
            return (payload == self.epoch or isinstance(payload, list) and payload[0] == self.epoch) and (
                self.revocation_key(token) not in self.revoked)
        except BadSignature:
            return False

    def issue(self,response):
        token = self.signer.dumps([self.epoch, secrets.token_hex(16)])
        response.set_cookie(COOKIE,token,httponly=True,samesite="lax",max_age=AGE)

    @staticmethod
    def revocation_key(token):
        return "revoked:" + hashlib.sha256(token.encode()).hexdigest()


async def guard(request,call_next):
    from .network import local_hosts
    host = request.url.hostname
    hosts = local_hosts(host, cached_only=True)
    if hosts is None:
        hosts = await run_in_threadpool(local_hosts, host)
    if host not in hosts:
        return JSONResponse({"detail":"主机地址无效"},status_code=400)
    if request.method not in ("GET","HEAD","OPTIONS"):
        origin=request.headers.get("origin")
        if request.headers.get("sec-fetch-site")=="cross-site" or origin and origin!=str(request.base_url).rstrip("/"):
            return JSONResponse({"detail":"请从影片库页面操作"},status_code=403)
    access=request.app.state.access
    path=request.url.path
    public={"/api/auth/login","/api/auth/status","/assets/login.js","/assets/styles.css"}
    if path not in public and not access.valid(request):
        if path=="/":
            return FileResponse(BASE/"frontend/login.html",headers={"Cache-Control":"no-store"})
        return JSONResponse({"detail":"请先登录"},status_code=401,headers={"Cache-Control":"no-store"})
    response=await call_next(request)
    if (path.startswith("/assets/") or path.endswith(("/thumb", "/stream", "/subtitles", "/sprite"))
            or "/subtitles/" in path):
        # Revalidate cached media against the current session, including after logout.
        response.headers["Cache-Control"]="private, no-cache, max-age=0"
        response.headers.add_vary_header("Cookie")
    else:
        response.headers["Cache-Control"]="private, no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    return response


class Password(BaseModel):
    password:str=Field(max_length=1024)


@router.get("/auth/status")
def status(request:Request):
    a=request.app.state.access
    return {"enabled":bool(a.value),"authenticated":a.valid(request),"environment":a.environment}


def recent_failures(client, timestamp):
    if len(_failures) > 512:
        for ip, times in list(_failures.items()):
            if not times or timestamp - times[-1] >= LOGIN_WINDOW:
                del _failures[ip]
    return [t for t in _failures.get(client, ()) if timestamp - t < LOGIN_WINDOW]


@router.post("/auth/login")
def login(body: Password, request: Request, response: Response):
    a = request.app.state.access
    client = request.client.host if request.client else "unknown"
    with lock:
        stored, epoch = a.value, a.epoch
        if not stored:
            return {"ok": True}
        # Reserve capacity while the expensive password check runs outside the lock.
        active = _checking.get(client, 0)
        if len(recent_failures(client, monotonic())) + active >= LOGIN_LIMIT:
            raise HTTPException(429, "尝试次数过多，请稍后再试")
        _checking[client] = active + 1
    matched = None
    try:
        candidate = encode(body.password, stored.split(".")[0])
        matched = hmac.compare_digest(candidate, stored)
    finally:
        with lock:
            _checking[client] -= 1
            if not _checking[client]:
                del _checking[client]
            current = a.epoch == epoch
            if matched is False and current:
                timestamp = monotonic()
                _failures[client] = [*recent_failures(client, timestamp), timestamp]
            elif matched and current:
                _failures.pop(client, None)
                a.issue(response)
    if not current:
        raise HTTPException(401, "访问密码已变更，请重新登录")
    if not matched:
        raise HTTPException(401, "密码不正确")
    return {"ok": True}


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    access = request.app.state.access
    if access.value and (token := request.cookies.get(COOKIE)):
        key = access.revocation_key(token)
        with database() as db:
            put(db, key, str(int(time.time()) + AGE + 1))
        access.revoked.add(key)
    response.delete_cookie(COOKIE)
    return {"ok":True}


@router.post("/settings/password")
def password(body:Password,request:Request,response:Response):
    a=request.app.state.access
    with lock:
        if not a.valid(request):
            raise HTTPException(401,"请重新登录")
        if a.environment:
            raise HTTPException(409,"密码由主机环境变量管理")
        value=encode(body.password) if body.password else ""
        epoch=secrets.token_hex(16)
        with database() as db:
            put(db,"password",value)
            put(db,"auth_epoch",epoch)
            put(db,"credential_fingerprint",hashlib.sha256(value.encode()).hexdigest())
        a.value,a.epoch=value,epoch
        if value:
            a.issue(response)
        else:
            response.delete_cookie(COOKIE)
    return {"enabled":bool(value)}


def require_host(request: Request):
    if not request.app.state.access.value and (
            not request.client or request.client.host not in ("127.0.0.1", "::1")):
        message = ("请先在主机设置访问密码后再启用局域网上传" if request.url.path.startswith("/api/uploads")
                   else "请在主机操作，或先设置访问密码")
        raise HTTPException(403, message)
