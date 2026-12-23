"""Everything the gateway does on a Spark goes through here, over SSH.

Rules that hold for every call:
  * the Spark's host key is pinned and checked strictly, so the gateway never talks to another box;
  * the user's own SSH configuration is not read (-F /dev/null): every option is given explicitly;
  * what runs on the Spark is a fixed script sent on standard input, with arguments quoted;
  * a password is used for one command only, handed to ssh through a private pipe (never on a
    command line, never in the environment) and never kept.

ssh is the one that comes with macOS, or on Windows the one that comes with the app (Microsoft's own
build of OpenSSH).
"""
from __future__ import annotations

import errno
import http.client
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from typing import IO, Callable, Dict, List, Optional, Sequence, Tuple

from . import proc, windows

DEFAULT_REMOTE_DIR = "~/adaptive-sovereign-ai-workforce"      # the folder on a Spark keeps its first name: installed Sparks have their data there
_DIR_PART = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")


def clean_remote_dir(text: object) -> Optional[str]:
    """The folder of the app on a Spark, as a person may type it. Returns its normal form, or None.

    "~/name" is a folder in the home of the account that signs in; a bare "name" means the same;
    "/opt/name" is a full path. Between the slashes only letters, digits, ".", "_" and "-" are taken,
    so the text can be handed to the Spark as one argument and never be read as anything else.
    The home folder itself and a folder directly under "/" are refused: the app gets a folder of its own.
    """
    raw = str(text or "").strip()
    if not raw or len(raw) > 200 or raw == "~":
        return None
    if raw.startswith("~/"):
        prefix, body = "~/", raw[2:]
    elif raw.startswith("/"):
        prefix, body = "/", raw[1:]
    elif raw.startswith("~"):
        return None                                              # another account's home ("~other") is not looked up
    else:
        prefix, body = "~/", raw
    parts = [part for part in body.split("/") if part]
    if not parts or any(part in (".", "..") or not _DIR_PART.fullmatch(part) for part in parts):
        return None
    if prefix == "/" and len(parts) < 2:
        return None
    return prefix + "/".join(parts)


class Target:
    """One Spark as SSH sees it."""

    def __init__(self, address: str, user: str, port: int = 22, identity: Optional[str] = None,
                 known_hosts: Sequence[str] = (), host_key_alias: Optional[str] = None) -> None:
        self.address = address
        self.user = user
        self.port = int(port)
        self.identity = identity or None
        self.known_hosts = [p for p in known_hosts if p]
        self.host_key_alias = host_key_alias or None


def _quoted(path: str) -> str:
    if '"' in path or "\n" in path:
        raise ValueError("unsupported character in a file path")
    return '"' + (path.replace("\\", "/") if windows.NT else path) + '"'      # inside quotes ssh reads a backslash as a sign, not as part of a path


def base_args(t: Target, batch: bool = True, connect_timeout: int = 6) -> List[str]:
    """The ssh command line up to, but not including, the address."""
    args = ["ssh", "-F", "/dev/null",
            "-o", "ConnectTimeout=%d" % connect_timeout,
            "-o", "StrictHostKeyChecking=yes",
            "-o", "UserKnownHostsFile=" + (" ".join(_quoted(p) for p in t.known_hosts) or "/dev/null"),
            "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "UpdateHostKeys=no",
            "-o", "LogLevel=ERROR",
            "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-p", str(t.port), "-l", t.user]
    if t.host_key_alias:
        args += ["-o", "HostKeyAlias=" + t.host_key_alias]
    if batch:
        args += ["-o", "BatchMode=yes"]
    if t.identity:
        args += ["-i", t.identity, "-o", "IdentitiesOnly=yes"]
    return args


def classify(code: int, stderr: str) -> str:
    """Why an ssh call failed: auth, hostkey, unreachable, or ssh (anything else)."""
    text = (stderr or "").lower()
    if "host key verification failed" in text or "identification has changed" in text or "no matching host key" in text:
        return "hostkey"
    if "permission denied" in text or "too many authentication failures" in text:
        return "auth"
    for marker in ("connection refused", "timed out", "no route to host", "network is unreachable",
                   "could not resolve", "connection closed", "connection reset", "host is down"):
        if marker in text:
            return "unreachable"
    return "ssh" if code == 255 else "remote"


