"""Running a command on the Spark for the system assistant.

A command runs as the app's own account, in its home folder, with an environment that holds none of
the app's keys, and its output is cleaned of anything that looks like a secret before the model, the
page or the log sees it. A read-only check runs without a shell when it is a single command. A
confirmed change runs in bash; when it uses sudo, the password the operator typed for this one command
goes to `sudo -v` on standard input and is gone after that: it is in no command line, no environment
variable, no file and no log. The command is stopped when it takes too long or the operator stops it.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

KEEP_OUTPUT = 200_000                    # characters of output kept per command (the end, where results are)
READ_TIMEOUT = 60.0
CHANGE_TIMEOUT = 3600.0
SAFE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "SHELL", "XDG_RUNTIME_DIR", "TZ")

# A changed command runs inside this wrapper. With "--sudo" the first line on standard input is the password:
# sudo -v reads it from a here-string (sudo's parent is this shell, so the commands below use the same
# credential) and the variable is emptied at once. The command itself gets no standard input.
WRAPPER = r'''
set -o pipefail
if [ "$1" = "--sudo" ]; then
  IFS= read -r __pw || __pw=""
  if ! sudo -S -p '' -v <<<"$__pw" 2>/dev/null; then __pw=""; echo "sudo did not accept the password." >&2; exit 97; fi
  __pw=""; unset __pw
fi
exec </dev/null
eval "$2"
__rc=$?
[ "$1" = "--sudo" ] && sudo -k
exit $__rc
'''

SECRET_LINE = re.compile(r"(?i)\b([A-Z0-9_]*(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|auth[_-]?key)[A-Z0-9_]*)"
                         r"(\s*[=:]\s*)(['\"]?)([^\s'\"]{6,})")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)", re.S)
KNOWN_SHAPES = re.compile(r"\b(hf_[A-Za-z0-9]{20,}|tskey-[A-Za-z0-9_-]{8,}|nvapi-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|"
                          r"sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})")


def clean_env(home: str | None = None) -> dict[str, str]:
    """The environment a command gets: the basics, no key of the app and no pager that waits for a keypress."""
    env = {k: v for k, v in os.environ.items() if k in SAFE_ENV}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env["HOME"] = home or env.get("HOME") or str(Path.home())
    env.update(PAGER="cat", SYSTEMD_PAGER="", GIT_PAGER="cat", TERM="dumb", DEBIAN_FRONTEND="noninteractive",
               SYSTEMD_COLORS="0", NO_COLOR="1")
    return env


def known_secrets() -> list[str]:
    """Values the output must never show: the app's own keys, from its environment."""
    out = []
    for key, value in os.environ.items():
        if value and len(value) >= 8 and re.search(r"TOKEN|KEY|SECRET|PASSWORD", key, re.I):
            out.append(value)
    return out


def redact(text: str, extra: list[str] | tuple[str, ...] = ()) -> str:
    for value in list(extra) + known_secrets():
        if value and len(value) >= 6:
            text = text.replace(value, "(hidden)")
    text = PRIVATE_KEY.sub("(a private key, hidden)", text)
    text = KNOWN_SHAPES.sub("(hidden)", text)
    return SECRET_LINE.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + "(hidden)", text)


class Run:
    """One command while it runs, and what came of it."""

    def __init__(self, command: str) -> None:
        self.command = command
        self.output = ""
        self.exit_code: int | None = None
        self.started = time.time()
        self.seconds = 0.0
        self.timed_out = False
        self.stopped = False
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def stop(self) -> None:
        """Stop the command and everything it started (sudo passes the signal on to what it runs)."""
        self.stopped = True
        self._kill()

    def _kill(self) -> None:
        proc = self._proc
        if not proc or proc.poll() is not None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            try:
                proc.wait(5)
                return
            except subprocess.TimeoutExpired:
                continue

    def _add(self, chunk: str) -> None:
        with self._lock:
            self.output = (self.output + chunk)[-KEEP_OUTPUT:]

    def text(self, secrets: tuple[str, ...] = ()) -> str:
        with self._lock:
            return redact(self.output, secrets)


def execute(run: Run, *, argv: list[str] | None = None, password: str | None = None, timeout: float = READ_TIMEOUT,
            home: str | None = None, on_output: Callable[[], None] | None = None) -> Run:
    """Run `run.command`: as `argv` without a shell when given, otherwise in bash; with sudo's credential when
    `password` is not None. Waits until it ends, is stopped or times out."""
    home = home or str(Path.home())
    if argv:
        cmd = list(argv)
    else:
        cmd = ["bash", "-c", WRAPPER, "asaw-system-assistant", "--sudo" if password is not None else "--plain", run.command]
    try:
        proc = subprocess.Popen(cmd, cwd=home, env=clean_env(home), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        run.output, run.exit_code = "It could not be started: %s" % exc, 127
        return run
    run._proc = proc
    try:
        if password is not None and proc.stdin:
            proc.stdin.write((password + "\n").encode("utf-8", "replace"))
        if proc.stdin:
            proc.stdin.close()
    except OSError:
        pass
    password = None

    def read() -> None:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(65536)
            if not chunk:
                break
            run._add(chunk.decode("utf-8", "replace"))
            if on_output:
                on_output()

    reader = threading.Thread(target=read, daemon=True, name="system-assistant-output")
    reader.start()
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        run.timed_out = True
        run._kill()
    reader.join(5)
    run.exit_code = proc.returncode if proc.returncode is not None else -1
    run.seconds = round(time.time() - run.started, 2)
    if run.timed_out:
        run._add("\n[stopped after %d seconds]" % int(timeout))
    elif run.stopped:
        run._add("\n[stopped by the operator]")
    return run


def sudo_mode(home: str | None = None) -> str:
    """How sudo behaves for this account: "passwordless", "password" or "none" (not an administrator)."""
    try:
        done = subprocess.run(["sudo", "-n", "true"], env=clean_env(home), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "none"
    if done.returncode == 0:
        return "passwordless"
    return "none" if "not in the sudoers" in (done.stderr or "") or "not allowed" in (done.stderr or "") else "password"
