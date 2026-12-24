"""Adding an ability to the sandbox of this machine, and taking it away again.

An ability is part of the sandbox image, which is built here from the pinned base image. While something is downloaded no
file of the user is in reach: the build is given the recipe and the list of versions, nothing else. The new image is tried
out without a network, and only then takes the place of the one before it. What is installed, from where and in which
version is written to var/abilities.json; the image is used by its own hash, so it cannot change unnoticed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .. import db
from ..config import settings
from ..logging_utils import get_logger, log
from .catalog import CATALOG, STANDARD, dockerfile, recipe_id

logger = get_logger("abilities")
_work = threading.Lock()                  # one image is built at a time
_state: dict[str, Any] = {"busy": None, "error": None}
_seen: dict[str, Any] = {"image": None, "at": float("-inf"), "there": False}


class AbilityError(RuntimeError):
    """It could not be added or removed. In words for the person who asked."""


def enabled() -> bool:
    return settings().get("abilities.enabled", True) is True


def _file() -> Path:
    return settings().var_dir / "abilities.json"


def record() -> dict[str, Any]:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        ok = isinstance(data, dict) and isinstance(data.get("installed"), list) and re.fullmatch(r"sha256:[0-9a-f]{64}", str(data.get("image")))
    except (OSError, ValueError):
        ok = False
    return data if ok else {"image": None, "installed": []}


def image() -> str | None:
    """The sandbox image with the added abilities, by its hash; None when there is none or Docker no longer has it."""
    ident = record()["image"]
    if not ident:
        return None
    if _seen["image"] != ident or time.monotonic() - _seen["at"] > 30:
        try:
            there = _docker(["image", "inspect", "--format", "{{.Id}}", ident], 20).returncode == 0
        except (OSError, subprocess.SubprocessError):
            there = False
        _seen.update(image=ident, at=time.monotonic(), there=there)
    return ident if _seen["there"] else None


def installed() -> list[str]:
    return [i["key"] for i in record()["installed"] if i.get("key") in CATALOG] if image() else []


def can_add() -> tuple[bool, str]:
    from ..sandbox.runner import SandboxRunner
    if not enabled():
        return False, "adding tools is switched off on this Spark (abilities.enabled in config/settings.yaml)"
    if not shutil.which("docker"):
        return False, "this Spark has no Docker for the account the app runs under"
    try:
        if not SandboxRunner().available(base=True):
            return False, "the sandbox image is missing or this account may not use Docker"
    except (OSError, subprocess.SubprocessError):
        return False, "Docker does not answer"
    return True, ""


def status() -> dict[str, Any]:
    """The catalog as the dashboard shows it."""
    have = {i["key"]: i for i in record()["installed"]} if image() else {}
    ok, why = can_add()
    rows = [{"key": a.key, "title": a.title, "tool": a.tool, "source": a.source, "mb": a.mb, "installed": a.key in have,
             **({k: have[a.key].get(k) for k in ("added_at", "added_by", "packages")} if a.key in have else {})} for a in CATALOG.values()]
    return {"abilities": rows, "can_add": ok, "why_not": why, "busy": _state["busy"], "error": _state["error"]}


def start(action: str, key: str, actor: str) -> dict[str, Any]:
    """Add or remove from the dashboard, in the background."""
    if key not in CATALOG:
        raise AbilityError("There is no such tool.")
    if _state["busy"]:
        raise AbilityError("Another tool is being changed. Try again in a moment.")
    if action == "remove" and db.one("SELECT 1 FROM jobs WHERE status='running' LIMIT 1"):
        raise AbilityError("A run is working and may be using it. Remove it when the run has finished.")
    if action == "add":
        ok, why = can_add()
        if not ok:
            raise AbilityError(f"It cannot be added: {why}.")
    _state.update(busy={"action": action, "key": key, "since": time.time()}, error=None)

    def go() -> None:
        try:
            add(key, actor) if action == "add" else remove(key, actor)
        except AbilityError as exc:
            _state["error"] = {"key": key, "text": str(exc)}
        except Exception as exc:
            log(logger, "ability_failed", key=key, error=str(exc)[:300])
            _state["error"] = {"key": key, "text": "It did not work. The log of the app says why."}
        finally:
            _state["busy"] = None

    threading.Thread(target=go, daemon=True, name=f"ability-{key}").start()
    return {"ok": True}


def add(key: str, actor: str, cancelled: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Add one ability and return its line of the record. AbilityError when it did not work; then nothing has changed."""
    with _work:
        have = record()["installed"] if image() else []
        found = next((i for i in have if i["key"] == key), None)
        if found:
            return found
        ok, why = can_add()
        if not ok:
            raise AbilityError(f"It cannot be added: {why}.")
        free = shutil.disk_usage(settings().var_dir).free
        if free < (CATALOG[key].mb * 3 + 2000) << 20:
            raise AbilityError("There is not enough room on the disk of this Spark.")
        line = {"key": key, "added_at": db.now(), "added_by": actor, "source": CATALOG[key].source}
        _switch([i["key"] for i in have] + [key], [*have, line], cancelled)
        log(logger, "ability_added", key=key, actor=actor, packages=line.get("packages"))
        return line


def remove(key: str, actor: str) -> None:
    with _work:
        have = record()["installed"]
        left = [i for i in have if i["key"] != key]
        if len(left) == len(have):
            return
        if left:
            _switch([i["key"] for i in left], left, None)
        else:
            old = record()["image"]
            _file().unlink(missing_ok=True)
            _seen["at"] = float("-inf")
            _drop(old)
        log(logger, "ability_removed", key=key, actor=actor)