def run_remote(t: Target, script: str, argv: Sequence[str] = (), interpreter: str = "python3 -",
               timeout: float = 30) -> Tuple[int, str, str]:
    """Run a script on the Spark with key authentication. Returns (exit code, stdout, stderr)."""
    remote = interpreter + "".join(" " + shlex.quote(a) for a in argv)
    return _finish(base_args(t) + [t.address, remote], script, timeout)


def _finish(cmd: List[str], text: str, timeout: float, **more: object) -> Tuple[int, str, str]:
    """Run ssh to its end. What keeps it from running or ending counts as a connection that failed (255)."""
    try:
        return proc.run(cmd, text, timeout, **more)
    except subprocess.TimeoutExpired:
        return 255, "", "timed out"
    except OSError as exc:
        return 255, "", str(exc)


def key_auth(t: Target, timeout: float = 12) -> Tuple[bool, str]:
    """Does the Spark accept this target's key? Returns (ok, reason when not)."""
    code, out, err = run_remote(t, "", interpreter="true", timeout=timeout)
    if code == 0:
        return True, ""
    return False, classify(code, err)


def generate_key(path: str, comment: str) -> str:
    """Create an Ed25519 key pair at path (private key mode 600) and return the public key line."""
    if not os.path.isfile(path) or not os.path.isfile(path + ".pub"):
        for stale in (path, path + ".pub"):
            if os.path.exists(stale):
                os.remove(stale)
        code, _out, err = proc.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path], timeout=20)
        if code != 0:
            raise OSError("ssh-keygen failed: " + err.strip()[:200])
    os.chmod(path, 0o600)
    with open(path + ".pub", encoding="utf-8") as handle:
        return handle.read().strip()


INSTALL_KEY = r"""
set -eu
umask 077
mkdir -p "$HOME/.ssh"
touch "$HOME/.ssh/authorized_keys"
chmod 700 "$HOME/.ssh"
chmod 600 "$HOME/.ssh/authorized_keys"
grep -qxF -- "$1" "$HOME/.ssh/authorized_keys" || printf '%s\n' "$1" >> "$HOME/.ssh/authorized_keys"
echo key-installed
"""


# What ssh gets of this computer's environment when a password is involved: what it needs to run, and nothing else.
_SSH_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR") + (
    ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH",
     "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "ALLUSERSPROFILE") if windows.NT else ())


def _password_args(t: Target, argv: Sequence[str], interpreter: str) -> List[str]:
    return base_args(t, batch=False) + [
        "-o", "PreferredAuthentications=password,keyboard-interactive",
        "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1",
        t.address, interpreter + "".join(" " + shlex.quote(a) for a in argv)]


def _password_env(helper: str, answer: str) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _SSH_ENV}
    env.update({"SSH_ASKPASS": helper, "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": env.get("DISPLAY", ":0"), "ASAW_GATEWAY_ANSWER": answer})
    return env


def _password_run_windows(t: Target, password: str, script: str, argv: Sequence[str], interpreter: str, timeout: float) -> Tuple[int, str, str, int]:
    """password_run where there is no FIFO and no script that is a program: a named pipe, and the app itself as the helper."""
    helper = windows.askpass()
    if not helper:
        return 255, "", "signing in with a password needs the Windows app", 0
    answers = windows.Answers([password, "", ""])
    try:
        code, out, err = _finish(_password_args(t, argv, interpreter), script, timeout, env=_password_env(helper, answers.name))
        return code, out, err, answers.asked
    finally:
        answers.close()


