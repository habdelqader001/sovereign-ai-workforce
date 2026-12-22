"""The screen of the Spark itself, for the AI System Assistant.

A run's desktop (box.py) is sealed off. This one is the opposite: the programs on it are the machine's own and run as the
account that runs the app. Two screens are possible, and which one is used follows from the machine:

  person's   somebody is logged in to a desktop (X11) with this account and it is not locked: that screen is used
  own        nobody is: a screen is made in memory, so that a Spark without a monitor has one too. It has its own session
             bus and ends with everything on it when it is closed.

NVIDIA NOCA's computer controller, which looks and clicks, still runs in a container without a network. It is handed the
screen's socket and the session's bus and nothing else.
"""
from __future__ import annotations

import configparser
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from ..config import settings
from ..logging_utils import get_logger, log
from .box import Desktop, DesktopError, option

logger = get_logger("desktop.screen")

X_SOCKETS = Path("/tmp/.X11-unix")
SESSION_PROGRAMS = ("gnome-shell", "gnome-session-b", "gnome-session-binary", "xfce4-session", "plasmashell", "cinnamon", "mate-session")
WANTED = ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE", "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP")
CHROMIUM = re.compile(r"(google-chrome|chromium|brave|microsoft-edge)", re.I)
PROGRAM = r"^[A-Za-z0-9][A-Za-z0-9 ._+-]{0,79}$"


