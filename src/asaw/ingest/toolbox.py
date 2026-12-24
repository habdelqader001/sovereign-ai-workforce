"""The parser sandbox: where the code in `box/` runs.

Reading a file someone uploaded means running parsers (poppler, LibreOffice, an imaging library, ZIP
and XML readers) over bytes nobody here wrote. A flaw in one of them must not become a way into this
machine, so they run in a throwaway container:

  --network none            no network at all
  --read-only               immutable root file system
  --cap-drop ALL, no-new-privileges, --user <uid>:<gid>   unprivileged, never root
  --pids-limit / --memory / --cpus                        resource ceilings
  /usr (read-only)          this machine's installed programs: the parsers themselves
  /opt/box (read-only)      the code in box/
  /in  (read-only)          the job's documents
  /out (read-write)         the folder the results are written to: for a document that needs a real
                            parser, a folder of its own that no other document's sandbox ever sees
  /tmp (tmpfs)

No home directory, no Docker socket, no project files, no keys. The request reaches the sandbox on its
standard input and its answers come back on its standard output; nothing is exchanged through files
that the parsers could replace. The image is the one the code sandbox
already pins; it only provides an empty root file system, because the programs come from /usr.

Where Docker or that image is missing, the same code runs as a plain child process with a small fixed
environment ("process" isolation). `ingest.isolation` in config/settings.yaml chooses: auto (container
when available), container (refuse otherwise) or process.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..abilities import setup as abilities
from ..config import settings
from ..logging_utils import get_logger, log
from ..sandbox.runner import SandboxRunner

logger = get_logger("ingest.toolbox")
BOX_DIR = Path(__file__).resolve().parent / "box"
HOST_MOUNTS = ("/etc/fonts", "/etc/libreoffice", "/var/lib/libreoffice")
_probe_cache: dict[str, Any] = {}
_probe_lock = threading.Lock()


class ToolboxError(RuntimeError):
    pass


class Cancelled(Exception):
    pass


class BoxPath:
    """A path as the sandbox will see it: inside the documents folder ("in") or the output folder ("out")."""

    def __init__(self, root: str, rel: str = "") -> None:
        assert root in ("in", "out")
        self.root, self.rel = root, rel


def isolation() -> str:
    """"container" or "process", as configured and as this machine allows."""
    cfg = settings()
    want = str(cfg.get("ingest.isolation", "auto")).lower()
    if want == "process":
        return "process"
    if shutil.which("docker") and os.path.isdir("/usr") and SandboxRunner().available(base=True):
        return "container"
    if want == "container":
        raise ToolboxError("ingest.isolation is 'container', but Docker or the sandbox image is not available")
    return "process"


def video_ready() -> bool:
    """Can a video be opened here: with the added tool, or, without containers, with a program of this machine."""
    if isolation() == "container":
        return "video" in abilities.installed()
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _python() -> str:
    """The interpreter for process isolation: the system one when there is one (it may have an imaging library)."""
    wanted = str(settings().get("ingest.python", "auto"))
    if wanted != "auto":
        return wanted
    return "/usr/bin/python3" if os.access("/usr/bin/python3", os.X_OK) else sys.executable


def _home_label() -> str:
    """Tells the parser containers of this deployment's jobs from those of another copy on the same machine
    (a test copy, a second installation): the label names the folder the jobs live in."""
    return "asaw.home=" + hashlib.sha256(str(settings().var_dir.resolve()).encode("utf-8", "replace")).hexdigest()[:16]


def _container(name: str, in_dir: Path | None, out_dir: Path | None, argv: list[str], image: str | None = None) -> list[str]:
    """With `image` the programs come from that image and not from this machine's /usr (the video tool)."""
    cfg = settings()
    memory = int(cfg.get("ingest.sandbox.memory_mb", 4096))
    cmd = ["docker", "run", "--rm", "-i", "--name", name, "--network", "none", "--read-only", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--pids-limit", str(cfg.get("ingest.sandbox.pids", 512)),
           "--memory", f"{memory}m", "--memory-swap", f"{memory}m", "--cpus", str(cfg.get("ingest.video.cpus", 8) if image else cfg.get("ingest.sandbox.cpus", 4)),
           "--user", f"{os.getuid()}:{os.getgid()}",
           "--tmpfs", f"/tmp:rw,nosuid,nodev,size={int(cfg.get('ingest.sandbox.tmpfs_mb', 1024))}m",
           "-v", f"{BOX_DIR}:/opt/box:ro", *(() if image else ("-v", "/usr:/usr:ro"))]
    for path in HOST_MOUNTS:
        if os.path.isdir(path) and not image:
            cmd += ["-v", f"{path}:{path}:ro"]
    if in_dir is not None:
        cmd += ["-v", f"{in_dir}:/in:ro"]
    if out_dir is not None:
        cmd += ["-v", f"{out_dir}:/out:rw"]
    cmd += ["-w", "/out" if out_dir is not None else "/tmp", "-e", "HOME=/tmp", "-e", "TMPDIR=/tmp", "-e", "LANG=C.UTF-8",
            "-e", "PYTHONDONTWRITEBYTECODE=1", "--label", "asaw.ingest=true", "--label", _home_label(), image or SandboxRunner().base_ref(),
            "python3" if image else "/usr/bin/python3", "-I", "-B", "/opt/box/main.py"] + argv
    return cmd


