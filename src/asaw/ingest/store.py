"""A job's documents as the tools see them: what each one is, and its text in pieces of any size.

The job's `data` folder holds the files themselves. Beside them, `_extracted/` holds what the parser
sandbox made of each one (see box/textio.py) and `manifest.json`, the list this module works from.

Everything under `_extracted/<document>/` was written by the sandbox and is treated as data from an
untrusted source: every value is checked for type and size before it is used, and files are opened
relative to folders that were themselves opened without following links, as regular files only.

A folder without a manifest (the benchmark cases, which write a few text files and never run the
parsers) behaves as it always did: every file is plain text.
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any

from ..sandbox import safefiles
from .box import detect
from .box.clock import picture_of

EXTRACTED = "_extracted"
TREE = "_tree"
MANIFEST = ".manifest.json"           # begins with a dot, as no document id can: a file called manifest.json is a document like any other
KINDS = set(detect.KINDS)
STATUSES = {"read", "partial", "visual", "stored"}
_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_DOC_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_TABLE = re.compile(r"^tables/[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.csv$")
META_MAX = 4 << 20
PARTS_MAX = 96 << 20
LIST_PAGE = 120


class NoSuchDocument(Exception):
    pass


def size_text(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    for unit, scale in (("kB", 1 << 10), ("MB", 1 << 20), ("GB", 1 << 30), ("TB", 1 << 40)):
        if count < scale * 1024 or unit == "TB":
            value = count / scale
            return f"{value:.0f} {unit}" if value >= 100 else f"{value:.1f} {unit}".replace(".0 ", " ")
    return f"{count} bytes"


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


# -- values the sandbox wrote: keep what has the right type and a sane size ----------------
def scrub(value: Any, limit: int) -> str:
    """A value a sandbox or a file name supplied, as one line of text that can be stored, logged and sent
    anywhere: half-characters from names in another encoding are replaced, runs of white space become one space."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return " ".join(str(value).encode("utf-8", "replace").decode("utf-8", "replace").split())[:limit]


_text = scrub


def _count(value: Any, top: int = 1 << 50) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= top else 0


def _tree_of(value: Any, depth: int = 0) -> Any:
    """Free-form facts (a file's own properties): bounded in depth, width and length."""
    if isinstance(value, dict) and depth < 4:
        return {_text(k, 60): _tree_of(v, depth + 1) for k, v in list(value.items())[:60] if _text(k, 60)}
    if isinstance(value, list) and depth < 4:
        return [_tree_of(v, depth + 1) for v in value[:60]]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if abs(value) < 1e18 else 0
    return _text(value, 500)


def clean_meta(raw: Any, doc_id: str) -> dict[str, Any]:
    """The facts about one document, from the sandbox's meta.json, with every field checked."""
    raw = raw if isinstance(raw, dict) else {}
    kind = raw.get("kind") if raw.get("kind") in KINDS else "binary"
    status = raw.get("status") if raw.get("status") in STATUSES else "stored"
    text = raw.get("text") if raw.get("text") in ("text.md", "@original") else ""
    meta: dict[str, Any] = {
        "id": doc_id, "kind": kind, "format": re.sub(r"[^A-Za-z0-9 ._+-]", "", _text(raw.get("format"), 40)),
        "language": re.sub(r"[^A-Za-z0-9 ._+#-]", "", _text(raw.get("language"), 30)),
        "label": re.sub(r"[^A-Za-z0-9 ()._+#-]", "", _text(raw.get("label"), 80)) or "file", "bytes": _count(raw.get("bytes")), "status": status,
        "engine": _text(raw.get("engine"), 80), "text": text, "text_bytes": _count(raw.get("text_bytes")),
        "chars": _count(raw.get("chars")), "lines": _count(raw.get("lines")), "paged": raw.get("paged") is True,
        "pages": _count(raw.get("pages"), 10_000_000), "encoding": re.sub(r"[^A-Za-z0-9_-]", "", _text(raw.get("encoding"), 20)),
        "notes": [n for n in (_text(n, 400) for n in (raw.get("notes") if isinstance(raw.get("notes"), list) else [])[:24]) if n],
        "metadata": _tree_of(raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}),
        "members": _count(raw.get("members"), 10_000_000), "seconds": float(_count(raw.get("seconds"), 1_000_000)),
    }
    look = raw.get("look") if isinstance(raw.get("look"), dict) else {}
    pages = [int(p) for p in (look.get("pages") if isinstance(look.get("pages"), list) else [])[:20000]
             if isinstance(p, int) and not isinstance(p, bool) and 0 < p <= 10_000_000]
    meta["look"] = {"pages": pages, "count": max(_count(look.get("count"), 10_000_000), len(pages))}
    tables = []
    for t in (raw.get("tables") if isinstance(raw.get("tables"), list) else [])[:200]:
        if isinstance(t, dict) and isinstance(t.get("file"), str) and _TABLE.fullmatch(t["file"]):
            tables.append({"file": t["file"], "label": _text(t.get("label"), 160), "rows": _count(t.get("rows")),
                           "columns": _count(t.get("columns"), 100000)})
    meta["tables"] = tables
    if isinstance(raw.get("table"), dict):
        meta["table"] = _tree_of(raw["table"])
    if isinstance(raw.get("structure"), dict):
        meta["structure"] = _tree_of(raw["structure"])
    if not text:
        meta.update(text_bytes=0, chars=0, lines=0)
    return meta


