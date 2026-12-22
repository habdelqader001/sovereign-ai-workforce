"""The control plane reaches the model over a Unix socket. These tests use a tiny local server, not the model."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import socketserver
import stat
import tempfile
import threading
from pathlib import Path

import pytest

from asaw.config import settings
from asaw.inference import manager as manager_module
from asaw.inference.client import InferenceClient
from asaw.inference.manager import ModelManager
from asaw.inference.recipe import MAX_SOCKET_PATH, RuntimeSpec

KEY = "unit-test-key"


class _Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorised(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {KEY}"

    def do_GET(self) -> None:  # noqa: N802 (name fixed by the standard library)
        if self.path == "/health":
            return self._send(200, {})
        if not self._authorised():
            return self._send(401, {"error": "Unauthorized"})
        self._send(200, {"data": [{"id": "served-model"}]} if self.path == "/v1/models" else {})

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if not self._authorised():
            return self._send(401, {"error": "Unauthorized"})
        self._send(200, {"path": self.path, "echo": body})

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def short_dir():
    """A short private directory: Unix socket paths are limited to about 107 bytes."""
    path = Path(tempfile.mkdtemp(prefix="asaw-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def served_socket(short_dir):
    path = short_dir / "api.sock"
    server = socketserver.UnixStreamServer(str(path), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield path
    server.shutdown()
    server.server_close()


def test_client_talks_to_the_model_over_a_unix_socket(served_socket):
    client = InferenceClient(api_key=KEY, socket_path=served_socket)
    assert client.health() and client.models() == [{"id": "served-model"}]
    status, data = client.post("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]})
    assert status == 200 and data["path"] == "/v1/chat/completions" and data["echo"]["messages"][0]["content"] == "hi"
    assert client.status_without_key() == 401                                   # the key is still required on the socket
    assert InferenceClient(api_key="wrong", socket_path=served_socket).models() == []


def test_client_refuses_anything_that_is_not_a_real_socket(served_socket, short_dir):
    plain = short_dir / "not-a-socket"
    plain.write_text("x")
    link = short_dir / "link.sock"
    link.symlink_to(served_socket)                                              # a link to a live socket is still refused
    for path in (plain, link, short_dir / "missing.sock"):
        client = InferenceClient(api_key=KEY, socket_path=path)
        assert client.health() is False and client.models() == [] and client.status_without_key() == 0
        status, data = client.post("/v1/chat/completions", {})
        assert status == 0 and "not a listening socket" in data["error"]


def test_client_follows_the_configured_mode(monkeypatch):
    cfg = settings()
    assert cfg.inference_network == "none"                                      # the shipped default
    client = InferenceClient(api_key=KEY)
    assert client.socket_path == str(cfg.inference_socket) and cfg.inference_endpoint == f"unix:{cfg.inference_socket}"
    assert InferenceClient(base_url="http://127.0.0.1:9", api_key=KEY).socket_path is None   # an explicit address means TCP
    monkeypatch.setitem(cfg.data["inference"], "network", "asaw-data-plane")
    assert InferenceClient(api_key=KEY).socket_path is None and InferenceClient(api_key=KEY).base_url == "http://172.30.250.2:8000"


def _spec(sock: Path) -> RuntimeSpec:
    return RuntimeSpec(model_id="m", image="img", container_name="asaw-vllm", network="none", socket_path=str(sock),
                       socket_in_container="/run/asaw/" + sock.name)


def test_manager_prepares_a_private_directory_and_clears_a_stale_socket(short_dir, monkeypatch):
    sock = short_dir / "run" / "vllm.sock"
    monkeypatch.setitem(settings().data["inference"], "socket", str(sock))
    calls: list[list[str]] = []
    monkeypatch.setattr(manager_module, "_run", lambda cmd, **kw: calls.append(cmd) or (_ for _ in ()).throw(AssertionError(cmd)))
    mgr = ModelManager()
    assert mgr.socket_problems(_spec(sock)) == []
    mgr.prepare_socket(_spec(sock))
    assert stat.S_IMODE(os.stat(sock.parent).st_mode) == 0o700                  # only this account can open it
    sock.write_text("left over")                                                # something an earlier container left behind
    os.chmod(sock.parent, 0o755)
    mgr.prepare_socket(_spec(sock))
    assert not sock.exists() and stat.S_IMODE(os.stat(sock.parent).st_mode) == 0o700
    mgr.ensure_network(_spec(sock))                                             # nothing to create for "none"
    assert mgr.claim_socket() is False                                          # no socket yet, and Docker is not asked
    assert calls == []


def test_manager_recognises_a_socket_that_is_already_ours(short_dir, monkeypatch):
    sock = short_dir / "vllm.sock"
    monkeypatch.setitem(settings().data["inference"], "socket", str(sock))
    monkeypatch.setattr(manager_module, "_run", lambda cmd, **kw: (_ for _ in ()).throw(AssertionError(cmd)))
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    try:
        os.chmod(sock, 0o600)
        assert ModelManager().claim_socket() is True                            # ours and private: no Docker call needed
    finally:
        listener.close()


def test_manager_reports_an_unusable_socket_path(short_dir):
    mgr = ModelManager()
    too_long = short_dir / ("d" * MAX_SOCKET_PATH) / "vllm.sock"
    assert any("bytes long" in p for p in mgr.socket_problems(_spec(too_long)))
    real = short_dir / "real"
    real.mkdir()
    (short_dir / "linked").symlink_to(real)
    assert any("symbolic link" in p for p in mgr.socket_problems(_spec(short_dir / "linked" / "vllm.sock")))
    assert mgr.socket_problems(RuntimeSpec(model_id="m", image="img", container_name="c", network="asaw-data-plane")) == []


# -- home volume for a model that does not run as root -------------------------
class _Docker:
    """Stands in for the Docker CLI: answers by matching the start of each command."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        for prefix, (code, out) in self.answers.items():
            if " ".join(cmd).startswith(prefix):
                return type("Result", (), {"returncode": code, "stdout": out, "stderr": "boom" if code else ""})()
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    def ran(self, prefix):
        return [c for c in self.calls if " ".join(c).startswith(prefix)]


