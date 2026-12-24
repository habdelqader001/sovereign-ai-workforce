"""Videos: what a recording is, and pictures from it with the moment each one shows.

A video becomes a document whose pages are pictures taken at even distances over its length; one that looks like the
picture before it is left out. Any other moment can be looked at on request (`shots`). Besides that a program measures two
things people ask about and a single picture cannot show: where the picture stands still, and how many different
pictures per second the recording really holds.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re

import proc
from clock import PARTS, clock, picture_of

FRAMES = 40                     # pictures taken over the length of a video, at most
LEAST_GAP = 2.0                 # seconds between two of them, at least
SAME = 1.6                      # mean difference (0 to 255) below which two pictures are taken for the same one
STILL = 2.0                     # seconds without a change that are worth a line
THUMB = (32, 18)


class VideoError(Exception):
    pass


def available() -> bool:
    return bool(proc.which("ffmpeg") and proc.which("ffprobe"))


def _rate(value: object) -> float:
    a, _, b = str(value or "").partition("/")
    try:
        return round(float(a) / float(b or 1), 2)
    except (ValueError, ZeroDivisionError):
        return 0.0


def facts(path: str) -> dict:
    code, out, err = proc.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "file:" + path], 120)
    try:
        found = json.loads(out) if code == 0 else {}
    except ValueError:
        found = {}
    streams = found.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    if v is None:
        raise VideoError("no picture track was found in it" + (f" ({err.strip().splitlines()[-1][:160]})" if err.strip() else ""))
    try:
        seconds = float((found.get("format") or {}).get("duration") or v.get("duration") or 0)
    except ValueError:
        seconds = 0.0
    sound = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {"seconds": seconds, "width": int(v.get("width") or 0), "height": int(v.get("height") or 0), "codec": str(v.get("codec_name") or ""),
            "rate": _rate(v.get("avg_frame_rate")), "sound": str(sound.get("codec_name") or "yes") if sound else "",
            "recorded": str(((found.get("format") or {}).get("tags") or {}).get("creation_time") or "")[:19]}


def shot(path: str, at: float, target: str, pixels: int, part: str = "") -> bytes:
    """One picture of the moment `at`, as a JPEG file; returns a tiny grey copy for comparing. b"" when there is none."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fit = f"scale='min({pixels},iw)':'min({pixels},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    if part:
        x, y, w, h = PARTS[part]
        fit = f"crop=iw*{w / 2}:ih*{h / 2}:iw*{x / 2}:ih*{y / 2}," + fit
    code, out, _ = proc.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, at):.3f}", "-i", "file:" + path, "-an", "-sn", "-dn",
                             "-map", "0:V:0", "-frames:v", "1", "-vf", fit, "-q:v", "3", "-y", target,
                             "-map", "0:V:0", "-frames:v", "1", "-vf", f"scale={THUMB[0]}:{THUMB[1]},format=gray", "-f", "rawvideo", "-"], 120)
    return out if code == 0 and len(out) == THUMB[0] * THUMB[1] and os.path.isfile(target) and os.path.getsize(target) > 0 else b""