def _process_env() -> dict[str, str]:
    tmp = tempfile.gettempdir()
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": tmp, "TMPDIR": tmp,
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}


MAX_LINE = 1 << 20


def run(command: str, request: dict[str, Any] | None, in_dir: Path | None, out_dir: Path | None, timeout: float,
        on_line: Callable[[dict[str, Any]], None] | None = None, cancel: Callable[[], bool] | None = None,
        max_lines: int = 200, min_free_bytes: int | None = None, video: bool = False) -> dict[str, Any]:
    """Run one command of box/main.py. A BoxPath in `request` becomes the path at which the sandbox sees that
    file. Returns {"lines": [...], "code", "stderr", "mode"}.

    The request goes to the sandbox on its standard input: nothing is written into a folder the parsers can
    write to. What the sandbox prints is JSON, one object per line; anything else is dropped, a line of more
    than a megabyte is dropped, and a sandbox that prints more than `max_lines` lines is stopped. With
    `min_free_bytes` it is also stopped when the disk has less than that left. Raises Cancelled when
    `cancel()` turns true, ToolboxError when the sandbox cannot be started or had to be stopped. With `video` it
    runs where the video tool is: in the sandbox image with the added abilities.
    """
    mode = isolation()
    image = None
    if video and mode == "container":
        image = abilities.image() if "video" in abilities.installed() else None
        if image is None:
            raise ToolboxError("the video tool is not installed on this Spark")
    # The output folder becomes writable for the parsers. Inside a job it lies under a folder an earlier
    # parser run could write to, so it must be a real folder, never a link that run left in its place.
    for folder in (out_dir, in_dir):
        if folder is not None and os.path.islink(folder):
            raise ToolboxError(f"{Path(folder).name} is a link, not a folder; the parsers were not started")
    in_dir = in_dir.resolve() if in_dir is not None else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dir = out_dir.resolve()
    roots = {"in": "/in" if mode == "container" else str(in_dir or ""), "out": "/out" if mode == "container" else str(out_dir or "")}

    def place(value: Any) -> Any:
        if isinstance(value, BoxPath):
            return roots[value.root] + ("/" + value.rel if value.rel else "")
        if isinstance(value, dict):
            return {k: place(v) for k, v in value.items()}
        if isinstance(value, list):
            return [place(v) for v in value]
        return value

    payload = json.dumps(place(request), ensure_ascii=True).encode("ascii") if request is not None else b""
    name = f"asaw-ing-{uuid.uuid4().hex[:10]}"
    if mode == "container":
        cmd = _container(name, in_dir, out_dir, [command], image)
        env = None
    else:
        cmd = [_python(), "-I", "-B", str(BOX_DIR / "main.py"), command]
        env = _process_env()
    lines: list[dict[str, Any]] = []
    with tempfile.TemporaryFile() as err:
        try:
            child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, env=env,
                                     start_new_session=True)
        except OSError as exc:
            raise ToolboxError(f"the parser sandbox could not be started ({exc})") from exc
        box: queue.Queue = queue.Queue(maxsize=512)                 # a full queue makes the sandbox wait: nothing piles up here

        def feed() -> None:
            try:
                assert child.stdin is not None
                child.stdin.write(payload)
                child.stdin.close()
            except (OSError, ValueError):
                pass

        def pump() -> None:
            assert child.stdout is not None
            while True:
                raw = child.stdout.readline(MAX_LINE + 1)
                if not raw:
                    break
                if len(raw) > MAX_LINE and not raw.endswith(b"\n"):   # a line without end: let it pass by unread
                    while True:
                        more = child.stdout.readline(MAX_LINE)
                        if not more or more.endswith(b"\n"):
                            break
                    raw = b"{}\n"
                box.put(raw)
            box.put(None)

        threading.Thread(target=feed, daemon=True, name="ingest-feed").start()
        threading.Thread(target=pump, daemon=True, name="ingest-pump").start()
        deadline = time.monotonic() + timeout
        seen, checked, why = 0, 0.0, None
        try:
            while True:
                try:
                    raw = box.get(timeout=0.5)
                except queue.Empty:
                    raw = b""
                if raw is None:
                    break
                if raw:
                    seen += 1
                    if seen > max_lines:
                        why = "flood"
                        break
                    try:
                        line = json.loads(raw)
                    except (ValueError, RecursionError):
                        line = None
                    if isinstance(line, dict) and line:
                        lines.append(line)
                        if on_line is not None:
                            on_line(line)
                now = time.monotonic()
                if cancel is not None and cancel():
                    why = "cancelled"
                    break
                if now > deadline:
                    why = "timeout"
                    break
                if min_free_bytes and now - checked > 2.0:
                    checked = now
                    if shutil.disk_usage(out_dir or in_dir or tempfile.gettempdir()).free < min_free_bytes:
                        why = "disk"
                        break
        finally:
            if child.poll() is None:
                if mode == "container":
                    subprocess.run(["docker", "kill", name], capture_output=True, text=True)
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        err.seek(0, os.SEEK_END)
        err.seek(max(0, err.tell() - 3000))
        stderr = err.read().decode("utf-8", "replace")
    if why == "cancelled":
        raise Cancelled()
    if why == "timeout":
        raise ToolboxError(f"the parser sandbox did not finish within {int(timeout)} s and was stopped")
    if why == "flood":
        raise ToolboxError("the parser sandbox printed far more than it could have had to say and was stopped")
    if why == "disk":
        raise ToolboxError("the parser sandbox was stopped because the disk was running full (uploads.keep_free_gb)")
    if child.returncode not in (0, None) and not lines:
        tail = stderr.strip().splitlines()[-1][:300] if stderr.strip() else f"exit code {child.returncode}"
        raise ToolboxError(f"the parser sandbox failed ({tail})")
    log(logger, "toolbox_run", command=command, mode=mode, exit_code=child.returncode, lines=len(lines))
    return {"lines": lines, "code": child.returncode, "stderr": stderr, "mode": mode}


