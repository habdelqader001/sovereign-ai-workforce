"""What the local gateway keeps on this computer.

Everything lives in one private folder (mode 700):

  registry.json   the DGX Sparks this computer has connected to. No secrets.
  sessions.json   signed-in browsers, as SHA-256 digests of their session values.
  control.key     a secret only this user's own processes can read. The launcher uses it to ask a
                  running gateway for a one-time sign-in code.
  known_hosts     host keys of Sparks that were added through the gateway.
  keys/           SSH keys the gateway generated for those Sparks.

The API keys themselves go to the macOS Keychain, or to a mode-600 file where there is none.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

SESSION_MAX_AGE = 30 * 24 * 3600      # a browser stays signed in for at most 30 days
SESSION_IDLE = 7 * 24 * 3600          # and is signed out after 7 days without use
KEYCHAIN_SERVICE = "ai.sovereign.workforce.gateway"
SECURITY = "/usr/bin/security"


def home() -> Path:
    """The gateway's private folder. ASAW_GATEWAY_HOME moves it (tests use that)."""
    env = os.environ.get("ASAW_GATEWAY_HOME")
    base = Path(env).expanduser() if env else Path.home() / ".config" / "sovereign-ai-gateway"
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(str(base), 0o700)
    keys = base / "keys"
    keys.mkdir(exist_ok=True)
    os.chmod(str(keys), 0o700)
    return base


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read, replacing the old one in a single step."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def control_key(root: Path) -> str:
    """The secret that lets this user's own processes talk to the running gateway."""
    path = root / "control.key"
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if len(value) < 32:
        value = secrets.token_urlsafe(32)
        write_private(path, value + "\n")
    return value


class Registry:
    """The Sparks this computer knows: where they were last seen and how to sign in. No secrets."""

    def __init__(self, root: Path) -> None:
        self.path = root / "registry.json"
        self._lock = threading.RLock()
        data = read_json(self.path, None)
        if not isinstance(data, dict) or not isinstance(data.get("sparks"), dict):
            data = {"version": 1, "sparks": {}, "last": None}
        self._data = data

    def _save(self) -> None:
        write_private(self.path, json.dumps(self._data, indent=1, sort_keys=True) + "\n")

    def sparks(self) -> Dict[str, dict]:
        with self._lock:
            return copy.deepcopy(self._data["sparks"])

    def get(self, spark_id: str) -> Optional[dict]:
        with self._lock:
            found = self._data["sparks"].get(spark_id)
            return copy.deepcopy(found) if found else None

    def put(self, spark: dict) -> None:
        with self._lock:
            self._data["sparks"][spark["id"]] = copy.deepcopy(spark)
            self._save()

    def update(self, spark_id: str, **fields: Any) -> Optional[dict]:
        with self._lock:
            spark = self._data["sparks"].get(spark_id)
            if not spark:
                return None
            changed = False
            for key, value in fields.items():
                if spark.get(key) != value:
                    spark[key] = copy.deepcopy(value)
                    changed = True
            if changed:
                self._save()
            return copy.deepcopy(spark)

    def remove(self, spark_id: str) -> None:
        with self._lock:
            if self._data["sparks"].pop(spark_id, None) is not None:
                if self._data.get("last") == spark_id:
                    self._data["last"] = None
                self._save()

    @property
    def last(self) -> Optional[str]:
        with self._lock:
            return self._data.get("last")

    def set_last(self, spark_id: Optional[str]) -> None:
        with self._lock:
            if self._data.get("last") != spark_id:
                self._data["last"] = spark_id
                self._save()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Sessions:
    """Signed-in browsers. Only a digest of each session value is kept, so the file cannot be replayed."""

    def __init__(self, root: Path, now: Callable[[], float] = time.time) -> None:
        self.path = root / "sessions.json"
        self._now = now
        self._lock = threading.RLock()
        data = read_json(self.path, {})
        self._items: Dict[str, Dict[str, float]] = data if isinstance(data, dict) else {}
        self._saved_at = 0.0
        self._prune()

    def _alive(self, item: Dict[str, float]) -> bool:
        now = self._now()
        try:
            return now - float(item["created"]) < SESSION_MAX_AGE and now - float(item["seen"]) < SESSION_IDLE
        except (KeyError, TypeError, ValueError):
            return False

    def _prune(self) -> None:
        dead = [key for key, item in self._items.items() if not isinstance(item, dict) or not self._alive(item)]
        for key in dead:
            del self._items[key]
        if dead:
            self._save()

    def _save(self) -> None:
        write_private(self.path, json.dumps(self._items, sort_keys=True) + "\n")
        self._saved_at = self._now()

    def create(self) -> str:
        value = secrets.token_urlsafe(32)
        with self._lock:
            self._prune()
            now = self._now()
            self._items[digest(value)] = {"created": now, "seen": now}
            self._save()
        return value

    def check(self, value: Optional[str]) -> Optional[str]:
        """The session's digest when the value belongs to a live session, else None."""
        if not value or len(value) > 200:
            return None
        key = digest(value)
        with self._lock:
            item = self._items.get(key)
            if not item:
                return None
            if not self._alive(item):
                del self._items[key]
                self._save()
                return None
            item["seen"] = self._now()
            if self._now() - self._saved_at > 300:          # "last used" does not need a write per request
                self._save()
            return key

    def revoke(self, value: Optional[str]) -> None:
        if not value:
            return
        with self._lock:
            if self._items.pop(digest(value), None) is not None:
                self._save()

    def count(self) -> int:
        with self._lock:
            self._prune()
            return len(self._items)

    def listing(self) -> list:
        """Signed-in browsers as [{"id", "created", "seen"}]. The id is the start of the digest: enough to tell them apart, useless for signing in."""
        with self._lock:
            self._prune()
            return [{"id": key[:8], "created": item["created"], "seen": item["seen"]}
                    for key, item in sorted(self._items.items(), key=lambda kv: kv[1]["created"])]


