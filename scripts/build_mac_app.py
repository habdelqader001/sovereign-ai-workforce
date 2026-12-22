#!/usr/bin/env python3
"""Make the Mac app and its disk image: dist/v<version>/Sovereign-AI-Workforce.dmg (and .zip)

    scripts/build_mac_app.py --no-dmg                 only the app, to try it on this Mac (signed "ad hoc")
    scripts/build_mac_app.py                          the app and its disk image, still for testing
    scripts/build_mac_app.py --identity "Developer ID Application: …" --notary-profile NAME
                                                      the app for other people: signed, checked by Apple, stapled

The app is packaging/mac/main.swift (the menu bar icon) around two folders:

  Resources/app      this project's files, the same list a Spark gets (install.ITEMS)
  Resources/python   Python, so that nothing has to be installed first: the builds of
                     astral-sh/python-build-standalone named below, checked against their SHA-256,
                     without the parts the dashboard has no use for, for Apple silicon and Intel in one

Next to the disk image it makes Sovereign-AI-Workforce.zip, the same app (stapled once Apple has checked
it): installed apps download that to replace themselves (src/asaw/gateway/appupdate.py).

It needs Xcode or its Command Line Tools (swiftc, lipo, codesign, hdiutil, notarytool).

The disk image is normally made on GitHub (.github/workflows/mac-app.yml). On a company's Mac, data
protection software may encrypt whatever is copied onto a disk image, and nobody else could read it;
the image is checked for that after it was made.

For other people's Macs to open the app without a warning, it has to be signed with a "Developer ID
Application" certificate (Apple Developer Program) and checked by Apple. Save the sign-in for that once:
    xcrun notarytool store-credentials NAME --apple-id … --team-id …
"""
from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import install, releases                    # noqa: E402

NAME = "Sovereign AI Workforce"
DMG = "Sovereign-AI-Workforce.dmg"
ZIP = "Sovereign-AI-Workforce.zip"                             # what an installed app downloads to update itself
BUNDLE_ID = "ai.sovereign.workforce.dashboard"                 # macOS remembers permissions under this name: never change it
OLDEST_MACOS = "13.0"
CACHE = Path(os.environ.get("ASAW_BUILD_CACHE") or Path.home() / ".cache" / "asaw-build" / "python")

PYTHON, PYTHON_BUILD = "3.14.11", "20261215"
PYTHON_URL = "https://github.com/astral-sh/python-build-standalone/releases/download/{build}/{name}"
PYTHON_NAME = "cpython-{version}+{build}-{arch}-apple-darwin-install_only_stripped.tar.gz"
PYTHON_SHA = {"aarch64": "31560ea435133f1f81691492e56a84471e618ce242a835eb87e24c79c57c993c",
              "x86_64": "9e108fdb39f20ebcd1e618c3ece8d34e9b98731429e5f81729c867e94604b191"}
# left out of the library: the Tk windows, the package installer, tests, and what only compiling needs. The rest
# stays, because a later version of the dashboard runs on this Python too and may use more of it than this one.
UNUSED = ("site-packages", "ensurepip", "idlelib", "tkinter", "turtledemo", "turtle.py", "pydoc_data", "test", "venv", "lib2to3",
          "config-*", "lib-dynload/_tkinter*", "lib-dynload/_test*", "lib-dynload/_xxtest*", "lib-dynload/xx*", "lib-dynload/_ctypes_test*")


PACK = """
import importlib._bootstrap_external as code, pathlib, sys, zipfile
library, target = map(pathlib.Path, sys.argv[1:])
with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as out:
    for path in sorted(library.rglob("*")):
        name = path.relative_to(library)
        if not path.is_file() or name.parts[0] == "lib-dynload" or "__pycache__" in name.parts:
            continue
        entry = zipfile.ZipInfo(str(name.with_suffix(".pyc") if path.suffix == ".py" else name), (2000, 1, 1, 0, 0, 0))
        data = path.read_bytes()
        if path.suffix == ".py":
            made = compile(data, "python/" + str(name), "exec", dont_inherit=True, optimize=0)
            data = bytes(code._code_to_hash_pyc(made, b"\\0" * 8, False))
        out.writestr(entry, data)
"""


class Stop(Exception):
    pass


