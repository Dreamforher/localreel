import os
import re
import stat
from urllib.parse import quote
from collections import OrderedDict
from threading import Lock
from time import monotonic

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, FiniteFloat

from .db import database, now, one, root, video
from .paths import MEDIA, checked, component, stat_identity

router=APIRouter(prefix="/api/videos")


class PlaybackActivity:
    # Progress is reported every five seconds. Allow one missed heartbeat.
    ttl = 12

    def __init__(self):
        self.lock = Lock()
        self.deadlines = OrderedDict()

    def _expire(self, timestamp):
        while self.deadlines and next(iter(self.deadlines.values())) <= timestamp:
            self.deadlines.popitem(last=False)

    def touch(self, key):
        with self.lock:
            timestamp = monotonic()
            self._expire(timestamp)
            self.deadlines[key] = timestamp + self.ttl
            self.deadlines.move_to_end(key)

    def finish(self, key):
        with self.lock:
            self.deadlines.pop(key, None)

    def active(self):
        with self.lock:
            self._expire(monotonic())
            return bool(self.deadlines)


activity = PlaybackActivity()


class StreamFileResponse(FileResponse):
    chunk_size = 256 * 1024

    async def __call__(self, scope, receive, send):
        if scope["method"] == "HEAD":
            return await super().__call__(scope, receive, send)

        token = object()
        renew_at = None

        async def track(message):
            nonlocal renew_at
            await send(message)
            if message["type"] == "http.response.start" and message["status"] in (200, 206):
                renew_at = 0
            if renew_at is not None and monotonic() >= renew_at:
                activity.touch(token)
                renew_at = monotonic() + activity.ttl / 2

        try:
            await super().__call__(scope, receive, track)
        finally:
            if renew_at is not None:
                activity.finish(token)


def _media_file(vid: int):
    with database() as db:
        row = one(db, """SELECT v.status,v.ext,v.rel_path,v.file_identity,
                         r.path,r.storage_identity,r.is_configured
                         FROM videos v JOIN roots r ON r.id=v.root_id WHERE v.id=?""", (vid,))
    if row["status"] != "active" or row["ext"] not in MEDIA:
        raise HTTPException(404, "影片未入库或已移除")
    path = checked(row, row["rel_path"])
    try:
        st = path.stat()
    except FileNotFoundError:
        raise HTTPException(409, "影片已移动或替换，请重新扫描")
    if not stat.S_ISREG(st.st_mode) or stat_identity(st) != row["file_identity"]:
        raise HTTPException(409, "影片已移动或替换，请重新扫描")
    return path, row, st


@router.api_route("/{vid}/download", methods=["GET", "HEAD"])
def download(vid: int):
    path, row, st = _media_file(vid)
    fallback = f"video-{vid}{row['ext']}"
    disposition = f'''attachment; filename="{fallback}"; filename*=UTF-8''{quote(path.name, safe="")}'''
    return FileResponse(path, media_type=MEDIA[row["ext"]], stat_result=st,
                        headers={"Content-Disposition": disposition})


@router.api_route("/{vid}/stream", methods=["GET", "HEAD"])
def stream(vid: int):
    path, row, st = _media_file(vid)
    return StreamFileResponse(path, media_type=MEDIA[row["ext"]], stat_result=st)


SUBTITLE_LIMIT = 5 * 1024 * 1024


def subtitle_suffix(movie, name):
    component(name)
    base, _, ext = name.rpartition(".")
    stem = movie.stem.casefold()
    if (ext.lower() not in {"srt", "vtt"} or
            not (base.casefold() == stem or base.casefold().startswith(stem + "."))):
        raise HTTPException(404, "字幕不匹配")
    return next(name[i:] for i, char in enumerate(name) if char == "." and name[:i].casefold() == stem)


def _subtitle(movie, row, name):
    subtitle_suffix(movie, name)
    folder = row["rel_path"].rpartition("/")[0]
    path = checked(row, f"{folder}/{name}" if folder else name)
    st = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_size > SUBTITLE_LIMIT:
        raise HTTPException(404, "字幕不可用")
    return path, st


@router.get("/{vid}/subtitles")
def subtitles(vid: int):
    try:
        movie, row, _ = _media_file(vid)
        names = os.listdir(movie.parent)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        return []
    except OSError:
        return []

    tracks = []
    for name in names:
        if not name.lower().endswith((".srt", ".vtt")):
            continue
        try:
            path, _ = _subtitle(movie, row, name)
        except (OSError, HTTPException):
            continue
        # Case folding can expand characters, so locate the separator in the original name.
        label = next((path.stem[i + 1:] for i, char in enumerate(path.stem)
                      if char == "." and path.stem[:i].casefold() == movie.stem.casefold()), "")
        tracks.append({
            "name": name, "format": path.suffix[1:].lower(),
            "label": label or "默认",
            "url": f"/api/videos/{vid}/subtitles/{quote(name, safe='')}",
        })
    return sorted(tracks, key=lambda t: (t["label"] != "默认", t["name"].casefold()))