def leftover_containers(kind: str = "asaw.ingest") -> list[str]:
    """Parser containers (or, as `kind` "asaw.desktop", desktops) of this deployment that are still there (after an API restart in the middle of a job).
    They are stopped. Another copy of the system on the same machine has its own and keeps them."""
    if not shutil.which("docker"):
        return []
    try:                                                             # a Docker that does not answer must not hold up the API's start
        found = subprocess.run(["docker", "ps", "-q", "--filter", f"label={kind}=true", "--filter", "label=" + _home_label()],
                               capture_output=True, text=True, timeout=20)
        ids = found.stdout.split() if found.returncode == 0 else []
        if ids:
            subprocess.run(["docker", "kill"] + ids, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return ids


def probe(refresh: bool = False) -> dict[str, Any]:
    """What the sandbox finds installed: PDF reader, office converter, imaging library, OCR engine. Cached."""
    with _probe_lock:
        # Only an answer that was actually kept counts. time.monotonic() counts from the machine's start, so a
        # default of 0 would look recent for ten minutes after a restart.
        fresh = "facts" in _probe_cache and _probe_cache["at"] > time.monotonic() - 600
        if fresh and not refresh:
            return dict(_probe_cache["facts"])
        facts: dict[str, Any] = {"isolation": None, "pdf": None, "pdf_pictures": False, "office": None, "imaging": None,
                                 "ocr": None, "ocr_languages": []}
        try:
            res = run("probe", None, None, None, timeout=90)
            if res["lines"]:
                facts.update({k: v for k, v in res["lines"][-1].items() if k in facts or k in ("python", "version")})
            facts["isolation"] = res["mode"]
        except (ToolboxError, Cancelled) as exc:
            facts["error"] = str(exc)
        _probe_cache.update(at=time.monotonic(), facts=facts)
        return dict(facts)
