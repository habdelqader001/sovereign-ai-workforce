"""The desktop's container: how it starts, how it is reached and how it ends.

A run that needs a screen gets a desktop of its own, thrown away afterwards. It is boxed in like the other sandboxes
of this project (see sandbox/runner.py) and has no network interface at all:

  in    two Unix sockets in a private folder lead to NVIDIA NOCA's computer and browser controllers, each with a
        certificate and a token made for this one desktop
  out   nothing, unless the run was allowed web sites: then a third socket leads to a proxy on the host that lets
        through only those (egress.py)

Documents are mounted read-only and copied to the desktop's own Documents folder, so a program there can only ever
change a copy. No home folder, key, Docker socket or GPU of this machine is visible inside.
"""
from __future__ import annotations

import os
import secrets
import shutil
import ssl
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from ..config import settings
from ..ingest import toolbox
from ..logging_utils import get_logger, log
from .egress import Egress

logger = get_logger("desktop")

SCOPES = "computer.observe.visual,computer.observe.semantic,computer.act.visual,computer.act.semantic"      # not computer.debug
APPS: dict[str, list[str]] = {
    "text_editor": ["mousepad"],
    "spreadsheet": ["soffice", "--norestore", "--nologo", "--calc"],
    "writer": ["soffice", "--norestore", "--nologo", "--writer"],
}


class DesktopError(RuntimeError):
    pass


def option(name: str, default: Any) -> Any:
    return settings().get("desktop." + name, default)