def password_run(t: Target, password: str, script: str, argv: Sequence[str] = (), interpreter: str = "bash -s --",
                 timeout: float = 40) -> Tuple[int, str, str, int]:
    """Run a script on the Spark, signing in with a password once.

    Returns (exit code, stdout, stderr, how often ssh asked for the password). Zero questions with
    a refused sign-in means the Spark does not offer password sign-in at all.

    ssh asks for the password through a helper program (SSH_ASKPASS). The helper reads it from a
    named pipe inside a folder only this user can open; the gateway writes the password into that
    pipe once. A second question (a one-time code, say) gets an empty answer, so the sign-in fails
    quickly instead of hanging.
    """
    if windows.NT:
        return _password_run_windows(t, password, script, argv, interpreter, timeout)
    work = tempfile.mkdtemp(prefix="asaw-gw-")
    os.chmod(work, 0o700)
    fifo = os.path.join(work, "answer")
    helper = os.path.join(work, "askpass")
    stop = threading.Event()
    asked = [0]
    try:
        os.mkfifo(fifo, 0o600)
        with open(helper, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\nexec cat "$ASAW_GATEWAY_ANSWER"\n')
        os.chmod(helper, stat.S_IRWXU)
        env = _password_env(helper, fifo)
        cmd = _password_args(t, argv, interpreter)

        def answer() -> None:
            replies = [password + "\n", "\n", "\n"]
            for reply in replies:
                fd = None
                while fd is None and not stop.is_set():
                    try:
                        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)      # succeeds only once ssh's helper is reading
                    except OSError as exc:
                        if exc.errno not in (errno.ENXIO, errno.EINTR):
                            return
                        time.sleep(0.05)
                if fd is None:
                    return
                try:
                    os.write(fd, reply.encode("utf-8"))
                    asked[0] += 1
                finally:
                    os.close(fd)
                time.sleep(0.2)                                              # let the helper finish before the next question

        writer = threading.Thread(target=answer, daemon=True)
        writer.start()
        try:
            code, out, err = _finish(cmd, script, timeout, env=env, start_new_session=True)
            return code, out, err, asked[0]
        finally:
            stop.set()
            writer.join(2)
    finally:
        stop.set()
        shutil.rmtree(work, ignore_errors=True)


BOOT_ID = "cat /proc/sys/kernel/random/boot_id"          # changes with every start of the Spark


def boot_id(t: Target, timeout: float = 12) -> Optional[str]:
    """The Spark's boot id, or None when it does not answer. A new one means it has restarted."""
    code, out, _err = run_remote(t, "", interpreter=BOOT_ID, timeout=timeout)
    text = out.strip()
    return text if code == 0 and re.fullmatch(r"[0-9a-f-]{32,40}", text) else None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Tunnel:
    """A local port, on 127.0.0.1 only, that leads to the API on the Spark's own loopback address."""

    def __init__(self, t: Target, remote_port: int) -> None:
        self.target = t
        self.remote_port = int(remote_port)
        self.local_port = 0
        self.proc: Optional[subprocess.Popen] = None
        self.error = ""

    def start(self, wait: float = 10) -> bool:
        for _ in range(3):                                       # a freed port can be taken again before ssh binds it
            self.local_port = free_port()
            cmd = base_args(self.target) + [
                "-N", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
                "-L", "127.0.0.1:%d:127.0.0.1:%d" % (self.local_port, self.remote_port), self.target.address]
            try:
                self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **windows.QUIET)
            except OSError as exc:
                self.error = str(exc)
                return False
            windows.tie(self.proc)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    self.error = proc.readable(self.proc.stderr.read() if self.proc.stderr else b"").strip()[:300]
                    break
                try:
                    with socket.create_connection(("127.0.0.1", self.local_port), 0.5):
                        return True
                except OSError:
                    time.sleep(0.15)
            else:
                self.error = "the tunnel did not open in time"
                self.stop()
                return False
            if "address already in use" not in self.error.lower():
                return False
        return False

    def connect(self, timeout: float) -> http.client.HTTPConnection:
        """A connection to the app on the Spark, for requests that carry its keys. It is made now, and only given out when this
        very tunnel is at its other end, and no other program on this computer that listens on the same port: in the tunnel's
        place after it has ended or, on Windows, next to it."""
        link = http.client.HTTPConnection("127.0.0.1", self.local_port, timeout=timeout)
        link.connect()
        held = self.proc
        if held is None or held.poll() is not None or not windows.ends_in(link.sock, held.pid):
            link.close()
            raise ConnectionError("the tunnel is not there any more")
        return link

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        link, self.proc = self.proc, None
        if link is None:
            return
        if link.poll() is None:
            link.terminate()
            try:
                link.wait(3)
            except subprocess.TimeoutExpired:
                link.kill()
        if link.stderr:
            link.stderr.close()


