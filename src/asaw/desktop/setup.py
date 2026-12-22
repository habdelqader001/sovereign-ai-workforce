"""Building the desktop's image on this machine, started from the dashboard and followed there."""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..config import settings
from ..logging_utils import get_logger, log
from . import screen
from .box import option

logger = get_logger("desktop.setup")
_lock = threading.Lock()
_state: dict[str, Any] = {"running": False, "error": None, "since": None}
_seen: dict[str, Any] = {"at": 0.0, "answer": (False, "setup")}


def status() -> dict[str, Any]:
    """Can the screen be used: ready, being set up, or what is missing. Docker is asked at most every ten seconds."""
    with _lock:
        if not _state["running"] and time.monotonic() - _seen["at"] > 10 or not _seen["at"]:
            _seen.update(at=time.monotonic(), answer=screen.available())
        ok, why = _seen["answer"]
        return {"ready": ok, "needs_setup": why == "setup", "why": "" if why == "setup" else why, "setting_up": _state["running"], "error": _state["error"]}


def start(actor: str) -> dict[str, Any]:
    script = Path(__file__).parent / "image" / "build.sh"
    with _lock:
        if _state["running"]:
            raise RuntimeError("It is already being set up.")
        if not script.is_file():
            raise RuntimeError("The files for it are missing on this Spark. Update it under Software updates, then try again.")
        _state.update(running=True, error=None, since=time.time())
    log(logger, "desktop_setup_started", actor=actor)
    threading.Thread(target=_build, args=(str(script),), daemon=True, name="desktop-setup").start()
    return {"ok": True}


def _build(script: str) -> None:
    error = None
    try:
        res = subprocess.run(["bash", script, str(option("image", "asaw-desktop:1"))], capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            lines = [l for l in (res.stderr + res.stdout).splitlines() if l.strip()]
            error = (lines[-1] if lines else "the build ended with an error")[:300]
    except (OSError, subprocess.SubprocessError) as exc:
        error = "it took too long" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)[:300]
    with _lock:
        _state.update(running=False, error=error)
        _seen["at"] = 0.0
    log(logger, "desktop_setup_finished", ok=error is None, error=error)
