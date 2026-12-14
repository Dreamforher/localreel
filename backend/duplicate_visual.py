"""Pairwise, experimental similarity from existing keyframe sheets only."""
from bisect import bisect_right
from io import BytesIO
from math import dist, isfinite
import json

from fastapi import HTTPException
from PIL import Image

from . import sprites
from .db import database, now

ALGO_VERSION = 1
MAX_CANDIDATES = 500_000
MAX_COMPARISONS = 25_000
MAX_MATCHES = 1_000
MAX_EDGE_DISTANCE = 24


def frame_signature(tile):
    gray = tile.convert("L")
    grid = gray.resize((8, 8)).tobytes()
    if max(grid) < 18 or sum(grid) < 64 * 6:
        return None
    mean = sum(grid) / 64
    ahash = sum(1 << i for i, v in enumerate(grid) if v >= mean)
    edges = gray.resize((9, 8)).tobytes()
    dhash = sum(1 << i for i in range(72) if i % 9 != 8 and edges[i] > edges[i + 1])
    hist = tile.convert("RGB").resize((32, 18)).histogram()
    colors = tuple(sum(hist[i:i + 32]) / (32 * 18) for i in range(0, len(hist), 32))
    return dhash, ahash, grid, colors


def similarity(a, b):
    edge = (a[0] ^ b[0]).bit_count() / 64
    shape = (a[1] ^ b[1]).bit_count() / 64
    light = dist(a[2], b[2]) / (255 * 8)
    color = sum(abs(x - y) for x, y in zip(a[3], b[3])) / 6
    return 1 - (.25 * edge + .25 * shape + .25 * light + .25 * color)


def encode(frames):
    return json.dumps([(t, dh, ah, grid.hex(), colors) for t, (dh, ah, grid, colors) in frames],
                      separators=(",", ":"))


def decode(row):
    try:
        frames = [(t, (dh, ah, bytes.fromhex(grid), tuple(colors)))
                  for t, dh, ah, grid, colors in json.loads(row["sig_json"])]
        if len(frames) == row["valid_frames"] <= 7 and all(
            0 <= t <= 1 and isinstance(dh, int) and isinstance(ah, int)
            and len(grid) == 64 and len(colors) == 24 and all(isfinite(v) for v in colors)
            for t, (dh, ah, grid, colors) in frames
        ):
            return frames
    except (TypeError, ValueError, OverflowError):
        pass  # Rebuild a damaged cache row from the verified sheet.


def signature(source, db=None):
    if db is None:
        with database() as conn:
            return signature(source, conn)
    try:
        with sprites.cache_lock, db:
            found = sprites.lookup(db, source.vid)
            if not found:
                return []
            sheet, path = found
            if (sheet["source_size"], sheet["source_mtime_ns"]) != source.stamp[1:]:
                return []
            key = (source.vid, sheet["version"], *source.stamp[1:])
            cached = db.execute("""SELECT valid_frames,sig_json FROM video_visual_sigs
                WHERE video_id=? AND sprite_version=? AND source_size=? AND source_mtime_ns=?
                AND algo_version=?""", (*key, ALGO_VERSION)).fetchone()
            if cached and (frames := decode(cached)) is not None:
                return frames
            raw = path.read_bytes()
        frames = extract_frames(raw, sheet, source.row["duration_sec"] or 0)
        # Decode without a DB lock. Only publish against the same ready snapshot.
        with db:
            db.execute("""INSERT OR REPLACE INTO video_visual_sigs
                SELECT video_id,version,source_size,source_mtime_ns,?,?,?,? FROM video_sprites
                WHERE video_id=? AND version=? AND source_size=? AND source_mtime_ns=?
                AND status='ready' AND updated_at=? AND pts_json=?""",
                (ALGO_VERSION, len(frames), encode(frames), now(), *key, sheet["updated_at"], sheet["pts_json"]))
        return frames
    except (OSError, ValueError, TypeError, HTTPException, Image.DecompressionBombError):
        return []


def extract_frames(raw, sheet, duration):
    count = sheet["frame_count"]
    pts = json.loads(sheet["pts_json"])
    if (not 2 <= count <= 24 or duration <= 0 or len(pts) != count
            or not all(isfinite(t) and 0 <= t <= duration for t in pts)
            or any(b <= a for a, b in zip(pts, pts[1:]))):
        return []
    frames = []
    times = []
    with Image.open(BytesIO(raw), formats=["JPEG"]) as image:
        if image.size != (1152, 432):
            return []
        for n in range(min(7, count)):
            index = round(n * (count - 1) / max(1, min(7, count) - 1))
            x, y = index % 6 * 192, index // 6 * 108
            frame = frame_signature(image.crop((x, y, x + 192, y + 108)))
            if frame and not any(similarity(frame, seen) > .985 for seen in frames):
                frames.append(frame)
                times.append(pts[index] / duration)
    # A run of intro frames or a static slate cannot support a match.
    return list(zip(times, frames)) if len(times) >= 2 and times[-1] - times[0] >= .30 else []


def pairs(sources, pause, update, db=None):
    # A sliding duration window bounds comparisons without bin-edge misses.
    candidates = []
    missing = 0
    update(stage="sprites", done=0, total=len(sources))
    for n, source in enumerate(sources, 1):
        pause(source.row["root_id"])
        frames = signature(source, db)
        duration = source.row["duration_sec"] or 0
        if frames and duration > 0:
            candidates.append((duration, source.vid, source, frames))
        else:
            missing += 1
        update(done=n, uncovered_count=missing)
    candidates.sort()
    durations = [c[0] for c in candidates]
    update(stage="visual", done=0, total=len(candidates))
    checked = compared = matched = 0
    for i, (duration, _, a, left) in enumerate(candidates):
        pause(a.row["root_id"])
        for j in range(i + 1, bisect_right(durations, duration * 115 / 100)):
            if checked >= MAX_CANDIDATES or compared >= MAX_COMPARISONS or matched >= MAX_MATCHES:
                update(truncated=True, candidates_checked=checked, comparisons=compared)
                return
            checked += 1
            if checked % 128 == 0:
                pause(a.row["root_id"])
            _, _, b, right = candidates[j]
            if (a.digest and a.digest == b.digest) or a.stamp[0] == b.stamp[0]:
                continue
            if (left[0][1][0] ^ right[0][1][0]).bit_count() > MAX_EDGE_DISTANCE:
                continue
            compared += 1
            # Compare corresponding instants. A match never implies a third edge.
            scores, times = [], []
            remaining = list(right)
            for t, frame in left:
                if not remaining:
                    break
                other = min(remaining, key=lambda pair: abs(t - pair[0]))
                if abs(t - other[0]) <= .10:
                    scores.append(similarity(frame, other[1]))
                    times.append(t)
                    remaining.remove(other)
            count = len(scores)
            if count < 2 or count * 2 < max(len(left), len(right)) or times[-1] - times[0] < .30:
                continue
            score = sum(scores) / count
            if score >= .86:
                matched += 1
                yield a, b, round(score, 4)
        update(done=i + 1)
    update(candidates_checked=checked, comparisons=compared)
