#!/usr/bin/env python3
"""Make a published version of the app: the files, their signed list, and the release on GitHub.

    scripts/make_release.py keygen      once: create the signing key and put its public half into release_signers
    scripts/make_release.py build       make dist/v<version>/ from the last commit, sign it and check it
    scripts/make_release.py publish     the same, then tag the commit and create the release with gh

The version is the one in src/asaw/version.py and its notes are the points under "## <version>" in
CHANGELOG.md. Only committed files are taken. `publish` also wants the commit to be on GitHub with
its tests passed there. When GitHub has made the signed Mac app of that commit (the workflow "mac
app", started with "signed"), the release gets that too, with its zip and that zip's SHA-256 in the
signed release.json, so that installed Mac apps can update themselves; without it, it has no Mac app.

The signing key is what makes a Spark accept a version, so it never belongs in the repository, on a
Spark or in GitHub's settings. It is kept in ~/.config/asaw-release/signing_key (or where
ASAW_RELEASE_KEY points). Keep a copy somewhere safe: dashboards accept only versions signed with it.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import appupdate, install, releases, update            # noqa: E402

KEY = Path(os.environ.get("ASAW_RELEASE_KEY") or Path.home() / ".config" / "asaw-release" / "signing_key")
DASHBOARD = "dashboard.tar.gz"                                 # what a new user downloads: the whole project
DASHBOARD_FOLDER = "sovereign-ai-dashboard"
WORKFLOW = "tests.yml"
MAC_WORKFLOW, MAC_ARTIFACT, MAC_APP = "mac-app.yml", "mac-app-signed", "Sovereign-AI-Workforce.dmg"
MAC_ZIP, MAC_BUNDLE_ID = appupdate.ZIP, "ai.sovereign.workforce.dashboard"


class Stop(Exception):
    pass


def run(cmd: List[str], root: Path, **more) -> str:
    done = subprocess.run(cmd, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **more)
    if done.returncode != 0:
        raise Stop("%s failed: %s" % (" ".join(cmd[:3]), done.stderr.strip()[-400:]))
    return done.stdout.strip()


def keygen(key: Path, signers: Path) -> str:
    """A new signing key, and its public half where the dashboard looks for it."""
    if key.exists():
        raise Stop("There is a signing key already (%s). It was left as it is." % key)
    key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", releases.IDENTITY, "-f", str(key)], key.parent)
    kind, public = key.with_name(key.name + ".pub").read_text(encoding="utf-8").split()[:2]
    line = '%s namespaces="%s" %s %s' % (releases.IDENTITY, releases.NAMESPACE, kind, public)
    signers.write_text(signers.read_text(encoding="utf-8").rstrip("\n") + "\n" + line + "\n", encoding="utf-8")
    return line


def notes_of(root: Path, version: str) -> List[str]:
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    part = re.search(r"^## %s\b[^\n]*\n(.*?)(?=^## |\Z)" % re.escape(version), text, re.M | re.S)
    points = re.findall(r"^- (.+(?:\n  .+)*)", part.group(1), re.M) if part else []
    if not points:
        raise Stop("CHANGELOG.md has no points under \"## %s\"." % version)
    return [re.sub(r"\s+", " ", point).strip() for point in points]


def build(root: Path, out: Path, key: Path, signers: Optional[Path] = None) -> Dict[str, object]:
    """Make the files of a release from the last commit of `root`. Returns the signed description."""
    if run(["git", "status", "--porcelain"], root):
        raise Stop("There are changes that are not committed. A version is made from a commit.")
    if not key.is_file():
        raise Stop("There is no signing key in %s. Make one with: scripts/make_release.py keygen" % key)
    commit, when = run(["git", "log", "-1", "--format=%H %cI"], root).split()
    stamp = int(run(["git", "log", "-1", "--format=%ct"], root))
    if out.exists():
        shutil.rmtree(str(out))
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="asaw-release-") as name:
        tree = Path(name) / "tree"
        tree.mkdir()
        packed = Path(name) / "tree.tar"
        run(["git", "archive", "--format=tar", "-o", str(packed), "HEAD"], root)
        run(["tar", "-xf", str(packed), "-C", str(tree)], root)
        version = releases.version_of(tree)
        if not version:
            raise Stop("src/asaw/version.py does not name a version like 1.2.3.")
        builder = tree / "scripts" / "build_ui.py"
        if builder.is_file():
            run([sys.executable, str(builder), "--check"], tree)
        files, body = {}, io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as tar:
            for item, path, size, mode in install.manifest(tree):
                data = path.read_bytes()
                files[item] = {"sha": hashlib.sha256(data).hexdigest(), "size": size, "mode": mode}
                info = tarfile.TarInfo(item)
                info.size, info.mode, info.mtime = size, mode, stamp
                tar.addfile(info, io.BytesIO(data))
        archive = gzip.compress(body.getvalue(), 9, mtime=0)
        (out / releases.ARCHIVE).write_bytes(archive)
        doc = {"app": "asaw", "schema": releases.SCHEMA, "version": version, "commit": commit, "created": when, "notes": notes_of(tree, version),
               "build": update.build_id({item: entry["sha"] for item, entry in files.items()}),
               "archive": {"name": releases.ARCHIVE, "sha256": hashlib.sha256(archive).hexdigest(), "size": len(archive)}, "files": files}
        text = sign_manifest(out, doc, key, signers or tree / "src" / "asaw" / "gateway" / "release_signers")
        run(["git", "archive", "--format=tar.gz", "--prefix=%s/" % DASHBOARD_FOLDER, "-o", str(out / DASHBOARD), "HEAD"], root)
        check = Path(name) / "check"
        check.mkdir()
        releases.unpack(out / releases.ARCHIVE, releases.read_manifest(text, version), check)
    return doc


def sign_manifest(out: Path, doc: Dict[str, object], key: Path, signers: Path) -> bytes:
    """Write release.json and its signature, and look at it the way a dashboard will, with the keys this version carries."""
    text = (json.dumps(doc, indent=1, sort_keys=True) + "\n").encode("utf-8")
    done = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", releases.NAMESPACE], input=text, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if done.returncode != 0:
        raise Stop("Signing failed: %s" % done.stderr.decode("utf-8", "replace").strip()[-300:])
    if not releases.signed(text, done.stdout, signers):
        raise Stop("A dashboard would not accept this signature: the key is not the one in src/asaw/gateway/release_signers.")
    (out / releases.MANIFEST).write_bytes(text)
    (out / releases.SIGNATURE).write_bytes(done.stdout)
    releases.read_manifest(text, str(doc["version"]))
    return text


def mac_app(root: Path, out: Path, doc: Dict[str, object]) -> Optional[Path]:
    """The disk image of the Mac app that GitHub made from this very commit, when Apple has checked it and the
    dashboard in it is the one that was signed here. None when there is none. Its zip, when the run made one,
    is checked the same way and goes into `doc` as "mac" (re-signed by the caller)."""
    runs = json.loads(run(["gh", "run", "list", "--repo", releases.REPOSITORY, "--commit", str(doc["commit"]), "--workflow", MAC_WORKFLOW,
                           "--event", "workflow_dispatch", "--status", "success", "--json", "databaseId"], root))
    for item in runs:
        place = out / "mac"
        shutil.rmtree(str(place), ignore_errors=True)
        try:
            run(["gh", "run", "download", str(item["databaseId"]), "--repo", releases.REPOSITORY, "--name", MAC_ARTIFACT, "--dir", str(place)], root)
        except Stop:
            continue                                           # that run made a test image
        check_mac_app(place / MAC_APP, doc, root)
        if (place / MAC_ZIP).is_file():
            check_mac_zip(place / MAC_ZIP, doc, root)
            data = (place / MAC_ZIP).read_bytes()
            doc["mac"] = {"name": MAC_ZIP, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "bundle_id": MAC_BUNDLE_ID}
        return place / MAC_APP
    return None


def check_mac_zip(zipped: Path, doc: Dict[str, object], root: Path) -> None:
    """The app an installed app will update itself to: stapled, accepted by macOS, this version, these files."""
    with tempfile.TemporaryDirectory(prefix="asaw-zip-") as look:
        run(["ditto", "-x", "-k", str(zipped), look], root)
        app = Path(look) / appupdate.APP_NAME
        if sorted(p.name for p in Path(look).iterdir()) != [appupdate.APP_NAME]:
            raise Stop("The Mac app's zip holds something else than the app. Nothing was published.")
        run(["xcrun", "stapler", "validate", str(app)], root)
        run(["codesign", "--verify", "--deep", "--strict", str(app)], root)
        run(["spctl", "--assess", "--type", "execute", str(app)], root)
        if appupdate.info_of(app).get("CFBundleShortVersionString") != doc["version"]:
            raise Stop("The Mac app's zip is not version %s. Nothing was published." % doc["version"])
        wrong = releases.differs(app / "Contents" / "Resources" / "app", doc)       # type: ignore[arg-type]
    if wrong:
        raise Stop("The Mac app's zip does not hold the files of this version (%s). Nothing was published." % wrong)


def check_mac_app(dmg: Path, doc: Dict[str, object], root: Path) -> None:
    run(["xcrun", "stapler", "validate", str(dmg)], root)
    with tempfile.TemporaryDirectory(prefix="asaw-look-") as look:
        run(["hdiutil", "attach", str(dmg), "-readonly", "-nobrowse", "-noautoopen", "-quiet", "-mountpoint", look], root)
        try:
            wrong = releases.differs(Path(look) / "Sovereign AI Workforce.app" / "Contents" / "Resources" / "app", doc)       # type: ignore[arg-type]
        finally:
            run(["hdiutil", "detach", look, "-quiet"], root)
    if wrong:
        raise Stop("The Mac app does not hold the files of this version (%s). Nothing was published." % wrong)


def publish(root: Path, out: Path, doc: Dict[str, object], yes: bool) -> None:
    version, commit = str(doc["version"]), str(doc["commit"])
    tag = "v" + version
    runs = json.loads(run(["gh", "run", "list", "--repo", releases.REPOSITORY, "--commit", commit, "--workflow", WORKFLOW, "--json", "status,conclusion"], root))
    if not runs or any(item["conclusion"] != "success" for item in runs[:1]):
        raise Stop("GitHub has not finished the tests of commit %s with success (%s). Push it and wait for them."
                   % (commit[:7], (runs[0]["conclusion"] or runs[0]["status"]) if runs else "no test run found"))
    if run(["git", "ls-remote", "--tags", "origin", tag], root):
        raise Stop("%s is on GitHub already. A published version is not changed: raise the number in src/asaw/version.py." % tag)
    print("Publish %s (commit %s) at https://github.com/%s/releases:" % (tag, commit[:7], releases.REPOSITORY))
    for note in doc["notes"]:                                  # type: ignore[attr-defined]
        print("  - " + note)
    image = mac_app(root, out, doc)
    if image and doc.get("mac"):
        sign_manifest(out, doc, KEY, releases.SIGNERS)        # now with the zip's SHA-256 in it
    print(("With the Mac app%s." % (", which installed apps update themselves to" if doc.get("mac") else " (no zip: installed apps do not update themselves to it)")) if image else "Without a Mac app: GitHub has made no signed one from this commit (gh workflow run %s -f signed=true)." % MAC_WORKFLOW)
    if not yes and input("Type the version to publish it: ").strip() != version:
        raise Stop("Nothing was published.")
    notes = out / "notes.md"
    notes.write_text("".join("- %s\n" % note for note in doc["notes"]), encoding="utf-8")       # type: ignore[attr-defined]
    print(run(["gh", "release", "create", tag, "--repo", releases.REPOSITORY, "--target", commit, "--title", tag, "--notes-file", str(notes)]
              + [str(out / item) for item in (releases.MANIFEST, releases.SIGNATURE, releases.ARCHIVE, DASHBOARD)] + ([str(image)] if image else [])
              + ([str(image.parent / MAC_ZIP)] if image and doc.get("mac") else []), root))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("keygen", "build", "publish"))
    parser.add_argument("--yes", action="store_true", help="publish without asking again")
    args = parser.parse_args()
    try:
        if args.command == "keygen":
            keygen(KEY, releases.SIGNERS)
            print("Signing key: %s (keep a copy somewhere safe, never in the repository)\nIts public half is in %s; commit that file." % (KEY, releases.SIGNERS))
            return 0
        version = releases.version_of(ROOT) or "unknown"
        out = ROOT / "dist" / ("v" + version)
        doc = build(ROOT, out, KEY)
        print("Version %s: %d files, signed and checked, in %s" % (doc["version"], len(doc["files"]), out))        # type: ignore[arg-type]
        if args.command == "publish":
            publish(ROOT, out, doc, args.yes)
        return 0
    except Stop as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
