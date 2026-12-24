"""Getting a job's documents ready before the agents start.

  1. every file is hashed (the hash identifies it in the job's record and in the cache);
  2. a sandbox looks at the first bytes of each file and says what it is;
  3. files that need no format parser (text, code, files nothing reads) are handled together in one
     sandbox; every other file (PDF, Office, pictures, archives, mail) is read in a sandbox of its own,
     whose only writable folder is that document's, so a parser that is taken over by the file it reads
     can touch nothing that belongs to another document;
  4. what a sandbox wrote is checked field by field and becomes the job's manifest; files unpacked from
     archives and e-mails become documents and go through steps 2 and 3 in turn; files that came with a
     folder path are also laid out as that folder tree for sandboxed code;
  5. pictures are read by the vision model or an OCR engine, up to a limit (see vision.py);
  6. all text is indexed for search (see index.py).

What was read of a file by a sandbox of its own is kept by the file's content under var/ingest-cache,
so a second run on the same documents skips the parsing and the reading of pictures.

Disk: every sandbox is stopped when the disk has less left than uploads may leave free, archives unpack
at most into the room that is left, and one document's extracted text has a ceiling.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..config import settings
from ..logging_utils import get_logger, log
from ..sandbox import safefiles
from . import index, toolbox
from .box import detect, names
from .store import EXTRACTED, KINDS, MANIFEST, TREE, DocumentSet, clean_meta, plural, scrub
from .vision import Viewer

logger = get_logger("ingest")
PIPELINE_VERSION = 2                 # part of the cache key: raise it when the parsers' output changes
SOURCES = ".sources.json"            # written at submission: the name or path each uploaded file came with
STAGING = ".box"                     # under _extracted: where a sandbox writes before its output is taken over
# Read without a format parser (see box/main.py LIGHT). Their reading is not kept in the cache: it costs
# nothing to repeat, and they share a sandbox.
LIGHT_KINDS = {"text", "code", "notebook", "binary", "audio", "video"}
VIDEO_EXT = {"mp4", "m4v", "mov", "mkv", "webm", "avi"}
VISUAL_EXT = VIDEO_EXT | {"pdf", "png", "jpg", "jpeg", "jpe", "gif", "bmp", "tif", "tiff", "webp", "zip", "tar", "tgz", "gz", "bz2", "xz",
              "eml", "docx", "pptx", "xlsx", "doc", "ppt", "xls", "odt", "odp", "ods", "rtf"}
VISUAL_MAGIC = (b"%PDF-", b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"II*\x00", b"MM\x00*", b"BM", b"PK\x03\x04", b"\x1f\x8b",
                b"\xd0\xcf\x11\xe0")
_pruned_at = float("-inf")             # not 0: time.monotonic() counts from the machine's start


def may_need_vision(data_dir: Path) -> bool:
    """Could there be a picture to read among the documents: a PDF, an image, an Office file, or an archive
    that may hold one? (A look at names and first bytes; nothing is parsed.)"""
    try:
        files, _ = safefiles.list_folder(data_dir)
    except (FileNotFoundError, safefiles.UnsafePath, OSError):
        return False
    dfd = safefiles.open_folder(data_dir)
    try:
        for name, size in files[:20000]:
            if name.startswith("."):
                continue
            if name.rsplit(".", 1)[-1].lower() in VISUAL_EXT:
                return True
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except OSError:
                continue
            try:
                head = os.read(fd, 16)
            finally:
                os.close(fd)
            if head.startswith(VISUAL_MAGIC) or head[4:8] == b"ftyp" or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
                return True
    finally:
        os.close(dfd)
    return False


def keep_free_bytes(path: Path) -> int:
    """How much of the disk uploads and extraction leave free (the larger of uploads.keep_free_gb and _percent)."""
    cfg = settings()
    usage = shutil.disk_usage(path)
    return max(int(float(cfg.get("uploads.keep_free_gb", 50)) * (1 << 30)),
               int(usage.total * float(cfg.get("uploads.keep_free_percent", 5)) / 100))


def box_options(data_dir: Path, **more: Any) -> dict[str, Any]:
    cfg = settings()
    room = max(0, shutil.disk_usage(data_dir).free - keep_free_bytes(data_dir))        # what is left now, not when the job began
    options = {
        "workers": max(1, int(cfg.get("ingest.workers", 4))),
        "timeout_base": float(cfg.get("ingest.file_timeout_s", 120)), "timeout_per_mb": float(cfg.get("ingest.file_timeout_per_mb_s", 4)),
        "timeout_max": float(cfg.get("ingest.file_timeout_max_s", 1800)),
        "pdf_layout": str(cfg.get("ingest.pdf_text", "layout")).lower() != "flow",
        "render_eager": int(cfg.get("ingest.pictures.pages_per_document_at_start", 20)),
        "page_pixels": int(cfg.get("ingest.pictures.page_pixels", 1800)),
        "frames": int(cfg.get("ingest.video.pictures", 40)), "frame_pixels": int(cfg.get("ingest.video.pixels", 1568)),
        "archive_depth": int(cfg.get("ingest.archives.depth", 2)), "archive_max_members": int(cfg.get("ingest.archives.max_files", 5000)),
        "archive_max_bytes": int(min(float(cfg.get("ingest.archives.max_unpacked_gb", 20)) * (1 << 30), room)),
        "max_output_bytes": int(min(float(cfg.get("ingest.max_extracted_gb_per_document", 8)) * (1 << 30), room)),
    }
    return options | more


def file_timeout(size: int) -> float:
    cfg = settings()
    return min(float(cfg.get("ingest.file_timeout_max_s", 1800)),
               float(cfg.get("ingest.file_timeout_s", 120)) + size / (1 << 20) * float(cfg.get("ingest.file_timeout_per_mb_s", 4)))


# -- hashing ---------------------------------------------------------------------------
def file_sha256(folder_fd: int, name: str) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder_fd)
    try:
        digest = hashlib.sha256()
        while True:
            block = os.read(fd, 1 << 20)
            if not block:
                break
            digest.update(block)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _hash_all(data_dir: Path, names_: list[str], cancel: Callable[[], bool]) -> dict[str, str]:
    if not names_:
        return {}
    dfd = safefiles.open_folder(data_dir)
    try:
        def one(name: str) -> tuple[str, str]:
            if cancel():
                raise toolbox.Cancelled()
            try:
                return name, file_sha256(dfd, name)
            except OSError:
                return name, ""
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="hash") as pool:
            return dict(pool.map(one, names_))
    finally:
        os.close(dfd)


# -- cache -----------------------------------------------------------------------------
class Cache:
    """What a sandbox of its own made of a file, kept by the file's content. An entry appears whole or not at
    all, and afterwards only ever gains files (the pages that were read off pictures later)."""

    def __init__(self) -> None:
        cfg = settings()
        self.enabled = bool(cfg.get("ingest.cache.enabled", True))
        self.root = cfg.var_dir / "ingest-cache"
        self.max_bytes = int(float(cfg.get("ingest.cache.max_gb", 20)) * (1 << 30))

    def _dir(self, sha: str, name: str) -> Path:
        """Where the reading of this content is kept. The extension is part of the key because the name
        refines what a file is taken for (the same bytes as .csv and as .txt are described differently)."""
        ext = "".join(c for c in detect.extension(name) if c.isalnum())[:10].lower() or "none"
        return self.root / sha[:2] / f"{sha}-{ext}-v{PIPELINE_VERSION}"

    def has(self, sha: str, name: str) -> bool:
        return self.enabled and bool(sha) and (self._dir(sha, name) / "meta.json").is_file()

    @staticmethod
    def _copy_in(src: Path, dst: Path) -> None:
        """Bring every regular file under `src` to `dst` (a hard link where possible), skipping what is already there."""
        for folder, _, files in os.walk(src, followlinks=False):
            rel = Path(folder).relative_to(src)
            if (dst / rel).is_symlink():
                continue
            (dst / rel).mkdir(parents=True, exist_ok=True)
            for name in files:
                source, target = Path(folder) / name, dst / rel / name
                if name.startswith(".") or not stat.S_ISREG(os.lstat(source).st_mode) or os.path.lexists(target):
                    continue
                try:
                    os.link(source, target, follow_symlinks=False)
                except OSError:
                    shutil.copyfile(source, target, follow_symlinks=False)

    def fetch(self, sha: str, name: str, doc_id: str, extracted: Path) -> bool:
        if not self.has(sha, name):
            return False
        src, dst = self._dir(sha, name), extracted / doc_id
        try:
            if os.path.lexists(dst):                              # nothing but this process puts a folder here
                shutil.rmtree(dst) if dst.is_dir() and not dst.is_symlink() else os.unlink(dst)
            self._copy_in(src, dst)
            os.utime(src)
        except OSError as exc:
            log(logger, "cache_fetch_failed", doc=doc_id, error=str(exc))
            shutil.rmtree(dst, ignore_errors=True)
            return False
        return True

    def store(self, sha: str, name: str, doc_id: str, extracted: Path) -> None:
        if not self.enabled or not sha or not (extracted / doc_id / "meta.json").is_file() or (extracted / doc_id).is_symlink():
            return
        dst = self._dir(sha, name)
        try:
            if dst.is_dir():
                self._copy_in(extracted / doc_id, dst)              # an entry that exists gains what is new (pages read since)
                return
            fresh = dst.parent / f".new-{uuid.uuid4().hex[:12]}"
            fresh.parent.mkdir(parents=True, exist_ok=True)
            self._copy_in(extracted / doc_id, fresh)
            try:
                os.rename(fresh, dst)                                # whole, or not there
            except OSError:
                shutil.rmtree(fresh, ignore_errors=True)
        except OSError as exc:
            log(logger, "cache_store_failed", doc=doc_id, error=str(exc))

    def prune(self) -> None:
        """Drop what an earlier version of the readers kept (it is never used again), and the entries used longest
        ago once the cache is over its size. At most once an hour."""
        global _pruned_at
        if not self.enabled or time.monotonic() - _pruned_at < 3600 or not self.root.is_dir():
            return
        _pruned_at = time.monotonic()
        entries = []
        for shard in self.root.iterdir():
            if shard.is_dir() and not shard.is_symlink():
                for entry in shard.iterdir():
                    if entry.is_dir() and not entry.is_symlink():
                        if entry.name.startswith(".new-"):
                            if time.time() - entry.stat().st_mtime > 3600:
                                shutil.rmtree(entry, ignore_errors=True)       # left behind by a process that stopped
                            continue
                        if not entry.name.endswith(f"-v{PIPELINE_VERSION}"):
                            shutil.rmtree(entry, ignore_errors=True)
                            continue
                        size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file() and not f.is_symlink())
                        entries.append((entry.stat().st_mtime, size, entry))
        total = sum(size for _, size, _ in entries)
        for _, size, entry in sorted(entries):
            if total <= self.max_bytes:
                break
            shutil.rmtree(entry, ignore_errors=True)
            total -= size


# -- taking over what a sandbox wrote ---------------------------------------------------
def _adopt(out: Path, doc_id: str, extracted: Path) -> bool:
    """Move a document's folder from the sandbox's output to its place. Only a real folder is taken."""
    src, dst = out / doc_id, extracted / doc_id
    try:
        if not stat.S_ISDIR(os.lstat(src).st_mode):
            return False
        if os.path.lexists(dst):
            shutil.rmtree(dst) if dst.is_dir() and not dst.is_symlink() else os.unlink(dst)
        os.rename(src, dst)
        return True
    except OSError:
        return False


def _status(docset: DocumentSet, doc_id: str) -> str | None:
    raw = docset.derived_bytes(doc_id, "meta.json", 4 << 20)
    try:
        value = json.loads(raw).get("status") if raw else None
    except (ValueError, RecursionError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def _entry(docset: DocumentSet, doc: dict[str, Any], sha: str, missing: str = "") -> dict[str, Any]:
    doc_id = doc["id"]
    raw = docset.derived_bytes(doc_id, "meta.json", 4 << 20)
    try:
        meta = clean_meta(json.loads(raw) if raw else {}, doc_id)
    except (ValueError, RecursionError):
        meta = clean_meta({}, doc_id)
    if raw is None:
        meta["notes"] = [missing or "the reader did not get to this file; it is kept as it is"]
    entry = {k: meta[k] for k in ("id", "kind", "format", "language", "label", "status", "engine", "text", "text_bytes", "chars",
                                    "lines", "paged", "pages", "encoding", "members")}
    entry.update(bytes=doc["bytes"], sha256=sha, look_count=meta["look"]["count"], tables=len(meta["tables"]), notes=meta["notes"][:8])
    if meta["text"] == "@original":
        entry["text_bytes"] = doc["bytes"]                             # the file is its own text: its size is the truth
    if doc.get("original") and doc["original"] != doc_id:
        entry["original"] = doc["original"][:400]
    if doc.get("member_of"):
        entry["member_of"] = doc["member_of"]
    if doc.get("tree"):
        entry["tree"] = doc["tree"]
    return entry


def _members(docset: DocumentSet, parent: dict[str, Any], taken: set[str], room: list[int]) -> tuple[list[dict[str, Any]], int]:
    """Make documents of the files a sandbox unpacked from `parent`: each gets an id from this process, and its
    file is moved into the job's folder as a regular file, never over an existing one. Returns them, and how
    many more there were when the job had taken as many files out of archives as it may (`room`)."""
    raw = docset.derived_bytes(parent["id"], "members.json", 64 << 20)
    try:
        listed = json.loads(raw).get("members") if raw else None
    except (ValueError, RecursionError, AttributeError):
        listed = None
    out: list[dict[str, Any]] = []
    left = 0
    folder = docset.extracted / parent["id"] / "members"
    if isinstance(listed, list) and listed:
        stem = parent["id"].rsplit(".", 1)[0] if "." in parent["id"] else parent["id"]
        for suffix in (".tar", ".TAR"):
            stem = stem[: -len(suffix)] if stem.endswith(suffix) else stem
        try:
            src_fd = safefiles.open_folder(folder)
        except (FileNotFoundError, safefiles.UnsafePath, OSError):
            src_fd = None
        if src_fd is not None:
            dst_fd = safefiles.open_folder(docset.data_dir)
            try:
                for at, m in enumerate(listed):
                    if room[0] <= 0:
                        left = len(listed) - at
                        break
                    if not isinstance(m, dict) or isinstance(m.get("n"), bool) or not isinstance(m.get("n"), int) or not 0 < m["n"] < 10_000_000:
                        continue
                    path = scrub(m.get("path"), 1000)
                    inside = names.split_path(path)
                    if not inside:
                        continue
                    if len(inside) > 1 and inside[0].lower() == stem.lower():      # "project.zip" holding "project/...": say it once
                        inside = inside[1:]
                    ident = names.free_name(taken, names.flat_id("/".join([stem] + inside)) or names.clean_name(path) or "document")
                    stored = f"{m['n']:06d}"
                    try:
                        info = os.stat(stored, dir_fd=src_fd, follow_symlinks=False)
                        if ident is None or not stat.S_ISREG(info.st_mode):
                            continue
                        os.link(stored, ident, src_dir_fd=src_fd, dst_dir_fd=dst_fd, follow_symlinks=False)
                        os.unlink(stored, dir_fd=src_fd)
                        fd = os.open(ident, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dst_fd)
                        try:
                            os.fchmod(fd, 0o600)
                        finally:
                            os.close(fd)
                    except OSError:
                        continue
                    taken.add(ident)
                    room[0] -= 1
                    tree = names.tree_path("/".join([stem] + inside))
                    out.append({"id": ident, "bytes": info.st_size, "member_of": parent["id"], "depth": int(parent.get("depth", 0)) + 1,
                                "original": f"{parent.get('original') or parent['id']}/{path}"[:400], "tree": "/".join(tree) if tree else ""})
            finally:
                os.close(src_fd)
                os.close(dst_fd)
    shutil.rmtree(folder, ignore_errors=True)                           # what was not taken is not kept
    try:
        os.unlink(docset.extracted / parent["id"] / "members.json")
    except OSError:
        pass
    return out, left


def _tree(data_dir: Path, documents: dict[str, dict[str, Any]]) -> int:
    """Lay the files that came with a folder path out as that folder tree (hard links), for sandboxed code."""
    root = data_dir / TREE
    made = 0
    for entry in documents.values():
        wanted = entry.pop("tree", None) or (entry.get("original") if "/" in str(entry.get("original") or "") else None)
        parts = names.tree_path(wanted) if wanted else None
        if not parts:
            continue
        try:
            if root.is_symlink():
                return made
            folder = root.joinpath(*parts[:-1])
            folder.mkdir(parents=True, exist_ok=True)
            if root.resolve() not in folder.resolve().parents and folder.resolve() != root.resolve():
                continue
            os.link(data_dir / entry["id"], folder / parts[-1], follow_symlinks=False)
            entry["tree"] = "/".join(parts)
            made += 1
        except OSError:
            continue
    return made


def opens(data_dir: Path, name: str) -> str | None:
    """Can the video tool take a picture from this file? None, or what is wrong."""
    with tempfile.TemporaryDirectory(prefix=".try-", dir=data_dir.parent) as folder:
        try:
            res = toolbox.run("render", {"file": toolbox.BoxPath("in", name), "kind": "video", "format": "", "out": toolbox.BoxPath("out"), "times": [0.5, 0], "pixels": 320, "timeout": 100},
                              data_dir, Path(folder), timeout=120, video=True)
        except (toolbox.ToolboxError, toolbox.Cancelled) as exc:
            return str(exc)
    said = res["lines"][-1] if res["lines"] else {}
    return None if said.get("moments") else str(said.get("error") or "no picture could be taken from it")


def _sources(data_dir: Path) -> dict[str, str]:
    try:
        data = json.loads(safefiles.read_file(data_dir, SOURCES, 64 << 20))
    except (FileNotFoundError, safefiles.UnsafePath, ValueError, RecursionError, OSError):
        return {}
    return {k: scrub(v, 400) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


def prepare(data_dir: Path, event: Callable[[dict[str, Any]], None], cancel: Callable[[], bool], abilities: Any = None) -> dict[str, Any]:
    """Steps 1 to 4 for the documents in `data_dir`. Returns a summary; the manifest is on disk afterwards. `abilities`
    (abilities.session.RunAbilities) asks the user when a video is among them and nothing here opens one."""
    cfg = settings()
    started = time.monotonic()
    deadline = started + float(cfg.get("ingest.max_seconds", 3600))
    data_dir = Path(data_dir).resolve()
    docset = DocumentSet(data_dir)
    extracted = data_dir / EXTRACTED
    if extracted.is_symlink():
        raise toolbox.ToolboxError("the folder for extracted text is a link; the documents were not read")
    extracted.mkdir(mode=0o700, exist_ok=True)
    summary: dict[str, Any] = {"documents": 0, "from_archives": 0, "by_type": {}, "not_readable": 0, "pictures": 0,
                               "reused": 0, "isolation": None, "seconds": 0.0}
    found_files = [(name, size) for name, size in docset._plain_files() if names.valid_id(name)]
    if not found_files:
        safefiles.write_file(extracted, MANIFEST, json.dumps({"version": PIPELINE_VERSION, "documents": {}}))
        return summary
    staging = extracted / STAGING
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o700)
    sources = _sources(data_dir)
    hashes = _hash_all(data_dir, [n for n, _ in found_files], cancel)
    cache = Cache()
    try:
        cache.prune()
    except OSError as exc:
        log(logger, "cache_prune_failed", error=str(exc))
    floor = keep_free_bytes(data_dir)
    workers = max(1, int(cfg.get("ingest.workers", 4)))
    depth_limit = int(cfg.get("ingest.archives.depth", 2))
    documents: dict[str, dict[str, Any]] = {}
    taken = {n for n, _ in found_files}
    member_cap = int(cfg.get("ingest.archives.max_files", 5000)) * 4             # for the whole job
    member_room = [member_cap]
    problems: list[str] = []
    counters = {"done": 0, "total": len(found_files)}
    said = threading.Lock()

    def left() -> float:
        return max(1.0, deadline - time.monotonic())

    def report(line: dict[str, Any], doc: dict[str, Any] | None = None) -> None:
        if line.get("event") != "doc" or line.get("status") == "deferred":
            return
        with said:
            counters["done"] += 1
            done = counters["done"]
        plain = line.get("kind") in ("text", "code") and line.get("status") == "read"
        if not plain or done % 100 == 0 or counters["total"] <= 40:
            event({"step": "read", "doc": scrub(line.get("id"), 80), "type": scrub(line.get("format") or line.get("kind"), 30),
                   "status": scrub(line.get("status"), 12), "pages": line.get("pages") if isinstance(line.get("pages"), int) else None,
                   "from": (doc or {}).get("member_of"), "done": done, "of": counters["total"]})

    def fail(text: str) -> None:
        if text not in problems:
            problems.append(text)
            event({"step": "read", "error": text})

    pending: list[dict[str, Any]] = [{"id": n, "original": sources.get(n, n), "bytes": size, "depth": 0, "member_of": None} for n, size in found_files]
    rounds = 0
    while pending and rounds <= depth_limit + 1:
        rounds += 1
        # 2. what is each file?
        kinds: dict[str, bool] = {}
        videos: set[str] = set()
        try:
            res = toolbox.run("classify", {"in": toolbox.BoxPath("in"), "docs": [{"id": d["id"], "original": d["original"]} for d in pending]},
                              data_dir, None, timeout=min(300.0, left()), cancel=cancel, max_lines=len(pending) + 8)
            summary["isolation"] = res["mode"]
            for line in res["lines"]:
                if line.get("event") == "kind" and isinstance(line.get("id"), str) and line.get("kind") in KINDS:
                    kinds[line["id"]] = line.get("light") is True and line["kind"] in LIGHT_KINDS | {"image"}
                    if line["kind"] == "video":
                        videos.add(line["id"])
        except toolbox.ToolboxError as exc:
            fail(f"the files could not be looked at together ({exc}); each one is read on its own")
        if videos:
            asked = time.monotonic()
            if toolbox.video_ready() or (abilities is not None and abilities.need("video", "Among the files: " + ", ".join(sorted(videos)[:3]) + ".", test=lambda: opens(data_dir, sorted(videos)[0]))):
                kinds.update({i: False for i in videos})                # each in a sandbox of its own, where the video tool is
            deadline += time.monotonic() - asked                       # the wait for a person is not reading time
        light = [d for d in pending if kinds.get(d["id"]) is True]
        heavy = [d for d in pending if kinds.get(d["id"]) is not True]

        # 3a. files that need no format parser, together
        if light:
            out = staging / f"light-{rounds}"
            out.mkdir(mode=0o700)
            request = {"in": toolbox.BoxPath("in"), "out": toolbox.BoxPath("out"),
                       "docs": [{"id": d["id"], "original": d["original"], "depth": d["depth"]} for d in light],
                       "options": box_options(data_dir, only_light=True)}
            try:
                toolbox.run("ingest", request, data_dir, out, timeout=left(), on_line=report, cancel=cancel,
                            max_lines=len(light) + 8, min_free_bytes=floor)
            except toolbox.ToolboxError as exc:
                fail(str(exc))
            for d in light:
                if _adopt(out, d["id"], extracted) and _status(docset, d["id"]) == "deferred":
                    shutil.rmtree(extracted / d["id"], ignore_errors=True)
                    heavy.append(d)                                    # it turned out to need a parser after all

        # 3b. every other file in a sandbox of its own (unless the same content was read before)
        alone: list[dict[str, Any]] = []
        for d in heavy:
            if cache.fetch(hashes.get(d["id"], ""), d["original"], d["id"], extracted):
                summary["reused"] += 1
                with said:
                    counters["done"] += 1
            else:
                alone.append(d)

        def read_alone(d: dict[str, Any]) -> None:
            out = staging / f"doc-{uuid.uuid4().hex[:12]}"
            out.mkdir(mode=0o700)
            request = {"in": toolbox.BoxPath("in"), "out": toolbox.BoxPath("out"),
                       "docs": [{"id": d["id"], "original": d["original"], "depth": d["depth"]}],
                       "options": box_options(data_dir, workers=1)}
            try:
                toolbox.run("ingest", request, data_dir, out, timeout=min(left(), file_timeout(d["bytes"]) + 90),
                            on_line=lambda line: report(line, d), cancel=cancel, max_lines=16, min_free_bytes=floor, video=d["id"] in videos)
            except toolbox.ToolboxError as exc:
                d["missing"] = f"this file could not be read: {exc}"
            _adopt(out, d["id"], extracted)
            shutil.rmtree(out, ignore_errors=True)

        if alone:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reader") as pool:
                list(pool.map(read_alone, alone))                       # raises here what a reader raised (a cancellation)

        # 4. the manifest entries of this round, and the files that were unpacked
        unpacked: list[dict[str, Any]] = []
        for d in pending:
            documents[d["id"]] = _entry(docset, d, hashes.get(d["id"], ""), d.get("missing") or (problems[0] if problems and d in light else ""))
            if documents[d["id"]]["members"] and d["depth"] < depth_limit:
                took, more = _members(docset, d, taken, member_room)
                unpacked += took
                if more:                                                 # said where a person looks: on the archive itself
                    note = (f"{more} of its files were not taken: a run takes at most {member_cap} files out of archives "
                            "(four times ingest.archives.max_files)")
                    documents[d["id"]]["notes"] = (documents[d["id"]].get("notes") or [])[:9] + [note]
            else:
                shutil.rmtree(extracted / d["id"] / "members", ignore_errors=True)
        if unpacked:
            hashes.update(_hash_all(data_dir, [m["id"] for m in unpacked], cancel))
            counters["total"] += len(unpacked)
        pending = unpacked
        if time.monotonic() > deadline:
            fail(f"reading the documents took longer than {int(cfg.get('ingest.max_seconds', 3600))} s (ingest.max_seconds); the rest is kept as it is")
            for d in pending:
                documents[d["id"]] = _entry(docset, d, hashes.get(d["id"], ""), problems[-1])
            pending = []
    _tree(data_dir, documents)
    shutil.rmtree(staging, ignore_errors=True)
    safefiles.write_file(extracted, MANIFEST, json.dumps({"version": PIPELINE_VERSION, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                           "documents": documents}, ensure_ascii=True))
    for entry in documents.values():
        summary["by_type"][entry["label"]] = summary["by_type"].get(entry["label"], 0) + 1
        summary["not_readable"] += int(entry["status"] == "stored")
        summary["pictures"] += int(entry["look_count"])
    summary.update(documents=len(documents), from_archives=sum(1 for e in documents.values() if e.get("member_of")),
                   seconds=round(time.monotonic() - started, 1))
    if summary["isolation"] is None:
        summary.pop("isolation")
    if problems:
        summary["problem"] = "; ".join(problems)[:600]
    log(logger, "documents_read", **{k: v for k, v in summary.items() if k != "by_type"})
    return summary


def add_notes(docset: DocumentSet, notes: dict[str, str]) -> None:
    """Add a remark to documents in the job's manifest (for what was found out after the parsers ran)."""
    manifest = docset.manifest
    if not manifest or not notes:
        return
    for doc_id, note in notes.items():
        entry = manifest["documents"].get(doc_id)
        if isinstance(entry, dict) and note not in entry.setdefault("notes", []):
            entry["notes"] = (entry["notes"] + [note])[:10]
    safefiles.write_file(docset.extracted, MANIFEST, json.dumps(manifest, ensure_ascii=True))
    docset.reload()


