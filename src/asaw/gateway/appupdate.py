"""The Mac app replaces itself with a newer published version.

A release can carry the whole Mac app as a zip, made on GitHub, signed with the publisher's Developer ID
and checked by Apple. The zip's SHA-256 is in the release's signed release.json ("mac"), so it counts
only when the publisher's release key signed it, like every other file of a release. After unpacking,
the new app must also:
  - be signed by the same Apple developer team as the app that runs now, and be accepted by Gatekeeper
    (Apple checked it);
  - be the same app (bundle identifier) and say it is that version;
  - hold exactly the dashboard files that the release lists.
A test build (signed "ad hoc", so with no team) never replaces itself, and neither does an app that
runs from the disk image or that this user may not change.

The new app is put in place when nothing is under way on the Spark and no dashboard page has asked for
anything for a while, or at once when the person says so. A small helper outside the app does that: it
lets the app quit (the app stops its gateway), moves the old app aside, puts the new one in its place
and opens it. When the new one's gateway does not answer within two minutes, the old app goes back and
that version is not tried again.
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import releases

APP_NAME = "Sovereign AI Workforce.app"         # the name inside the zip; the app on this Mac may have been renamed
ZIP = "Sovereign-AI-Workforce.zip"
MAX_ZIP = 200 << 20
IDLE = 600                 # no dashboard page has asked for anything this long: a restart bothers nobody
TICK_EVERY = 60
RETRY_EVERY = 900          # after a download that did not work
GIVE_UP_AFTER = 300        # the helper was started but this gateway still runs: the app did not quit

_SHA = re.compile(r"^[0-9a-f]{64}\Z")
_TEAM = re.compile(r"^[A-Z0-9]{10}\Z")
_BUNDLE_ID = re.compile(r"^[A-Za-z0-9.-]{1,200}\Z")

# The helper. It runs on its own (the gateway and the app are about to stop) and uses nothing from the app,
# whose files it moves. Its words go to gateway.out.
HELPER = r'''
app_pid=$1; gw_pid=$2; app=$3; new=$4; previous=$5; port=$6; version=$7; failed=$8; limit=${ASAW_APP_UPDATE_WAIT:-120}
say() { echo "$(date '+%Y-%m-%dT%H:%M:%S') Mac app update to $version: $*"; }
alive() { [ "$1" -gt 0 ] 2>/dev/null && kill -0 "$1" 2>/dev/null; }
wait_gone() { n=0; while alive "$1"; do n=$((n + 1)); [ "$n" -ge "$2" ] && return 1; sleep 0.2; done; return 0; }
answers() { curl -s --noproxy '*' --max-time 2 "http://127.0.0.1:$port/healthz" 2>/dev/null | grep -q '"service": *"asaw-gateway"'; }
start() { open -n -a "$1" --args --updated; }
inside() { ps -axww -o pid=,comm= | awk -v p="$1/Contents/" 'index($0, p) { print $1 }'; }

sleep 1
say "starting"
if alive "$app_pid"; then
    kill -TERM "$app_pid"
    wait_gone "$app_pid" 300 || { say "the app did not quit, so nothing was changed"; exit 1; }
fi
if alive "$gw_pid"; then
    wait_gone "$gw_pid" 50 || kill -TERM "$gw_pid"
    wait_gone "$gw_pid" 100 || { say "the gateway did not stop, so nothing was changed"; start "$app"; exit 1; }
fi
rm -rf "$previous"
if ! mv "$app" "$previous"; then say "the app could not be moved aside, so nothing was changed"; start "$app"; exit 1; fi
if ! mv "$new" "$app"; then say "the new app could not be put in place; the old one is back"; mv "$previous" "$app"; start "$app"; exit 1; fi
say "in place, opening it"
start "$app"
n=0
until answers; do
    n=$((n + 1))
    if [ "$n" -ge "$limit" ]; then
        say "it did not start within two minutes; the old app is back and this version is not tried again"
        for pid in $(inside "$app"); do kill -TERM "$pid" 2>/dev/null; done
        sleep 3
        for pid in $(inside "$app"); do kill -KILL "$pid" 2>/dev/null; done
        [ -d "$previous" ] || { say "the old app is missing too; download the app again"; exit 1; }
        rm -rf "$app"
        mv "$previous" "$app"
        echo "it did not start" > "$failed"
        start "$app"
        exit 1
    fi
    sleep 1
done
rm -rf "$previous"
rmdir "$(dirname "$new")" 2>/dev/null
say "done"
'''


class Refused(Exception):
    """The download is not the app it should be. In words for the screen."""


def mac_part(doc: Any) -> Optional[Dict[str, Any]]:
    """What the signed release.json says about the Mac app, or None when it has no Mac app (or says it oddly)."""
    mac = doc.get("mac") if isinstance(doc, dict) else None
    if not isinstance(mac, dict):
        return None
    good = (mac.get("name") == ZIP and _SHA.match(str(mac.get("sha256"))) and isinstance(mac.get("size"), int)
            and 0 < mac["size"] <= MAX_ZIP and _BUNDLE_ID.match(str(mac.get("bundle_id"))))
    return mac if good else None


def running_app(executable: Optional[str] = None) -> Optional[Path]:
    """The Mac app this gateway runs from (its Python is inside it), or None when it was started some other way."""
    if not os.environ.get("ASAW_GATEWAY_APP"):
        return None
    for parent in Path(os.path.realpath(executable or sys.executable)).parents:
        if parent.suffix == ".app":
            return parent if (parent / "Contents" / "Info.plist").is_file() else None
    return None


def info_of(app: Path) -> Dict[str, Any]:
    try:
        with open(str(app / "Contents" / "Info.plist"), "rb") as handle:
            data = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}
    return data if isinstance(data, dict) else {}


def _quiet(cmd: list, run: Callable[..., Any], timeout: int = 180) -> Tuple[int, str]:
    try:
        done = run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, type(exc).__name__
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def team_of(app: Path, run: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """The Apple developer team that signed the app; None for a test build signed "ad hoc"."""
    code, said = _quiet(["codesign", "-dv", "--verbose=2", str(app)], run)
    found = re.search(r"^TeamIdentifier=(\S+)$", said, re.M)
    return found.group(1) if code == 0 and found and _TEAM.match(found.group(1)) else None


def check_new(app: Path, version: str, doc: Dict[str, Any], team: str, bundle_id: str, run: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """None when this unpacked app may take the running one's place; else why not."""
    info = info_of(app)
    if info.get("CFBundleIdentifier") != bundle_id:
        return "it is another app"
    if info.get("CFBundleShortVersionString") != version:
        return "it says it is version %s" % (info.get("CFBundleShortVersionString") or "unknown")
    requirement = 'anchor apple generic and identifier "%s" and certificate leaf[subject.OU] = "%s"' % (bundle_id, team)
    if _quiet(["codesign", "--verify", "--deep", "--strict", "-R=" + requirement, str(app)], run)[0] != 0:
        return "it is not signed whole by the same developer as this app"
    if _quiet(["spctl", "--assess", "--type", "execute", str(app)], run)[0] != 0:
        return "macOS does not accept it (Apple has not checked it)"
    wrong = releases.differs(app / "Contents" / "Resources" / "app", doc)
    if wrong:
        return "its dashboard files are not the ones that were signed (%s)" % wrong
    return None


