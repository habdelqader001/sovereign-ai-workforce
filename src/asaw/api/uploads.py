"""Files uploaded from the dashboard for a run.

An upload is a folder `data/uploads/<upload id>/`. A job names it as its documents exactly like a
folder the operator placed under `data/` by hand; `submit_job` gives the job its own links to the
files, and the job then reads them (any type: see asaw.ingest).

Nothing here trusts the browser, and nothing here parses a file:
  * a file is stored under an id the document tools accept (letters, digits, '.', '_' and '-', at
    most 80), made from its name or, for a file from a folder, from its path; the name or path it
    came with is kept beside it;
  * a file of any size arrives in parts, each appended to a pending file only at the position the
    server expects, so a dropped connection costs one part and nothing is ever held in memory beyond
    one request;
  * how much may be stored follows from the disk: an upload is taken while enough of the disk stays
    free afterwards (`uploads.keep_free_gb` and `keep_free_percent`), with optional ceilings;
  * files are created new, as regular files only (never through a link, never over an existing one).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .. import db
from ..config import settings
from ..ingest.box import detect, names

UPLOAD_ID = re.compile(r"up-\d{8}-\d{6}-[0-9a-f]{6}")
FOLDER = "uploads"
NAME_MAX = names.NAME_MAX
NAMES_FILE = names.NAMES_FILE         # one line per stored file: the name or path it came with
PENDING = ".part-"                     # a file still arriving: .part-<id>
_lock = threading.Lock()
# "at" starts at minus infinity, never 0: time.monotonic() counts from the machine's start, so 0 looks recent just after a restart
_store: dict[str, float] = {"at": float("-inf"), "bytes": 0.0}
_counts: dict[str, int] = {}           # files (finished or arriving) per upload, so a folder is not listed for every file
_swept = {"at": float("-inf")}


class UploadError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _mb(count: float) -> str:
    return f"{count / (1 << 30):.1f} GB" if count >= (1 << 30) else f"{count / (1 << 20):.0f} MB"


def limits() -> dict[str, Any]:
    """The ceilings, from config/settings.yaml (`uploads:`). 0 means "none: the disk decides"."""
    cfg = settings()
    return {
        "max_files": int(cfg.get("uploads.max_files", 20000)),
        "max_file_bytes": int(float(cfg.get("uploads.max_file_gb", 0) or 0) * (1 << 30)),
        "part_bytes": max(1 << 20, int(float(cfg.get("uploads.part_mb", 8)) * (1 << 20))),
        "max_request_bytes": max(1 << 20, int(float(cfg.get("uploads.max_request_mb", 64)) * (1 << 20))),
        "name_max": NAME_MAX,
    }


def root() -> Path:
    """`data/uploads`, created private on first use. It must really be inside the data directory."""
    data = settings().data_dir.resolve()
    path = data / FOLDER
    if path.is_symlink():
        raise UploadError(500, "the uploads folder is a link; uploads are switched off until it is a real folder")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if data not in path.resolve().parents:
        raise UploadError(500, "the uploads folder is outside the data directory")
    return path


def _store_bytes(fresh: bool = False) -> int:
    """Bytes held by all uploads together. Walking the folders is not free, so the figure is kept for a moment."""
    with _lock:
        if not fresh and time.monotonic() - _store["at"] < 20:
            return int(_store["bytes"])
    total = 0
    for folder in root().iterdir():
        if folder.is_dir() and not folder.is_symlink():
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
    with _lock:
        _store.update(at=time.monotonic(), bytes=float(total))
    return total


def _grew(count: int) -> None:
    with _lock:
        _store["bytes"] = max(0.0, _store["bytes"] + count)


def storage() -> dict[str, int]:
    """What the disk allows: how much is free, how much stays free, and what may still be uploaded."""
    cfg = settings()
    usage = shutil.disk_usage(root())
    keep = max(int(float(cfg.get("uploads.keep_free_gb", 50)) * (1 << 30)),
               int(usage.total * float(cfg.get("uploads.keep_free_percent", 5)) / 100))
    ceiling = int(float(cfg.get("uploads.max_store_gb", 0) or 0) * (1 << 30))
    used = _store_bytes()
    available = max(0, usage.free - keep)
    if ceiling:
        available = min(available, max(0, ceiling - used))
    return {"disk_total_bytes": usage.total, "disk_free_bytes": usage.free, "keep_free_bytes": keep,
            "uploads_bytes": used, "max_store_bytes": ceiling, "available_bytes": available}


def _room_for(count: int) -> None:
    room = storage()
    if count <= room["available_bytes"]:
        return
    by_disk = max(0, room["disk_free_bytes"] - room["keep_free_bytes"])
    by_ceiling = max(0, room["max_store_bytes"] - room["uploads_bytes"]) if room["max_store_bytes"] else None
    if by_ceiling is not None and by_ceiling <= by_disk:
        why = f"all uploads together may hold {_mb(room['max_store_bytes'])} (uploads.max_store_gb) and hold {_mb(room['uploads_bytes'])}"
    else:
        why = f"{_mb(room['disk_free_bytes'])} are free on the Spark's disk and {_mb(room['keep_free_bytes'])} of that stay free (uploads.keep_free_gb)"
    raise UploadError(507, f"not enough room for {_mb(count)}: {_mb(room['available_bytes'])} can still be uploaded, because {why}. "
                           "Remove old folders under data/uploads on the Spark, or change the setting.")


def clean_name(name: str) -> str:
    """The id for a bare file name (see asaw.ingest.box.names)."""
    stored = names.clean_name(name)
    if stored is None or not names.valid_id(stored):
        raise UploadError(400, "this file name cannot be used; rename the file and try again")
    return stored


def stored_name(path: str) -> str:
    """The id for a file that may come with a folder path: "src/api/app.py" becomes "src__api__app.py"."""
    stored = names.flat_id(path) if "/" in str(path).replace("\\", "/").strip("/") else names.clean_name(path)
    if stored is None or not names.valid_id(stored):
        raise UploadError(400, "this file name cannot be used; rename the file and try again")
    return stored


def _folder(upload_id: str) -> Path:
    if not UPLOAD_ID.fullmatch(str(upload_id)):
        raise UploadError(404, "unknown upload")
    path = root() / upload_id
    if path.is_symlink() or not path.is_dir():
        raise UploadError(404, "unknown upload")
    return path


def _listing(path: Path) -> tuple[dict[str, int], dict[str, int]]:
    """(finished files, files still arriving) of an upload, each as id -> bytes."""
    done: dict[str, int] = {}
    pending: dict[str, int] = {}
    with os.scandir(path) as entries:
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            size = entry.stat(follow_symlinks=False).st_size
            if entry.name.startswith(PENDING):
                pending[entry.name[len(PENDING):]] = size
            elif not entry.name.startswith("."):
                done[entry.name] = size
    return done, pending


def _taken(path: Path, name: str) -> bool:
    return os.path.lexists(path / name) or os.path.lexists(path / (PENDING + name))


def _count(upload_id: str, path: Path, change: int = 0) -> int:
    """Files in an upload, finished or arriving (call with the lock held)."""
    if upload_id not in _counts:
        done, pending = _listing(path)
        if len(_counts) > 256:
            _counts.clear()
        _counts[upload_id] = len(done) + len(pending)
    _counts[upload_id] += change
    return _counts[upload_id]


def sweep(force: bool = False) -> list[str]:
    """Remove uploads that never became a run's documents and have not been touched for a week
    (`uploads.abandoned_after_hours`, 168; 0 keeps them): a dialog that was closed while files were on their way,
    a browser that went away. An upload a run was made from is never removed here, nor a folder that the upload
    API did not create. Looked at every ten minutes at most."""
    hours = float(settings().get("uploads.abandoned_after_hours", 168) or 0)
    if hours <= 0 or (not force and time.monotonic() - _swept["at"] < 600):
        return []
    _swept["at"] = time.monotonic()
    used = set()
    for row in db.query("SELECT budgets FROM jobs"):
        used.add(str((db.loads(row["budgets"], {}) or {}).get("documents") or ""))
    removed, cutoff = [], time.time() - hours * 3600
    for folder in root().iterdir():
        if not UPLOAD_ID.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir() or f"{FOLDER}/{folder.name}" in used:
            continue
        try:
            with os.scandir(folder) as entries:
                newest = max([folder.stat().st_mtime] + [e.stat(follow_symlinks=False).st_mtime for e in entries])
            if newest < cutoff:
                shutil.rmtree(folder)
                removed.append(folder.name)
        except OSError:
            continue
    if removed:
        with _lock:
            for name in removed:
                _counts.pop(name, None)
        _store_bytes(fresh=True)
    return removed


def create() -> dict[str, Any]:
    try:
        sweep()
    except Exception:                                        # tidying up must never stand in the way of an upload
        pass
    room = storage()
    if room["available_bytes"] <= 0:
        _room_for(1)
    for _ in range(5):
        upload_id = "up-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        try:
            (root() / upload_id).mkdir(mode=0o700)
            return {"upload_id": upload_id, "documents": f"{FOLDER}/{upload_id}", "limits": limits(), "storage": room}
        except FileExistsError:
            continue
    raise UploadError(500, "could not create an upload folder")


def describe(upload_id: str) -> dict[str, Any]:
    path = _folder(upload_id)
    done, pending = _listing(path)
    return {"upload_id": upload_id, "documents": f"{FOLDER}/{upload_id}",
            "files": [{"name": name, "bytes": size} for name, size in sorted(done.items())],
            "arriving": [{"name": name, "received": size} for name, size in sorted(pending.items())],
            "total_bytes": sum(done.values())}


def _append(path: Path, name: str, data: bytes, offset: int) -> int:
    """Append `data` to the pending file of `name` at `offset`. Returns its size afterwards."""
    fd = os.open(str(path / (PENDING + name)), os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)                             # two requests with the same part must not both pass the check below
        size = os.fstat(fd).st_size
        if offset != size:
            raise UploadError(409, f"this part does not continue the file: {size} bytes have arrived, the part starts at {offset}")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]                       # the file was opened for appending: bytes only ever go to its end
        return os.fstat(fd).st_size
    finally:
        os.close(fd)


def _finish(path: Path, name: str, original: str, sha256: str | None) -> dict[str, Any]:
    """Turn a pending file into a file of the upload and say what it looks like."""
    pending = path / (PENDING + name)
    try:
        os.link(pending, path / name, follow_symlinks=False)           # fails if the name was taken meanwhile
    except FileExistsError:
        raise UploadError(409, f"a file named '{name}' was added to this upload at the same moment; try again") from None
    os.unlink(pending)
    target = path / name
    size = target.stat().st_size
    if sha256 is None:
        digest = hashlib.sha256()
        with open(target, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        sha256 = digest.hexdigest()
    with open(target, "rb") as fh:
        head = fh.read(65536)
    what = detect.sniff(str(target), original, size, head, deep=False)    # a look at the first bytes; nothing is parsed here
    with _lock:
        fd = os.open(str(path / NAMES_FILE), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.write(fd, (json.dumps({"id": name, "from": original[:400]}, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    return {"name": name, "original": original[:400], "renamed": name != original, "bytes": size, "sha256": sha256,
            "kind": what["kind"], "type": detect.label(what["format"], what["language"]), "note": what["note"] or None,
            "complete": True, "received": size}


def _same(target: Path, data: bytes) -> bool:
    """Is `target` a regular file that holds exactly `data`?"""
    try:
        if target.is_symlink() or not target.is_file() or target.stat().st_size != len(data):
            return False
        with open(target, "rb") as fh:
            return fh.read(len(data) + 1) == data
    except OSError:
        return False


def _sent_before(path: Path, wanted: str, original: str, data: bytes, total: int) -> dict[str, Any] | None:
    """A request that is sent a second time because its answer was lost must not store the file twice.
    If the upload already holds exactly these bytes under the name this file would get, say what was said then."""
    if total == len(data) and _same(path / wanted, data):
        what = detect.sniff(str(path / wanted), original, total, data[:65536], deep=False)
        return {"name": wanted, "original": original[:400], "renamed": wanted != original, "bytes": total, "sha256": hashlib.sha256(data).hexdigest(),
                "kind": what["kind"], "type": detect.label(what["format"], what["language"]), "note": what["note"] or None,
                "complete": True, "received": total, "again": True}
    if total > len(data) and _same(path / (PENDING + wanted), data):
        return {"name": wanted, "original": original[:400], "received": len(data), "size": total, "complete": False, "again": True}
    return None


def begin(upload_id: str, name: str, data: bytes, size: int | None = None) -> dict[str, Any]:
    """Store a file, or the first part of one that is `size` bytes long in all."""
    path = _folder(upload_id)
    caps = limits()
    original = " ".join(str(name).replace("\\", "/").split())[:1000].strip("/")
    left_out = names.skipped(original)
    if left_out:
        return {"name": None, "original": original[:400], "skipped": True, "complete": True,
                "note": f"left out: files under {left_out} are not taken" if left_out in names.SKIP_DIRS else f"left out: {left_out} files are not taken"}
    total = len(data) if size is None else int(size)
    if total < len(data):
        raise UploadError(400, "more bytes were sent than the file was said to have")
    if caps["max_file_bytes"] and total > caps["max_file_bytes"]:
        raise UploadError(413, f"'{original[:80]}' is larger than the limit of {_mb(caps['max_file_bytes'])} per file (uploads.max_file_gb)")
    wanted = stored_name(original)
    again = _sent_before(path, wanted, original, data, total)
    if again is not None:
        return again
    _room_for(total)
    class _Taken:                                            # answers "is this id in use?" without listing the folder
        def __contains__(self, candidate: str) -> bool:
            return _taken(path, candidate)

    with _lock:
        if _count(upload_id, path) >= caps["max_files"]:
            raise UploadError(413, f"an upload holds at most {caps['max_files']} files (uploads.max_files)")
        stored = names.free_name(_Taken(), wanted)
        if stored is None:
            raise UploadError(409, f"too many files named '{wanted}' in this upload")
        try:
            fd = os.open(str(path / (PENDING + stored)), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            raise UploadError(409, f"a file named '{stored}' is arriving in this upload at the same moment; try again") from None
        os.close(fd)
        _count(upload_id, path, +1)
    try:
        received = _append(path, stored, data, 0)
    except OSError:
        (path / (PENDING + stored)).unlink(missing_ok=True)
        raise
    _grew(len(data))
    if received >= total:
        return _finish(path, stored, original, hashlib.sha256(data).hexdigest())
    return {"name": stored, "original": original[:400], "received": received, "size": total, "complete": False}


def add_part(upload_id: str, stored: str, data: bytes, offset: int, size: int, original: str = "") -> dict[str, Any]:
    """Append the next part of a file that is arriving. When the last byte is in, the file joins the upload."""
    path = _folder(upload_id)
    if not names.valid_id(stored) or not (path / (PENDING + stored)).is_file() or (path / (PENDING + stored)).is_symlink():
        raise UploadError(404, "no file of that name is arriving in this upload")
    if offset + len(data) > size:
        raise UploadError(400, "more bytes were sent than the file was said to have")
    caps = limits()
    if caps["max_file_bytes"] and size > caps["max_file_bytes"]:
        raise UploadError(413, f"the file is larger than the limit of {_mb(caps['max_file_bytes'])} per file (uploads.max_file_gb)")
    _room_for(len(data))
    received = _append(path, stored, data, offset)
    _grew(len(data))
    if received >= size:
        return _finish(path, stored, " ".join(str(original or stored).replace("\\", "/").split())[:1000].strip("/") or stored, None)
    return {"name": stored, "received": received, "size": size, "complete": False}


def progress(upload_id: str, stored: str) -> dict[str, Any]:
    """How much of a file has arrived (so an interrupted upload can continue where it stopped)."""
    path = _folder(upload_id)
    if not names.valid_id(stored):
        raise UploadError(404, "unknown file")
    if (path / stored).is_file() and not (path / stored).is_symlink():
        return {"name": stored, "received": (path / stored).stat().st_size, "complete": True}
    pending = path / (PENDING + stored)
    if pending.is_file() and not pending.is_symlink():
        return {"name": stored, "received": pending.stat().st_size, "complete": False}
    raise UploadError(404, "unknown file")


def discard(upload_id: str) -> dict[str, Any]:
    """Remove an upload that will not be used (the dialog was cancelled, or the run was not accepted)."""
    path = _folder(upload_id)
    shutil.rmtree(path)
    with _lock:
        _counts.pop(upload_id, None)
    _store_bytes(fresh=True)
    return {"upload_id": upload_id, "discarded": True}
