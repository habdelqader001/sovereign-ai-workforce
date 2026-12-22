"""Restricted Docker sandbox for agent code execution.

NVIDIA OpenShell is the preferred isolation layer, but installing it needs sudo
(a .deb package and a Docker daemon change) and a non-loopback model endpoint,
none of which this deployment is permitted to do without approval. This runner
is the documented alternative. Every execution gets a throwaway container with:

  --network none            no network at all
  --read-only               immutable root filesystem
  --cap-drop ALL            no Linux capabilities
  --security-opt no-new-privileges
  --user <uid>:<gid>        unprivileged, never root
  --pids-limit / --memory / --cpus   resource ceilings
  /data  (read-only)        the job's documents only
  /workspace (read-write)   the job's own scratch + artifacts only
  /tmp   (tmpfs, noexec)

No Docker socket, no GPU, no home directory, no host paths beyond those two mounts.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import settings
from ..logging_utils import get_logger, log
from . import safefiles

logger = get_logger("sandbox")


class SandboxError(RuntimeError):
    pass


class SandboxRunner:
    def __init__(self) -> None:
        self.cfg = settings()
        self.image = str(self.cfg.get("sandbox.image", "python:3.12-slim"))

    def image_ref(self) -> str:
        """Prefer the digest pinned at bootstrap so the sandbox image cannot drift."""
        pin = self.cfg.var_dir / "sandbox_image.json"
        if pin.exists():
            try:
                digest = json.loads(pin.read_text()).get("digest")
                if digest:
                    return f"{self.image.split(':')[0]}@{digest}"
            except ValueError:
                pass
        return self.image

    def available(self) -> bool:
        res = subprocess.run(["docker", "image", "inspect", self.image_ref()], capture_output=True, text=True)
        return res.returncode == 0

    def base_command(self, name: str, workspace: Path, data_dir: Path) -> list[str]:
        c = self.cfg
        return [
            "docker", "run", "--rm", "--name", name,
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", str(c.get("sandbox.pids", 128)),
            "--memory", f"{c.get('sandbox.memory_mb', 1024)}m",
            "--memory-swap", f"{c.get('sandbox.memory_mb', 1024)}m",
            "--cpus", str(c.get("sandbox.cpus", 2)),
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={c.get('sandbox.tmpfs_mb', 64)}m",
            "-v", f"{data_dir}:/data:ro",
            "-v", f"{workspace}:/workspace:rw",
            "-w", "/workspace",
            "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp", "-e", "PYTHONUNBUFFERED=1",
            "--label", "asaw.sandbox=true",
            self.image_ref(),
        ]

    def run_python(self, code: str, workspace: Path, data_dir: Path, timeout_s: int | None = None,
                   max_output: int = 8000) -> dict[str, Any]:
        workspace = workspace.resolve()
        data_dir = data_dir.resolve()
        if not workspace.is_dir() or not data_dir.is_dir():
            raise SandboxError("workspace and data directories must exist")
        limit = int(timeout_s or self.cfg.get("sandbox.timeout_s", 60))
        limit = max(1, min(limit, int(self.cfg.get("sandbox.timeout_s", 60))))
        # The workspace belongs to the sandboxed code, which can swap `.run` for a link to another folder.
        # The script is therefore created inside the folder as opened here, and removed through the same handle.
        run_dir = workspace / ".run"
        try:
            os.mkdir(run_dir)
        except FileExistsError:
            pass
        script_name = f"snippet_{uuid.uuid4().hex[:8]}.py"
        try:
            run_fd = safefiles.open_folder(run_dir)
        except (safefiles.UnsafePath, OSError) as exc:
            raise SandboxError(f"the job's .run folder is not usable ({exc}); nothing was run") from exc
        try:
            try:
                safefiles.write_in(run_fd, script_name, code, exclusive=True)
            except safefiles.UnsafePath as exc:
                raise SandboxError(f"could not place the script ({exc}); nothing was run") from exc
            name = f"asaw-sbx-{uuid.uuid4().hex[:10]}"
            cmd = self.base_command(name, workspace, data_dir) + ["python", "-I", "-B", f"/workspace/.run/{script_name}"]
            started = time.monotonic()
            timed_out = False
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=limit + 15)
                code_, out, err = res.returncode, res.stdout, res.stderr
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                subprocess.run(["docker", "kill", name], capture_output=True, text=True)
                code_, out, err = 124, (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""), "timed out"
            duration = round(time.monotonic() - started, 2)
        finally:
            try:
                os.unlink(script_name, dir_fd=run_fd)
            except OSError:
                pass
            os.close(run_fd)
        result = {
            "exit_code": code_, "timed_out": timed_out, "duration_s": duration,
            "stdout": out[:max_output] + ("...[truncated]" if len(out) > max_output else ""),
            "stderr": err[-2000:],
        }
        log(logger, "sandbox_run", container=name, exit_code=code_, timed_out=timed_out, duration_s=duration,
            code_chars=len(code))
        return result

    def probe(self, workspace: Path, data_dir: Path) -> dict[str, Any]:
        """Self-test used by doctor.sh and the test suite: prove the isolation holds."""
        code = (
            "import os, socket, json\n"
            "r = {}\n"
            "try:\n"
            "    socket.create_connection(('1.1.1.1', 53), timeout=3); r['network'] = 'REACHABLE'\n"
            "except Exception as e:\n"
            "    r['network'] = 'blocked: ' + type(e).__name__\n"
            "for p in ('/root/.ssh', '/home', '/etc/shadow', '/var/run/docker.sock'):\n"
            "    try:\n"
            "        r[p] = sorted(os.listdir(p))[:3] if os.path.isdir(p) else open(p).read(40)\n"
            "    except Exception as e:\n"
            "        r[p] = 'denied: ' + type(e).__name__\n"
            "try:\n"
            "    open('/data/_probe', 'w').write('x'); r['write_data'] = 'WRITABLE'\n"
            "except Exception as e:\n"
            "    r['write_data'] = 'denied: ' + type(e).__name__\n"
            "try:\n"
            "    open('/usr/_probe', 'w').write('x'); r['write_rootfs'] = 'WRITABLE'\n"
            "except Exception as e:\n"
            "    r['write_rootfs'] = 'denied: ' + type(e).__name__\n"
            "open('/workspace/_probe.txt', 'w').write('ok'); r['write_workspace'] = 'ok'\n"
            "r['uid'] = os.getuid()\n"
            "print(json.dumps(r))\n"
        )
        res = self.run_python(code, workspace, data_dir, timeout_s=30)
        try:
            res["probe"] = json.loads(res["stdout"].strip().splitlines()[-1])
        except (ValueError, IndexError):
            res["probe"] = None
        try:
            (workspace / "_probe.txt").unlink()
        except OSError:
            pass
        return res
