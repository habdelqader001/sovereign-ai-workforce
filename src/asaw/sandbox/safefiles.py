"""Host-side access to folders that sandboxed code can write to.

Code running in the sandbox owns everything inside its workspace. It can replace a folder such as
`artifacts` or `.run` with a symbolic link to any other folder on this machine, or leave a link or a
named pipe where a file is expected. Anything the host then does through an ordinary path follows that
link, and would list, serve or write files in a folder outside the job.

These helpers never follow one. A folder is opened as itself, a file is opened relative to that open
folder and only by a plain name, and only a regular file is read or written.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

MAX_READ_BYTES = 20 * 1024 * 1024


class UnsafePath(Exception):
    """Not what the host expects there: a link, a pipe, a folder in place of a file, or a file that is too large."""


def _kind(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "a symbolic link"
    if stat.S_ISDIR(mode):
        return "a folder"
    if stat.S_ISFIFO(mode):
        return "a named pipe"
    if stat.S_ISSOCK(mode):
        return "a socket"
    return "a device" if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) else "not a regular file"


def _size(count: int) -> str:
    return f"{count // (1024 * 1024)} MB" if count >= 1024 * 1024 else f"{count} bytes"


def _plain(name: str) -> str:
    if not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\x00" in name:
        raise UnsafePath(f"{name!r} is not a plain file name")
    return name


def open_folder(folder: Path) -> int:
    """A descriptor for `folder` itself. A symbolic link in its place is refused, wherever it points.

    Raises FileNotFoundError if nothing is there. The caller closes the descriptor.
    """
    try:
        return os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise
    except OSError as exc:
        try:
            what = _kind(os.lstat(folder).st_mode)
        except OSError:
            what = "not a folder"
        raise UnsafePath(f"{Path(folder).name} is {what}, not a folder") from exc


def list_in(dfd: int) -> tuple[list[tuple[str, int]], list[tuple[str, str]]]:
    """Regular files in the open folder as (name, size), and everything else except sub-folders as (name, kind)."""
    files: list[tuple[str, int]] = []
    odd: list[tuple[str, str]] = []
    for name in sorted(os.listdir(dfd)):
        try:
            info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            files.append((name, info.st_size))
        elif not stat.S_ISDIR(info.st_mode):
            odd.append((name, _kind(info.st_mode)))
    return files, odd


def read_in(dfd: int, name: str, max_bytes: int = MAX_READ_BYTES) -> str:
    """Text of the regular file `name` in the open folder. Raises FileNotFoundError if there is none."""
    return bytes_in(dfd, name, max_bytes).decode("utf-8", errors="replace")


def bytes_in(dfd: int, name: str, max_bytes: int = MAX_READ_BYTES) -> bytes:
    """The regular file `name` in the open folder, as it is."""
    try:
        fd = os.open(_plain(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UnsafePath(f"{name} is {_what_is(dfd, name)}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePath(f"{name} is {_kind(info.st_mode)}")
        if info.st_size > max_bytes:
            raise UnsafePath(f"{name} is larger than {_size(max_bytes)}")
        chunks, left = [], max_bytes + 1
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise UnsafePath(f"{name} is larger than {_size(max_bytes)}")
        return data
    finally:
        os.close(fd)


def write_in(dfd: int, name: str, text: str | bytes, exclusive: bool = False, mode: int = 0o666) -> None:
    """Write `text` to the regular file `name` in the open folder: never through a link, never into a pipe.

    With `exclusive`, the name must not exist yet in any form.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_EXCL if exclusive else 0)
    try:
        fd = os.open(_plain(name), flags, mode, dir_fd=dfd)
    except OSError as exc:
        raise UnsafePath(f"{name} is {_what_is(dfd, name)}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePath(f"{name} is {_kind(os.fstat(fd).st_mode)}")
        os.ftruncate(fd, 0)                                   # only once it is known to be a regular file
        view = memoryview(text if isinstance(text, bytes) else text.encode("utf-8"))
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def _what_is(dfd: int, name: str) -> str:
    try:
        return _kind(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode)
    except OSError:
        return "not a file that can be opened"


def list_folder(folder: Path) -> tuple[list[tuple[str, int]], list[tuple[str, str]]]:
    dfd = open_folder(folder)
    try:
        return list_in(dfd)
    finally:
        os.close(dfd)


def read_file(folder: Path, name: str, max_bytes: int = MAX_READ_BYTES) -> str:
    dfd = open_folder(folder)
    try:
        return read_in(dfd, name, max_bytes)
    finally:
        os.close(dfd)


def read_bytes(folder: Path, name: str, max_bytes: int = MAX_READ_BYTES) -> bytes:
    dfd = open_folder(folder)
    try:
        return bytes_in(dfd, name, max_bytes)
    finally:
        os.close(dfd)


def write_file(folder: Path, name: str, text: str | bytes) -> None:
    dfd = open_folder(folder)
    try:
        write_in(dfd, name, text)
    finally:
        os.close(dfd)