# ---------------------------------------------------------------------------- scripts that run on the Spark
# Each prints one line of JSON. They read; the only thing they may write is the two API keys when
# those are missing, in the same file and the same way scripts/bootstrap.sh creates them.
INSPECT = r'''
import json, os, re, socket, subprocess, sys, urllib.request

d = os.path.expanduser(sys.argv[1])
want_keys = len(sys.argv) > 2 and sys.argv[2] == "keys"
NAMES = ("ASAW_API_TOKEN", "ASAW_APPROVER_TOKEN")


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def parse_env(text):
    vals = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            vals[key.strip()] = value.strip().strip('"').strip("'")
    return vals


out = {"hostname": socket.gethostname(), "user": os.environ.get("USER") or "", "dir": d, "arch": os.uname().machine,
       "home": os.path.expanduser("~")}
out["product"] = read("/sys/class/dmi/id/product_name").strip()
release = parse_env(read("/etc/dgx-release"))
out["dgx"] = {k: release[k] for k in ("DGX_NAME", "DGX_PRETTY_NAME", "DGX_SWBUILD_VERSION") if k in release}
try:
    gpu = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, timeout=6).stdout.strip().splitlines()
    out["gpu"] = gpu[0].strip() if gpu else ""
except Exception:
    out["gpu"] = ""
m = re.search(r"^MemTotal:\s+(\d+)", read("/proc/meminfo"), re.M)
out["memory_gib"] = round(int(m.group(1)) / 1048576.0, 1) if m else None

deployed = os.path.isfile(os.path.join(d, "scripts", "start.sh"))
out["deployment"] = deployed
# The files alone are not a working system: scripts/bootstrap.sh makes the environment that scripts/start.sh
# needs (step 1) and pins the sandbox image (step 4, the last step that can stop it).
out["set_up"] = (deployed and os.access(os.path.join(d, ".venv", "bin", "ai-workforce"), os.X_OK)
                 and os.path.isfile(os.path.join(d, "var", "sandbox_image.json")))
out["install_running"] = False
try:
    with open(os.path.join(d, "var", "install.pid"), encoding="utf-8") as handle:
        os.kill(int(handle.read().strip()), 0)
    out["install_running"] = True
except (OSError, ValueError):
    pass
port, in_api = 8700, False
for line in read(os.path.join(d, "config", "settings.yaml")).splitlines():
    if re.match(r"^api:\s*(#.*)?$", line):
        in_api = True
        continue
    if in_api and re.match(r"^\S", line):
        break
    found = re.match(r"^\s+port:\s*(\d+)", line) if in_api else None
    if found:
        port = int(found.group(1))
        break
out["api_port"] = port


def healthy():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/healthz" % port, timeout=2) as answer:
            return json.loads(answer.read().decode("utf-8")).get("service") == "asaw-api"
    except Exception:
        return False


out["api_running"] = healthy() if deployed else False
env_path = os.path.join(d, ".env")
vals = parse_env(read(env_path))
missing = [n for n in NAMES if not vals.get(n) or vals[n].startswith("change-me")]
out["keys_present"] = deployed and not missing
out["generated"] = []
if want_keys and deployed:
    if missing:
        import secrets
        old = os.umask(0o077)
        try:
            if not os.path.exists(env_path):
                # the file scripts/bootstrap.sh writes, with the same kind of values
                lines = ["%s=%s" % (n, secrets.token_urlsafe(32)) for n in NAMES + ("ASAW_VLLM_API_KEY",)] + ["HF_TOKEN="]
            else:
                lines = []
                for line in read(env_path).splitlines():
                    key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
                    if key not in missing:
                        lines.append(line)
                lines += ["%s=%s" % (n, secrets.token_urlsafe(32)) for n in missing]
            tmp = env_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, env_path)
        finally:
            os.umask(old)
        out["generated"] = list(missing)
        vals = parse_env(read(env_path))
    out["keys"] = {"api": vals.get("ASAW_API_TOKEN", ""), "approver": vals.get("ASAW_APPROVER_TOKEN", "")}
    out["keys_present"] = bool(out["keys"]["api"] and out["keys"]["approver"])
print(json.dumps(out))
'''

