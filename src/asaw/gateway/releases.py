"""Published versions of the app: finding them on GitHub, checking who made them, keeping them here.

A release is three files next to a tag such as v1.0.0: release.json (the version, its notes and the
SHA-256 of every file), release.json.sig (a signature over it) and app.tar.gz (the files). Nothing
GitHub says is believed by itself: a release counts only when its signature was made by a key in
release_signers, which came with the dashboard, and when every unpacked file is the one that was
signed. So someone who can change the repository or its releases still cannot put code on a Spark.

Only this computer talks to GitHub, and it sends nothing but the request. The Spark gets the files
over the SSH connection the dashboard already has (update.py) and needs no account, no key for
GitHub and no internet connection for it.

The gateway can also move itself to a release ("the dashboard on this computer"). It then runs from
the checked copy in its private folder; the folder the person downloaded is left alone and is what
runs when that copy is missing or damaged. A folder with a .git directory is somebody's working
copy: that dashboard always runs from the folder.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import install, proc, update, windows
from .store import inner_folder, move, read_json, scratch, write_private

REPOSITORY = "habdelqader001/sovereign-ai-workforce"
LIST_URL = "https://api.github.com/repos/%s/releases?per_page=30" % REPOSITORY
FILE_URL = "https://github.com/%s/releases/download/v%%s/%%s" % REPOSITORY
SIGNERS = Path(__file__).resolve().parent / "release_signers"
IDENTITY = "releases@sovereign-ai-workforce"                # the name the signing key goes by in release_signers
NAMESPACE = "asaw-release"                                  # a signature made for anything else does not count
MANIFEST, SIGNATURE, ARCHIVE = "release.json", "release.json.sig", "app.tar.gz"
SCHEMA = 1
MAX_LIST, MAX_MANIFEST, MAX_SIGNATURE, MAX_ARCHIVE, MAX_APP = 4 << 20, 2 << 20, 16 << 10, 200 << 20, 600 << 20
LISTED = 10                # how many versions are offered
KEPT = 4                   # unpacked versions kept on this computer
CHECK_EVERY = 6 * 3600     # with a dashboard page open, GitHub is asked this often
RETRY_EVERY = 900          # ...and again this soon after it could not be reached

_VERSION = re.compile(r"^(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\Z")
_SHA = re.compile(r"^[0-9a-f]{64}\Z")


class ReleaseError(Exception):
    """In words for the screen."""


def key(version: str) -> Tuple[int, int, int]:
    """For comparing versions: 1.10.0 is newer than 1.9.1."""
    found = _VERSION.match(version or "")
    if not found:
        raise ValueError("not a version: %r" % (version,))
    return int(found.group(1)), int(found.group(2)), int(found.group(3))


def valid(version: Any) -> bool:
    return isinstance(version, str) and bool(_VERSION.match(version))


def newer(one: Optional[str], other: Optional[str]) -> bool:
    return valid(one) and (not valid(other) or key(str(one)) > key(str(other)))


def version_of(root: Optional[Path]) -> Optional[str]:
    """The version a copy of the app says it is."""
    try:
        text = (root / "src" / "asaw" / "version.py").read_text(encoding="utf-8") if root else ""
    except OSError:
        return None
    found = re.search(r'^VERSION = "([^"]+)"$', text, re.M)
    return found.group(1) if found and valid(found.group(1)) else None


def _windows_curl(url: str, search: bool = False) -> List[str]:
    """What curl has to be told on Windows. It does not look up the proxy that is set in Windows by itself, as a name or as a
    script (one that asks who is there gets the Windows sign-in); and where a company looks into encrypted connections, the
    lists of certificates that were taken back often cannot be reached: that is not an error then. What a release is, its own
    signature says. `search`: also ask the network which proxy it has."""
    more = ["--ssl-revoke-best-effort"]
    if not any(os.environ.get(name) for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")):
        proxy = windows.scripted_proxy(url, search)
        if not proxy and not urllib.request.proxy_bypass("github.com"):
            proxy = urllib.request.getproxies().get("https")
        if proxy and re.match(r"^(?:https?://)?[A-Za-z0-9._-]+(?::\d{1,5})?/?$", proxy):
            more += ["--proxy", proxy, "--proxy-anyauth", "--proxy-user", ":"]
    return more


NOT_REACHED = (5, 6, 7, 28, 35, 56)                           # curl: no proxy, no such name, no connection, no answer in time, broken off
_ways: Dict[str, List[str]] = {}                              # what the network said when it was asked for a proxy, once that has worked


def _curl(cmd: List[str], url: str, timeout: int) -> Tuple[int, str]:
    """Run curl: (its code, what it complained about). On Windows, where GitHub cannot be reached, the network is asked for its proxy."""
    def run(more: List[str]) -> Tuple[int, str]:
        code, _out, err = proc.run(cmd + more + [url], timeout=timeout)
        if code == 2 and more:                                # the curl of an older Windows does not know the first of these
            code, _out, err = proc.run(cmd + more[1:] + [url], timeout=timeout)
        return code, err

    if not windows.NT:
        return run([])
    first = _ways.get("found") or _windows_curl(url)
    code, err = run(first)
    if code in NOT_REACHED:
        _ways.clear()
        other = _windows_curl(url, search=True)
        if other != first:
            code, err = run(other)
            if code not in NOT_REACHED:
                _ways["found"] = other
    return code, err


def fetch(url: str, target: Path, most: int, timeout: int = 120) -> None:
    """Download with the system's curl: it uses the computer's own certificates and proxy settings, which
    a Python from python.org does not."""
    cmd = ["curl", "-q", "--silent", "--show-error", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "5",
           "--connect-timeout", "10", "--max-time", str(timeout), "--max-filesize", str(most), "--user-agent", "asaw-gateway", "--output", str(target)]
    try:
        code, err = _curl(cmd, url, timeout + 15)
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseError("GitHub could not be reached from this computer.")
    if code == 22:
        raise ReleaseError("GitHub refused the request or does not have that file (%s)." % ((re.findall(r"error: (\d{3})", err) or ["no reason given"])[0]))
    if code == 63:
        raise ReleaseError("The file on GitHub is larger than a release may be.")
    if code != 0:
        raise ReleaseError("GitHub could not be reached from this computer.")
    if target.stat().st_size > most:                          # a server that does not say the size first
        raise ReleaseError("The file on GitHub is larger than a release may be.")


def has_signers(signers: Path = SIGNERS) -> bool:
    try:
        return any(line.strip() and not line.startswith("#") for line in signers.read_text(encoding="utf-8").splitlines())
    except OSError:
        return False


def signed(data: bytes, signature: bytes, signers: Path = SIGNERS) -> bool:
    """Was this written by the holder of a key in release_signers, for this purpose?"""
    if not has_signers(signers):
        return False
    with tempfile.TemporaryDirectory(prefix="asaw-sig-") as folder:
        path = Path(folder) / "signature"
        path.write_bytes(signature)
        try:
            done = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", IDENTITY, "-n", NAMESPACE, "-s", str(path)],
                                  input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, **windows.QUIET)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0


def read_manifest(data: bytes, version: str) -> Dict[str, Any]:
    """The content of a signed release.json, checked for shape: what is missing or odd is refused, not guessed."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except ValueError:
        raise ReleaseError("The description of version %s cannot be read." % version)
    if not isinstance(doc, dict) or doc.get("app") != "asaw" or doc.get("schema") != SCHEMA:
        raise ReleaseError("Version %s is described in a way this dashboard does not know. Update the dashboard first." % version)
    if doc.get("version") != version:                         # an old signed release put under a new name
        raise ReleaseError("The files offered as version %s belong to another version." % version)
    files, archive = doc.get("files"), doc.get("archive")
    good = (isinstance(files, dict) and files and isinstance(archive, dict) and bool(_SHA.match(str(archive.get("sha256"))))
            and all(isinstance(name, str) and _plain(name) and isinstance(item, dict) and _SHA.match(str(item.get("sha")))
                    and isinstance(item.get("size"), int) and item.get("mode") in (0o644, 0o755) for name, item in files.items())
            and isinstance(doc.get("notes"), list) and all(isinstance(note, str) for note in doc["notes"]) and isinstance(doc.get("created"), str))
    if not good:
        raise ReleaseError("The description of version %s is not complete." % version)
    return doc


