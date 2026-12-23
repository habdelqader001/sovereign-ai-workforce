"""What the builds of the Mac app and of the Windows app have in common."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import install, releases                    # noqa: E402

NAME = "Sovereign AI Workforce"
CACHE = Path(os.environ.get("ASAW_BUILD_CACHE") or Path.home() / ".cache" / "asaw-build")


class Stop(Exception):
    pass


def run(cmd: List[str], **more) -> str:
    done = subprocess.run([str(part) for part in cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", **more)
    if done.returncode != 0:
        raise Stop("%s failed:\n%s" % (" ".join(str(part) for part in cmd[:3]), (done.stderr or done.stdout).strip()[-2000:]))
    return done.stdout.strip()


def fetch(name: str, url: str, sha: str, folder: Path) -> Path:
    """Somebody else's build that goes into the app: downloaded once, and checked against the SHA-256 named here every time."""
    kept = folder / name
    if not kept.is_file():
        folder.mkdir(parents=True, exist_ok=True)
        part = kept.with_name(name + ".part")
        print("Downloading %s" % name)
        run(["curl", "-fsSL", "--proto", "=https", "-o", part, url])
        part.replace(kept)
    if hashlib.sha256(kept.read_bytes()).hexdigest() != sha:
        raise Stop("%s is not the file this script expects. Delete it and try again." % kept)
    return kept


def copy_app(target: Path) -> None:
    """The project's files, exactly those a release of this version lists."""
    for name, path, _size, mode in install.manifest(ROOT):
        place = target / name
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(path), str(place))
        place.chmod(mode)


def version(dirty: bool) -> str:
    """The version that is built. Only what is committed is built, unless it is for a test."""
    if run(["git", "status", "--porcelain"], cwd=str(ROOT)) and not dirty:
        raise Stop("There are changes that are not committed. Commit them, or add --dirty for a test.")
    found = releases.version_of(ROOT)
    if not found:
        raise Stop("src/asaw/version.py does not name a version like 1.2.3.")
    return found
