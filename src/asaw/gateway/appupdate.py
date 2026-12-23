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
that version is not tried again. When the app could not be replaced at all (something kept its files), the
next try by itself is hours later, so that it does not quit and open again and again.

The Windows app does the same with the means of Windows: winupdate.py has what is different there.
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import releases, windows
from .store import inner_folder, move, read_json, scratch, write_private

APP_NAME = "Sovereign AI Workforce.app"         # the name inside the zip; the app on this Mac may have been renamed
ZIP = "Sovereign-AI-Workforce.zip"
MAX_ZIP = 200 << 20
IDLE = 600                 # no dashboard page has asked for anything this long: a restart bothers nobody
TICK_EVERY = 60
RETRY_EVERY = 900          # after a download that did not work
RETRY_REFUSED = 86400      # after one that was not what it should be: the network can have changed it, or a virus scanner
RETRY_SWAP = 6 * 3600      # after the app could not be replaced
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


DID_NOT_START = "it did not start"      # what the helper writes into "failed-<version>"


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


def updater(root: Path, kept: releases.Releases, log: Callable[..., None]) -> "AppUpdater":
    """The updater for the app of this system."""
    if windows.NT:
        from . import winupdate                               # late: it builds on this module
        return winupdate.WindowsUpdater(root, kept, log)
    return AppUpdater(root, kept, log)