def _plain(name: str) -> bool:
    parts = name.split("/")
    return (not any(part in ("", ".", "..") for part in parts) and "\\" not in name and "\0" not in name
            and any(name == item or name.startswith(item + "/") for item in install.ITEMS))


def differs(root: Path, doc: Dict[str, Any]) -> Optional[str]:
    """Is this folder exactly the release? None when it is, else the first thing that is not."""
    there = {name: path for name, path, _size, _mode in install.manifest(root)}
    for name in sorted(set(there) ^ set(doc["files"])):
        return name
    for name, path in there.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != doc["files"][name]["sha"]:
            return name
    return None


def unpack(archive: Path, doc: Dict[str, Any], target: Path) -> None:
    """Put the files of a release into a new folder. Only names the signed list has, only plain files."""
    digest = hashlib.sha256()
    with open(archive, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    if digest.hexdigest() != doc["archive"]["sha256"]:
        raise ReleaseError("The files of version %s are not the ones that were signed, so they were not used." % doc["version"])
    total = 0
    try:
        with tarfile.open(str(archive), "r:gz") as tar:
            for member in tar:
                item = doc["files"].get(member.name)
                total += member.size
                if not item or not member.isfile() or member.size != item["size"] or total > MAX_APP:
                    raise ReleaseError("The files of version %s do not match their signed list, so they were not used." % doc["version"])
                path = target / member.name
                path.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                with open(str(path), "xb") as out:
                    shutil.copyfileobj(source, out)            # type: ignore[arg-type]
                os.chmod(str(path), item["mode"])
    except (tarfile.TarError, OSError, EOFError, gzip.BadGzipFile) as exc:
        raise ReleaseError("The files of version %s could not be unpacked (%s)." % (doc["version"], type(exc).__name__))
    wrong = differs(target, doc)
    if wrong:
        raise ReleaseError("The files of version %s do not match their signed list (%s), so they were not used." % (doc["version"], wrong))


class Releases:
    """The versions this dashboard knows, and the copies of them on this computer."""

    def __init__(self, root: Path, signers: Path = SIGNERS, get: Callable[[str, Path, int], None] = fetch) -> None:
        self.dir = root / "releases"
        self.signers = signers
        self.get = get
        self._lock = threading.RLock()
        self._getting = threading.Lock()                     # one download at a time; nothing else waits for it
        self._trusted: Dict[str, Dict[str, Any]] = {}        # sha256 of release.json + its signature -> its checked content
        self.checking = False

    # -- what is kept on disk: list.json (when GitHub was last asked, what it had) and one folder per version
    def _list(self) -> Dict[str, Any]:
        kept = read_json(self.dir / "list.json", {})
        return kept if isinstance(kept, dict) else {}

    def _save(self, **fields: Any) -> None:
        with self._lock:
            inner_folder(self.dir)
            write_private(self.dir / "list.json", json.dumps({**self._list(), **fields}) + "\n")

    @property
    def auto(self) -> bool:
        return self._list().get("auto") is not False

    def set_auto(self, on: bool) -> None:
        self._save(auto=bool(on))

    def due(self) -> bool:
        kept = self._list()
        wait = RETRY_EVERY if kept.get("error") else CHECK_EVERY
        return self.auto and has_signers(self.signers) and not self.checking and abs(time.time() - float(kept.get("checked") or 0)) > wait

    def manifest(self, version: str) -> Optional[Dict[str, Any]]:
        """The signed description of a version kept here; None when there is none or its signature does not hold."""
        folder = self.dir / version
        try:
            data, signature = (folder / MANIFEST).read_bytes(), (folder / SIGNATURE).read_bytes()
        except OSError:
            return None
        mark = hashlib.sha256(data + b"\0" + signature).hexdigest()
        with self._lock:
            if mark in self._trusted:
                return self._trusted[mark] if self._trusted[mark]["version"] == version else None
        if not signed(data, signature, self.signers):
            return None
        try:
            doc = read_manifest(data, version)
        except ReleaseError:
            return None
        doc["build"] = update.build_id({name: item["sha"] for name, item in doc["files"].items()})      # worked out here, not taken from the file
        with self._lock:
            self._trusted[mark] = doc
        return doc

    def known(self) -> List[Dict[str, Any]]:
        """Every version with a good signature that GitHub listed, newest first. `kept`: its files are on this computer."""
        out = []
        for version in self._list().get("versions") or []:
            doc = self.manifest(version) if valid(version) else None
            if doc:
                out.append({"version": version, "created": doc["created"], "notes": doc["notes"], "build": doc["build"], "count": len(doc["files"]),
                            "kept": (self.dir / version / "app").is_dir()})
        return sorted(out, key=lambda item: key(item["version"]), reverse=True)

    def summary(self) -> Dict[str, Any]:
        kept = self._list()
        return {"trusted": has_signers(self.signers), "auto": self.auto, "checked": kept.get("checked"), "error": kept.get("error") or "",
                "refused": list(kept.get("refused") or []), "checking": self.checking}

    def refresh(self) -> None:
        """Ask GitHub which versions there are and fetch the description of each new one. Never raises: what went
        wrong is kept for the screen, and what was known before stays."""
        with self._lock:
            if self.checking:
                return
            self.checking = True
        try:
            if not has_signers(self.signers):
                raise ReleaseError("This copy of the dashboard does not know whose releases to accept, so it accepts none.")
            inner_folder(self.dir)
            with scratch(self.dir) as folder:
                self.get(LIST_URL, folder / "list", MAX_LIST)
                try:
                    listed = json.loads((folder / "list").read_text(encoding="utf-8"))
                except ValueError:
                    listed = None
                if not isinstance(listed, list):
                    raise ReleaseError("GitHub's answer could not be read.")
                tags = [str(item.get("tag_name") or "") for item in listed if isinstance(item, dict) and not item.get("draft") and not item.get("prerelease")]
                versions = sorted({tag[1:] for tag in tags if tag.startswith("v") and valid(tag[1:])}, key=key, reverse=True)[:LISTED]
                good, refused = [], []
                for version in versions:
                    if not self.manifest(version):
                        try:
                            self._fetch_manifest(version, folder)
                        except ReleaseError as exc:
                            refused.append({"version": version, "why": str(exc)})
                            continue
                    good.append(version)
            self._save(checked=time.time(), versions=good, refused=refused, error="")
        except ReleaseError as exc:
            self._save(checked=time.time(), error=str(exc))
        except OSError as exc:
            self._save(checked=time.time(), error="The list of versions could not be kept on this computer (%s)." % type(exc).__name__)
        finally:
            self.checking = False

    def _fetch_manifest(self, version: str, folder: Path) -> None:
        self.get(FILE_URL % (version, MANIFEST), folder / MANIFEST, MAX_MANIFEST)
        self.get(FILE_URL % (version, SIGNATURE), folder / SIGNATURE, MAX_SIGNATURE)
        data, signature = (folder / MANIFEST).read_bytes(), (folder / SIGNATURE).read_bytes()
        if not signed(data, signature, self.signers):
            raise ReleaseError("Version %s is not signed by this app's publisher, so it is not offered." % version)
        read_manifest(data, version)
        place = inner_folder(self.dir / version)
        (place / MANIFEST).write_bytes(data)
        (place / SIGNATURE).write_bytes(signature)

    def folder(self, version: str) -> Optional[Path]:
        """The files of a version on this computer, checked one by one against the signed list; None when they are not there or not right."""
        doc = self.manifest(version) if valid(version) else None
        place = self.dir / version / "app" if doc else None
        return place if place and doc and place.is_dir() and differs(place, doc) is None else None

    def ensure(self, version: str) -> Path:
        """The files of a version, downloaded first when they are not here. Raises ReleaseError in words for the screen."""
        if not valid(version):
            raise ReleaseError("That is not a version.")
        with self._getting:
            ready = self.folder(version)
            if ready:
                return ready
            doc = self.manifest(version)
            if not doc:
                raise ReleaseError("Version %s is not one this dashboard knows. Check for new versions first." % version)
            place = self.dir / version / "app"
            with scratch(self.dir) as folder:
                archive, fresh = folder / ARCHIVE, inner_folder(folder / "app")
                self.get(FILE_URL % (version, ARCHIVE), archive, MAX_ARCHIVE)
                unpack(archive, doc, fresh)
                if place.exists():
                    move(place, folder / "damaged")
                move(fresh, place)
            self._tidy(version)
            return place

    def _tidy(self, just: str) -> None:
        keep = {just, self.current()}
        unpacked = sorted((p.parent.name for p in self.dir.glob("*/app") if valid(p.parent.name)), key=key, reverse=True)
        for version in [v for v in unpacked if v not in keep][max(0, KEPT - len(keep)):]:
            shutil.rmtree(str(self.dir / version / "app"), ignore_errors=True)

    # -- the version the dashboard on this computer runs
    def current(self) -> Optional[str]:
        version = read_json(self.dir / "current.json", {}).get("version") if (self.dir / "current.json").is_file() else None
        return version if valid(version) else None

    def use(self, version: Optional[str], check: bool = True) -> None:
        """Remember which version the dashboard runs (None: the downloaded folder's own). Without `check` only the
        choice is written down, to go back to one that ran before; a start checks the files in any case."""
        if version is None:
            try:
                (self.dir / "current.json").unlink()
            except OSError:
                pass
            return
        if check:
            self.ensure(version)
        write_private(self.dir / "current.json", json.dumps({"version": version, "since": time.time()}) + "\n")

    def better_than(self, own: Optional[Path]) -> Optional[Path]:
        """The copy the dashboard should run from instead of `own`, or None. Never an older one, never in place of a working copy."""
        version = self.current()
        if not version or is_working_copy(own) or not newer(version, version_of(own)):
            return None
        return self.folder(version)


def is_working_copy(root: Optional[Path]) -> bool:
    return bool(root) and (root / ".git").exists()             # type: ignore[operator]
