"""Settings loader. One place that knows where the repository and its config live."""
from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Any

import yaml


def repo_root() -> Path:
    env = os.environ.get("ASAW_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def load_env(root: Path | None = None) -> None:
    """Load KEY=VALUE pairs from .env without overriding the real environment."""
    path = (root or repo_root()) / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class Settings:
    """Dotted read access over the YAML configuration files."""

    def __init__(self, root: Path):
        self.root = root
        cfg = root / "config"
        self.data: dict[str, Any] = self._read(cfg / "settings.yaml")
        self.policy: dict[str, Any] = self._read(cfg / "policy.yaml")
        self.sources: dict[str, Any] = self._read(cfg / "trusted_sources.yaml")
        self.candidates: list[dict[str, Any]] = self._read(cfg / "candidates.yaml").get("candidates", [])

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        return yaml.safe_load(path.read_text()) or {}

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def path(self, dotted: str, default: str) -> Path:
        raw = Path(str(self.get(dotted, default))).expanduser()
        return raw if raw.is_absolute() else (self.root / raw)

    @property
    def var_dir(self) -> Path:
        p = self.path("paths.var_dir", "var")
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def data_dir(self) -> Path:
        return self.path("paths.data_dir", "data")

    @property
    def logs_dir(self) -> Path:
        p = self.path("paths.logs_dir", "logs")
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def db_path(self) -> Path:
        return Path(os.environ.get("ASAW_DB", str(self.var_dir / "asaw.sqlite")))

    @property
    def hf_cache(self) -> Path:
        return Path(str(self.get("inference.hf_cache", "~/.cache/huggingface"))).expanduser()

    @property
    def inference_network(self) -> str:
        """'none' (no network at all, API on a Unix socket), a Docker network name, or '' (host loopback)."""
        return str(self.get("inference.network") or "").strip()

    @property
    def inference_socket(self) -> Path | None:
        """Host path of the inference server's Unix socket; None unless the container runs with no network."""
        if self.inference_network.lower() != "none":
            return None
        return self.path("inference.socket", "var/run/vllm.sock")

    @property
    def inference_base_url(self) -> str:
        if self.inference_socket:
            return "http://asaw-vllm"      # only a label: requests travel over the Unix socket, not over TCP
        return f"http://{self.get('inference.host', '127.0.0.1')}:{self.get('inference.port', 8000)}"

    @property
    def inference_endpoint(self) -> str:
        """Where the model is reached, for people to read."""
        sock = self.inference_socket
        return f"unix:{sock}" if sock else self.inference_base_url


@functools.lru_cache(maxsize=1)
def settings() -> Settings:
    root = repo_root()
    load_env(root)
    return Settings(root)


def reset_settings_cache() -> None:
    settings.cache_clear()