def run(cmd: List[str], **more) -> str:
    done = subprocess.run([str(part) for part in cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **more)
    if done.returncode != 0:
        raise Stop("%s failed:\n%s" % (" ".join(str(part) for part in cmd[:3]), (done.stderr or done.stdout).strip()[-2000:]))
    return done.stdout.strip()


def is_program(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(4) in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


def fetch_python(arch: str, into: Path) -> Path:
    """One architecture's Python, downloaded once and checked every time."""
    name = PYTHON_NAME.format(version=PYTHON, build=PYTHON_BUILD, arch=arch)
    kept = CACHE / name
    if not kept.is_file():
        CACHE.mkdir(parents=True, exist_ok=True)
        part = kept.with_name(name + ".part")
        print("Downloading %s" % name)
        run(["curl", "-fsSL", "--proto", "=https", "-o", part, PYTHON_URL.format(build=PYTHON_BUILD, name=name.replace("+", "%2B"))])
        part.replace(kept)
    if hashlib.sha256(kept.read_bytes()).hexdigest() != PYTHON_SHA[arch]:
        raise Stop("%s is not the file this script expects. Delete it and try again." % kept)
    place = into / arch
    place.mkdir()
    run(["tar", "-xzf", kept, "-C", place])
    return place / "python"


def make_python(target: Path, work: Path) -> None:
    """The two Pythons as one that runs on both kinds of Mac."""
    arm, intel = fetch_python("aarch64", work), fetch_python("x86_64", work)
    short = "python" + ".".join(PYTHON.split(".")[:2])
    for tree in (arm, intel):
        library = tree / "lib" / short
        for pattern in UNUSED:
            for path in library.glob(pattern):
                shutil.rmtree(str(path)) if path.is_dir() else path.unlink()
        for cache in list(library.rglob("__pycache__")):
            shutil.rmtree(str(cache))
    (target / "bin").mkdir(parents=True)
    shutil.copytree(str(arm / "lib" / short), str(target / "lib" / short), symlinks=True)
    run(["lipo", "-create", arm / "bin" / short, intel / "bin" / short, "-output", target / "bin" / short])
    (target / "bin" / "python3").symlink_to(short)
    for path in sorted((target / "lib").rglob("*")):
        if path.is_file() and not path.is_symlink() and is_program(path):
            other = intel / path.relative_to(target)
            if not other.is_file():
                raise Stop("%s has no Intel counterpart." % path.name)
            run(["lipo", "-create", path, other, "-output", path.with_suffix(".both")])
            path.with_suffix(".both").replace(path)
    pack_library(target, short)


def pack_library(target: Path, short: str) -> None:
    """The library as one archive, compiled ahead (nothing may be written into the app later). Python looks for it
    under this very name. Hundreds of files fewer to copy, sign and check. Not compressed: the disk image is."""
    library = target / "lib" / short
    run([target / "bin" / "python3", "-I", "-c", PACK, library, target / "lib" / (short.replace(".", "") + ".zip")])
    for path in list(library.iterdir()):
        if path.name not in ("lib-dynload", "LICENSE.txt"):
            shutil.rmtree(str(path)) if path.is_dir() else path.unlink()
    run([target / "bin" / "python3", "-I", "-c", "import encodings, http.server, json, ssl, tarfile, urllib.request"], cwd="/")


def copy_app(target: Path) -> None:
    """The project's files, exactly those a release of this version lists."""
    for name, path, _size, mode in install.manifest(ROOT):
        place = target / name
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(path), str(place))
        place.chmod(mode)


def make_program(sources: List[Path], output: Path, work: Path) -> None:
    parts = []
    for arch in ("arm64", "x86_64"):
        part = work / ("%s-%s" % (output.name.replace(" ", "-"), arch))
        run(["xcrun", "swiftc", "-O", "-swift-version", "5", "-target", "%s-apple-macos%s" % (arch, OLDEST_MACOS), "-o", part] + sources)
        parts.append(part)
    run(["lipo", "-create"] + parts + ["-output", output])


def make_icon(target: Path, work: Path) -> None:
    tool, folder = work / "icon", work / "AppIcon.iconset"
    run(["xcrun", "swiftc", "-swift-version", "5", "-o", tool, ROOT / "packaging" / "mac" / "icon.swift"])
    run([tool, folder])
    run(["iconutil", "-c", "icns", folder, "-o", target])


def info(version: str) -> dict:
    return {
        "CFBundleIdentifier": BUNDLE_ID, "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleExecutable": NAME,
        "CFBundlePackageType": "APPL", "CFBundleInfoDictionaryVersion": "6.0", "CFBundleDevelopmentRegion": "en",
        "CFBundleShortVersionString": version, "CFBundleVersion": version, "CFBundleIconFile": "AppIcon",
        "LSMinimumSystemVersion": OLDEST_MACOS, "LSApplicationCategoryType": "public.app-category.developer-tools",
        "LSUIElement": True,                                   # it lives in the menu bar, not in the Dock
        "NSPrincipalClass": "NSApplication", "NSHighResolutionCapable": True, "NSSupportsAutomaticTermination": False, "NSSupportsSuddenTermination": False,
        "NSLocalNetworkUsageDescription": "The dashboard finds your DGX Spark on this network and connects to it.",
        "NSBonjourServices": ["_ssh._tcp", "_workstation._tcp"],
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    }


def sign(app: Path, identity: str, entitlements: Optional[Path]) -> None:
    """From the inside out: every program in it, then the app."""
    more = ["--force", "--sign", identity]
    if identity == "-":
        more += ["--timestamp=none"]
    else:
        more += ["--timestamp", "--options", "runtime"]
    if entitlements:                                           # tests: the hardened runtime without a certificate
        more += ["--options", "runtime", "--entitlements", str(entitlements)]
    programs = [p for p in sorted((app / "Contents" / "Resources").rglob("*")) if p.is_file() and not p.is_symlink() and is_program(p)]
    run(["codesign"] + more + programs)
    run(["codesign"] + more + [app])
    run(["codesign", "--verify", "--deep", "--strict", app])


def make_dmg(app: Path, dmg: Path, work: Path) -> None:
    folder = work / "image"
    folder.mkdir()
    run(["ditto", app, folder / app.name])
    (folder / "Applications").symlink_to("/Applications")
    if dmg.exists():
        dmg.unlink()
    run(["hdiutil", "create", "-volname", NAME, "-srcfolder", folder, "-fs", "APFS", "-format", "ULFO", "-quiet", dmg])
    look = work / "look"
    look.mkdir()
    run(["hdiutil", "attach", dmg, "-readonly", "-nobrowse", "-noautoopen", "-quiet", "-mountpoint", look])
    try:
        same = all((look / path.relative_to(folder)).read_bytes() == path.read_bytes() for path in (folder / app.name).rglob("*") if path.is_file())
        if same:
            run(["codesign", "--verify", "--deep", "--strict", look / app.name])
    finally:
        run(["hdiutil", "detach", look, "-quiet"])
    if not same:
        dmg.unlink()
        raise Stop("The files on the disk image are not the ones that were copied there. Data protection software on this Mac probably encrypts them.\n"
                   "The app itself is fine and can be tried here (--no-dmg makes only that). Let GitHub make the disk image: .github/workflows/mac-app.yml")


def notarize(dmg: Path, profile: str, keychain: Optional[str] = None) -> None:
    print("Waiting for Apple's check (usually a few minutes)")
    said = run(["xcrun", "notarytool", "submit", dmg, "--keychain-profile", profile, "--wait"] + (["--keychain", keychain] if keychain else []))
    if "status: Accepted" not in said:
        raise Stop("Apple did not accept it:\n%s\nDetails: xcrun notarytool log <id> --keychain-profile %s" % (said[-800:], profile))
    run(["xcrun", "stapler", "staple", dmg])


def build(out: Path, identity: str = "-", profile: Optional[str] = None, entitlements: Optional[Path] = None, dirty: bool = False,
          image: bool = True, keychain: Optional[str] = None) -> Path:
    if run(["git", "status", "--porcelain"], cwd=str(ROOT)) and not dirty:
        raise Stop("There are changes that are not committed. Commit them, or add --dirty for a test.")
    version = releases.version_of(ROOT)
    if not version:
        raise Stop("src/asaw/version.py does not name a version like 1.2.3.")
    out = out.resolve()                                        # some steps run in another folder
    out.mkdir(parents=True, exist_ok=True)
    app, dmg = out / (NAME + ".app"), out / DMG
    if app.exists():
        shutil.rmtree(str(app))
    with tempfile.TemporaryDirectory(prefix="asaw-mac-") as name:
        work, inside = Path(name), app / "Contents"
        (inside / "MacOS").mkdir(parents=True)
        (inside / "Resources").mkdir()
        (inside / "Info.plist").write_bytes(plistlib.dumps(info(version)))
        copy_app(inside / "Resources" / "app")
        make_python(inside / "Resources" / "python", work)
        make_program([ROOT / "packaging" / "mac" / "main.swift"], inside / "MacOS" / NAME, work)
        make_icon(inside / "Resources" / "AppIcon.icns", work)
        sign(app, identity, entitlements)
        if not image:
            return app
        make_dmg(app, dmg, work)
    if identity != "-":
        run(["codesign", "--force", "--sign", identity, "--timestamp", dmg])
    if profile:
        notarize(dmg, profile, keychain)
        run(["xcrun", "stapler", "staple", app])               # Apple's ticket for the app itself, from the same check
    zipped = out / ZIP
    if zipped.exists():
        zipped.unlink()
    run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", app, zipped])
    return dmg


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--identity", default="-", help="the Developer ID Application certificate in the keychain")
    parser.add_argument("--notary-profile", help="the name the notarytool sign-in was saved under")
    parser.add_argument("--notary-keychain", help="the keychain it was saved in, when it is not the usual one")
    parser.add_argument("--no-dmg", action="store_true", help="only the app, no disk image")
    parser.add_argument("--dirty", action="store_true", help="build from changes that are not committed")
    parser.add_argument("--out", type=Path, help="where to put it (default dist/v<version>)")
    parser.add_argument("--entitlements", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.notary_profile and args.identity == "-":
        parser.error("Apple checks only an app that is signed: add --identity")
    if args.notary_profile and args.no_dmg:
        parser.error("Apple checks the disk image: leave --no-dmg out")
    try:
        made = build(args.out or ROOT / "dist" / ("v%s" % releases.version_of(ROOT)), args.identity, args.notary_profile, args.entitlements, args.dirty, not args.no_dmg, args.notary_keychain)
    except Stop as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("%s%s" % (made, "" if made.is_dir() else " (%.1f MB)" % (made.stat().st_size / 1e6)))
    if not args.notary_profile:
        print("For testing only: on other Macs, macOS blocks an app that Apple has not checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
