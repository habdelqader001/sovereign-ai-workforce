"""Resource-aware model lifecycle: preflight, start, stop, switch.

One substantial model is resident at a time. A model can only be started if the
registry says its artifacts were approved, and only *approved* models serve jobs.
"""
from __future__ import annotations

import fcntl
import json
import os
import socket
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .. import db
from ..config import settings
from ..logging_utils import get_logger, log
from . import resources
from .client import InferenceClient
from .recipe import MAX_SOCKET_PATH, SOCKET_MOUNT, RuntimeSpec, runtime_from_recipe

logger = get_logger("inference.manager")
SERVE_STATES_EVAL = {"staged", "benchmarked", "awaiting_approval", "approved", "active"}
SERVE_STATES_PROD = {"approved", "active"}


class ManagerError(RuntimeError):
    pass


def _run(cmd: list[str], timeout: float = 60, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


class ModelManager:
    def __init__(self) -> None:
        self.cfg = settings()
        self.name = str(self.cfg.get("inference.container_name", "asaw-vllm"))
        self.client = InferenceClient()

    @contextmanager
    def _lock(self) -> Iterator[None]:
        path = self.cfg.var_dir / "model_manager.lock"
        with open(path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def busy(self) -> bool:
        """Is a start, a stop or a switch under way, in this process or another (scripts/start.sh, the CLI)?
        Asks without waiting, and changes nothing."""
        path = self.cfg.var_dir / "model_manager.lock"
        try:
            with open(path, "a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return True
                fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            return False
        return False

    # -- observation ---------------------------------------------------------
    def container(self) -> dict[str, Any] | None:
        res = _run(["docker", "inspect", self.name])
        if res.returncode != 0:
            return None
        try:
            info = json.loads(res.stdout)[0]
        except (ValueError, IndexError):
            return None
        return {
            "running": bool(info["State"].get("Running")), "status": info["State"].get("Status"),
            "started_at": info["State"].get("StartedAt"), "exit_code": info["State"].get("ExitCode"),
            "image": info["Config"].get("Image"), "image_id": info.get("Image"),
            "model": (info["Config"].get("Labels") or {}).get("asaw.model"),
            "network_mode": (info.get("HostConfig") or {}).get("NetworkMode"),
            "ipc_mode": (info.get("HostConfig") or {}).get("IpcMode"),
            "user": info["Config"].get("User") or "root",
        }

    def container_memory_gb(self) -> float | None:
        res = _run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self.name], timeout=20)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        used = res.stdout.split("/")[0].strip()
        for unit, mult in (("GiB", 1.0), ("MiB", 1 / 1024), ("KiB", 1 / 1024 ** 2)):
            if used.endswith(unit):
                try:
                    return float(used[: -len(unit)]) * mult
                except ValueError:
                    return None
        return None

    def status(self) -> dict[str, Any]:
        c = self.container()
        if c and c["running"]:
            self.claim_socket()                    # no-op unless a socket is waiting to be handed to this account
        healthy = self.client.health() if c and c["running"] else False
        served = [m.get("id") for m in self.client.models()] if healthy else []
        mem = resources.meminfo()
        pointer = db.kv_get("active_model")
        row = db.one("SELECT state FROM models WHERE model_id=?", [pointer]) if pointer else None
        return {
            "container": c, "healthy": healthy, "served_models": served,
            "active_model": pointer if row and row["state"] == "active" else None,
            "loaded_model": c["model"] if c and c["running"] else None,
            "memory": {k: round(v, 1) for k, v in mem.items()},
            "engine_memory_gb": self.container_memory_gb() if c and c["running"] else None,
            "disk_free_gb": round(resources.disk_free_gb(), 1),
            "gpu_power_w": resources.gpu_power_watts(),
            "endpoint": self.cfg.inference_endpoint,
        }

    def logs(self, tail: int = 80) -> str:
        res = _run(["docker", "logs", "--tail", str(tail), self.name], timeout=30)
        return (res.stdout + res.stderr)[-12000:]

    # -- preflight -----------------------------------------------------------
    def image_digest(self, image: str) -> str | None:
        res = _run(["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"])
        if res.returncode != 0:
            return None
        try:
            digests = json.loads(res.stdout)
        except ValueError:
            return None
        return digests[0].split("@")[-1] if digests else None

    # -- API socket (used when the container has no network) -----------------
    def socket_problems(self, spec: RuntimeSpec) -> list[str]:
        """Why the configured API socket cannot be used; an empty list means it can. Changes nothing."""
        if not spec.socket_path:
            return []
        path, problems = Path(spec.socket_path), []
        size = len(str(path).encode())
        if size > MAX_SOCKET_PATH:
            problems.append(f"the socket path is {size} bytes long and Unix sockets allow about {MAX_SOCKET_PATH}; "
                            "set a shorter inference.socket")
        folder = path.parent
        if folder.is_symlink():
            problems.append(f"the socket directory {folder} is a symbolic link; use a real directory")
        elif folder.exists() and folder.stat().st_uid != os.getuid():
            problems.append(f"the socket directory {folder} belongs to another account")
        return problems

    def prepare_socket(self, spec: RuntimeSpec) -> None:
        """Make the private directory the socket lives in, and clear a socket left by an earlier container
        (the server refuses to start if the path is taken)."""
        if not spec.socket_path:
            return
        path = Path(spec.socket_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)               # only this account may open the directory, whatever the socket's own mode
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def claim_socket(self) -> bool:
        """Hand the API socket to this account. The server creates it as root with no write access for
        anyone else, so until this is done the control plane cannot connect. True once the socket is ours."""
        path = self.cfg.inference_socket
        if not path:
            return False
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISSOCK(st.st_mode):
            return False
        if st.st_uid == os.getuid():
            if stat.S_IMODE(st.st_mode) != 0o600:  # created by a model that runs as this account: only the mode is left to set
                os.chmod(path, 0o600)
                log(logger, "socket_claimed", socket=str(path), by="mode only")
            return True
        code = "import os, sys; os.chown(sys.argv[1], int(sys.argv[2]), int(sys.argv[3])); os.chmod(sys.argv[1], 0o600)"
        res = _run(["docker", "exec", self.name, "python3", "-c", code, f"{SOCKET_MOUNT}/{path.name}",
                    str(os.getuid()), str(os.getgid())], timeout=30)
        if res.returncode != 0:
            log(logger, "socket_claim_failed", error=res.stderr.strip()[-200:])
            return False
        log(logger, "socket_claimed", socket=str(path))
        return True

    # -- home volume (used when the model runs as a non-root account) --------
    @staticmethod
    def seed_marker(spec: RuntimeSpec) -> str:
        """What a home volume must have been seeded from, and for whom, to be usable with this spec."""
        return f"{spec.image_digest or spec.image} {spec.user}"

    def home_volume_state(self, spec: RuntimeSpec) -> str:
        """'ready', 'missing', or 'stale' (seeded from another image, for another account, or incompletely)."""
        if _run(["docker", "volume", "inspect", spec.home_volume or ""]).returncode != 0:
            return "missing"
        got = _run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat",
                    "-v", f"{spec.home_volume}:/seed:ro", spec.image, "/seed/.asaw-seed"], timeout=180)
        return "ready" if got.returncode == 0 and got.stdout.strip() == self.seed_marker(spec) else "stale"

    def prepare_home(self, spec: RuntimeSpec) -> dict[str, Any] | None:
        """Give the non-root model account a home that holds the image's prebuilt caches.

        NVIDIA's image keeps those caches in root's home, which no other account can open. They are
        copied once, by a short-lived container with no network, into a volume owned by the model
        account; kernel autotune results from the earlier autotune volume are copied in as well. The
        volume is rebuilt when the image or the account changes."""
        if not (spec.user and spec.home_volume):
            return None
        state = self.home_volume_state(spec)
        if state == "ready":
            return {"home_volume": spec.home_volume, "seeded": False}
        if state == "stale":
            ours = _run(["docker", "volume", "inspect", spec.home_volume, "--format", '{{index .Labels "asaw.managed"}}'])
            if ours.stdout.strip() != "true":
                raise ManagerError(f"Docker volume '{spec.home_volume}' exists but was not created by this project; "
                                   "set another inference.home_volume")
            gone = _run(["docker", "volume", "rm", spec.home_volume], timeout=120)
            if gone.returncode != 0:
                raise ManagerError(f"cannot replace the outdated home volume: {gone.stderr.strip()[-300:]}")
        made = _run(["docker", "volume", "create", "--label", "asaw.managed=true", spec.home_volume])
        if made.returncode != 0:
            raise ManagerError(f"cannot create the home volume: {made.stderr.strip()[-300:]}")
        script = ('set -e; cp -a /root/.cache /seed/.cache; '
                  'if [ -d /old ] && [ -n "$(ls -A /old 2>/dev/null)" ]; then '
                  'mkdir -p /seed/.cache/vllm/flashinfer_autotune_cache; cp -a /old/. /seed/.cache/vllm/flashinfer_autotune_cache/; fi; '
                  'chown -R "$SEED_OWNER" /seed; chmod 700 /seed; printf "%s" "$SEED_MARKER" > /seed/.asaw-seed; '
                  'chown "$SEED_OWNER" /seed/.asaw-seed')
        cmd = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh",
               "-e", f"SEED_OWNER={spec.user}", "-e", f"SEED_MARKER={self.seed_marker(spec)}", "-v", f"{spec.home_volume}:/seed"]
        legacy = spec.legacy_cache_volume
        if legacy and _run(["docker", "volume", "inspect", legacy]).returncode == 0:
            cmd += ["-v", f"{legacy}:/old:ro"]
        started = time.monotonic()
        res = _run(cmd + [spec.image, "-c", script], timeout=1200)
        if res.returncode != 0:
            _run(["docker", "volume", "rm", spec.home_volume], timeout=120)
            raise ManagerError(f"cannot prepare the model account's home volume: {res.stderr.strip()[-400:]}")
        seconds = round(time.monotonic() - started, 1)
        log(logger, "home_volume_seeded", volume=spec.home_volume, owner=spec.user, replaced=state == "stale",
            autotune_results_copied=bool(legacy and "/old:ro" in " ".join(cmd)), seconds=seconds)
        return {"home_volume": spec.home_volume, "seeded": True, "replaced_outdated": state == "stale", "seconds": seconds}

    def image_env_problems(self, spec: RuntimeSpec) -> list[str]:
        """A non-root model cannot read root's home; report image variables that still point there."""
        if not spec.user:
            return []
        res = _run(["docker", "image", "inspect", spec.image, "--format", "{{json .Config.Env}}"])
        try:
            image_env = json.loads(res.stdout or "[]") or []
        except ValueError:
            return []
        problems = []
        for item in image_env:
            name, _, value = str(item).partition("=")
            if (value == "/root" or value.startswith("/root/")) and name not in spec.env:
                problems.append(f"the image sets {name}={value}, inside root's home, which the model account cannot read; "
                                "add it to HOME_ENV in inference/recipe.py")
        return problems

    def ensure_network(self, spec: RuntimeSpec) -> None:
        """Create the internal data-plane network if needed and refuse one that is not internal."""
        if not spec.network or spec.network == "none":
            return
        res = _run(["docker", "network", "inspect", spec.network, "--format", "{{.Internal}}"])
        if res.returncode != 0:
            cmd = ["docker", "network", "create", "--internal", "--label", "asaw.managed=true"]
            if spec.network_subnet:
                cmd += ["--subnet", spec.network_subnet]
            made = _run(cmd + [spec.network])
            if made.returncode != 0:
                raise ManagerError(f"cannot create the data-plane network: {made.stderr.strip()[-300:]}")
            log(logger, "network_created", network=spec.network, subnet=spec.network_subnet)
        elif res.stdout.strip() != "true":
            raise ManagerError(f"Docker network '{spec.network}' exists but is not internal; refusing to attach the model to it")

    def port_free(self, host: str, port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            return s.connect_ex((host, port)) != 0

    def weights_gb(self, spec: RuntimeSpec) -> float:
        return sum(resources.snapshot_size_gb(r["repo"], r.get("revision") or None) for r in spec.model_repos)

    def preflight(self, spec: RuntimeSpec) -> dict[str, Any]:
        problems: list[str] = []
        digest = self.image_digest(spec.image)
        if digest is None:
            problems.append(f"container image not present locally: {spec.image} (pulling needs approval)")
        elif spec.image_digest and digest != spec.image_digest:
            problems.append(f"image digest {digest} does not match the pinned {spec.image_digest}")
        for repo in spec.model_repos:
            have = resources.cached_revision(repo["repo"])
            if have is None:
                problems.append(f"model files not cached: {repo['repo']} (download needs approval)")
            elif repo.get("revision") and have != repo["revision"]:
                problems.append(f"{repo['repo']} cache is at {have[:12]}, expected pinned {repo['revision'][:12]}")
        current = self.container()
        ours_running = bool(current and current["running"])
        if not spec.network and not ours_running and not self.port_free(spec.host, spec.port):
            problems.append(f"port {spec.port} on {spec.host} is already in use by another process")
        problems += self.socket_problems(spec)
        if digest is not None:
            problems += self.image_env_problems(spec)
        free = resources.disk_free_gb()
        if free < float(self.cfg.get("disk.min_free_gb", 100)):
            problems.append(f"only {free:.0f} GiB disk free")
        resident = (self.container_memory_gb() or 0.0) if ours_running else 0.0
        estimate = resources.estimate_fit(self.weights_gb(spec), spec.gpu_memory_utilization,
                                          engine_currently_resident_gb=resident)
        if not estimate["fits"]:
            problems += [f"memory: {r}" for r in estimate["reasons"]]
        return {"ok": not problems, "problems": problems, "estimate": estimate, "image_digest": digest}

    # -- lifecycle -----------------------------------------------------------
    def _spec_for(self, model_id: str, purpose: str) -> RuntimeSpec:
        row = db.one("SELECT state, runtime FROM models WHERE model_id=?", [model_id])
        if not row:
            raise ManagerError(f"{model_id} is not in the registry")
        allowed = SERVE_STATES_PROD if purpose == "production" else SERVE_STATES_EVAL
        if row["state"] not in allowed:
            raise ManagerError(f"{model_id} is '{row['state']}'; it cannot be loaded for {purpose}. "
                               "Models move forward only through the approval state machine.")
        runtime = db.loads(row["runtime"])
        if not runtime:
            raise ManagerError(f"{model_id} has no runtime specification")
        full = db.one("SELECT revision FROM models WHERE model_id=?", [model_id])
        return self.spec_from_row(model_id, full["revision"], runtime)

    @staticmethod
    def spec_from_row(model_id: str, revision: str, runtime: dict[str, Any]) -> RuntimeSpec:
        """Pins (model revision, image digest, recipe) come from the registry; network, ports and
        cache settings come from the operator's current configuration."""
        recipe = runtime.get("pinned_recipe")
        if recipe:
            return runtime_from_recipe(recipe, model_id, revision, runtime.get("image_digest"),
                                       runtime.get("recipes_commit"), runtime.get("draft_revision"))
        return RuntimeSpec(**{k: v for k, v in runtime.items() if k in RuntimeSpec.model_fields})

    def stop(self, reason: str = "operator request") -> dict[str, Any]:
        with self._lock():
            return self._stop(reason)

    def _stop(self, reason: str) -> dict[str, Any]:
        c = self.container()
        if not c:
            return {"stopped": False, "note": "no managed inference container"}
        before = resources.meminfo().get("MemAvailable", 0.0)
        try:
            (self.cfg.logs_dir / f"vllm-last-{int(time.time())}.log").write_text(self.logs(400))
        except OSError:
            pass
        started = time.monotonic()
        _run(["docker", "stop", "--time", "30", self.name], timeout=90)
        _run(["docker", "rm", "-f", self.name], timeout=60)
        sock = self.cfg.inference_socket
        if sock:
            try:
                sock.unlink()                      # nothing listens on it any more
            except OSError:
                pass
        after = before
        for _ in range(30):
            time.sleep(1)
            after = resources.meminfo().get("MemAvailable", 0.0)
            if after - before > 1 or not c["running"]:
                break
        log(logger, "model_stopped", model=c.get("model"), reason=reason, freed_gb=round(after - before, 1))
        return {"stopped": True, "model": c.get("model"), "seconds": round(time.monotonic() - started, 1),
                "freed_gb": round(after - before, 1)}

    def start(self, model_id: str, purpose: str = "evaluation", wait: bool = True) -> dict[str, Any]:
        with self._lock():
            spec = self._spec_for(model_id, purpose)
            current = self.container()
            if current and current["running"]:
                if current.get("model") == model_id and self.client.health():
                    return {"started": False, "already_running": True, "model": model_id}
                if int(self.cfg.get("memory.max_resident_models", 1)) <= 1:
                    self._stop(f"switching to {model_id}")
            elif current:
                _run(["docker", "rm", "-f", self.name])
            pre = self.preflight(spec)
            if not pre["ok"]:
                raise ManagerError("preflight failed: " + "; ".join(pre["problems"]))
            env = dict(os.environ)
            env["VLLM_API_KEY"] = os.environ.get("ASAW_VLLM_API_KEY", "")
            if "VLLM_API_KEY" in spec.secret_env and not env["VLLM_API_KEY"]:
                raise ManagerError("ASAW_VLLM_API_KEY is not set; run scripts/bootstrap.sh")
            self.ensure_network(spec)
            self.prepare_socket(spec)
            home = self.prepare_home(spec)
            t0 = time.monotonic()
            res = _run(spec.docker_command(), timeout=120, env=env)
            if res.returncode != 0:
                raise ManagerError(f"docker run failed: {res.stderr.strip()[-600:]}")
            log(logger, "model_starting", model=model_id, purpose=purpose, image=spec.image,
                network=spec.network or "host", endpoint=self.cfg.inference_endpoint, runs_as=spec.user or "root",
                estimate=pre["estimate"])
            result: dict[str, Any] = {"started": True, "model": model_id, "purpose": purpose,
                                      "network": spec.network or "host", "endpoint": self.cfg.inference_endpoint,
                                      "runs_as": spec.user or "root", "home": home,
                                      "estimate": pre["estimate"], "container_id": res.stdout.strip()[:12]}
            if wait:
                result.update(self._wait_ready(spec, t0))
            db.kv_set("loaded_model", {"model_id": model_id, "purpose": purpose, "since": db.now(),
                                       "load_seconds": result.get("load_seconds")})
            return result

    def _wait_ready(self, spec: RuntimeSpec, t0: float) -> dict[str, Any]:
        deadline = t0 + float(self.cfg.get("inference.startup_timeout_s", 2400))
        peak_used = 0.0
        while time.monotonic() < deadline:
            c = self.container()
            if not c or not c["running"]:
                tail = self.logs(60)
                try:
                    (self.cfg.logs_dir / f"vllm-failed-{int(time.time())}.log").write_text(self.logs(600))
                except OSError:
                    pass
                raise ManagerError(f"inference container exited during startup (exit {c['exit_code'] if c else '?'}):\n{tail[-1500:]}")
            mem = resources.meminfo()
            peak_used = max(peak_used, mem.get("MemTotal", 0) - mem.get("MemAvailable", 0))
            if spec.socket_path:
                self.claim_socket()
            if self.client.health():
                load = round(time.monotonic() - t0, 1)
                log(logger, "model_ready", model=spec.model_id, load_seconds=load)
                return {"ready": True, "load_seconds": load, "peak_system_used_gb": round(peak_used, 1),
                        "served_models": [m.get("id") for m in self.client.models()]}
            time.sleep(5)
        raise ManagerError("inference server did not become healthy before the startup timeout")

    def switch(self, model_id: str, purpose: str = "evaluation") -> dict[str, Any]:
        """Unload whatever is resident, then load the requested model. Returns measured costs."""
        t0 = time.monotonic()
        with self._lock():
            unload = self._stop(f"switch to {model_id}")
        load = self.start(model_id, purpose=purpose, wait=True)
        return {"switched_to": model_id, "unload": unload, "load": load,
                "switch_seconds": round(time.monotonic() - t0, 1)}