def _apart(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def stills(path: str, seconds: float) -> list[tuple[float, float]] | None:
    """Stretches in which nothing on the screen changes. None when it was not measured (a long video costs too much)."""
    if not 4 <= seconds <= 1800:
        return None
    try:
        code, _, err = proc.run(["ffmpeg", "-nostdin", "-v", "info", "-nostats", "-skip_frame", "noref", "-i", "file:" + path, "-an", "-sn", "-dn", "-map", "0:V:0",
                                 "-vf", f"fps=5,scale=480:-2,freezedetect=n=0.0008:d={STILL}", "-f", "null", "-"], min(240.0, 30 + seconds))
    except proc.ToolFailed:
        return None
    if code != 0:
        return None
    out: list[tuple[float, float]] = []
    begin = None
    for what, value in re.findall(r"freeze_(start|end): ([0-9.]+)", err):
        if what == "start":
            begin = float(value)
        elif begin is not None:
            out.append((begin, float(value)))
            begin = None
    if begin is not None:
        out.append((begin, seconds))
    return out


def pace(path: str, seconds: float) -> list[tuple[float, float]]:
    """How many different pictures per second the recording shows while something moves, at up to four places of three seconds.
    From the usual distance between two different pictures: a moment in which nothing moves does not make it look slow."""
    out = []
    for i in range(4 if seconds >= 24 else 1):
        at = seconds * (i + 0.5) / 4 if seconds >= 24 else max(0.0, seconds / 2 - 1.5)
        span = min(3.0, seconds - at)
        if span < 1:
            continue
        try:
            code, _, err = proc.run(["ffmpeg", "-nostdin", "-v", "info", "-ss", f"{at:.3f}", "-t", f"{span:.3f}", "-i", "file:" + path, "-an", "-sn", "-dn", "-map", "0:V:0",
                                     "-vf", "scale=640:-2,mpdecimate=hi=512:lo=256:frac=0.01,showinfo", "-fps_mode", "passthrough", "-f", "null", "-"], 60)
        except proc.ToolFailed:
            break
        times = [float(t) for t in re.findall(r" pts_time:([0-9.]+)", err)]
        gaps = sorted(b - a for a, b in zip(times, times[1:]) if b > a)
        if code == 0 and len(gaps) >= 8:
            out.append((at, 1 / gaps[len(gaps) // 2]))
    return out


def read(path: str, w, opts: dict) -> tuple[str, dict, str]:
    f = facts(path)
    seconds, pixels = f["seconds"], int(opts.get("frame_pixels") or 1568)
    many = max(1, min(int(opts.get("frames") or FRAMES), int(seconds / LEAST_GAP) or 1))
    times = [seconds * (i + 0.5) / many for i in range(many)]
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        tiny = list(pool.map(lambda at: shot(path, at, os.path.join(w.dir, "pages", f"raw-{int(at * 1000):09d}.jpg"), pixels), times))
    kept: list[float] = []
    last = b""
    for at, small in zip(times, tiny):
        raw = os.path.join(w.dir, "pages", f"raw-{int(at * 1000):09d}.jpg")
        if small and (not last or _apart(small, last) >= SAME):
            kept.append(at)
            last = small
            os.replace(raw, os.path.join(w.dir, "pages", f"p-{len(kept):04d}.jpg"))
        elif os.path.lexists(raw):
            os.unlink(raw)
    if not kept:
        raise VideoError("no picture could be taken from it")
    for n, at in enumerate(kept, 1):
        w.part("frame", n, clock(at), empty=True)
    meta = {"length": clock(seconds), "seconds": round(seconds, 1), "size": f"{f['width']}x{f['height']}", "codec": f["codec"], "file_frames_per_second": f["rate"],
            "sound": f["sound"] or "none"}
    if f["recorded"]:
        meta["recorded"] = f["recorded"]
    speed = pace(path, seconds)
    if speed:
        meta["different_pictures_per_second_while_it_moves"] = ", ".join(f"{rate:.0f} at {clock(at)}" for at, rate in speed)
    still = stills(path, seconds)
    if still is not None:
        meta["nothing_moves"] = ", ".join(f"{clock(a)} to {clock(b)}" for a, b in still[:20]) or f"never for {STILL:.0f} seconds or more"
    w.note(f"{len(kept)} pictures were taken over its length; view_document looks at any other moment")
    if f["sound"]:
        w.note("it has sound, which is not transcribed")
    return "ffmpeg", {"metadata": meta, "look": {"pages": list(range(1, len(kept) + 1)), "count": len(kept), "rendered": list(range(1, len(kept) + 1))}}, "visual"


def shots(path: str, times: list[float], out: str, pixels: int, part: str = "") -> dict[str, str]:
    done = {}
    for at in times:
        rel = picture_of(at, part)
        if shot(path, at, os.path.join(out, rel), pixels, part):
            done[f"{at:.3f}"] = rel
    return done
