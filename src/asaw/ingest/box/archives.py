"""Archives: every file inside becomes a document of its own.

Members are copied out one at a time into a staging folder under numbers, never under their own names,
so a path inside an archive can never decide where a file lands. Folders that only weigh a job down
(.git, node_modules and the like) are left out and counted. Copying stops at a limit on the number of
files and on the total size after decompression, whatever the archive's directory claims.
"""
from __future__ import annotations

import bz2
import gzip
import lzma
import os
import stat
import tarfile
import zipfile
import zlib

import names

BLOCK = 1 << 20


class Full(Exception):
    pass


def plain(name: str) -> str:
    """A member's name as text that can be written anywhere: a name in another encoding arrives with
    half-characters that no file, log or reply could carry."""
    return str(name).encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class _Stage:
    def __init__(self, folder: str, max_members: int, max_bytes: int) -> None:
        self.folder, self.max_members, self.max_bytes = folder, max_members, max_bytes
        os.makedirs(folder, exist_ok=True)
        self.members: list[dict] = []
        self.total = 0
        self.left_out: dict[str, int] = {}
        self.notes: list[str] = []

    def skip(self, why: str) -> None:
        self.left_out[why] = self.left_out.get(why, 0) + 1

    def wanted(self, path: str) -> list[str] | None:
        reason = names.skipped(path)
        if reason:
            self.skip(reason)
            return None
        parts = names.tree_path(path)
        if parts is None:
            self.skip("unusable path")
            return None
        if len(self.members) >= self.max_members:
            raise Full(f"the archive holds more than {self.max_members} files; the rest was not unpacked")
        return parts

    def take(self, path: str, parts: list[str], stream) -> None:
        number = len(self.members) + 1
        target = os.path.join(self.folder, f"{number:06d}")
        size = 0
        with open(target, "wb") as out:
            while True:
                block = stream.read(BLOCK)
                if not block:
                    break
                size += len(block)
                if self.total + size > self.max_bytes:
                    out.close()
                    os.unlink(target)
                    raise Full(f"unpacking stopped at {self.max_bytes >> 20} MB; the rest was not unpacked")
                out.write(block)
        self.total += size
        self.members.append({"n": number, "file": target, "path": "/".join(parts), "bytes": size})

    def result(self) -> dict:
        return {"members": self.members, "left_out": self.left_out, "notes": self.notes, "bytes": self.total}


def _zip(path: str, stage: _Stage) -> None:
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if not info.flag_bits & 0x800:                    # not marked UTF-8: often it is anyway
                try:
                    name = name.encode("cp437").decode("utf-8")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    pass
            name = plain(name)
            if stat.S_ISLNK(info.external_attr >> 16):
                stage.skip("links")
                continue
            if info.flag_bits & 1:
                stage.skip("password-protected files")
                continue
            parts = stage.wanted(name)
            if parts is None:
                continue
            try:
                with zf.open(info) as stream:
                    stage.take(name, parts, stream)
            except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError, OSError) as exc:
                stage.skip("damaged files")
                if len(stage.notes) < 3:
                    stage.notes.append(f"'{name[:80]}' could not be unpacked ({type(exc).__name__})")


def _tar(path: str, stage: _Stage) -> None:
    with tarfile.open(path, mode="r|*") as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isreg():
                stage.skip("links and special files")
                continue
            name = plain(member.name)
            parts = stage.wanted(name)
            if parts is None:
                continue
            stream = tar.extractfile(member)
            if stream is None:
                continue
            stage.take(name, parts, stream)


def _single(path: str, name: str, opener, stage: _Stage) -> None:
    inner = os.path.basename(name)
    for suffix in (".gz", ".bz2", ".xz", ".GZ", ".BZ2", ".XZ"):
        if inner.endswith(suffix):
            inner = inner[: -len(suffix)]
            break
    else:
        inner += ".unpacked"
    parts = stage.wanted(inner or "content")
    if parts is not None:
        with opener(path, "rb") as stream:
            stage.take(inner, parts, stream)


def expand(path: str, fmt: str, name: str, staging: str, max_members: int, max_bytes: int) -> dict:
    """Unpack the archive at `path` into `staging`. Returns the members and what was left out."""
    stage = _Stage(staging, max_members, max_bytes)
    try:
        if fmt in ("zip", "jar"):
            _zip(path, stage)
        elif fmt == "tar":
            _tar(path, stage)
        elif fmt == "gzip":
            _single(path, name, gzip.open, stage)
        elif fmt == "bzip2":
            _single(path, name, bz2.open, stage)
        elif fmt == "xz":
            _single(path, name, lzma.open, stage)
        else:
            stage.notes.append(f"nothing installed here opens {fmt} archives; the file is kept as it is")
    except Full as exc:
        stage.notes.append(str(exc))
    except (zipfile.BadZipFile, tarfile.TarError, zlib.error, EOFError, OSError, lzma.LZMAError, ValueError) as exc:
        stage.notes.append(f"the archive is damaged or cut short ({type(exc).__name__}); what could be unpacked before that was kept")
    return stage.result()