# Starts the system the way `spark ai-start` does: in tmux, so a dropped connection cannot stop it.
START = r"""
set -u
d="$1"; session="$2"
case "$d" in "~/"*) d="$HOME/${d#\~/}" ;; esac
cd "$d" || { echo no-directory; exit 3; }
command -v tmux >/dev/null 2>&1 || { echo no-tmux; exit 4; }
done_re='model ready|No active model|failed|Error'
if tmux has-session -t "=$session" 2>/dev/null && ! grep -Eq "$done_re" var/start-latest.log 2>/dev/null; then
  echo already-starting
else
  tmux kill-session -t "=$session" 2>/dev/null
  mkdir -p var
  rm -f var/start-latest.log
  tmux new-session -d -s "$session" 'scripts/start.sh --model 2>&1 | tee var/start-latest.log; sleep 600'
  echo started
fi
"""

PROGRESS = r'''
import json, os, re, sys, urllib.request

d = os.path.expanduser(sys.argv[1])
port = int(sys.argv[2])
try:
    with open(os.path.join(d, "var", "start-latest.log"), encoding="utf-8", errors="replace") as handle:
        lines = [l.strip() for l in handle.read().splitlines() if l.strip()]
except OSError:
    lines = []
lines = [l for l in lines if "token" not in l.lower() and "key" not in l.lower()]
text = "\n".join(lines)
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:%d/healthz" % port, timeout=2) as answer:
        api = json.loads(answer.read().decode("utf-8")).get("service") == "asaw-api"
except Exception:
    api = False
print(json.dumps({"api_running": api, "last": lines[-1][:200] if lines else "",
                  "finished": bool(re.search(r"model ready|No active model|failed|Error", text)),
                  "failed": bool(re.search(r"API failed to start|run scripts/bootstrap\.sh first", text))}))
'''


