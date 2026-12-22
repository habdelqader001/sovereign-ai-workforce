"""Convert an NVIDIA recipe into a concrete, auditable runtime specification.

The recipe is kept verbatim except for a short list of deliberate, logged
deviations (no network, detached container, offline model cache, API key).
"""
from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any

from pydantic import BaseModel, Field

from ..config import settings

SOCKET_MOUNT = "/run/asaw"       # where the host's socket directory appears inside the container
MAX_SOCKET_PATH = 100            # Unix socket paths are limited to 107 bytes; leave some margin
MODEL_HOME = "/home/model"       # home of the non-root account the model runs as, inside the container
# Variables NVIDIA's image points into root's home; a non-root account needs them pointed at its own.
HOME_ENV = {"TIKTOKEN_CACHE_DIR": ".cache/tiktoken_cache", "TIKTOKEN_RS_CACHE_DIR": ".cache/tiktoken_cache"}


def run_as_user(cfg: Any = None) -> str | None:
    """The uid:gid the model runs as inside its container, or None for the image's default (root)."""
    raw = str((cfg or settings()).get("inference.user") or "").strip().lower()
    if not raw:
        return None
    if raw == "operator":
        uid, gid = os.getuid(), os.getgid()
    elif re.fullmatch(r"\d+:\d+", raw):
        uid, gid = (int(part) for part in raw.split(":"))
    else:
        raise ValueError("inference.user must be 'operator', a numeric 'uid:gid', or empty for the image's default")
    if uid == 0:
        raise ValueError("inference.user resolves to root; leave it empty to use the image's default account instead")
    return f"{uid}:{gid}"


class RuntimeSpec(BaseModel):
    kind: str = "vllm-container"
    model_id: str
    image: str
    image_digest: str | None = None
    container_name: str
    network: str | None = None           # "none", the name of an internal Docker network, or None (host loopback)
    network_subnet: str | None = None
    socket_path: str | None = None       # host path of the API's Unix socket when network is "none"
    socket_in_container: str | None = None
    ipc: str | None = None               # "private" or "host" when the operator's settings override the recipe
    user: str | None = None              # uid:gid inside the container; None = the image's default (root)
    home_volume: str | None = None       # Docker volume that is that account's home, seeded from the image's caches
    home_in_container: str | None = None
    legacy_cache_volume: str | None = None   # earlier autotune volume whose results are copied in when seeding
    docker_args: list[str] = Field(default_factory=list)
    entrypoint: str = "vllm"
    command: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)       # non-secret environment
    secret_env: list[str] = Field(default_factory=list)     # names resolved from the process env at start
    host: str = "127.0.0.1"
    port: int = 8000
    served_model_name: str = ""
    model_repos: list[dict[str, str]] = Field(default_factory=list)
    gpu_memory_utilization: float | None = None
    max_model_len: int | None = None
    deviations: list[dict[str, str]] = Field(default_factory=list)
    recipe_id: str | None = None
    recipes_commit: str | None = None

    def docker_command(self, secrets: dict[str, str] | None = None) -> list[str]:
        cmd = ["docker", "run", "-d", "--name", self.container_name, *self.docker_args]
        for k, v in self.env.items():
            cmd += ["-e", f"{k}={v}"]
        for name in self.secret_env:
            cmd += ["-e", name]                       # value inherited from our environment, not argv
        cmd += ["--entrypoint", self.entrypoint, self.image, *self.command]
        return cmd

    def printable(self) -> str:
        return " ".join(shlex.quote(c) for c in self.docker_command())


def _tokens(command: str) -> list[str]:
    return shlex.split(command.replace("\\\n", " "))


