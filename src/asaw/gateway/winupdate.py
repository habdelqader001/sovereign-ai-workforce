"""The Windows app replaces itself with a newer published version: what is different from the Mac app.

When there is something newer, what is downloaded, when it is put in place and what the screen says is decided in
appupdate.py, for both. A release carries the whole Windows app as a zip as well, and the zip's SHA-256
is in the release's signed release.json ("windows"). After unpacking, the new app must also:
  - say it is that version, and that it was built to be published;
  - be signed by the same publisher as the app that runs now, when that one is signed (Authenticode, as
    Windows itself judges it);
  - hold exactly the dashboard files that the release lists.
A test build never replaces itself, and neither does an app that this user may not change (one that an
administrator installed for everybody).

The helper that swaps the two folders is a copy of the app's own program, started with "--replace"
(packaging/windows/App.cs): a program cannot replace the folder it runs from.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import appupdate, releases, windows
from .appupdate import MAX_ZIP, Refused
from .store import inner_folder

APP_NAME = "Sovereign AI Workforce"              # the folder inside the zip
PROGRAM = APP_NAME + ".exe"
ZIP = "Sovereign-AI-Workforce-Windows.zip"
SETUP = "Sovereign-AI-Workforce-Setup.exe"       # what a person downloads
APP_ID = "ai.sovereign.workforce.dashboard"
ABOUT = "build.json"                             # which version the app is, and whether it was built to be published
MAX_UNPACKED = 600 << 20

_SHA = re.compile(r"^[0-9a-f]{64}\Z")


def windows_part(doc: Any) -> Optional[Dict[str, Any]]:
    """What the signed release.json says about the Windows app, or None when it has none (or says it oddly)."""
    part = doc.get("windows") if isinstance(doc, dict) else None
    if not isinstance(part, dict):
        return None
    good = (part.get("name") == ZIP and _SHA.match(str(part.get("sha256"))) and isinstance(part.get("size"), int)
            and 0 < part["size"] <= MAX_ZIP and part.get("app_id") == APP_ID)
    return part if good else None


def running_app(executable: Optional[str] = None) -> Optional[Path]:
    """The folder of the Windows app this gateway runs from (its Python is inside it), or None when it was started some other way."""
    if not os.environ.get("ASAW_GATEWAY_APP"):
        return None
    folder = Path(os.path.realpath(executable or sys.executable)).parent.parent
    return folder if (folder / PROGRAM).is_file() and (folder / ABOUT).is_file() else None


def about(app: Optional[Path]) -> Dict[str, Any]:
    try:
        data = json.loads((app / ABOUT).read_text(encoding="utf-8")) if app else {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def may_write(folder: Path) -> bool:
    """Asked by trying: on Windows the access rules decide, and os.access does not look at them."""
    probe = folder / (".asaw-" + secrets.token_hex(6))
    try:
        os.close(os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        os.remove(str(probe))
        return True
    except OSError:
        return False


class WindowsUpdater(appupdate.AppUpdater):
    what = "Windows app"
    package = ZIP
    folder = APP_NAME
    publisher_of = staticmethod(windows.publisher)
    _writable: Optional[bool] = None

    def running(self) -> Optional[Path]:
        return running_app()

    def part(self, doc: Any) -> Optional[Dict[str, Any]]:
        return windows_part(doc)

    def version(self) -> Optional[str]:
        found = about(self.app).get("version")
        return found if releases.valid(found) else None

    def team(self) -> Optional[str]:
        """Who signed the app that runs now; None when nobody did."""
        if not self._team_known and self.app is not None:
            self._team, self._team_known = self.publisher_of(self.app / PROGRAM), True
        return self._team

    def misplaced(self) -> str:
        return ""

    def may_change(self) -> bool:
        if self._writable is None and self.app is not None:
            self._writable = may_write(self.app) and may_write(self.app.parent)
        return bool(self._writable)

    def unsigned(self) -> str:
        return "" if about(self.app).get("release") is True else "This copy is a test build, so it does not replace itself."

    def unpack(self, packed: Path, target: Path) -> None:
        """Only plain files below the app's own folder; a name that leads anywhere else stops it."""
        try:
            with zipfile.ZipFile(str(packed)) as archive:
                items = [item for item in archive.infolist() if not item.is_dir()]
                if sum(item.file_size for item in items) > MAX_UNPACKED:
                    raise Refused("it is larger than the app can be")
                for item in items:
                    parts = item.orig_filename.split("/")        # as it is written there: Python turns "\\" into "/" on Windows
                    if parts[0] != self.folder or any(part in ("", ".", "..") or re.search(r'[\\:*?"<>|\x00-\x1f]|[. ]$', part) for part in parts):
                        raise Refused("the zip holds something else than the app")
                    place = target.joinpath(*parts)
                    place.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(item) as source, open(str(place), "xb") as out:
                        shutil.copyfileobj(source, out, 1 << 20)
        except (zipfile.BadZipFile, NotImplementedError, EOFError, RuntimeError) as exc:
            raise Refused("it could not be unpacked (%s)" % type(exc).__name__)

    def check(self, new: Path, version: str, doc: Dict[str, Any], part: Dict[str, Any]) -> Optional[str]:
        said = about(new)
        if not (new / PROGRAM).is_file() or not (new / "python" / "python.exe").is_file():
            return "it is not the whole app"
        if said.get("version") != version:
            return "it says it is version %s" % (said.get("version") or "unknown")
        if said.get("release") is not True:
            return "it is a test build"
        own = self.team()
        if own and self.publisher_of(new / PROGRAM) != own:
            return "it is not signed by the same publisher as this app"
        wrong = releases.differs(new / "app", doc)
        if wrong:
            return "its dashboard files are not the ones that were signed (%s)" % wrong
        return None

    def helper(self, new: Path, port: int, version: str) -> List[str]:
        place = inner_folder(self.dir / "helper") / PROGRAM
        shutil.copyfile(str(self.app / PROGRAM), str(place))                      # type: ignore[operator]
        return [str(place), "--replace", str(os.getpid()), str(self.app), str(new), str(self.dir / "previous"), str(port), version,
                str(self.dir / ("failed-" + version))]

    def helper_env(self) -> Dict[str, str]:
        """The surroundings the app was started in, without what it added for its gateway."""
        mine = ("ASAW_GATEWAY_HANDED", "ASAW_GATEWAY_APP", "ASAW_GATEWAY_ASKPASS", "ASAW_GATEWAY_ANSWER")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON") and k.upper() not in mine}
        inside = os.path.normcase(str(self.app))
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p and not os.path.normcase(p).startswith(inside))
        return env