def keep(docset: DocumentSet) -> None:
    """Add what this job read to the cache (also the pages read off pictures while it ran).

    Kept: what a sandbox of its own read, in full. Not kept: files that shared a sandbox (text, code: nothing
    to save), archives and mail with attachments (their files are entries of their own), and files that were
    read only in part or not at all (the next run may have more time, or a reader this one did not have).
    """
    cache = Cache()
    if not cache.enabled or not docset.ingested:
        return
    for doc_id in docset.ids():
        entry = docset.entry(doc_id)
        if (entry.get("sha256") and entry.get("kind") not in (LIGHT_KINDS - {"video"}) | {"archive"} and not entry.get("members")
                and entry.get("status") in ("read", "visual")):
            cache.store(entry["sha256"], entry.get("original") or doc_id, doc_id, docset.extracted)


def ready(ctx: Any, served_model_name: str | None, job_cancelled: type[BaseException]) -> tuple[DocumentSet, Viewer, dict[str, Any]]:
    """Everything a job does with its documents before planning: read, look at pictures, index. Audited as it goes.

    The job's time budget is for the agents: while the documents are read it does not run (reading has its
    own limit, ingest.max_seconds), and the tokens spent on reading pictures are added to the job's allowance.
    """
    cfg = settings()
    started = time.monotonic()
    budget, ctx.max_seconds = ctx.max_seconds, float("inf")

    def event(payload: dict[str, Any]) -> None:
        ctx.event("documents", "reader", {k: v for k, v in payload.items() if v is not None})

    def cancel() -> bool:
        return bool(ctx.cancelled()) if hasattr(ctx, "cancelled") else False

    try:
        summary = prepare(ctx.data_dir, event, cancel, getattr(getattr(ctx, "tools", None), "abilities", None))
        docset = DocumentSet(ctx.data_dir)
        viewer = Viewer(ctx, docset, served_model_name)
        pictures = viewer.read_at_start(event, cancel) if summary["pictures"] else {"engine": viewer.name, "pages_read": 0, "pages_left_for_later": 0, "failed": 0}
        cap = float(cfg.get("ingest.index.max_text_mb_per_document", 8192))
        try:
            indexed = index.build(docset, on_progress=lambda p: event({"step": "index", **p}), cancel=cancel,
                                  max_bytes_per_doc=int(cap * (1 << 20)) if cap > 0 else None)
        except (OSError, index.sqlite3.Error, safefiles.UnsafePath) as exc:      # without an index the tools look through the files
            indexed = {"passages": 0, "cut_short": [], "documents": 0}
            summary["problem"] = (summary.get("problem", "") + f"; the search index could not be built ({exc})").strip("; ")
            event({"step": "index", "error": str(exc)})
        add_notes(docset, {doc_id: f"only the first {cap:,.0f} MB of the text are searchable (ingest.index.max_text_mb_per_document); "
                                   "the rest is read by position, or processed with code in the sandbox" for doc_id in indexed["cut_short"]})
        try:
            keep(docset)
        except OSError as exc:
            log(logger, "cache_keep_failed", error=str(exc))
    except (toolbox.Cancelled, index.Stopped) as exc:
        raise job_cancelled("cancelled by operator") from exc
    finally:
        ctx.max_seconds = budget
        ctx.started = time.monotonic()                               # the agents' time starts when the documents are ready
    if cancel():
        raise job_cancelled("cancelled by operator")
    summary.update(pictures_read=pictures["pages_read"], pictures_left_for_later=pictures["pages_left_for_later"],
                   pictures_failed=pictures["failed"], pictures_engine=pictures["engine"],
                   passages_indexed=indexed["passages"], index_cut_short=indexed["cut_short"][:20],
                   seconds=round(time.monotonic() - started, 1))
    if pictures.get("reason"):
        summary["pictures_note"] = pictures["reason"]
    event({"step": "done", **{k: v for k, v in summary.items() if k != "by_type"}, "types": summary["by_type"]})
    return docset, viewer, summary


def describe_for_plan(docset: DocumentSet, limit: int = 40) -> str:
    """The documents in a few lines, for the planner: ids, types and sizes. Nothing a file says about itself
    (its original name, its title) goes into this prompt."""
    ids = docset.ids()
    if not ids:
        return "(none)"
    if not docset.ingested:
        return ", ".join(ids[:limit]) + (f" … and {len(ids) - limit} more" if len(ids) > limit else "")
    lines = [docset.summary_line(docset.entry(i), plain=True).replace("\t", " — ") for i in ids[:limit]]
    if len(ids) > limit:
        lines.append(f"… and {plural(len(ids) - limit, 'more document')} (list_documents shows all)")
    return "\n" + "\n".join(f"- {line}" for line in lines)
