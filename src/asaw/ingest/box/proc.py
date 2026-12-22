"""Running the installed programs (poppler, LibreOffice, tesseract) on one file.

Each program gets a small fixed environment, no terminal, its own process group and a time limit;
when the limit passes the whole group is killed. The proxy variables point at a closed port, so a
program that tries to fetch something a document names gets a refusal at once even where the
sandbox is a plain process and not a container.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time

PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_DEAD = "http://127.0.0.1:9"
DEADLINE: float | None = None      # set for each document: no program started for it runs past this moment
CURRENT = None                     # a shared integer the batch's parent reads: the process group of the program running now


def remaining(wanted: float) -> float:
    """`wanted` seconds, or what is left of the document's time if that is less."""
    if DEADLINE is None:
        return wanted
    return max(0.0, min(wanted, DEADLINE - time.monotonic()))


def running(pid: int) -> None:
    if CURRENT is not None:
        CURRENT.value = pid


class ToolFailed(Exception):
    pass


def which(name: str) -> str | None:
    return shutil.which(name, path=PATH)


def environment(home: str | None = None) -> dict[str, str]:
    tmp = os.environ.get("TMPDIR") or tempfile.gettempdir()
    return {"PATH": PATH, "HOME": home or tmp, "TMPDIR": tmp, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "http_proxy": _DEAD, "https_proxy": _DEAD, "HTTP_PROXY": _DEAD, "HTTPS_PROXY": _DEAD,
            "ftp_proxy": _DEAD, "all_proxy": _DEAD, "ALL_PROXY": _DEAD, "no_proxy": "", "NO_PROXY": "",
            "SAL_USE_VCLPLUGIN": "svp"}


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def run(argv: list[str], timeout: float, cwd: str | None = None, home: str | None = None,
        max_output: int = 8 << 20) -> tuple[int, bytes, str]:
    """(exit code, stdout up to `max_output`, last part of stderr). Raises ToolFailed on a timeout."""
    timeout = remaining(timeout)
    if timeout <= 0.5:
        raise ToolFailed(f"the time for this file was used up before {os.path.basename(argv[0])} could run")
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, cwd=cwd,
                                env=environment(home), start_new_session=True)
        running(proc.pid)
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            proc.communicate()
            raise ToolFailed(f"{os.path.basename(argv[0])} did not finish within {int(timeout)} s") from None
        finally:
            running(0)
        err.seek(0, os.SEEK_END)
        size = err.tell()
        err.seek(max(0, size - 4000))
        tail = err.read().decode("utf-8", "replace")
    return proc.returncode, out[:max_output], tail


def version(argv: list[str]) -> str | None:
    """First line a program prints about itself, or None if it is not installed."""
    if not which(argv[0]):
        return None
    try:
        code, out, err = run(argv, timeout=20)
    except (ToolFailed, OSError):
        return None
    lines = (out.decode("utf-8", "replace") + "\n" + err).strip().splitlines()
    return lines[0].strip()[:120] if lines else "installed"