def _loginctl(*args: str) -> str:
    try:
        return subprocess.run(["loginctl", *args], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def person_session() -> tuple[dict[str, str] | None, str]:
    """The environment of the desktop a person of this account is logged in to, or None and why there is none to use."""
    why = "nobody is logged in at the Spark's screen"
    for line in _loginctl("list-sessions", "--no-legend").splitlines():
        if not line.split():
            continue
        facts = dict(p.split("=", 1) for p in _loginctl("show-session", line.split()[0], "-p", "User", "-p", "Type", "-p", "Class", "-p", "State", "-p", "LockedHint").splitlines() if "=" in p)
        if facts.get("User") != str(os.getuid()) or facts.get("Class") != "user" or facts.get("Type") not in ("x11", "wayland") or facts.get("State") == "closing":
            continue
        if facts["Type"] == "wayland":
            why = "the person at the Spark's screen is logged in with Wayland, which does not let programs be operated"
            continue
        if facts.get("LockedHint") == "yes":
            why = "the Spark's screen is locked"
            continue
        env = _session_env()
        if env:
            return env, ""
        why = "the desktop at the Spark's screen could not be joined"
    return None, why


def about(env: dict[str, str] | None, why: str) -> str:
    """Which screen the assistant is on, in words for the model: a black screen that nobody explained looks like a fault."""
    if env:
        return "your screen is the desktop of the person who is logged in at the Spark; the pointer is theirs too"
    return ("your screen is one of the Spark's own, made in memory because " + why + ". It works, starts empty and black, and is not what a monitor shows; open_program puts a program on it. "
            "Nobody has to log in for it, and you cannot log anybody in at the Spark's own login screen: the operator does that there")


def _session_env() -> dict[str, str] | None:
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != os.getuid() or (proc / "comm").read_text().strip() not in SESSION_PROGRAMS:
                continue
            raw = (proc / "environ").read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        env = {k: v for k, v in (e.split("=", 1) for e in raw if "=" in e) if k in WANTED}
        if re.fullmatch(r":\d+(\.\d+)?", env.get("DISPLAY", "")) and Path(env.get("XAUTHORITY", "")).is_file() and env.get("DBUS_SESSION_BUS_ADDRESS", "").startswith("unix:path="):
            return env
    return None


def programs() -> dict[str, dict[str, Any]]:
    """The programs of the machine's menu, by name: what a person could start there."""
    found: dict[str, dict[str, Any]] = {}
    for folder in ("/usr/share/applications", "/var/lib/snapd/desktop/applications", str(Path.home() / ".local/share/applications")):
        for path in sorted(Path(folder).glob("*.desktop")):
            entry = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                entry.read(path, encoding="utf-8")
                d = entry["Desktop Entry"]
            except (configparser.Error, KeyError, OSError, UnicodeDecodeError):
                continue
            if d.get("Type") != "Application" or d.get("NoDisplay", "").lower() == "true" or d.get("Hidden", "").lower() == "true" or not d.get("Exec"):
                continue
            name = (d.get("Name") or path.stem).strip()
            found[name] = {"id": path.stem, "file": str(path), "exec": d["Exec"], "terminal": d.get("Terminal", "").lower() == "true"}
    return found


def find_program(name: str) -> tuple[str, dict[str, Any]] | None:
    """By its name in the menu, then by the name of its file or command, then by a part of its name when only one has it."""
    known, want = programs(), " ".join(name.lower().split())
    for test in (lambda n, p: n.lower() == want, lambda n, p: p["id"].lower() == want or os.path.basename(p["exec"].split()[0]).lower() == want):
        for n, p in known.items():
            if test(n, p):
                return n, p
    part = [(n, p) for n, p in known.items() if want in n.lower() or want.replace(" ", "-") in p["id"].lower()]
    return part[0] if len(part) == 1 else None


class Screen(Desktop):
    """The same way in as a run's desktop (a socket, a certificate, a token), to another place."""

    def __init__(self, home: str | None = None, folder: Path | None = None, own: bool | None = None):
        super().__init__(folder=folder or settings().var_dir / "run" / ("s" + secrets.token_hex(4)))
        self.name = "asaw-screen-" + secrets.token_hex(5)
        self.home = home or str(Path.home())
        env, self.why_own = (None, "asked for") if own else person_session()
        self.person = env
        self.env: dict[str, str] = {}
        self._bus: subprocess.Popen[bytes] | None = None
        self._started: list[subprocess.Popen[bytes]] = []
        self.display_id: str | None = None

    @property
    def kind(self) -> str:
        return "person" if self.person else "own"

    # -- life -------------------------------------------------------------------------------------------
    def command(self) -> list[str]:
        cmd = ["docker", "run", "-d", "--rm", "--name", self.name, "--hostname", socket.gethostname(),       # the screen's cookie holds the machine's name
               "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               # Ubuntu's session bus answers no program under Docker's AppArmor profile; the other limits stay
               "--security-opt", "apparmor=unconfined",
               # a window belongs to a program by its process number, which only means something among the machine's own processes
               "--pid", "host", "--user", f"{os.getuid()}:{os.getgid()}", "--ipc", "private", "--shm-size", "256m",
               "--pids-limit", "256", "--cpus", "2", "--memory", "1024m", "--memory-swap", "1024m", "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777",
               "-v", f"{X_SOCKETS}:{X_SOCKETS}:rw", "-v", f"{self.folder}:/run/desktop:ro", "-v", f"{self.folder / 'io'}:/run/desktop-io:rw", "-v", f"{self.folder / 'passwd'}:/etc/passwd:ro",
               "-e", "DISPLAY=" + self.env["DISPLAY"], "-e", "DBUS_SESSION_BUS_ADDRESS=unix:path=" + self._bus_path(), "--label", "asaw.screen=true", "--label", _home_label()]
        if self.person:
            for bus in (self._bus_path(), os.path.join(self.env.get("XDG_RUNTIME_DIR") or os.path.dirname(self._bus_path()), "at-spi")):
                if os.path.exists(bus):
                    cmd += ["-v", f"{bus}:{bus}"]
        else:                                                         # its two buses are in its own folder, seen in there under the same name
            cmd += ["-v", f"{self.folder}:{self.folder}:ro", "-e", "SCREEN_MADE=1", "-e", f"DESKTOP_SIZE={self.width}x{self.height}"]
        return cmd + ["--entrypoint", "/opt/desktop/screen.sh", str(option("image", "asaw-desktop:1"))]

    def _bus_path(self) -> str:
        return self.env["DBUS_SESSION_BUS_ADDRESS"].split("unix:path=", 1)[1].split(",")[0]

    def start(self, timeout_s: float = 45) -> "Screen":
        t = time.monotonic()
        self.folder.mkdir(parents=True, mode=0o700)
        try:
            (self.folder / "io").mkdir(mode=0o700)
            self._credentials()
            (self.folder / "passwd").write_text(f"root:x:0:0:root:/nonexistent:/usr/sbin/nologin\nagent:x:{os.getuid()}:{os.getgid()}:Agent:/tmp/home:/bin/sh\n")
            if self.person:
                self._join()
            else:
                self._make()
            res = subprocess.run(self.command(), capture_output=True, text=True, timeout=60)
            if res.returncode != 0:
                raise DesktopError("the screen did not start: " + res.stderr.strip()[-400:])
            while not self.ready():
                if not self.running():
                    raise DesktopError("the screen ended while it was starting")
                if time.monotonic() - t > timeout_s:
                    raise DesktopError("the screen did not become ready in time:\n" + self.logs()[-1500:])
                time.sleep(0.2)
            self._measure()
        except BaseException:
            self.stop()
            raise
        self.started_in = round(time.monotonic() - t, 2)
        if self.person:
            self.tell("The AI System Assistant is using this screen", "It was allowed on the dashboard and can be stopped there.")
        log(logger, "screen_started", name=self.name, screen=self.kind, seconds=self.started_in)
        return self

    def _join(self) -> None:
        self.env = dict(self.person)
        shutil.copyfile(self.env["XAUTHORITY"], self.folder / "xauth")
        os.chmod(self.folder / "xauth", 0o600)

    def _make(self) -> None:
        """A display number nobody uses, a cookie only this account can read, and a session bus of its own."""
        size = str(settings().get("system_assistant.screen_size", "1440x900"))
        self.width, self.height = (int(n) for n in size.split("x"))
        X_SOCKETS.mkdir(mode=0o1777, exist_ok=True)
        number = next((n for n in range(70, 100) if _free(X_SOCKETS / f"X{n}")), None)
        if number is None:
            raise DesktopError("there is no free display number")
        auth = self.folder / "xauth"
        auth.touch(mode=0o600)
        subprocess.run(["xauth", "-q", "-f", str(auth), "add", f":{number}", ".", secrets.token_hex(16)], check=True, capture_output=True, timeout=10)
        bus, runtime = self.folder / "bus", self.folder / "rt"
        runtime.mkdir(mode=0o700)
        if len(str(runtime / "at-spi" / "bus_99")) > 100:
            raise DesktopError("the app's folder has too long a path for the sockets of a screen")
        self._bus = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--nopidfile", "--address=unix:path=" + str(bus)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=self._environment({"DISPLAY": f":{number}", "XAUTHORITY": str(auth), "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(bus)}) | {"XDG_RUNTIME_DIR": str(runtime)}, start_new_session=True)
        (self.folder / "bus.pid").write_text(str(self._bus.pid))
        for _ in range(100):
            if bus.exists():
                break
            time.sleep(0.05)
        self.env = {"DISPLAY": f":{number}", "XAUTHORITY": str(auth), "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(bus), "XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}
        # what programs show is told over a second bus, which this program keeps; it is started by the first bus when somebody asks for it
        launcher = next((p for p in ("/usr/libexec/at-spi-bus-launcher", "/usr/lib/at-spi2-core/at-spi-bus-launcher") if os.path.exists(p)), None)
        if launcher is None:
            raise DesktopError("the accessibility service (at-spi2-core) is not installed on the Spark")
        self._started.append(subprocess.Popen([launcher, "--launch-immediately"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                              env=self._environment(self.env) | {"XDG_RUNTIME_DIR": str(runtime)}, start_new_session=True))

    def _environment(self, env: dict[str, str]) -> dict[str, str]:
        """What a program gets that is started on the screen: the basics and the screen, none of the app's keys."""
        from ..sysadmin.runner import clean_env
        out = clean_env(self.home)
        for key in ("TERM", "NO_COLOR", "PAGER", "GIT_PAGER", "SYSTEMD_PAGER", "DEBIAN_FRONTEND"):
            out.pop(key, None)
        out |= env | {"GTK_MODULES": "gail:atk-bridge", "QT_ACCESSIBILITY": "1", "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1", "ACCESSIBILITY_ENABLED": "1", "GNOME_ACCESSIBILITY": "1"}
        if self.kind == "own":                                        # a screen in memory has no graphics card behind it
            out |= {"GSK_RENDERER": "cairo", "LIBGL_ALWAYS_SOFTWARE": "1", "WEBKIT_DISABLE_COMPOSITING_MODE": "1", "GVFS_DISABLE_FUSE": "1"}
        return out

    def _measure(self) -> None:
        shown = self.http("computer").get("/screenshot/screen", timeout=15).json()["data"]["displays"]
        main = next((d for d in shown if d.get("primary")), shown[0])
        self.display_id = main["display_id"]
        self.left, self.top = int(main["bounds_desktop_px"]["x"]), int(main["bounds_desktop_px"]["y"])
        self.width, self.height = int(main["bounds_desktop_px"]["width"]), int(main["bounds_desktop_px"]["height"])

    def ready(self) -> bool:
        try:
            return self.http("computer").get("/health/ready", timeout=5).status_code == 200
        except Exception:                                             # not there yet: the caller has the time limit
            return False

    def alive(self) -> bool:
        return bool(self._clients) and self.running() and self.ready()

    def stop(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients = {}
        subprocess.run(["docker", "stop", "-t", "3", self.name], capture_output=True, text=True, timeout=30)
        if self.kind == "own":
            for proc in self._started:
                _end(proc.pid)
            _end_all(self.folder)
            if self._bus:
                _end(self._bus.pid)
                try:
                    self._bus.wait(3)
                except subprocess.TimeoutExpired:
                    self._bus.kill()
            for proc in self._started:
                proc.poll()                                           # so that none stays behind as a zombie
            number = self.env.get("DISPLAY", ":").lstrip(":")
            if number.isdigit():
                _tidy(X_SOCKETS / f"X{number}")
        self._started = []
        _remove(self.folder)

    # -- programs ---------------------------------------------------------------------------------------
    def launch(self, app: str, document: str | None = None) -> None:
        found = find_program(app)
        if found is None:
            raise DesktopError(f"there is no program called {app} in the menu")
        words = [w for w in _words(found[1]["exec"]) if not re.fullmatch(r"%[a-zA-Z]", w)]
        if document:
            words.append(document)
        self.run(words)

    def run(self, argv: list[str]) -> None:
        if CHROMIUM.search(os.path.basename(argv[0])):
            argv = [argv[0], "--force-renderer-accessibility", "--no-first-run", *argv[1:]]        # else its pages name nothing
        try:
            self._started.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=self.home,
                                                  env=self._environment(self.env), start_new_session=True))
        except OSError as exc:
            raise DesktopError(f"{argv[0]} could not be started: {exc.strerror}") from exc

    def raise_window(self, window: dict[str, Any]) -> None:
        """Bring a window to the front, as a click on it in the bar of windows would. The tool for it is in the container."""
        number = re.search(r"(\d+)$", str(window.get("native_id") or ""))
        by = ["-i", "-a", hex(int(number.group(1)))] if number else ["-F", "-a", window.get("title") or ""]
        res = subprocess.run(["docker", "exec", "-e", "DISPLAY=" + self.env["DISPLAY"], "-e", "XAUTHORITY=/run/desktop/xauth", self.name, "wmctrl", *by], capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            raise DesktopError("the window could not be brought to the front")

    def tell(self, title: str, text: str) -> None:
        """A note on the person's own screen. Nothing depends on it."""
        try:
            subprocess.run(["notify-send", "-a", "Sovereign AI Workforce", title, text], env=self._environment(self.env), capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


def _words(line: str) -> list[str]:
    import shlex
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def _end(pid: int) -> None:
    """End a program that was started here, with what it started."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass


def _end_all(folder: Path) -> None:
    """End every program that was started on a screen of its own, also those that programs started: they carry the address of its bus,
    which no other program on the machine has."""
    mark = ("DBUS_SESSION_BUS_ADDRESS=unix:path=" + str(folder / "bus")).encode()

    def there() -> list[int]:
        out = []
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                if proc.stat().st_uid == os.getuid() and int(proc.name) != os.getpid() and any(e == mark or e.startswith(mark + b",") for e in (proc / "environ").read_bytes().split(b"\0")):
                    out.append(int(proc.name))
            except (OSError, ValueError):
                continue
        return out

    for sig, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0)):
        for pid in there():
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        end = time.monotonic() + wait
        while there() and time.monotonic() < end:
            time.sleep(0.1)


def _remove(folder: Path) -> None:
    """Remove a screen's folder. GNOME's file services mount folders of their own in it, which are let go first."""
    for name in ("gvfs", "doc"):
        if (folder / "rt" / name).is_dir() or os.path.ismount(folder / "rt" / name):
            subprocess.run(["fusermount3" if shutil.which("fusermount3") else "fusermount", "-u", "-z", str(folder / "rt" / name)], capture_output=True, timeout=10)
    shutil.rmtree(folder, ignore_errors=True)


def _free(path: Path) -> bool:
    return not path.exists() or _tidy(path)


def _tidy(path: Path) -> bool:
    """Remove the socket of a screen of this account that is no longer there."""
    try:
        if path.lstat().st_uid != os.getuid():
            return False
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(1)
            s.connect(str(path))
        return False                                                  # somebody answers
    except ConnectionRefusedError:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return not path.exists()


def _home_label() -> str:
    from ..ingest import toolbox
    return toolbox._home_label()


def leftovers() -> int:
    """Screens of this installation that outlived the API: ended, with their bus and their folder with the short-lived keys."""
    from ..ingest import toolbox
    ids = toolbox.leftover_containers("asaw.screen")
    for folder in (settings().var_dir / "run").glob("s????????"):
        if folder.is_symlink() or not ((folder / "cert.pem").is_file() or (folder / "rt").is_dir()):
            continue
        _end_all(folder)
        try:
            pid = int((folder / "bus.pid").read_text())
            if str(folder / "bus") in Path(f"/proc/{pid}/cmdline").read_text():
                _end(pid)
        except (OSError, ValueError):
            pass
        _remove(folder)
    for path in X_SOCKETS.glob("X[7-9][0-9]"):
        _tidy(path)
    return len(ids)


def available() -> tuple[bool, str]:
    """Can a screen be used on this machine, and if not, what is missing."""
    for tool in ("docker", "dbus-daemon", "xauth"):
        if not shutil.which(tool):
            return False, f"the program {tool} is missing on the Spark"
    try:
        res = subprocess.run(["docker", "image", "inspect", str(option("image", "asaw-desktop:1"))], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False, "Docker does not answer"
    return (True, "") if res.returncode == 0 else (False, "setup")