def _app_pid(app: Path, run: Callable[..., Any]) -> int:
    """The running app's own process (its menu bar icon), or 0."""
    executable = str(app / "Contents" / "MacOS" / str(info_of(app).get("CFBundleExecutable") or app.stem))
    code, said = _quiet(["ps", "-axww", "-o", "pid=,comm="], run, 20)
    for line in said.splitlines() if code == 0 else []:
        pid, _, comm = line.strip().partition(" ")
        if comm.strip() == executable and pid.isdigit():
            return int(pid)
    return 0


def _download(url: str, target: Path, most: int) -> None:
    releases.fetch(url, target, most, timeout=1200)


class AppUpdater:
    """Keeps the Mac app this gateway runs from up to date. Does nothing when the gateway was not started by the app."""

    def __init__(self, root: Path, kept: releases.Releases, log: Callable[..., None], app: Optional[Path] = None,
                 run: Callable[..., Any] = subprocess.run, spawn: Callable[..., Any] = subprocess.Popen,
                 get: Callable[[str, Path, int], None] = _download, from_app: Optional[bool] = None) -> None:
        self.dir = root / "app-update"
        self.kept = kept
        self.log = log
        self.app = app if app is not None or from_app is False else running_app()
        self.run, self.spawn, self.get = run, spawn, get
        self._lock = threading.Lock()
        self._team: Optional[str] = None
        self._team_known = False
        self.state = "idle"               # idle, downloading, ready, installing, failed
        self.ready: Optional[str] = None
        self.error = ""
        self._then_install: Optional[int] = None
        self._next_try = 0.0
        self._installing_since = 0.0
        if self.app is not None:
            self._tidy()

    # ---- what is kept: one folder per downloaded version, "failed-<version>" marks, the old app for a moment
    def _tidy(self) -> None:
        own = self.version()
        if not self.dir.is_dir():
            return
        previous = self.dir / "previous"
        try:
            if time.time() - previous.stat().st_mtime > 86400:                 # left by a helper that was stopped half way
                shutil.rmtree(str(previous), ignore_errors=True)
        except OSError:
            pass                                                               # (a helper that runs now removes it itself)
        for path in self.dir.iterdir():
            if path.name.startswith(".get-") or (path.is_dir() and releases.valid(path.name) and not releases.newer(path.name, own)):
                shutil.rmtree(str(path), ignore_errors=True)
            elif path.is_dir() and releases.valid(path.name) and (path / APP_NAME).is_dir():
                self.state, self.ready = "ready", path.name                       # downloaded and checked before; still newer

    def _failed(self, version: str) -> bool:
        return (self.dir / ("failed-" + version)).exists()

    def _mark_failed(self, version: str, why: str) -> None:
        try:
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            (self.dir / ("failed-" + version)).write_text(why + "\n", encoding="utf-8")
        except OSError:
            pass

    @property
    def auto(self) -> bool:
        return not (self.dir / "manual").exists()

    def set_auto(self, on: bool) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if on:
            try:
                (self.dir / "manual").unlink()
            except OSError:
                pass
        else:
            (self.dir / "manual").write_text("The Mac app is updated only when asked.\n", encoding="utf-8")

    # ---- facts
    def version(self) -> Optional[str]:
        found = info_of(self.app).get("CFBundleShortVersionString") if self.app else None
        return found if releases.valid(found) else None

    def team(self) -> Optional[str]:
        if not self._team_known and self.app is not None:
            self._team, self._team_known = team_of(self.app, self.run), True
        return self._team

    def why_not(self) -> str:
        """Why this app cannot replace itself, in words for the screen; "" when it can."""
        if self.app is None:
            return "The dashboard does not run from the Mac app."
        path = str(self.app)
        if path.startswith("/Volumes/") or "/AppTranslocation/" in path:
            return "The app runs from the disk image. Move it to Applications first."
        if not (os.access(path, os.W_OK) and os.access(str(self.app.parent), os.W_OK)):
            return "This user may not change %s, so the app cannot replace itself. Download new versions from GitHub." % self.app.parent
        if not self.version():
            return "The app does not say which version it is."
        if not self.team():
            return "This copy is a test build (not signed by the publisher), so it does not replace itself."
        return ""

    def wanted(self) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """The newest published version with a Mac app that is newer than this one and was not refused before."""
        own = self.version()
        for item in self.kept.known():
            version = item["version"]
            if not releases.newer(version, own):
                return None
            doc = self.kept.manifest(version)
            mac = mac_part(doc)
            if doc and mac and not self._failed(version):
                return version, doc, mac
        return None

    def status(self) -> Dict[str, Any]:
        if self.app is None:
            return {"app": False}
        why = self.why_not()
        target = None if why else self.wanted()
        return {"app": True, "version": self.version(), "can": not why, "why_not": why, "auto": self.auto, "state": self.state,
                "available": target[0] if target else None, "ready": self.ready if self.state in ("ready", "installing") else None,
                "error": self.error}

    # ---- the work
    def tick(self, busy: bool, page_idle: bool, port: Optional[int]) -> None:
        """Called about once a minute by the gateway."""
        if self.app is None or self.why_not():
            return
        now = time.time()
        if self.state == "installing":
            if now - self._installing_since > GIVE_UP_AFTER:              # still here: the app did not quit
                self.state, self.error, self._next_try = "ready", "The app did not quit for the update. It is tried again later.", now + 6 * 3600
                self.log("app_update_waits", version=self.ready)
            return
        target = self.wanted()
        if not target:
            return
        if self.state == "ready" and self.ready == target[0]:
            if self.auto and not busy and page_idle and now >= self._next_try and port:
                self.install(port)
            return
        if self.auto and self.state != "downloading" and now >= self._next_try:
            self.prepare_soon(target[0])

    def prepare_soon(self, version: str, then_install: Optional[int] = None) -> bool:
        with self._lock:
            if self.state in ("downloading", "installing"):
                return False
            self.state, self.error, self._then_install = "downloading", "", then_install
        threading.Thread(target=self._prepare, args=(version,), daemon=True, name="app-update").start()
        return True

    def _prepare(self, version: str) -> None:
        try:
            self.prepare(version)
        except Refused as exc:
            self._mark_failed(version, str(exc))
            self.state, self.error = "failed", "Version %s of the Mac app was not used: %s." % (version, exc)
            self.log("app_update_refused", version=version, why=str(exc))
            return
        except (releases.ReleaseError, OSError) as exc:
            self.state, self.error, self._next_try = "failed", "Version %s of the Mac app could not be downloaded: %s" % (version, exc), time.time() + RETRY_EVERY
            self.log("app_update_failed", version=version, error=str(exc))
            return
        self.state, self.ready = "ready", version
        self.log("app_update_ready", version=version)
        port, self._then_install = self._then_install, None
        if port:
            self.install(port)

    def prepare(self, version: str) -> Path:
        """Download a version's Mac app, check it and keep it ready. Raises Refused, ReleaseError or OSError."""
        doc = self.kept.manifest(version)
        mac = mac_part(doc)
        team, own = self.team(), info_of(self.app) if self.app else {}
        if not doc or not mac or not team or not self.app:
            raise releases.ReleaseError("Version %s has no Mac app this one can take." % version)
        if mac["bundle_id"] != own.get("CFBundleIdentifier"):
            raise Refused("it is another app")
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        place = self.dir / version
        with tempfile.TemporaryDirectory(prefix=".get-", dir=str(self.dir)) as name:
            zipped, unpacked = Path(name) / ZIP, Path(name) / "unpacked"
            self.get(releases.FILE_URL % (version, ZIP), zipped, MAX_ZIP)
            digest = hashlib.sha256()
            with open(str(zipped), "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
            if digest.hexdigest() != mac["sha256"] or zipped.stat().st_size != mac["size"]:
                raise Refused("the download is not the file that was signed")
            unpacked.mkdir()
            code, said = _quiet(["ditto", "-x", "-k", str(zipped), str(unpacked)], self.run, 600)
            if code != 0:
                raise Refused("it could not be unpacked (%s)" % said.strip()[-200:])
            new = unpacked / APP_NAME
            if sorted(p.name for p in unpacked.iterdir()) != [APP_NAME] or not new.is_dir():
                raise Refused("the zip holds something else than the app")
            why = check_new(new, version, doc, team, str(mac["bundle_id"]), self.run)
            if why:
                raise Refused(why)
            if place.exists():
                shutil.rmtree(str(place))
            place.mkdir(mode=0o700)
            os.replace(str(new), str(place / APP_NAME))
        return place / APP_NAME

    def install(self, port: int) -> None:
        """Hand over to the helper: the app quits, the new one takes its place and opens. Returns at once."""
        with self._lock:
            if self.state != "ready" or not self.ready or self.app is None:
                return
            version = self.ready
            new = self.dir / version / APP_NAME
            if not new.is_dir():
                self.state, self.ready = "idle", None
                return
            self.state, self._installing_since, self.error = "installing", time.time(), ""
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON") and k not in ("ASAW_GATEWAY_HANDED", "ASAW_GATEWAY_APP")}
        env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        args = [str(_app_pid(self.app, self.run)), str(os.getpid()), str(self.app), str(new), str(self.dir / "previous"), str(port), version,
                str(self.dir / ("failed-" + version))]
        self.log("app_update_installing", version=version, app=str(self.app))
        try:
            with open(str(self.dir.parent / "gateway.out"), "a", encoding="utf-8") as out:
                self.spawn(["/bin/sh", "-c", HELPER, "asaw-app-update"] + args, env=env, cwd="/", stdin=subprocess.DEVNULL,
                           stdout=out, stderr=out, start_new_session=True)
        except OSError as exc:
            self.state, self.error = "ready", "The update could not be started (%s)." % type(exc).__name__
            self.log("app_update_failed", version=version, error=self.error)

    def now(self, busy: bool, port: Optional[int]) -> str:
        """The person asked for it: download what is missing and put the new app in place. Returns what happens next."""
        why = self.why_not()
        if why:
            raise ValueError(why)
        if busy:
            raise ValueError("Something is under way on the Spark. Update the app when it has finished.")
        if not port:
            raise ValueError("The gateway does not know its own port. Quit the app and open it again.")
        target = self.wanted()
        if not target:
            raise ValueError("This is the newest version of the Mac app that was published.")
        self._next_try = 0.0
        if self.state == "ready" and self.ready == target[0]:
            self.install(port)
            return "installing"
        if not self.prepare_soon(target[0], then_install=port):
            raise ValueError("The update is already under way.")
        return "downloading"