# -- the image --------------------------------------------------------------------------------------------
def _docker(args: list[str], timeout: float, **more: Any) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, **more)


def _tag(base: str, keys: list[str]) -> str:
    """Another copy of the app on the same machine has its own images: removing one never touches the other's."""
    home = hashlib.sha256(str(settings().var_dir.resolve()).encode("utf-8", "replace")).hexdigest()[:8]
    return f"asaw-sandbox-{home}:{recipe_id(base, keys)}"


def _switch(keys: list[str], lines: list[dict[str, Any]], cancelled: Callable[[], bool] | None) -> None:
    from ..sandbox.runner import SandboxRunner
    base, old = SandboxRunner().base_ref(), record()["image"]
    tag = _tag(base, keys)
    with tempfile.TemporaryDirectory(prefix="asaw-ability-") as folder:      # all the build can see
        for key in keys:
            if CATALOG[key].lock:
                Path(folder, CATALOG[key].lock).write_text(CATALOG[key].lock_text(), encoding="utf-8")
        Path(folder, "Dockerfile").write_text(dockerfile(base, keys), encoding="utf-8")
        _build(["docker", "build", "-t", tag, folder], cancelled)
    ident = _docker(["image", "inspect", "--format", "{{.Id}}", tag], 30).stdout.strip()
    try:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", ident):
            raise AbilityError("The new sandbox could not be found after it was built.")
        for key in keys:
            res = _docker(["run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
                           "--memory", "1g", "--pids-limit", "256", "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m", "-e", "HOME=/tmp", ident, "python", "-I", "-B", "-c", CATALOG[key].check], 180)
            if res.returncode != 0:
                log(logger, "ability_check_failed", key=key, error=res.stderr[-600:])
                raise AbilityError(f"It was downloaded, but {CATALOG[key].tool} did not pass its test. Nothing was changed.")
        for line in lines:
            line["packages"] = _versions(ident, line["key"])
    except subprocess.TimeoutExpired as exc:
        _drop(tag)
        raise AbilityError("The test of the new tool took too long. Nothing was changed.") from exc
    except AbilityError:
        if ident != old:
            _drop(tag)
        raise
    fresh = _file().with_suffix(".new")
    fresh.write_text(json.dumps({"image": ident, "tag": tag, "base": base, "installed": lines}, indent=1), encoding="utf-8")
    os.replace(fresh, _file())
    _seen["at"] = float("-inf")
    if old and old != ident:
        _drop(old)


def _build(cmd: list[str], cancelled: Callable[[], bool] | None) -> None:
    limit = time.monotonic() + float(settings().get("abilities.build_timeout_s", 1800))
    with tempfile.TemporaryFile() as out:
        try:
            child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            raise AbilityError("Docker could not be started.") from exc
        why = None
        while child.poll() is None:
            if cancelled is not None and cancelled():
                why = "It was stopped. Nothing was changed."
            elif time.monotonic() > limit:
                why = "The download took too long. Nothing was changed."
            if why:
                child.kill()
                child.wait()
                raise AbilityError(why)
            time.sleep(0.3)
        out.seek(0)
        said = out.read()[-6000:].decode("utf-8", "replace")
    if child.returncode != 0:
        log(logger, "ability_build_failed", output=said[-1500:])
        if re.search(r"resolv|network is unreachable|connection (?:refused|timed out|reset)|i/o timeout|temporary failure|no route to host|failed to fetch", said, re.I):
            raise AbilityError("This Spark could not reach the internet to download it.")
        if re.search(r"hash(?:es)? .{0,80}(?:mismatch|do not match)|THESE PACKAGES DO NOT MATCH", said, re.I):
            raise AbilityError("What was downloaded is not the version that was checked, so it was not installed.")
        if "no space left" in said.lower():
            raise AbilityError("There is not enough room on the disk of this Spark.")
        raise AbilityError("The download did not work. The log of the app says why.")


def _versions(ident: str, key: str) -> list[str]:
    a = CATALOG[key]
    if not a.apt:
        return a.pinned()
    res = _docker(["run", "--rm", "--network", "none", ident, "dpkg-query", "-W", "-f", "${Package}=${Version}\\n", *a.apt], 60)
    return res.stdout.split()[:20]


def sweep() -> None:
    """Images of this copy of the app that a run's own container held on to until now."""
    if _work.acquire(blocking=False):                       # not while one is being built
        try:
            current = record().get("tag")
            for tag in _docker(["images", "--format", "{{.Repository}}:{{.Tag}}", _tag("", []).split(":")[0]], 20).stdout.split():
                if tag != current and not tag.endswith(":<none>"):
                    _drop(tag)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            _work.release()


def _drop(ref: str | None) -> None:
    if ref:
        try:
            _docker(["rmi", ref], 60)             # an image that a run's own container still uses stays until that is gone
        except (OSError, subprocess.SubprocessError):
            pass


if __name__ == "__main__":                        # a new installation: the tools every Spark starts with
    for wanted in STANDARD:
        try:
            print(f"      {CATALOG[wanted].tool}: {', '.join(add(wanted, 'installation')['packages'][:4])}")
        except (AbilityError, OSError, subprocess.SubprocessError) as problem:
            print(f"      {CATALOG[wanted].tool} was not added: {problem} A run asks for it when it needs it.")