def start_session_name(remote_dir: str) -> str:
    """tmux session for the start. The default folder has a short name of its own."""
    if remote_dir.rstrip("/") == DEFAULT_REMOTE_DIR:
        return "asaw-start"
    import hashlib
    return "asaw-start-" + hashlib.sha256(remote_dir.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------------------- installing the app on a Spark
# What the installer asks before anything is changed. It reads; the one request it sends goes to the
# package index, to see whether the Spark can reach it. Arguments: the folder, the baseline model's
# cache name, the address of the package index (empty: not asked), the port the app's API uses.
PREFLIGHT = r'''
import json, os, shutil, subprocess, sys

d = os.path.expanduser(sys.argv[1])
model_cache = sys.argv[2] if len(sys.argv) > 2 else ""
index_url = sys.argv[3] if len(sys.argv) > 3 else ""
api_port = int(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4].isdigit() else 8700
out = {"home": os.path.expanduser("~"), "user": os.environ.get("USER") or "", "dir": d, "python": list(sys.version_info[:3]),
       "arch": os.uname().machine}
out["exists"] = os.path.lexists(d)
out["is_dir"] = os.path.isdir(d) and not os.path.islink(d)
names = None
if out["is_dir"]:
    try:
        names = sorted(os.listdir(d))
    except OSError:
        names = None
out["entries"] = len(names) if names is not None else None
out["sample"] = [n[:60] for n in (names or [])[:6]]
out["marker"] = os.path.isfile(os.path.join(d, ".asaw-install.json"))
out["app_files"] = os.path.isfile(os.path.join(d, "scripts", "bootstrap.sh")) and os.path.isfile(os.path.join(d, "pyproject.toml"))
out["set_up"] = (os.access(os.path.join(d, ".venv", "bin", "ai-workforce"), os.X_OK)
                 and os.path.isfile(os.path.join(d, "var", "sandbox_image.json")))
out["env_file"] = os.path.isfile(os.path.join(d, ".env"))
probe = d                                   # the nearest folder that exists decides whether the folder can be made, and on which disk
while not os.path.isdir(probe):
    parent = os.path.dirname(probe.rstrip("/")) or "/"
    if parent == probe:
        break
    probe = parent
out["parent"] = probe
out["writable"] = os.access(probe, os.W_OK | os.X_OK)
try:
    out["free_bytes"] = shutil.disk_usage(probe).free
except OSError:
    out["free_bytes"] = None
try:
    import ensurepip, venv   # noqa: F401  (Ubuntu ships these apart from python3 itself)
    out["venv"] = True
except Exception:
    out["venv"] = False
out["docker"] = bool(shutil.which("docker"))
out["docker_ok"], out["docker_note"], out["sandbox_image"] = False, "", False
if out["docker"]:
    try:
        done = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12)
        out["docker_ok"] = done.returncode == 0
        note = (done.stdout if out["docker_ok"] else done.stderr).strip().splitlines()
        out["docker_note"] = note[-1][:200] if note else ""
        if out["docker_ok"]:
            out["sandbox_image"] = subprocess.run(["docker", "image", "inspect", "python:3.12-slim"], stdin=subprocess.DEVNULL,
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12).returncode == 0
    except Exception as exc:
        out["docker_note"] = str(exc)[:200]
out["tmux"] = bool(shutil.which("tmux"))
# What the administrator step of an automatic setup would need, and whether this account may take it.
try:
    import grp
    out["docker_group"] = any(g.gr_name == "docker" for g in grp.getgrall())
    names = set()
    for gid in set(os.getgroups()) | {os.getegid()}:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            pass
    out["groups"] = sorted(names)
except Exception:
    out["docker_group"], out["groups"] = False, []
out["in_docker_group"] = "docker" in out["groups"]
out["admin"] = bool(set(out["groups"]) & {"sudo", "admin", "wheel"})
out["sudo_tool"] = bool(shutil.which("sudo"))
out["apt"] = bool(shutil.which("apt-get"))
out["systemctl"] = bool(shutil.which("systemctl"))
# Is the app already running on this Spark, from some other folder? Then a second copy must not be put next to it.
out["other_api"] = False
try:
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:%d/healthz" % api_port, timeout=2) as answer:
        out["other_api"] = json.loads(answer.read().decode("utf-8")).get("service") == "asaw-api"
except Exception:
    pass
out["index"], out["index_note"] = None, ""
if index_url.startswith("https://"):
    try:
        import urllib.request
        with urllib.request.urlopen(urllib.request.Request(index_url, method="HEAD"), timeout=6) as answer:
            out["index"] = answer.status < 400
    except Exception as exc:
        out["index"], out["index_note"] = False, type(exc).__name__
out["model_present"] = bool(model_cache) and os.path.isfile(os.path.join(out["home"], ".cache", "huggingface", "hub", model_cache, "refs", "main"))
print(json.dumps(out))
'''

# Takes the app's files (a gzipped tar on standard input) into the folder. It never unpacks into a
# folder that holds something else. Argument: the folder.
RECEIVE = r"""
set -eu
d="$1"
case "$d" in "~/"*) d="$HOME/${d#\~/}" ;; esac
if [ -e "$d" ] && [ ! -d "$d" ]; then echo not-a-folder; exit 3; fi
if [ -L "$d" ]; then echo not-a-folder; exit 3; fi
if [ -d "$d" ] && [ -n "$(ls -A "$d" 2>/dev/null)" ] && [ ! -f "$d/.asaw-install.json" ] && [ ! -f "$d/scripts/bootstrap.sh" ]; then
  echo not-empty; exit 4
fi
umask 022
mkdir -p "$d"
tar -xzf - -C "$d" --no-same-owner
echo copied
"""

# Starts scripts/bootstrap.sh in a session of its own, so that it goes on when the connection drops.
# Its output goes to var/install-latest.log, its exit code to var/install-latest.exit. Arguments: the
# folder, and "with-model" when the person chose to download the baseline model as part of the setup.
INSTALL_START = r'''
import json, os, subprocess, sys

d = os.path.expanduser(sys.argv[1])
with_model = len(sys.argv) > 2 and sys.argv[2] == "with-model"
try:
    os.chdir(d)
except OSError:
    print(json.dumps({"started": False, "why": "no-folder"}))
    sys.exit(0)
if not os.path.isfile("scripts/bootstrap.sh"):
    print(json.dumps({"started": False, "why": "no-bootstrap"}))
    sys.exit(0)
os.makedirs("var", exist_ok=True)
try:
    with open("var/install.pid", encoding="utf-8") as handle:
        pid = int(handle.read().strip())
    os.kill(pid, 0)
    print(json.dumps({"started": False, "why": "already-running", "pid": pid}))
    sys.exit(0)
except (OSError, ValueError):
    pass
for name in ("var/install-latest.log", "var/install-latest.exit"):
    try:
        os.remove(name)
    except OSError:
        pass
run = 'bash scripts/bootstrap.sh' + (' --approve-baseline-download' if with_model else '') + '; code=$?; echo "$code" > var/install-latest.exit; rm -f var/install.pid; exit "$code"'
with open("var/install-latest.log", "ab", buffering=0) as log:
    child = subprocess.Popen(["bash", "-c", run], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True)
with open("var/install.pid", "w", encoding="utf-8") as handle:
    handle.write(str(child.pid))
print(json.dumps({"started": True, "pid": child.pid}))
'''

# How far the installation is: the step bootstrap.sh announced last ("[3/6] ..."), the end of its
# output, and its exit code once it has ended. Argument: the folder.
INSTALL_PROGRESS = r'''
import json, os, re, sys

d = os.path.expanduser(sys.argv[1])


def read(name, tail=None):
    try:
        with open(os.path.join(d, "var", name), "rb") as handle:
            if tail:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - tail))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return None


text = read("install-latest.log", 200000)
ended = read("install-latest.exit")
running = False
try:
    os.kill(int((read("install.pid") or "").strip()), 0)
    running = True
except (OSError, ValueError):
    pass
lines = [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).rstrip() for line in (text or "").replace("\r", "\n").splitlines()]
lines = [re.sub(r"((?:ASAW_[A-Z_]+|HF_TOKEN)\s*=\s*)\S+", r"\1(hidden)", line) for line in lines if line.strip()]
step = None
for line in lines:
    found = re.match(r"^\[(\d+)/(\d+)\]\s+(.*)$", line)
    if found:
        step = {"n": int(found.group(1)), "of": int(found.group(2)), "title": found.group(3).strip()[:120]}
code = None
if ended is not None:
    try:
        code = int(ended.strip())
    except ValueError:
        code = 1
print(json.dumps({"log": text is not None, "running": running, "exit": code, "step": step, "tail": [line[:400] for line in lines[-40:]]}))
'''

# Stops a running installation: the whole process group that INSTALL_START made. Argument: the folder.
INSTALL_STOP = r'''
import json, os, signal, sys

d = os.path.expanduser(sys.argv[1])
stopped = False
try:
    with open(os.path.join(d, "var", "install.pid"), encoding="utf-8") as handle:
        pid = int(handle.read().strip())
    os.killpg(pid, signal.SIGTERM)
    stopped = True
except (OSError, ValueError):
    pass
try:
    os.remove(os.path.join(d, "var", "install.pid"))
except OSError:
    pass
print(json.dumps({"stopped": stopped}))
'''


# The administrator part of an automatic setup: the few system changes the app needs and an account
# cannot make for itself; and, on its own, a restart of the Spark ("reboot"). Each action is a fixed command; the arguments only name which ones to take.
# The password arrives on standard input, goes to sudo on its standard input, and is in no command line,
# file or log. Without a password, sudo is asked not to ask (it works where the account needs none).
ADMIN = r"""
import json, os, pwd, subprocess, sys, time

user = pwd.getpwuid(os.getuid()).pw_name
password = sys.stdin.readline().rstrip("\n")
wanted = [a for a in sys.argv[1:] if a]
out = {"done": [], "failed": None, "output": []}


def hide(text):
    return text.replace(password, "(hidden)") if password else text


def sudo(cmd, timeout):
    args = (["sudo", "-S", "-k", "-p", "", "--"] if password else ["sudo", "-n", "--"]) + cmd
    try:
        done = subprocess.run(args, input=(password + "\n") if password else "", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout)
        return done.returncode, hide(done.stdout)
    except subprocess.TimeoutExpired:
        return 124, "it took longer than %d seconds" % timeout
    except OSError as exc:
        return 127, str(exc)


APT = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-o", "DPkg::Lock::Timeout=300", "-q", "-y"]
packages = [a[4:] for a in wanted if a.startswith("pkg-") and a[4:] in ("python3-venv", "tmux")]
steps = []
if "docker-start" in wanted:
    steps.append(("docker-start", [["systemctl", "start", "docker"]], 120))
if "docker-group" in wanted:
    steps.append(("docker-group", [["usermod", "-aG", "docker", user]], 60))
if packages:
    steps.append(("packages", [APT + ["install", "--no-install-recommends"] + packages], 1200))
if wanted == ["reboot"]:
    # The password is checked first; then the restart is set for three seconds later, so that this
    # command can answer before the connection goes.
    steps.append(("reboot", [["true"], ["systemd-run", "--on-active=3", "--unit=asaw-gateway-reboot-%d" % int(time.time()),
                                        "--description=Restart asked for from the Sovereign AI dashboard", "/bin/systemctl", "reboot"]], 60))
for name, commands, limit in steps:
    for cmd in commands:
        code, text = sudo(cmd, limit)
        if code != 0 and name == "packages" and ("unable to locate package" in text.lower() or "no installation candidate" in text.lower()):
            sudo(APT + ["update"], 600)                     # the package lists were stale: fetch them once, then try again
            code, text = sudo(cmd, limit)
        out["output"] += [line[:400] for line in text.splitlines() if line.strip()][-20:]
        if code != 0:
            out["failed"] = {"action": name, "code": code}
            break
    if out["failed"]:
        break
    out["done"].append(name)
password = ""
print(json.dumps(out))
"""


def admin_run(t: Target, password: str, actions: Sequence[str], timeout: float = 1500) -> Tuple[int, str, str]:
    """Run ADMIN on the Spark with the access key; the password travels on standard input only."""
    remote = "python3 -c " + shlex.quote(ADMIN) + "".join(" " + shlex.quote(a) for a in actions)
    return _finish(base_args(t) + [t.address, remote], (password or "") + "\n", timeout)


def send_archive(t: Target, remote_dir: str, write: Callable[[IO[bytes]], None], timeout: float = 600) -> Tuple[int, str, str]:
    """Stream a gzipped tar to the Spark, where RECEIVE unpacks it into remote_dir."""
    return send_stream(t, RECEIVE, [remote_dir], write, timeout)


def send_stream(t: Target, script: str, argv: Sequence[str], write: Callable[[IO[bytes]], None], timeout: float = 600) -> Tuple[int, str, str]:
    """Run a fixed bash script on the Spark and stream data to its standard input.

    `write` is given the pipe and writes into it. Returns (exit code, stdout, stderr).
    The script travels as an argument of `bash -c` this once, because standard input carries the data.
    """
    remote = "bash -c " + shlex.quote(script) + " asaw-receive" + "".join(" " + shlex.quote(a) for a in argv)
    cmd = base_args(t) + [t.address, remote]
    try:
        link = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **windows.QUIET)
    except OSError as exc:
        return 255, "", str(exc)
    windows.tie(link)
    failure = [""]

    def feed() -> None:
        try:
            write(link.stdin)                                    # type: ignore[arg-type]
        except (OSError, ValueError) as exc:                     # the Spark closed the pipe: its own message says why
            failure[0] = str(exc)
        finally:
            try:
                link.stdin.close()                               # type: ignore[union-attr]
            except OSError:
                pass

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    try:
        out, err = _collect(link, timeout)
    except subprocess.TimeoutExpired:
        link.kill()
        link.wait(5)
        return 255, "", "timed out"
    feeder.join(5)
    return link.returncode, out, err or failure[0]


def _collect(link: "subprocess.Popen", timeout: float) -> Tuple[str, str]:
    """Read what the remote side printed while another thread writes its standard input."""
    chunks: dict = {"out": b"", "err": b""}

    def drain(name: str, stream: IO[bytes]) -> None:
        chunks[name] = stream.read()

    readers = [threading.Thread(target=drain, args=("out", link.stdout), daemon=True),
               threading.Thread(target=drain, args=("err", link.stderr), daemon=True)]
    for reader in readers:
        reader.start()
    try:
        link.wait(timeout)
        for reader in readers:
            reader.join(5)
    finally:
        for stream in (link.stdout, link.stderr):
            try:
                stream.close()                                   # type: ignore[union-attr]
            except (OSError, ValueError):
                pass
    return chunks["out"].decode("utf-8", "replace"), chunks["err"].decode("utf-8", "replace")
