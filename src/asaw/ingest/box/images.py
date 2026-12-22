"""Images: what the file says about itself, and a copy the vision model can take.

The size of a picture is read straight from its header. Everything else (turning it the right way up,
shrinking it, converting a TIFF or a transparent PNG to a plain JPEG, the camera's notes) needs an
imaging library; Pillow is used when the Python that runs this code has it, and nothing breaks when
it has not: the picture is then passed on as it is if the model server can decode it.
"""
from __future__ import annotations

import os
import shutil
import struct
import warnings

PASS_THROUGH = {"png", "jpeg", "gif", "webp", "bmp"}        # formats the model server decodes itself
PASS_LIMIT = 12 << 20
MAX_PIXELS = 250_000_000


def pillow():
    try:
        from PIL import Image
        return Image
    except Exception:                                        # not installed, or broken
        return None


def header_size(path: str, fmt: str) -> tuple[int, int] | None:
    """(width, height) from the file's header, for the common formats."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
            if fmt == "png" and len(head) >= 24:
                return struct.unpack(">II", head[16:24])
            if fmt == "gif" and len(head) >= 10:
                return struct.unpack("<HH", head[6:10])
            if fmt == "bmp" and len(head) >= 26:
                w, h = struct.unpack("<ii", head[18:26])
                return abs(w), abs(h)
            if fmt == "webp" and len(head) >= 30:
                if head[12:16] == b"VP8X":
                    return (int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1)
                if head[12:16] == b"VP8 ":
                    w, h = struct.unpack("<HH", head[26:30])
                    return w & 0x3FFF, h & 0x3FFF
                if head[12:16] == b"VP8L":
                    bits = int.from_bytes(head[21:25], "little")
                    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if fmt == "jpeg":
                fh.seek(2)
                for _ in range(400):                          # walk the segments to the frame header
                    marker = fh.read(4)
                    if len(marker) < 4 or marker[0] != 0xFF:
                        return None
                    kind, length = marker[1], struct.unpack(">H", marker[2:4])[0]
                    if kind in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        data = fh.read(5)
                        h, w = struct.unpack(">HH", data[1:5])
                        return w, h
                    fh.seek(length - 2, os.SEEK_CUR)
    except (OSError, struct.error):
        return None
    return None


def _exif(img) -> dict:
    wanted = {0x010F: "camera_make", 0x0110: "camera_model", 0x0131: "software", 0x0132: "modified", 0x010E: "description",
              0x013B: "artist", 0x8298: "copyright"}
    out: dict = {}
    try:
        exif = img.getexif()
        for tag, key in wanted.items():
            value = exif.get(tag)
            if isinstance(value, (str, bytes)) and value:
                out[key] = (value.decode("utf-8", "replace") if isinstance(value, bytes) else value).strip("\x00 ")[:200]
        detail = exif.get_ifd(0x8769)
        for tag, key in ((0x9003, "taken"), (0xA434, "lens")):
            value = detail.get(tag)
            if isinstance(value, str) and value.strip("\x00 "):
                out[key] = value.strip("\x00 ")[:120]
        gps = exif.get_ifd(0x8825)
        if gps.get(2) and gps.get(4):
            def degrees(parts, ref) -> float:
                d, m, s = (float(x) for x in parts)
                value = d + m / 60 + s / 3600
                return round(-value if ref in ("S", "W") else value, 6)
            out["gps"] = [degrees(gps[2], gps.get(1, "N")), degrees(gps[4], gps.get(3, "E"))]
    except Exception:                                        # damaged notes never stop the picture from being used
        pass
    return {k: v for k, v in out.items() if v}


def inspect(path: str, fmt: str) -> dict:
    """{"width", "height", "frames", "mode", "metadata"} as far as they can be found."""
    out: dict = {"frames": 1, "metadata": {}}
    size = header_size(path, fmt)
    if size:
        out["width"], out["height"] = int(size[0]), int(size[1])
    Image = pillow()
    if Image is None:
        return out
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as img:
                out["width"], out["height"] = img.size
                out["mode"] = img.mode
                out["frames"] = int(getattr(img, "n_frames", 1) or 1)
                dpi = img.info.get("dpi")
                if isinstance(dpi, tuple) and dpi and float(dpi[0]) >= 30:
                    out["metadata"]["dpi"] = round(float(dpi[0]))
                out["metadata"].update(_exif(img))
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def view(path: str, fmt: str, target: str, pixels: int, frame: int = 1) -> bool:
    """Write frame `frame` of the picture as a JPEG whose longer side is at most `pixels`. False if that is not possible."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    Image = pillow()
    if Image is None:
        if fmt in PASS_THROUGH and frame == 1 and os.path.getsize(path) <= PASS_LIMIT:
            shutil.copyfile(path, target)
            return True
        return False
    from PIL import ImageFile, ImageOps
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as img:
                if frame > 1:
                    img.seek(frame - 1)
                img.draft("RGB", (pixels, pixels))                  # lets the JPEG decoder shrink while it reads
                img = ImageOps.exif_transpose(img)
                if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    flat = Image.new("RGB", rgba.size, (255, 255, 255))
                    flat.paste(rgba, mask=rgba.split()[-1])
                    img = flat
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                img.thumbnail((pixels, pixels), getattr(Image, "LANCZOS", 1))
                img.save(target, "JPEG", quality=90, optimize=True)
        return True
    except Exception:
        try:
            os.unlink(target)
        except OSError:
            pass
        return False
