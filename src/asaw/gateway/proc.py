"""Running other programs (ssh, ssh-keygen, curl) the same way on a Mac and on Windows.

Text goes in and out byte for byte, as UTF-8. Python's own text mode is not used, because on Windows it
ends every line it sends with a carriage return as well: a shell on the Spark takes that as part of the
command, and sudo as part of the password.
"""
from __future__ import annotations

import subprocess
from typing import Any, List, Optional, Tuple

from . import windows


def readable(data: Optional[bytes]) -> str:
    """What a program printed, with plain line ends."""
    return (data or b"").decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")


def run(cmd: List[str], text: Optional[str] = None, timeout: Optional[float] = None, **more: Any) -> Tuple[int, str, str]:
    """Run a program to its end and return (exit code, stdout, stderr). `text` is what it reads; without it, it reads
    nothing. Raises what subprocess.run raises: OSError, subprocess.TimeoutExpired."""
    feed: Any = {"stdin": subprocess.DEVNULL} if text is None else {"input": text.encode("utf-8")}
    done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **feed, **windows.QUIET, **more)
    return done.returncode, readable(done.stdout), readable(done.stderr)
