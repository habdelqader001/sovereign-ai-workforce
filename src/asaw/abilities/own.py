"""Tools a run writes for itself.

They exist in one place: a container of that run, made when a person has allowed the first tool. It is boxed in like the
sandbox (no network, no capabilities, never root, the documents read-only) and stays with the run, stopped, when the run
has ended. Deleting the run removes the container with everything in it. No other run ever sees such a tool.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from .. import db
from ..logging_utils import get_logger, log
from ..sandbox.runner import SandboxRunner
from . import setup

logger = get_logger("abilities.own")
NAME = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
FOLDER = "/tools"
LABEL = "asaw.run"


def container(job_id: str) -> str:
    return "asaw-run-" + job_id


def _docker(args: list[str], timeout: float = 60, **more: Any) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, **more)


class OwnTools:
    def __init__(self, job_id: str, sandbox: SandboxRunner, workspace: Path, data_dir: Path):
        self.job_id, self.sandbox, self.workspace, self.data_dir = job_id, sandbox, workspace, data_dir
        self.name = container(job_id)
        self.code: dict[str, str] = {}               # while the run works: to carry the tools into a renewed container
        self.running = False

    def start(self) -> None:
        from ..ingest.toolbox import _home_label
        _docker(["rm", "-f", "-v", self.name])
        cmd = self.sandbox.box(self.name, self.workspace, self.data_dir, keep=True, more=[
            "--init", "--mount", f"type=volume,dst={FOLDER}", "--label", f"{LABEL}={self.job_id}", "--label", _home_label()]) + ["sleep", "infinity"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode == 0:                      # the folder belongs to root when it is made; the run works under an ordinary account
            res = _docker(["exec", "-u", "0", self.name, "chmod", "1777", FOLDER])
        if res.returncode != 0:
            _docker(["rm", "-f", "-v", self.name])
            raise RuntimeError("the run's own container did not start: " + res.stderr.strip()[-300:])
        self.running = True

    def put(self, name: str, code: str) -> None:
        if not NAME.fullmatch(name):
            raise ValueError("a tool's name is 2 to 31 small letters, digits and underscores, and begins with a letter")
        if not self.running:
            self.start()
        res = _docker(["exec", "-i", self.name, "sh", "-c", f"cat > {FOLDER}/{name}.py"], input=code)
        if res.returncode != 0:
            raise RuntimeError("the tool could not be saved: " + res.stderr.strip()[-300:])
        self.code[name] = code

    def renew(self) -> None:
        """After an ability was added: the same tools in a container of the new sandbox image."""
        if self.running:
            self.start()
            for name, code in list(self.code.items()):
                self.put(name, code)

    def stop(self) -> None:
        if self.running:
            self.running = False
            try:
                _docker(["stop", "-t", "1", self.name])
            except (OSError, subprocess.SubprocessError):
                pass


def wipe(job_id: str) -> bool:
    """Remove a run's own container and its volume. True when nothing of it is left."""
    try:
        _docker(["rm", "-f", "-v", container(job_id)])
        left = _docker(["ps", "-a", "-q", "--filter", f"label={LABEL}={job_id}"], 20)
        gone = left.returncode == 0 and not left.stdout.strip()
        if gone:
            setup.sweep()
        return gone
    except FileNotFoundError:
        return True                                  # no Docker on this machine: there never was a container
    except (OSError, subprocess.SubprocessError):
        return False


def tidy() -> int:
    """When the app starts: containers whose run is gone are removed, those of a run that was cut off are stopped."""
    from ..ingest.toolbox import _home_label
    done = 0
    try:
        found = _docker(["ps", "-a", "--filter", f"label={LABEL}", "--filter", "label=" + _home_label(), "--format", "{{.Label \"" + LABEL + "\"}} {{.State}}"], 20)
        for line in found.stdout.splitlines() if found.returncode == 0 else []:
            job_id, _, state = line.partition(" ")
            row = db.one("SELECT status FROM jobs WHERE id=?", [job_id])
            if row is None:
                done += wipe(job_id)
            elif state == "running" and row["status"] != "running":
                _docker(["stop", "-t", "1", container(job_id)])
                done += 1
    except (OSError, subprocess.SubprocessError):
        pass
    if done:
        log(logger, "run_containers_tidied", count=done)
    return done