def _decode_subtitle(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    return data.decode("latin-1")


_SRT_TIME = r"([0-9]+)(:[0-9]{2}:[0-9]{2})[,.]([0-9]{1,3})"
_SRT_TIMING = re.compile(rf"^[ \t]*{_SRT_TIME}[ \t]*-->[ \t]*{_SRT_TIME}(?=[ \t]|$)", re.M)


def _vtt_timing(match):
    def stamp(hours, minutes_seconds, millis):
        return f"{hours.zfill(2)}{minutes_seconds}.{millis.ljust(3, '0')}"

    start = stamp(*match.group(1, 2, 3))
    end = stamp(*match.group(4, 5, 6))
    return f"{start} --> {end}"


@router.get("/{vid}/subtitles/{name}")
def subtitle(vid: int, name: str):
    movie, row, _ = _media_file(vid)
    try:
        path, expected = _subtitle(movie, row, name)
        with path.open("rb") as source:
            # Compare the open handle before reading in case the entry was replaced.
            actual = os.fstat(source.fileno())
            if not stat.S_ISREG(actual.st_mode) or stat_identity(actual) != stat_identity(expected):
                raise HTTPException(409, "字幕已改变")
            data = source.read(SUBTITLE_LIMIT + 1)
    except OSError:
        raise HTTPException(404, "字幕不可用")
    if len(data) > SUBTITLE_LIMIT:
        raise HTTPException(413, "字幕超过 5 MB")
    text = _decode_subtitle(data).replace("\r\n", "\n").replace("\r", "\n")
    if path.suffix.lower() == ".srt":
        # Preserve punctuation in cue text and replace commas only in timing lines.
        text = _SRT_TIMING.sub(_vtt_timing, text)
        text = "WEBVTT\n\n" + text.lstrip("\n")
    return Response(text, media_type="text/vtt")


class Report(BaseModel):
    session:str=Field(min_length=1,max_length=128)
    seq:int=Field(ge=0)
    started:bool=False
    play_generation: int | None = Field(default=None, ge=0)
    position:FiniteFloat=Field(default=0,ge=0)
    duration:FiniteFloat=Field(default=0,ge=0)
    played:FiniteFloat=Field(default=0,ge=0)
    ended:bool=False
    preserve_position: bool = False


@router.post("/{vid}/progress")
def report(vid:int,body:Report):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        v=video(db,vid)
        if not root(db,v["root_id"])["is_configured"] or v["status"]!="active":
            raise HTTPException(409,"影片状态已改变")
        args=(vid,body.session)
        if body.started:
            # Delayed starts must stay duplicates even after many newer sessions.
            inserted=db.execute("INSERT OR IGNORE INTO plays(vid,session,seq) VALUES(?,?,?)",(*args,body.seq)).rowcount
            if inserted:
                db.execute("INSERT OR IGNORE INTO play_generations VALUES(?,0)", (vid,))
                # Legacy clients omit the generation. A stale start still owns
                # its count, but may never take the bookmark from a newer play.
                if db.execute("""UPDATE play_generations SET generation=generation+1
                        WHERE vid=? AND generation=coalesce(?,generation)""",
                        (vid, body.play_generation)).rowcount:
                    db.execute("INSERT OR REPLACE INTO playing VALUES(?,?)",args)
                activity.touch(args)
            return {"counted":False}
        row=db.execute("SELECT * FROM plays WHERE vid=? AND session=?",args).fetchone()
        if not row:
            raise HTTPException(409,"会话尚未开始")
        if row["seq"]>=body.seq:
            return {"counted":False}
        duration=body.duration or v["duration_sec"] or 0
        count=not row["counted"] and (body.played>=5 or (body.ended and 0<duration<5))
        db.execute("UPDATE plays SET seq=?,counted=max(counted,?) WHERE vid=? AND session=?",(body.seq,count,*args))
        if count:
            db.execute("UPDATE videos SET play_count=play_count+1,last_played_at=? WHERE id=?",(now(),vid))
        if not body.preserve_position and db.execute("SELECT 1 FROM playing WHERE vid=? AND session=?",args).fetchone():
            position=min(body.position,duration) if duration else body.position
            if body.ended or duration>15 and (position>=duration-5 or position>=duration*.95):
                position=0
            db.execute("UPDATE videos SET last_position_sec=? WHERE id=?",(position,vid))
    if body.ended:
        activity.finish(args)
    else:
        activity.touch(args)
    return {"counted":bool(count)}