class Desktop:
    def __init__(self, documents: Path | None = None, sites: list[str] | None = None, on_request: Any = None, folder: Path | None = None):
        self.name = "asaw-desktop-" + secrets.token_hex(5)
        self.folder = folder or settings().var_dir / "run" / ("d" + secrets.token_hex(4))        # short: a socket's path has a limit
        self.documents = documents.resolve() if documents else None
        self.width, self.height = (int(n) for n in str(option("size", "1280x800")).split("x"))
        self.egress = Egress(self.folder / "egress.sock", sites, on_request, option("internal_sites", {})) if sites else None
        self._tls: ssl.SSLContext | None = None
        self._tokens: dict[str, str] = {}
        self._clients: dict[str, httpx.Client] = {}
        self.started_in = 0.0

    # -- life -------------------------------------------------------------------------------------------
    def command(self) -> list[str]:
        cmd = ["docker", "run", "-d", "--rm", "--name", self.name, "--hostname", "desktop",
               "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--init",
               "--user", f"{os.getuid()}:{os.getgid()}", "--ipc", "private", "--shm-size", "512m",
               "--pids-limit", str(option("pids", 1024)), "--cpus", str(option("cpus", 4)),
               "--memory", f"{option('memory_mb', 4096)}m", "--memory-swap", f"{option('memory_mb', 4096)}m",
               "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g,mode=1777", "--tmpfs", f"/home/agent:rw,nosuid,nodev,size=1g,uid={os.getuid()},gid={os.getgid()},mode=700",
               "-v", f"{self.folder}:/run/desktop:ro", "-v", f"{self.folder / 'io'}:/run/desktop-io:rw", "-v", f"{self.folder / 'passwd'}:/etc/passwd:ro", "-e", f"DESKTOP_SIZE={self.width}x{self.height}", "--label", "asaw.desktop=true", "--label", toolbox._home_label()]
        if self.documents:
            cmd += ["-v", f"{self.documents}:/data:ro"]
        return cmd + [str(option("image", "asaw-desktop:1"))]

    def start(self, timeout_s: float = 60) -> "Desktop":
        t = time.monotonic()
        self.folder.mkdir(parents=True, mode=0o700)
        try:
            (self.folder / "io").mkdir(mode=0o700)                    # the only place of this machine the desktop can write to: its two sockets
            self._credentials()
            # the session bus wants to know the name of the account it runs under
            (self.folder / "passwd").write_text(f"root:x:0:0:root:/nonexistent:/usr/sbin/nologin\nagent:x:{os.getuid()}:{os.getgid()}:Agent:/home/agent:/bin/sh\n")
            if self.egress:
                self.egress.start()
            res = subprocess.run(self.command(), capture_output=True, text=True, timeout=60)
            if res.returncode != 0:
                raise DesktopError("the desktop did not start: " + res.stderr.strip()[-400:])
            while not self.ready():
                if not self.running():
                    raise DesktopError("the desktop ended while it was starting")
                if time.monotonic() - t > timeout_s:
                    raise DesktopError("the desktop did not become ready in time:\n" + self.logs()[-1500:])
                time.sleep(0.2)
        except BaseException:
            self.stop()
            raise
        self.started_in = round(time.monotonic() - t, 2)
        log(logger, "desktop_started", name=self.name, seconds=self.started_in, sites=self.egress.sites if self.egress else [])
        return self

    def ready(self) -> bool:
        try:
            return (self.http("computer").get("/health/ready", timeout=5).status_code == 200
                    and self.http("browser").get("/health", timeout=5).status_code == 200)
        except (httpx.HTTPError, OSError):
            return False

    def running(self) -> bool:
        res = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", self.name], capture_output=True, text=True, timeout=20)
        return res.stdout.strip() == "true"

    def stop(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients = {}
        subprocess.run(["docker", "kill", self.name], capture_output=True, text=True, timeout=30)
        if self.egress:
            self.egress.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def __enter__(self) -> "Desktop":
        return self.start()

    def __exit__(self, *_: Any) -> None:
        self.stop()

    def logs(self) -> str:
        res = subprocess.run(["docker", "exec", self.name, "sh", "-c", "tail -n 15 /tmp/logs/*.log"], capture_output=True, text=True, timeout=20)
        return res.stdout + res.stderr

    # -- reaching it ------------------------------------------------------------------------------------
    def _credentials(self) -> None:
        """A certificate and two tokens that live as long as this desktop."""
        made = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc", "-days", "2", "-subj", "/CN=localhost",
                               "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1", "-keyout", str(self.folder / "key.pem"), "-out", str(self.folder / "cert.pem")],
                              capture_output=True, text=True, timeout=30)
        if made.returncode != 0:
            raise DesktopError("no certificate could be made: " + made.stderr[-300:])
        for service, scopes in (("computer", "\t" + SCOPES), ("browser", "")):
            self._tokens[service] = secrets.token_urlsafe(32)
            path = self.folder / (service + ".token")
            path.touch(mode=0o600)
            path.write_text(self._tokens[service] + scopes + "\n")
        os.chmod(self.folder / "key.pem", 0o600)
        self._tls = ssl.create_default_context(cafile=str(self.folder / "cert.pem"))

    def http(self, service: str) -> httpx.Client:
        path = self.folder / "io" / (service + ".sock")
        if not stat.S_ISSOCK(os.lstat(path).st_mode):                 # the desktop made it: never follow a link to a socket of this machine
            raise DesktopError("the desktop's connection is not a socket")
        if service not in self._clients:
            self._clients[service] = httpx.Client(
                transport=httpx.HTTPTransport(uds=str(path), verify=self._tls), base_url="https://localhost",
                headers={"Authorization": "Bearer " + self._tokens[service]}, timeout=45, trust_env=False)
        return self._clients[service]

    def launch(self, app: str, document: str | None = None) -> None:
        """Start one of the known programs, optionally with a document from the desktop's Documents folder."""
        argv = list(APPS[app]) + ([f"/home/agent/Documents/{document}"] if document else [])
        env = ["-e", "DISPLAY=:1", "-e", "XAUTHORITY=/tmp/.Xauthority", "-e", "HOME=/home/agent", "-e", "SAL_USE_VCLPLUGIN=gtk3", "-e", "XDG_RUNTIME_DIR=/tmp/runtime"]
        bus = subprocess.run(["docker", "exec", self.name, "sh", "-c", "cat /tmp/session-bus"], capture_output=True, text=True, timeout=20).stdout.strip()
        res = subprocess.run(["docker", "exec", "-d", *env, "-e", "DBUS_SESSION_BUS_ADDRESS=" + bus, self.name, *argv], capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            raise DesktopError(f"{app} could not be started: {res.stderr.strip()[-300:]}")


def leftovers() -> int:
    """Desktops of this installation that outlived the API, stopped, and their folders with the short-lived keys, removed."""
    ids = toolbox.leftover_containers("asaw.desktop")
    for folder in (settings().var_dir / "run").glob("d????????"):
        if (folder / "cert.pem").is_file() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)
    return len(ids)
