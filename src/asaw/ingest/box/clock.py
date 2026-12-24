"""Moments of a video, the way people write them: 0:35, 2:50, 1:02:03."""
from __future__ import annotations

import re

# parts of a picture as (left, top, width, height), each in halves of the whole: small text is legible only in a part
PARTS = {"left": (0, 0, 1, 2), "right": (1, 0, 1, 2), "top left": (0, 0, 1, 1), "top right": (1, 0, 1, 1), "bottom left": (0, 1, 1, 1),
         "bottom right": (1, 1, 1, 1), "middle": (0.5, 0.5, 1, 1)}


def clock(seconds: float) -> str:
    whole = int(seconds + 1e-6)
    h, m, s = whole // 3600, whole // 60 % 60, whole % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def picture_of(at: float, part: str = "") -> str:
    """Where the picture of a moment is kept, relative to the document's own folder."""
    return f"moments/t-{int(round(at * 1000)):09d}" + (f"-{part.replace(' ', '-')}" if part else "") + ".jpg"


def moment(text: str) -> float | None:
    """Seconds from "2:50", "1:02:03.5" or "170.5"; None when it is no moment."""
    m = re.fullmatch(r"(?:(?:(\d{1,3}):)?(\d{1,2}):)?(\d{1,6}(?:\.\d{1,3})?)\s*s?", str(text).strip())
    return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3)) if m else None
