"""The names documents are stored under.

The document tools address a document by an id made of letters, digits, '.', '_' and '-', at most
80 long, so that it can be listed, read and cited without quoting rules. A file that arrives with
another name, or from inside a folder or an archive, gets an id made from its path; the path it
came with is kept beside it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata

NAME_MAX = 80
DOC_ID = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"
_DOC_ID = re.compile(DOC_ID)
SEP = "__"                              # stands for '/' in the id of a file that came from a folder


def valid_id(name: object) -> bool:
    """Is `name` a document id? The whole of it: "a.txt" followed by a line break is not."""
    return isinstance(name, str) and _DOC_ID.fullmatch(name) is not None

# Folders and files that are left out when a whole folder or an archive is taken in: version-control
# data, dependency and build caches, and what an operating system scatters around.
SKIP_DIRS = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache",
                       ".pytest_cache", ".ruff_cache", ".idea", ".gradle", "__MACOSX", ".Trash", ".terraform"})
SKIP_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", ".localized"})


NAMES_FILE = ".names.jsonl"            # in an upload: one line per stored file, {"id": ..., "from": name or path it came with}


def load_names(folder: str) -> dict:
    """id -> the name or path each file in an upload folder came with."""
    out: dict = {}
    target = os.path.join(str(folder), NAMES_FILE)
    if os.path.islink(target) or not os.path.isfile(target):
        return out
    with open(target, encoding="utf-8") as fh:
        for line in fh:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("from"), str):
                out[item["id"]] = item["from"]
    return out


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def clean_name(name: str) -> str | None:
    """The id for one file name, or None if nothing usable can be made of it.

    "Q3 report (final).txt" becomes "Q3_report_final.txt"; a path keeps only its last part; a
    leading dot is dropped; letters with accents lose them. A name written entirely in another
    script keeps its extension and becomes "document.<ext>".
    """
    base = str(name).replace("\\", "/").rsplit("/", 1)[-1]
    hidden = base.startswith(".")                            # ".env": what follows the dot is the name, not an extension
    base = _ascii(base)
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    base = re.sub(r"_*\.[._]*", ".", base)                   # "report_.txt", "report._txt" and "a..b" read better with one dot
    base = re.sub(r"_{2,}", "_", base)
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem, ext = stem.strip("._-"), ext.strip("._-")
    if hidden and not stem:
        stem, ext = ext, ""
    if not re.search(r"[A-Za-z0-9]", stem):
        stem = "document"                                    # nothing of the name could be kept
    if len(ext) > 8 or not ext:
        stem, ext = (stem + ("_" + ext if ext else "")), ""  # not an extension: part of the name
    room = NAME_MAX - (len(ext) + 1 if ext else 0)
    base = stem[:room].rstrip("._-") + ("." + ext if ext else "")
    return base if valid_id(base) else None


def split_path(path: str) -> list[str]:
    """The parts of a relative path, without empty parts, '.' and '..'."""
    return [p for p in str(path).replace("\\", "/").split("/") if p not in ("", ".", "..")]


def skipped(path: str) -> str | None:
    """Why a file inside a folder or archive is left out, or None if it is taken."""
    parts = split_path(path)
    for part in parts[:-1]:
        if part in SKIP_DIRS:
            return part
    if parts and parts[-1] in SKIP_FILES:
        return parts[-1]
    return None


def _folder(part: str) -> str:
    part = re.sub(r"[^A-Za-z0-9._-]+", "_", _ascii(part))
    return re.sub(r"_{2,}", "_", part).strip("._-")[:24].rstrip("._-")


def _fit(leaf: str, room: int) -> str:
    """`leaf` cut to `room` characters, keeping its extension."""
    if len(leaf) <= room:
        return leaf
    stem, dot, ext = leaf.rpartition(".")
    if not dot or len(ext) > 8:
        return leaf[:room].rstrip("._-") or "document"
    return (stem[: max(1, room - len(ext) - 1)].rstrip("._-") or "d") + "." + ext


def flat_id(path: str) -> str | None:
    """One id for a file that came with a folder path: "src/api/app.py" becomes "src__api__app.py".

    When that is longer than an id may be, the nearest folders are kept and the rest is replaced by a
    short tag made from the whole path, so two long paths that end alike still get different ids.
    """
    parts = split_path(path)
    if not parts:
        return None
    leaf = clean_name(parts[-1])
    if leaf is None:
        return None
    folders = [f for f in (_folder(p) for p in parts[:-1]) if f]
    if not folders:
        return leaf
    full = SEP.join(folders + [leaf])
    if len(full) <= NAME_MAX and valid_id(full):
        return full
    tag = "x" + hashlib.sha1("/".join(parts).encode("utf-8", "replace")).hexdigest()[:6]
    kept = [_fit(leaf, NAME_MAX - len(tag) - len(SEP))]
    for folder in reversed(folders):
        if len(tag) + len(SEP) * (len(kept) + 1) + len(folder) + sum(map(len, kept)) > NAME_MAX:
            break
        kept.insert(0, folder)
    full = SEP.join([tag] + kept)
    return full if valid_id(full) else None


def free_name(taken, stored: str) -> str | None:
    """`stored`, or "<name>-2.<ext>", "<name>-3.<ext>" ... when that id is taken. `taken` answers `in`."""
    if stored not in taken:
        return stored
    stem, dot, ext = stored.rpartition(".")
    if not dot or len(ext) > 8:
        stem, ext = stored, ""
    for n in range(2, 10000):
        tail = f"-{n}" + ("." + ext if ext else "")
        candidate = stem[: NAME_MAX - len(tail)] + tail
        if candidate not in taken:
            return candidate
    return None


def tree_path(path: str) -> list[str] | None:
    """The parts of `path` as they may be recreated in a folder tree for sandboxed code, or None.

    Unlike an id this keeps the real names, including other scripts and leading dots. It refuses what
    would not be a plain relative path: nothing absolute, no '..', no control characters, nothing
    that is too long or too deep for a file system.
    """
    raw = str(path).replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raw = raw.lstrip("/")
        raw = re.sub(r"^[A-Za-z]:/*", "", raw)
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or len(parts) > 40 or ".." in parts:
        return None
    for part in parts:
        if any(ord(c) < 32 or ord(c) == 127 for c in part) or len(part.encode("utf-8", "replace")) > 200:
            return None
    return parts