def clean_parts(raw: Any, text_bytes: int) -> dict[str, list[dict[str, Any]]]:
    raw = raw if isinstance(raw, dict) else {}
    parts, outline = [], []
    reached, numbers = 0, set()
    for p in (raw.get("parts") if isinstance(raw.get("parts"), list) else [])[:500000]:
        if not isinstance(p, dict) or p.get("kind") not in ("page", "sheet", "slide", "frame"):
            continue
        start, end = _count(p.get("start")), _count(p.get("end"))
        if end < start or end > text_bytes:
            start = end = min(start, text_bytes)
        if start < reached or _count(p.get("n"), 10_000_000) in numbers:     # pages follow each other: none overlaps the one before, none comes twice
            continue
        reached = end
        numbers.add(_count(p.get("n"), 10_000_000))
        part = {"kind": p["kind"], "n": _count(p.get("n"), 10_000_000), "label": _text(p.get("label"), 200), "start": start, "end": end}
        if p.get("empty") is True:
            part["empty"] = True
        for key in ("rows", "columns"):
            if key in p:
                part[key] = _count(p.get(key))
        parts.append(part)
    for o in (raw.get("outline") if isinstance(raw.get("outline"), list) else [])[:600]:
        if isinstance(o, dict) and _text(o.get("label"), 160):
            entry = {"label": _text(o.get("label"), 160), "level": min(max(_count(o.get("level"), 9), 1), 6),
                     "offset": min(_count(o.get("offset")), text_bytes)}
            if "line" in o:
                entry["line"] = _count(o.get("line"))
            outline.append(entry)
    return {"parts": parts, "outline": outline}


# -- files, opened without ever following a link ------------------------------------------
def _walk(root_fd: int, parts: list[str]) -> int:
    """A descriptor for the regular file at root/<parts...>. Raises UnsafePath or FileNotFoundError."""
    for name in parts:
        if not _PART.fullmatch(name):
            raise safefiles.UnsafePath(f"{name!r} is not a plain name")
    fd = os.dup(root_fd)
    try:
        for name in parts[:-1]:
            nxt = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        try:
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                raise
            raise safefiles.UnsafePath(f"{parts[-1]} cannot be opened as a file") from exc
        if not stat.S_ISREG(os.fstat(leaf).st_mode):
            os.close(leaf)
            raise safefiles.UnsafePath(f"{parts[-1]} is not a regular file")
        return leaf
    except NotADirectoryError as exc:
        raise safefiles.UnsafePath("a folder on the way is not a folder") from exc
    except OSError as exc:
        if isinstance(exc, (FileNotFoundError, safefiles.UnsafePath)):
            raise
        raise safefiles.UnsafePath(str(exc)) from exc
    finally:
        os.close(fd)


def _slurp(fd: int, limit: int) -> bytes:
    try:
        if os.fstat(fd).st_size > limit:
            raise safefiles.UnsafePath("the file is larger than expected")
        chunks, left = [], limit + 1
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _window(fd: int, start: int, end: int, max_chars: int) -> tuple[str, int]:
    """Up to `max_chars` characters of the UTF-8 text in bytes [start, end). Returns (text, bytes used)."""
    length = max(0, min(end - start, max_chars * 4 + 8))
    data = os.pread(fd, length, start)
    skipped = 0
    while skipped < len(data) and skipped < 4 and (data[skipped] & 0xC0) == 0x80:     # landed inside a character
        skipped += 1
    text = data[skipped:].decode("utf-8", "ignore")
    if len(text) > max_chars:
        text = text[:max_chars]
    used = skipped + len(text.encode("utf-8"))
    if start + used < end:                                        # more follows: end the piece with a whole line where one ends nearby
        cut = text.rfind("\n")
        if cut > 0 and cut >= len(text) - 4000:
            text = text[: cut + 1]
            used = skipped + len(text.encode("utf-8"))
    if start == 0:
        text = text.lstrip("\ufeff")
    return text.replace("\x00", ""), used