class AppUpdater:
    """Keeps the Mac app this gateway runs from up to date. Does nothing when the gateway was not started by the app.

    What another system does in its own way has a method of its own: running, part, version, team, misplaced, unsigned,
    may_change, unpack, check, helper."""

    what = "Mac app"                      # in the words for the screen
    package = ZIP                         # the file of a release that holds the app
    folder = APP_NAME                     # what is in it

    # ---- the ways of a Mac
    def running(self) -> Optional[Path]:
        return running_app()

    def part(self, doc: Any) -> Optional[Dict[str, Any]]:
        return mac_part(doc)

    def version(self) -> Optional[str]:
        found = info_of(self.app).get("CFBundleShortVersionString") if self.app else None
        return found if releases.valid(found) else None

    def team(self) -> Optional[str]:
        if not self._team_known and self.app is not None:
            self._team, self._team_known = team_of(self.app, self.run), True
        return self._team

    def misplaced(self) -> str:
        path = str(self.app)
        return "The app runs from the disk image. Move it to Applications first." if path.startswith("/Volumes/") or "/AppTranslocation/" in path else ""

    def may_change(self) -> bool:
        return bool(self.app) and os.access(str(self.app), os.W_OK) and os.access(str(self.app.parent), os.W_OK)       # type: ignore[union-attr]

    def unsigned(self) -> str:
        return "" if self.team() else "This copy is a test build (not signed by the publisher), so it does not replace itself."

    def unpack(self, packed: Path, target: Path) -> None:
        code, said = _quiet(["ditto", "-x", "-k", str(packed), str(target)], self.run, 600)
        if code != 0:
            raise Refused("it could not be unpacked (%s)" % said.strip()[-200:])

    def check(self, new: Path, version: str, doc: Dict[str, Any], part: Dict[str, Any]) -> Optional[str]:
        if part["bundle_id"] != info_of(self.app).get("CFBundleIdentifier"):      # type: ignore[arg-type]
            return "it is another app"
        return check_new(new, version, doc, str(self.team()), str(part["bundle_id"]), self.run)

    def helper(self, new: Path, port: int, version: str) -> List[str]:
        """The program that puts the new app in place, with what it has to know."""
        return ["/bin/sh", "-c", HELPER, "asaw-app-update", str(_app_pid(self.app, self.run)), str(os.getpid()), str(self.app), str(new),      # type: ignore[arg-type]
                str(self.dir / "previous"), str(port), version, str(self.dir / ("failed-" + version))]

    def helper_env(self) -> Dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON") and k not in ("ASAW_GATEWAY_HANDED", "ASAW_GATEWAY_APP")}
        env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        return env

    def __init__(self, root: Path, kept: releases.Releases, log: Callable[..., None], app: Optional[Path] = None,
                 run: Callable[..., Any] = subprocess.run, spawn: Callable[..., Any] = subprocess.Popen,
                 get: Callable[[str, Path, int], None] = _download, from_app: Optional[bool] = None) -> None:
        self.dir = root / "app-update"
        self.kept = kept
        self.log = log
        self.app = app if app is not None or from_app is False else self.running()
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

    # ---- what is kept: one folder per downloaded version, "failed-<version>" marks, when the app was last to be replaced ("tried"),
    #      the old app for a moment
    def _tidy(self) -> None:
        own = self.version()
        if not self.dir.is_dir():
            return
        previous = self.dir / "previous"
        try:
            there = previous.stat()                                            # its content is as old as its installation; when it was moved here says the second
            if time.time() - max(there.st_mtime, there.st_ctime) > 86400:      # left by a helper that was stopped half way
                shutil.rmtree(str(previous), ignore_errors=True)
        except OSError:
            pass                                                               # (a helper that runs now removes it itself)
        for path in self.dir.iterdir():
            if path.name.startswith(".get-") or (path.is_dir() and releases.valid(path.name) and not releases.newer(path.name, own)):
                shutil.rmtree(str(path), ignore_errors=True)
            elif path.is_dir() and releases.valid(path.name) and (path / self.folder).is_dir():
                self.state, self.ready = "ready", path.name                       # downloaded and checked before; still newer
        tried = read_json(self.dir / "tried", {})
        if self.ready and isinstance(tried, dict) and tried.get("version") == self.ready and isinstance(tried.get("at"), (int, float)) and 0 <= time.time() - tried["at"] < RETRY_SWAP:
            self._next_try, self.error = tried["at"] + RETRY_SWAP, "Version %s could not be put in place. It is tried again later." % self.ready

    def _failed(self, version: str) -> bool:
        """Is this version left out? For good when it was in place and did not start, for a day when its download was refused."""
        mark = self.dir / ("failed-" + version)
        try:
            return time.time() - mark.stat().st_mtime < RETRY_REFUSED or mark.read_text(encoding="utf-8").strip() == DID_NOT_START
        except OSError:
            return False

    def _mark_failed(self, version: str, why: str) -> None:
        try:
            inner_folder(self.dir)
            (self.dir / ("failed-" + version)).write_text(why + "\n", encoding="utf-8")
        except OSError:
            pass

    @property
    def auto(self) -> bool:
        return not (self.dir / "manual").exists()

    def set_auto(self, on: bool) -> None:
        inner_folder(self.dir)
        if on:
            try:
                (self.dir / "manual").unlink()
            except OSError:
                pass
        else:
            (self.dir / "manual").write_text("The %s is updated only when asked.\n" % self.what, encoding="utf-8")

    # ---- facts
    def why_not(self) -> str:
        """Why this app cannot replace itself, in words for the screen; "" when it can."""
        if self.app is None:
            return "The dashboard does not run from the %s." % self.what
        misplaced = self.misplaced()
        if misplaced:
            return misplaced
        if not self.may_change():
            return "This user may not change %s, so the app cannot replace itself. Download new versions from GitHub." % self.app.parent
        if not self.version():
            return "The app does not say which version it is."
        return self.unsigned()

    def wanted(self) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """The newest published version with this system's app that is newer than this one and was not refused before."""
        own = self.version()
        for item in self.kept.known():
            version = item["version"]
            if not releases.newer(version, own):
                return None
            doc = self.kept.manifest(version)
            part = self.part(doc)
            if doc and part and not self._failed(version):
                return version, doc, part
        return None

    def status(self) -> Dict[str, Any]:
        if self.app is None:
            return {"app": False}
        why = self.why_not()
        target = None if why else self.wanted()
        return {"app": True, "what": self.what, "version": self.version(), "can": not why, "why_not": why, "auto": self.auto, "state": self.state,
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
                self.state, self.error, self._next_try = "ready", "The app did not quit for the update. It is tried again later.", now + RETRY_SWAP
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
            self.state, self.error = "failed", "Version %s of the %s was not used: %s." % (version, self.what, exc)
            self.log("app_update_refused", version=version, why=str(exc))
            return
        except (releases.ReleaseError, OSError) as exc:
            self.state, self.error, self._next_try = "failed", "Version %s of the %s could not be downloaded: %s" % (version, self.what, exc), time.time() + RETRY_EVERY
            self.log("app_update_failed", version=version, error=str(exc))
            return
        self.state, self.ready = "ready", version
        self.log("app_update_ready", version=version)
        port, self._then_install = self._then_install, None
        if port:
            self.install(port)

    def prepare(self, version: str) -> Path:
        """Download a version's app, check it and keep it ready. Raises Refused, ReleaseError or OSError."""
        doc = self.kept.manifest(version)
        part = self.part(doc)
        if not doc or not part or not self.app or self.unsigned():
            raise releases.ReleaseError("Version %s has no %s this one can take." % (version, self.what))
        inner_folder(self.dir)
        place = self.dir / version
        with scratch(self.dir) as folder:
            packed, unpacked = folder / self.package, folder / "unpacked"
            self.get(releases.FILE_URL % (version, self.package), packed, MAX_ZIP)
            digest = hashlib.sha256()
            with open(str(packed), "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
            if digest.hexdigest() != part["sha256"] or packed.stat().st_size != part["size"]:
                raise Refused("the download is not the file that was signed")
            unpacked.mkdir()
            self.unpack(packed, unpacked)
            new = unpacked / self.folder
            if sorted(p.name for p in unpacked.iterdir()) != [self.folder] or not new.is_dir():
                raise Refused("the zip holds something else than the app")
            why = self.check(new, version, doc, part)
            if why:
                raise Refused(why)
            if place.exists():
                shutil.rmtree(str(place))
            inner_folder(place)
            move(new, place / self.folder)
        return place / self.folder

    def install(self, port: int) -> None:
        """Hand over to the helper: the app quits, the new one takes its place and opens. Returns at once."""
        with self._lock:
            if self.state != "ready" or not self.ready or self.app is None:
                return
            version = self.ready
            new = self.dir / version / self.folder
            if not new.is_dir():
                self.state, self.ready = "idle", None
                return
            self.state, self._installing_since, self.error = "installing", time.time(), ""
        self.log("app_update_installing", version=version, app=str(self.app))
        try:
            write_private(self.dir / "tried", json.dumps({"version": version, "at": time.time()}) + "\n")
            with open(str(self.dir.parent / "gateway.out"), "a", encoding="utf-8") as out:
                self.spawn(self.helper(new, port, version), env=self.helper_env(), cwd=str(self.dir) if windows.NT else "/", stdin=subprocess.DEVNULL,
                           stdout=out, stderr=out, **windows.APART)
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
            raise ValueError("This is the newest version of the %s that was published." % self.what)
        self._next_try = 0.0
        if self.state == "ready" and self.ready == target[0]:
            self.install(port)
            return "installing"
        if not self.prepare_soon(target[0], then_install=port):
            raise ValueError("The update is already under way.")
        return "downloading"