# ---------------------------------------------------------------------------- secrets
class SecretStore:
    """Where API keys are kept at rest. account is "<spark id>/<api|approver>"."""

    kind = "none"

    def get(self, account: str) -> Optional[str]:
        raise NotImplementedError

    def put(self, account: str, value: str) -> None:
        raise NotImplementedError

    def delete(self, account: str) -> None:
        raise NotImplementedError


class MemoryStore(SecretStore):
    kind = "memory"

    def __init__(self) -> None:
        self._items: Dict[str, str] = {}

    def get(self, account: str) -> Optional[str]:
        return self._items.get(account)

    def put(self, account: str, value: str) -> None:
        self._items[account] = value

    def delete(self, account: str) -> None:
        self._items.pop(account, None)


class FileStore(SecretStore):
    """A mode-600 file in the gateway's folder: the fallback where there is no keychain."""

    kind = "file"

    def __init__(self, root: Path) -> None:
        self.path = root / "secrets.json"
        self._lock = threading.RLock()

    def _load(self) -> Dict[str, str]:
        data = read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def get(self, account: str) -> Optional[str]:
        with self._lock:
            value = self._load().get(account)
            return value if isinstance(value, str) and value else None

    def put(self, account: str, value: str) -> None:
        with self._lock:
            data = self._load()
            data[account] = value
            write_private(self.path, json.dumps(data, sort_keys=True) + "\n")

    def delete(self, account: str) -> None:
        with self._lock:
            data = self._load()
            if data.pop(account, None) is not None:
                write_private(self.path, json.dumps(data, sort_keys=True) + "\n")


def _pack(value: str) -> str:
    """Letters, digits, '-' and '_' only, so the value survives any command parser unchanged."""
    return "v1." + base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _unpack(text: str) -> Optional[str]:
    text = text.strip()
    if not text.startswith("v1."):
        return None
    raw = text[3:]
    try:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _safe_word(text: str) -> str:
    """Account and service names are built here, from ids; this keeps them to one harmless word."""
    cleaned = "".join(ch for ch in text if ch.isalnum() or ch in "._/-")
    if not cleaned or cleaned != text:
        raise ValueError("unsafe keychain name")
    return cleaned


class KeychainStore(SecretStore):
    """The login keychain, through macOS's own `security` tool.

    The value is written through the tool's interactive mode, on its standard input, so it never
    appears in a process list. Reading prints the value on the tool's standard output only.
    """

    kind = "keychain"

    def __init__(self, service: str = KEYCHAIN_SERVICE, run: Callable[..., Any] = subprocess.run) -> None:
        self.service = _safe_word(service)
        self._run = run

    def get(self, account: str) -> Optional[str]:
        try:
            done = self._run([SECURITY, "find-generic-password", "-s", self.service, "-a", _safe_word(account), "-w"],
                             capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        return _unpack(done.stdout)

    def put(self, account: str, value: str) -> None:
        line = "add-generic-password -U -s %s -a %s -l %s -w %s\n" % (
            self.service, _safe_word(account), _safe_word("Sovereign-AI-Workforce/" + account), _pack(value))
        done = self._run([SECURITY, "-i"], input=line, capture_output=True, text=True, timeout=15)
        if done.returncode != 0 or self.get(account) != value:
            raise OSError("the keychain did not accept the key")

    def delete(self, account: str) -> None:
        try:
            self._run([SECURITY, "delete-generic-password", "-s", self.service, "-a", _safe_word(account)],
                      capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass


def default_secret_store(root: Path) -> SecretStore:
    """Keychain on a Mac; a private file elsewhere. ASAW_GATEWAY_SECRETS=file forces the file."""
    choice = os.environ.get("ASAW_GATEWAY_SECRETS", "").strip().lower()
    if choice == "file":
        return FileStore(root)
    if choice == "memory":
        return MemoryStore()
    if sys.platform == "darwin" and os.access(SECURITY, os.X_OK):
        service = os.environ.get("ASAW_GATEWAY_KEYCHAIN_SERVICE") or KEYCHAIN_SERVICE
        return KeychainStore(service)
    return FileStore(root)