def _home_spec() -> RuntimeSpec:
    return RuntimeSpec(model_id="m", image="img", image_digest="sha256:abc", container_name="c", user="1000:1000",
                       home_volume="asaw-engine-home", home_in_container="/home/model", legacy_cache_volume="asaw-engine-cache")


def test_a_ready_home_volume_is_used_as_it_is(monkeypatch):
    docker = _Docker({"docker run --rm --network none --entrypoint cat": (0, "sha256:abc 1000:1000\n")})
    monkeypatch.setattr(manager_module, "_run", docker)
    assert ModelManager().prepare_home(_home_spec()) == {"home_volume": "asaw-engine-home", "seeded": False}
    assert not docker.ran("docker volume create") and not docker.ran("docker volume rm")


def test_a_missing_home_volume_is_seeded_from_the_image_without_network(monkeypatch):
    docker = _Docker({"docker volume inspect asaw-engine-home": (1, "")})
    monkeypatch.setattr(manager_module, "_run", docker)
    out = ModelManager().prepare_home(_home_spec())
    assert out["seeded"] is True and docker.ran("docker volume create --label asaw.managed=true asaw-engine-home")
    seed = docker.ran("docker run --rm --network none --entrypoint sh")[0]
    assert "SEED_OWNER=1000:1000" in seed and "SEED_MARKER=sha256:abc 1000:1000" in seed
    assert "asaw-engine-home:/seed" in seed and "asaw-engine-cache:/old:ro" in seed          # earlier autotune results come along
    assert "--gpus" not in seed and "--privileged" not in seed and seed[seed.index("-c") - 1] == "img"


def test_a_home_volume_from_another_image_is_rebuilt_only_if_it_is_ours(monkeypatch):
    stale = {"docker run --rm --network none --entrypoint cat": (0, "sha256:OLD 1000:1000")}
    docker = _Docker(stale | {"docker volume inspect asaw-engine-home --format": (0, "true\n")})
    monkeypatch.setattr(manager_module, "_run", docker)
    out = ModelManager().prepare_home(_home_spec())
    assert out["seeded"] and out["replaced_outdated"] and docker.ran("docker volume rm asaw-engine-home")
    foreign = _Docker(stale | {"docker volume inspect asaw-engine-home --format": (0, "\n")})
    monkeypatch.setattr(manager_module, "_run", foreign)
    with pytest.raises(manager_module.ManagerError):
        ModelManager().prepare_home(_home_spec())
    assert not foreign.ran("docker volume rm")                                               # someone else's volume is left alone


def test_a_failed_seed_leaves_no_half_made_volume(monkeypatch):
    docker = _Docker({"docker volume inspect asaw-engine-home": (1, ""), "docker run --rm --network none --entrypoint sh": (1, "")})
    monkeypatch.setattr(manager_module, "_run", docker)
    with pytest.raises(manager_module.ManagerError):
        ModelManager().prepare_home(_home_spec())
    assert docker.ran("docker volume rm asaw-engine-home")


def test_image_variables_that_point_into_roots_home_are_reported(monkeypatch):
    env = '["PATH=/usr/bin", "TIKTOKEN_CACHE_DIR=/root/.cache/tiktoken_cache", "OTHER_CACHE=/root/.cache/other"]'
    monkeypatch.setattr(manager_module, "_run", _Docker({"docker image inspect": (0, env)}))
    spec = _home_spec()
    spec.env = {"TIKTOKEN_CACHE_DIR": "/home/model/.cache/tiktoken_cache"}
    problems = ModelManager().image_env_problems(spec)
    assert len(problems) == 1 and "OTHER_CACHE" in problems[0]                               # the overridden one is fine
    spec.user = None
    assert ModelManager().image_env_problems(spec) == []                                     # root can read root's home


def test_a_socket_made_by_a_model_running_as_this_account_only_needs_its_mode_set(short_dir, monkeypatch):
    sock = short_dir / "vllm.sock"
    monkeypatch.setitem(settings().data["inference"], "socket", str(sock))
    monkeypatch.setattr(manager_module, "_run", lambda cmd, **kw: (_ for _ in ()).throw(AssertionError(cmd)))
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    try:
        os.chmod(sock, 0o755)
        assert ModelManager().claim_socket() is True and stat.S_IMODE(os.lstat(sock).st_mode) == 0o600   # no Docker call
    finally:
        listener.close()