class DocumentSet:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.extracted = self.data_dir / EXTRACTED
        self._manifest: dict[str, Any] | None = None
        self._loaded = False
        self._parts: dict[str, dict] = {}
        self._lock = threading.Lock()

    # -- the list -----------------------------------------------------------------
    def reload(self) -> None:
        self._loaded = False
        self._parts.clear()

    @property
    def manifest(self) -> dict[str, Any] | None:
        if not self._loaded:
            self._manifest = None
            try:
                data = json.loads(safefiles.read_file(self.extracted, MANIFEST, 256 << 20))
                if isinstance(data, dict) and isinstance(data.get("documents"), dict):
                    self._manifest = data
            except (FileNotFoundError, safefiles.UnsafePath, ValueError, RecursionError, OSError):
                pass
            self._loaded = True
        return self._manifest

    @property
    def ingested(self) -> bool:
        return self.manifest is not None

    def _plain_files(self) -> list[tuple[str, int]]:
        try:
            files, _ = safefiles.list_folder(self.data_dir)
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return []
        return [(name, size) for name, size in files if not name.startswith(".")]

    def ids(self) -> list[str]:
        if self.manifest is None:
            return [name for name, _ in self._plain_files()]
        return list(self.manifest["documents"])

    def entry(self, doc_id: str) -> dict[str, Any]:
        if not isinstance(doc_id, str) or not _DOC_ID.fullmatch(doc_id):
            raise NoSuchDocument(f"invalid document id: {doc_id!r}")
        if self.manifest is None:
            for name, size in self._plain_files():
                if name == doc_id:
                    return {"id": name, "kind": "text", "format": "text", "label": "text", "bytes": size, "status": "read",
                            "text": "@original", "text_bytes": size, "paged": False, "legacy": True}
            raise NoSuchDocument(f"no such document: {doc_id}")
        found = self.manifest["documents"].get(doc_id)
        if not isinstance(found, dict):
            raise NoSuchDocument(f"no such document: {doc_id}")
        return found

    # -- files --------------------------------------------------------------------
    def open_original(self, doc_id: str) -> int:
        dfd = safefiles.open_folder(self.data_dir)
        try:
            return _walk(dfd, [doc_id])
        finally:
            os.close(dfd)

    def open_derived(self, doc_id: str, rel: str) -> int:
        dfd = safefiles.open_folder(self.extracted)
        try:
            return _walk(dfd, [doc_id] + rel.split("/"))
        finally:
            os.close(dfd)

    def derived_bytes(self, doc_id: str, rel: str, limit: int) -> bytes | None:
        try:
            return _slurp(self.open_derived(doc_id, rel), limit)
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return None

    def full_meta(self, doc_id: str) -> dict[str, Any]:
        entry = self.entry(doc_id)
        if entry.get("legacy"):
            return entry
        raw = self.derived_bytes(doc_id, "meta.json", META_MAX)
        try:
            meta = clean_meta(json.loads(raw) if raw else {}, doc_id)
        except (ValueError, RecursionError):
            meta = clean_meta({}, doc_id)
        for note in entry.get("notes") or []:                    # remarks added after the parsers ran (the index, the job)
            if isinstance(note, str) and note not in meta["notes"]:
                meta["notes"].append(note[:400])
        return meta | {k: entry[k] for k in ("original", "tree", "member_of", "sha256") if entry.get(k)}

    def parts(self, doc_id: str) -> dict[str, list[dict[str, Any]]]:
        entry = self.entry(doc_id)
        with self._lock:
            if doc_id in self._parts:
                return self._parts[doc_id]
        raw = None if entry.get("legacy") else self.derived_bytes(doc_id, "parts.json", PARTS_MAX)
        try:
            parts = clean_parts(json.loads(raw) if raw else {}, int(entry.get("text_bytes") or 0))
        except (ValueError, RecursionError):
            parts = {"parts": [], "outline": []}
        with self._lock:
            if len(self._parts) > 48:
                self._parts.clear()
            self._parts[doc_id] = parts
        return parts

    def _text_fd(self, entry: dict[str, Any]) -> int | None:
        try:
            if entry.get("text") == "@original":
                return self.open_original(entry["id"])
            if entry.get("text") == "text.md":
                return self.open_derived(entry["id"], "text.md")
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return None
        return None

    # -- pages read by the vision model or an OCR engine ----------------------------
    @staticmethod
    def overlay_name(page: int) -> str:
        return f"ocr/p-{int(page):04d}.md"

    def overlay(self, doc_id: str, page: int) -> str | None:
        data = self.derived_bytes(doc_id, self.overlay_name(page), 8 << 20)
        return data.decode("utf-8", "replace") if data is not None else None

    def write_overlay(self, doc_id: str, page: int, text: str) -> None:
        """Keep what was read off a page. Written once; a page that already has its text keeps it."""
        self.entry(doc_id)
        try:
            dfd = safefiles.open_folder(self.extracted)
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return
        try:
            doc_fd = os.open(doc_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError:
            return
        finally:
            os.close(dfd)
        try:
            try:
                os.mkdir("ocr", 0o700, dir_fd=doc_fd)
            except FileExistsError:
                pass
            try:
                ocr_fd = os.open("ocr", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=doc_fd)
            except OSError:
                return                                         # a link or a file where the folder belongs: nothing is written
            try:
                safefiles.write_in(ocr_fd, f"p-{int(page):04d}.md", text, exclusive=True, mode=0o600)
            except safefiles.UnsafePath:
                pass                                           # already there (two readers at once), or not a place to write
            finally:
                os.close(ocr_fd)
        finally:
            os.close(doc_fd)

    def page_image(self, doc_id: str, page: int) -> bytes | None:
        return self.derived_bytes(doc_id, f"pages/p-{int(page):04d}.jpg", 40 << 20) or None

    def moment_image(self, doc_id: str, at: float, part: str = "") -> bytes | None:
        """The picture of a video at a moment, when it was taken before."""
        return self.derived_bytes(doc_id, picture_of(at, part), 40 << 20) or None

    @staticmethod
    def picture_in(folder: Path, rel: str) -> bytes | None:
        """A picture a parser sandbox left in a folder of its own."""
        try:
            dfd = safefiles.open_folder(folder)
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return None
        try:
            return _slurp(_walk(dfd, rel.split("/")), 40 << 20) or None
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return None
        finally:
            os.close(dfd)

    def label(self, doc_id: str, page: int) -> str:
        return next((p["label"] for p in self.parts(doc_id)["parts"] if p["n"] == page), str(page))

    def read_pages(self, doc_id: str) -> list[int]:
        """Pages of a document whose text was read off a picture so far."""
        try:
            dfd = safefiles.open_folder(self.extracted / doc_id / "ocr")
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            return []
        try:
            return sorted(int(m.group(1)) for m in (re.fullmatch(r"p-(\d{4,8})\.md", n) for n in os.listdir(dfd)) if m)
        finally:
            os.close(dfd)

    # -- reading ------------------------------------------------------------------
    def page_text(self, entry: dict[str, Any], part: dict[str, Any], offset: int, max_chars: int) -> tuple[str, int, int] | None:
        """(text, bytes used, bytes in the page) of one page from `offset` on, or None if the page has no text yet."""
        if part.get("empty") or part["end"] <= part["start"]:
            seen = self.overlay(entry["id"], part["n"])
            if seen is None:
                return None
            data = seen.encode("utf-8")
            piece = data[offset:].decode("utf-8", "ignore")[:max_chars]
            if offset + len(piece.encode("utf-8")) < len(data):   # more of the page follows: stop at the end of a line
                cut = piece.rfind("\n")
                if cut > 0 and cut >= len(piece) - 4000:
                    piece = piece[: cut + 1]
            return piece, len(piece.encode("utf-8")), len(data)
        fd = self._text_fd(entry)
        if fd is None:
            return None
        try:
            text, used = _window(fd, part["start"] + offset, part["end"], max_chars)
        finally:
            os.close(fd)
        return text, used, part["end"] - part["start"]

    def read_flat(self, entry: dict[str, Any], offset: int, max_chars: int) -> tuple[str, int, int]:
        """(text, next offset, total bytes) of a document that has no pages."""
        total = int(entry.get("text_bytes") or 0)
        fd = self._text_fd(entry)
        if fd is None:
            return "", offset, total
        try:
            if entry.get("legacy"):
                total = os.fstat(fd).st_size
            text, used = _window(fd, min(offset, total), total, max_chars)
        finally:
            os.close(fd)
        return text, min(offset, total) + used, total

    def iter_text(self, doc_id: str, limit_bytes: int | None = None):
        """(part or None, start, end) spans of a document's text, for indexing: pages in order, or the whole text."""
        entry = self.entry(doc_id)
        total = int(entry.get("text_bytes") or 0)
        if limit_bytes is not None:
            total = min(total, limit_bytes)
        paged = [p for p in self.parts(doc_id)["parts"]] if entry.get("paged") else []
        if not paged:
            if total:
                yield None, 0, total
            return
        for part in paged:
            if part["end"] > part["start"] and part["start"] < total:
                yield part, part["start"], min(part["end"], total)

    # -- what the model is told -------------------------------------------------------
    def summary_line(self, entry: dict[str, Any], plain: bool = False) -> str:
        """One line about a document. `plain` leaves out what the file says about itself (the name it came with)."""
        if entry.get("legacy"):
            return f"{entry['id']}\t{entry['bytes']} bytes"
        bits = [entry.get("label") or "file", size_text(int(entry.get("bytes") or 0))]
        status = entry.get("status")
        look = int(entry.get("look_count") or 0)
        if entry.get("paged") and entry.get("pages"):
            unit = {"spreadsheet": "sheet", "presentation": "slide", "image": "picture", "video": "picture"}.get(entry["kind"], "page")
            bits.append(plural(int(entry["pages"]), unit))
        if status in ("read", "partial") and entry.get("chars"):
            bits.append(f"{int(entry['chars']):,} characters")
        if status == "visual":
            bits.append("a picture: read_document reads it with the vision model" if entry["kind"] == "image"
                        else "taken over its length: read_document says what each shows, view_document looks at any moment" if entry["kind"] == "video"
                        else "pictures of pages: read_document reads them with the vision model")
        elif look:
            bits.append(f"{plural(look, 'page')} are pictures")
        if status == "partial":
            bits.append("only partly readable")
        if status == "stored":
            bits.append("not readable as text")
        if entry.get("members"):
            bits.append(f"holds {plural(int(entry['members']), 'file')} listed separately")
        line = f"{entry['id']}\t" + ", ".join(bits)
        if not plain and entry.get("original") and entry["original"] != entry["id"]:
            line += f"\t(was: {entry['original'][:160]})"
        return line

    def listing(self, contains: str | None = None, offset: int = 0, room: int = 11000) -> tuple[str, dict[str, Any]]:
        """The documents, one line each, as many as fit in `room` characters from `offset` on."""
        if self.manifest is None:
            rows = [f"{name}\t{size} bytes" for name, size in self._plain_files()]
            return "\n".join(rows) or "(no documents)", {"count": len(rows)}
        entries = list(self.manifest["documents"].values())
        total = len(entries)
        if contains:
            needle = contains.lower()
            entries = [e for e in entries if needle in e["id"].lower() or needle in str(e.get("original") or "").lower()]
        offset = max(0, min(int(offset or 0), len(entries)))
        rows, used = [], 700                                         # the lines above the list are counted in
        for e in entries[offset: offset + LIST_PAGE]:
            line = self.summary_line(e)
            if used + len(line) + 1 > room and rows:
                break
            rows.append(line)
            used += len(line) + 1
        shown = entries[offset: offset + len(rows)]
        head = plural(total, "document")
        if contains:
            head += f", {len(entries)} matching {contains!r}"
        if len(entries) > len(shown):
            head += f"; showing {offset + 1} to {offset + len(shown)}"
            if offset + len(shown) < len(entries):
                head += f" (continue with offset={offset + len(shown)}, or narrow it with `contains`)"
        kinds: dict[str, int] = {}
        for e in entries:
            kinds[e.get("label") or "file"] = kinds.get(e.get("label") or "file", 0) + 1
        if len(entries) > 12:
            head += "\nBy type: " + ", ".join(f"{n} × {k}" for k, n in sorted(kinds.items(), key=lambda kv: -kv[1])[:12])
        text = head + "\n" + ("\n".join(rows) if rows else "(none)")
        return text, {"count": total, "matching": len(entries), "shown": len(shown)}

    def describe(self, doc_id: str) -> tuple[str, dict[str, Any]]:
        meta = self.full_meta(doc_id)
        if meta.get("legacy"):
            return f"{doc_id}: text, {meta['bytes']} bytes", {"doc_id": doc_id}
        parts = self.parts(doc_id)
        lines = [f"{doc_id}: {meta['label']}, {size_text(meta['bytes'])}"]
        if meta.get("original") and meta["original"] != doc_id:
            lines.append(f"Came as: {meta['original']}")
        if meta.get("member_of"):
            lines.append(f"From inside: {meta['member_of']}")
        lines.append("Read with: " + (meta["engine"] or "nothing (stored as it is)"))
        if meta["text"]:
            lines.append(f"Text: {meta['chars']:,} characters, {meta['lines']:,} lines" + (f", stored as {meta['encoding']}" if meta["encoding"] not in ("", "utf-8") else ""))
        paged = parts["parts"]
        if paged:
            unit = {"sheet": "Sheets", "slide": "Slides", "frame": "Pictures"}.get(paged[0]["kind"], "Pages" if meta["kind"] != "image" else "Pictures")
            lines.append(f"{unit}: {len(paged)}")
            if paged[0]["kind"] in ("sheet", "slide"):
                for p in paged[:60]:
                    size = f" ({plural(p['rows'], 'row')}, {plural(p.get('columns', 0), 'column')})" if "rows" in p else ""
                    lines.append(f"  {p['n']}. {p['label']}{size}")
            if paged[0]["kind"] == "frame":
                lines.append("  Taken at (page number, minute:second): " + ", ".join(f"{p['n']} = {p['label']}" for p in paged[:80]))
            empty = [p["n"] for p in paged if p.get("empty")]
            if empty:
                done = set(self.read_pages(doc_id))
                lines.append(f"Pictures without a text layer: {_ranges(empty)}" + (f"; already read by the vision model: {_ranges(sorted(done))}" if done else ""))
        if parts["outline"]:
            lines.append(f"Outline ({len(parts['outline'])} entries; give the offset to read_document):")
            for o in parts["outline"][:80]:
                where = f"line {o['line']}, " if "line" in o else ""
                lines.append("  " + "  " * (o["level"] - 1) + f"{o['label']}  [{where}offset {o['offset']}]")
            if len(parts["outline"]) > 80:
                lines.append(f"  … {len(parts['outline']) - 80} more")
        if meta.get("table"):
            t = meta["table"]
            lines.append(f"Table: about {t.get('rows', 0):,} rows, separator {t.get('separator')}, columns: " + ", ".join(map(str, (t.get("columns") or [])[:60])))
        if meta.get("structure"):
            lines.append("Shape: " + json.dumps(meta["structure"].get("shape", meta["structure"]), ensure_ascii=False)[:1500])
        if meta["metadata"]:
            facts = {k: v for k, v in meta["metadata"].items() if k != "sheets" and v not in ("", None)}
            if facts:
                lines.append(("Measured by a program: " if meta["kind"] == "video" else "Recorded in the file: ") + "; ".join(f"{k}: {json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}" for k, v in list(facts.items())[:24])[:1800])
        box = f"/data/{doc_id}"
        code = [f"the file itself: {box}"]
        if meta["text"] == "text.md":
            code.append(f"its text: /data/{EXTRACTED}/{doc_id}/text.md")
        for t in meta["tables"][:30]:
            code.append(f"{t['label'] or 'table'} ({plural(t['rows'], 'row')} × {plural(t['columns'], 'column')}): /data/{EXTRACTED}/{doc_id}/{t['file']}")
        if meta.get("tree"):
            code.append(f"in its original folder: /data/{TREE}/{meta['tree']}")
        lines.append("For code in the sandbox:\n  " + "\n  ".join(code))
        for note in meta["notes"]:
            lines.append("Note: " + note)
        return "\n".join(lines), {"doc_id": doc_id, "kind": meta["kind"], "status": meta["status"]}


def _ranges(numbers: list[int]) -> str:
    """[1,2,3,7,9,10] -> "1-3, 7, 9-10" (long lists are cut)."""
    out, start, prev = [], None, None
    for n in numbers:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}-{prev}" if prev != start else str(start))
            start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if prev != start else str(start))
    return ", ".join(out[:40]) + (" …" if len(out) > 40 else "")