def runtime_from_recipe(recipe: dict[str, Any], model_id: str, model_revision: str,
                        image_digest: str | None = None, recipes_commit: str | None = None,
                        draft_revision: str | None = None) -> RuntimeSpec:
    cfg = settings()
    rt, serve = recipe.get("runtime") or {}, recipe.get("serve") or {}
    image = rt.get("image")
    if not image:
        raise ValueError("recipe has no container image")
    host = str(cfg.get("inference.host", "127.0.0.1"))
    port = int(cfg.get("inference.port", 8000))
    sock = cfg.inference_socket                   # set only when the container gets no network at all
    network = "none" if sock else (cfg.inference_network or None)
    sock_inside = f"{SOCKET_MOUNT}/{sock.name}" if sock else None
    bind = "0.0.0.0" if network else host        # inside an isolated network namespace, or loopback on the host
    ipc = str(cfg.get("inference.ipc") or "").strip().lower()     # "" keeps whatever the recipe says
    if ipc not in ("", "private", "host"):
        raise ValueError(f"inference.ipc must be 'private' or 'host', not '{ipc}'")
    user = run_as_user(cfg)                        # None = root, as the image and the recipe have it
    home_volume = str(cfg.get("inference.home_volume") or "asaw-engine-home") if user else None
    deviations: list[dict[str, str]] = []

    def ipc_args(recipe_value: str) -> list[str]:
        if ipc and ipc != recipe_value:
            deviations.append({"item": "--ipc", "recipe": recipe_value, "used": ipc,
                               "reason": "with the host's IPC namespace the container can read and write this machine's /dev/shm "
                                         "and see its System V shared memory; a private namespace keeps both apart, and the "
                                         "container's own shared memory is sized by --shm-size"
                               if ipc == "private" else "the operator's settings ask for the host's IPC namespace"})
        return ["--ipc", ipc or recipe_value]

    def network_args(recipe_value: str) -> list[str]:
        if sock:
            deviations.append({"item": "--network", "recipe": recipe_value, "used": "none",
                               "reason": "the container's only interface is its own loopback: it cannot reach the LAN, the "
                                         "internet or any service on this machine, and nothing can reach it over a network. "
                                         "Host networking exposed the engine's internal ports on the LAN address; an internal "
                                         "Docker network still let the container reach services on this machine that listen "
                                         "on all interfaces"})
            deviations.append({"item": "-v socket directory", "recipe": "(not in the recipe)", "used": f"{sock.parent}:{SOCKET_MOUNT}",
                               "reason": "holds the API's Unix socket and nothing else; the directory is mode 700, so only the "
                                         "operator account can open it. It is the one writable host path the container is given"})
            return ["--network", "none", "-v", f"{sock.parent}:{SOCKET_MOUNT}"]
        deviations.append({"item": "--network", "recipe": recipe_value, "used": f"{network} (internal) --ip {host}",
                           "reason": "host networking exposed the engine's internal ports on the LAN address; the internal "
                                     "network has no route to the LAN or the internet, so the model cannot be reached from the LAN "
                                     "and cannot reach the internet. It can still reach services on this machine that listen on "
                                     "all interfaces, through the bridge address"})
        return ["--network", str(network), "--ip", host]

    # --- docker run arguments ----------------------------------------------
    docker_args: list[str] = []
    toks = _tokens(rt.get("setup_command", ""))
    i = toks.index("run") + 1 if "run" in toks else 0
    cache = str(cfg.hf_cache)
    readonly = bool(cfg.get("inference.hf_cache_readonly", True))
    while i < len(toks):
        tok = toks[i]
        if tok == image:
            break
        if tok in ("--rm", "-it", "-i", "-t", "-ti", "-d"):
            deviations.append({"item": tok, "recipe": tok, "used": "-d --name", "reason": "run detached under a managed name so it can be health-checked, stopped and rolled back"})
        elif tok == "--entrypoint":
            deviations.append({"item": "--entrypoint", "recipe": toks[i + 1], "used": "vllm", "reason": "launch the server directly, as the NVIDIA playbook's saved-script step describes"})
            i += 1
        elif tok == "-e" and i + 1 < len(toks):
            name = toks[i + 1].split("=")[0]
            if "$" in toks[i + 1] or name == "HF_TOKEN":
                deviations.append({"item": f"-e {name}", "recipe": toks[i + 1], "used": "(omitted)", "reason": "checkpoint is not gated; no Hugging Face token is given to the container"})
            else:
                docker_args += ["-e", toks[i + 1]]
            i += 1
        elif tok == "-v" and i + 1 < len(toks):
            src, _, dst = toks[i + 1].partition(":")
            if "huggingface" in src:
                target = dst.split(":")[0]
                if user and target.startswith("/root/"):
                    target = MODEL_HOME + target[len("/root"):]          # root's home is closed to the model account
                mount = f"{cache}:{target}" + (":ro" if readonly else "")
                docker_args += ["-v", mount]
                if readonly or user:
                    why = ["model cache mounted read-only; weights are pre-downloaded and pinned"] if readonly else []
                    why += ["mounted under the model account's home instead of root's"] if user else []
                    deviations.append({"item": "-v huggingface cache", "recipe": toks[i + 1], "used": mount, "reason": "; ".join(why)})
            else:
                docker_args += ["-v", toks[i + 1].replace("~", str(cfg.hf_cache.parent.parent))]
            i += 1
        elif tok in ("--network", "--net") and i + 1 < len(toks) and network:
            docker_args += network_args(toks[i + 1])
            i += 1
        elif tok.startswith(("--network=", "--net=")) and network:
            docker_args += network_args(tok.split("=", 1)[1])
        elif tok == "--ipc" and i + 1 < len(toks):
            docker_args += ipc_args(toks[i + 1])
            i += 1
        elif tok.startswith("--ipc="):
            docker_args += ipc_args(tok.split("=", 1)[1])
        elif tok.startswith("--") and "=" not in tok and i + 1 < len(toks) and not toks[i + 1].startswith("-"):
            docker_args += [tok, toks[i + 1]]
            i += 1
        else:
            docker_args.append(tok)
        i += 1
    if network and "--network" not in docker_args:
        docker_args += network_args("(Docker's default bridge)")      # a recipe that names no network still gets ours
    if ipc and "--ipc" not in docker_args:
        docker_args += ipc_args("(Docker's default)")
    if ipc == "private" and not any(a == "--shm-size" or a.startswith("--shm-size=") for a in docker_args):
        shm = str(cfg.get("inference.shm_size") or "16g")
        docker_args.append(f"--shm-size={shm}")                       # Docker's default of 64 MB is too small for the engine
        deviations.append({"item": "--shm-size", "recipe": "(not set)", "used": shm,
                           "reason": "a private IPC namespace gets its own /dev/shm, which the engine's processes share"})
    volume = cfg.get("inference.engine_cache_volume")
    if user:
        docker_args += ["--user", user, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                        "-v", f"{home_volume}:{MODEL_HOME}", "--workdir", MODEL_HOME]
        deviations.append({"item": "--user", "recipe": "(the image's default account: root)", "used": user,
                           "reason": "the model does not run as root, so a fault in the engine does not hold root's rights "
                                     "inside the container or over the files it is given"})
        deviations.append({"item": "--cap-drop / --security-opt", "recipe": "(Docker's default capabilities)",
                           "used": "--cap-drop ALL --security-opt no-new-privileges",
                           "reason": "nothing in the container can regain privileges, for example through the image's setuid programs"})
        deviations.append({"item": "-v home volume", "recipe": "(caches inside the image, in root's home)",
                           "used": f"{home_volume}:{MODEL_HOME} (working directory and HOME)",
                           "reason": "root's home is closed to other accounts, so the image's prebuilt caches are copied once into "
                                     "this volume, which is the model account's home. It also keeps kernel autotune results "
                                     "between starts, which the separate autotune volume did before"})
    elif volume:
        target = str(cfg.get("inference.engine_cache_path", "/root/.cache/vllm/flashinfer_autotune_cache"))
        docker_args += ["-v", f"{volume}:{target}"]
        deviations.append({"item": "-v engine cache", "recipe": "(only the Hugging Face cache is mounted)", "used": f"{volume}:{target}",
                           "reason": "a named volume, seeded by Docker from the image's own directory, keeps kernel autotune results "
                                     "between starts; it covers only that one sub-directory, so the image's other prebuilt caches stay visible"})
    docker_args += ["--label", "asaw.managed=true", "--label", f"asaw.model={model_id}"]

    # --- server command -----------------------------------------------------
    stoks = _tokens(serve.get("command", ""))
    if len(stoks) < 3 or stoks[1] != "serve":
        raise ValueError("recipe serve command is not `vllm serve MODEL ...`")
    command = ["serve", stoks[2]]
    gpu_util: float | None = None
    max_len: int | None = None
    j = 3
    while j < len(stoks):
        tok = stoks[j]
        nxt = stoks[j + 1] if j + 1 < len(stoks) and not stoks[j + 1].startswith("--") else None
        if tok == "--host":
            if sock:
                deviations.append({"item": "--host / --port", "recipe": f"{nxt} on the host's interfaces", "used": f"--uds {sock_inside}",
                                   "reason": f"the API listens on a Unix socket ({sock} on this machine), not on any TCP port; "
                                             "the recipe's bind would expose an unauthenticated API on the network"})
            else:
                deviations.append({"item": "--host", "recipe": f"{nxt} on the host's interfaces", "used": f"{bind}" + (f" inside {network}" if network else ""),
                                   "reason": f"the API is reachable only from this machine at {host}:{port}; the recipe's bind would expose an unauthenticated API on the network"})
                command += ["--host", bind]
        elif tok == "--port":
            if not sock:
                command += ["--port", str(port)]
        elif tok == "--uds":
            pass                                  # the socket path is ours to choose, never the recipe's
        else:
            command.append(tok)
            if nxt is not None:
                command.append(nxt)
            if tok == "--gpu-memory-utilization" and nxt:
                gpu_util = float(nxt)
            if tok == "--max-model-len" and nxt and nxt.isdigit():
                max_len = int(nxt)
        j += 2 if nxt is not None else 1
    if sock:
        command += ["--uds", str(sock_inside)]
    else:
        if "--host" not in command:
            command += ["--host", bind]
        if "--port" not in command:
            command += ["--port", str(port)]
    command += ["--revision", model_revision]
    deviations.append({"item": "--revision", "recipe": "(default branch)", "used": model_revision, "reason": "pin the exact validated commit"})

    env = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "VLLM_NO_USAGE_STATS": "1", "DO_NOT_TRACK": "1"}
    deviations.append({"item": "environment", "recipe": "(none)", "used": json.dumps(env), "reason": "data plane stays offline and sends no usage telemetry"})
    if user:
        home_env = {"HOME": MODEL_HOME} | {name: f"{MODEL_HOME}/{rel}" for name, rel in HOME_ENV.items()}
        env |= home_env
        deviations.append({"item": "HOME and cache paths", "recipe": "(root's home)", "used": json.dumps(home_env),
                           "reason": "the model account's own home; the image points these cache paths into root's"})
    if sock:
        env["VLLM_HOST_IP"] = "127.0.0.1"
        deviations.append({"item": "VLLM_HOST_IP", "recipe": "(detected from the network)", "used": "127.0.0.1",
                           "reason": "with no network there is no address to detect; the engine's internal sockets use the "
                                     "container's own loopback"})
    deviations.append({"item": "VLLM_API_KEY", "recipe": "(none)", "used": "set from .env",
                       "reason": "the /v1 endpoints require a bearer key even from this machine"})

    repos = [{"repo": stoks[2], "revision": model_revision}]
    draft = (recipe.get("checkpoint") or {}).get("draft_label")
    if draft:
        repos.append({"repo": draft, "revision": draft_revision or ""})
    return RuntimeSpec(
        model_id=model_id, image=image, image_digest=image_digest,
        container_name=str(cfg.get("inference.container_name", "asaw-vllm")),
        network=str(network) if network else None, network_subnet=None if sock else cfg.get("inference.network_subnet"),
        socket_path=str(sock) if sock else None, socket_in_container=sock_inside, ipc=ipc or None,
        user=user, home_volume=home_volume, home_in_container=MODEL_HOME if user else None,
        legacy_cache_volume=str(volume) if user and volume else None,
        docker_args=docker_args, command=command, env=env, secret_env=["VLLM_API_KEY"], host=host, port=port,
        served_model_name=serve.get("api_model") or stoks[2], model_repos=repos,
        gpu_memory_utilization=gpu_util, max_model_len=max_len, deviations=deviations,
        recipe_id=recipe.get("id"), recipes_commit=recipes_commit,
    )
