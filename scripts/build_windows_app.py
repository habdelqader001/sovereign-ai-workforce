#!/usr/bin/env python3
"""Make the Windows app and its installer: dist/v<version>/Sovereign-AI-Workforce-Setup.exe (and the zip)

    python scripts/build_windows_app.py --no-setup      only the app's folder, to try it on this PC
    python scripts/build_windows_app.py                 the app, its zip and its installer, still for testing
    python scripts/build_windows_app.py --release --certificate SHA1
                                                        for other people: marked as published, and signed

The app is packaging/windows/App.cs (the icon next to the clock) around three folders:

  app        this project's files, the same list a Spark gets (install.ITEMS)
  python     Python for Windows, the "embeddable package" of python.org
  openssh    ssh, ssh-keygen and ssh-keyscan, Microsoft's own build of OpenSSH

so nothing has to be installed first. (Windows has an ssh of its own, but not every one of them can read the
identity of a Spark: Microsoft's issue PowerShell/Win32-OpenSSH#2140.) Both downloads are checked against the
SHA-256 named below, and both are signed by their publishers. Next to the installer it makes Sovereign-AI-Workforce-Windows.zip, the same
app: installed apps download that to replace themselves (src/asaw/gateway/winupdate.py).

It runs on Windows and needs nothing but Python for the app itself (the C# compiler is part of Windows),
Inno Setup 6 for the installer, and signtool from the Windows SDK to sign. The installer is normally made on
GitHub (.github/workflows/windows-app.yml).

For Windows to show who published the app, it has to be signed with a code-signing certificate of an authority
Windows knows. The certificate, or the adapter of a cloud signing service, has to be in the certificate store
of the account that builds ("Personal"); --certificate names it by its thumbprint.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))

import shared                                                  # noqa: E402
from shared import NAME, Stop, releases, run                   # noqa: E402
from asaw.gateway import winupdate                             # noqa: E402

HERE = ROOT / "packaging" / "windows"
PYTHON = "3.14.11"
PYTHON_NAME = "python-%s-embeddable-amd64.zip" % PYTHON
PYTHON_URL = "https://www.python.org/ftp/python/%s/%s" % (PYTHON, PYTHON_NAME)
PYTHON_SHA = "516a66eb4ac3e0ae7d3ec16ae637f7857b4e7e50bfd7655a66a3c483cfbc8c47"
OPENSSH = "10.4.0.0p1-Preview"
OPENSSH_NAME = "OpenSSH-Win64.zip"
OPENSSH_URL = "https://github.com/PowerShell/Win32-OpenSSH/releases/download/%s/%s" % (OPENSSH, OPENSSH_NAME)
OPENSSH_SHA = "b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957"
OPENSSH_FILES = ("ssh.exe", "ssh-keygen.exe", "ssh-keyscan.exe", "libcrypto.dll", "LICENSE.txt", "NOTICE.txt")
TIMESTAMP = "http://timestamp.digicert.com"                    # says when it was signed, so the signature outlives the certificate
ABOUT = """using System.Reflection;
using System.Runtime.Versioning;
[assembly: AssemblyTitle("{name}")]
[assembly: AssemblyProduct("{name}")]
[assembly: AssemblyDescription("Private AI agents that run entirely on your own NVIDIA DGX Spark")]
[assembly: AssemblyCompany("{name}")]
[assembly: AssemblyVersion("{version}.0")]
[assembly: AssemblyFileVersion("{version}.0")]
[assembly: AssemblyInformationalVersion("{version}")]
[assembly: TargetFramework(".NETFramework,Version=v4.8", FrameworkDisplayName = ".NET Framework 4.8")]
"""


def tool(name: str, places: List[str]) -> Path:
    """A program of this PC: the newest one found in these places."""
    for pattern in places:
        base, rest = pattern.split("|")
        root = Path(os.environ.get(base) or "C:\\does-not-exist")
        found = sorted(root.glob(rest), key=lambda p: [int(n) if n.isdigit() else 0 for n in str(p).replace("\\", ".").split(".")])
        if found:
            return found[-1]
    named = shutil.which(name)
    if named:
        return Path(named)
    raise Stop("%s was not found on this PC." % name)


def unpack_python(target: Path) -> None:
    """The Python in the app. (scripts/make_release.py does this too, on a Mac, to compare.)"""
    kept = shared.fetch(PYTHON_NAME, PYTHON_URL, PYTHON_SHA, shared.CACHE / "python")
    with zipfile.ZipFile(str(kept)) as archive:
        archive.extractall(str(target))
    for name in ("python.cat", "pythonw.exe", "__install__.json"):
        (target / name).unlink()
    short = "python" + "".join(PYTHON.split(".")[:2])
    (target / (short + "._pth")).write_bytes(b"%s.zip\n.\nimport site\n" % short.encode("ascii"))       # these places and no others; "import site" runs sitecustomize
    with zipfile.ZipFile(str(target / (short + ".zip")), "a", zipfile.ZIP_DEFLATED) as library:
        library.writestr("sitecustomize.py", (HERE / "sitecustomize.py").read_bytes())       # in the library's archive, next to which Python writes nothing


def unpack_openssh(target: Path) -> None:
    kept = shared.fetch(OPENSSH.split("p")[0] + "-" + OPENSSH_NAME, OPENSSH_URL, OPENSSH_SHA, shared.CACHE / "openssh")
    target.mkdir()
    with zipfile.ZipFile(str(kept)) as archive:
        for name in OPENSSH_FILES:
            (target / name).write_bytes(archive.read("OpenSSH-Win64/" + name))


def make_program(target: Path, version: str, work: Path) -> None:
    """The icon next to the clock, with the compiler that is part of Windows."""
    for name, more in (("app.ico", []), ("dim.ico", ["--dim"])):
        run([sys.executable, HERE / "icon.py", work / name] + more)
    (work / "About.cs").write_text(ABOUT.format(name=NAME, version=version), encoding="utf-8")
    compiler = tool("csc", ["SYSTEMROOT|Microsoft.NET/Framework64/v4*/csc.exe", "SYSTEMROOT|Microsoft.NET/FrameworkArm64/v4*/csc.exe"])
    run([compiler, "/nologo", "/target:winexe", "/platform:anycpu", "/optimize+", "/warn:4", "/warnaserror+", "/codepage:65001", "/out:" + str(target),
         "/win32icon:" + str(work / "app.ico"), "/win32manifest:" + str(HERE / "app.manifest"),
         "/resource:%s,app.ico" % (work / "app.ico"), "/resource:%s,dim.ico" % (work / "dim.ico"),
         "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll", "/reference:System.Web.Extensions.dll",
         HERE / "App.cs", work / "About.cs"])


def signer(certificate: str, timestamp: str) -> List[str]:
    program = tool("signtool", ["ProgramFiles(x86)|Windows Kits/10/bin/10.*/x64/signtool.exe"])
    return [str(program), "sign", "/q", "/sha1", certificate, "/fd", "SHA256", "/tr", timestamp, "/td", "SHA256", "/d", NAME]


def make_zip(app: Path, target: Path) -> None:
    with zipfile.ZipFile(str(target), "w", zipfile.ZIP_DEFLATED, compresslevel=9) as out:
        for path in sorted(app.rglob("*")):
            if path.is_file():
                out.write(str(path), "%s/%s" % (app.name, path.relative_to(app).as_posix()))


def make_setup(app: Path, version: str, out: Path, work: Path, sign: Optional[List[str]]) -> Path:
    compiler = tool("iscc", ["ProgramFiles(x86)|Inno Setup 6/ISCC.exe", "ProgramFiles|Inno Setup 6/ISCC.exe", "LOCALAPPDATA|Programs/Inno Setup 6/ISCC.exe"])
    script = work / "installer.iss"
    shutil.copyfile(str(HERE / "installer.iss"), str(script))  # next to the pictures it uses
    for name in ("small.png", "side.png"):
        run([sys.executable, HERE / "icon.py", work / name])
    cmd = [compiler, "/Qp", "/DVersion=" + version, "/DApp=" + str(app), "/DOut=" + str(out)]
    if sign:
        cmd += ["/DSign", "/Sapp=" + " ".join("$q%s$q" % part if " " in part else part for part in sign) + " $f"]
    run(cmd + [script])
    return out / winupdate.SETUP


def build(out: Path, certificate: Optional[str] = None, timestamp: str = TIMESTAMP, release: bool = False, dirty: bool = False, setup: bool = True) -> Path:
    if os.name != "nt":
        raise Stop("The Windows app is built on Windows. GitHub does it: .github/workflows/windows-app.yml")
    version = shared.version(dirty)
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    app = out / winupdate.APP_NAME
    if app.exists():
        shutil.rmtree(str(app))
    app.mkdir()
    sign = signer(certificate, timestamp) if certificate else None
    with tempfile.TemporaryDirectory(prefix="asaw-win-") as name:
        work = Path(name)
        shared.copy_app(app / "app")
        unpack_python(app / "python")
        unpack_openssh(app / "openssh")
        run([app / "python" / "python.exe", "-c", "import asyncio, ctypes, encodings, http.server, json, ssl, tarfile, urllib.request, zipfile"], cwd=name)
        run([app / "openssh" / "ssh.exe", "-V"], cwd=name)
        make_program(app / winupdate.PROGRAM, version, work)
        (app / winupdate.ABOUT).write_text(json.dumps({"version": version, "release": release, "commit": run(["git", "rev-parse", "HEAD"], cwd=str(ROOT)),
                                                       "python": PYTHON, "openssh": OPENSSH}, indent=1) + "\n", encoding="utf-8")
        if sign:
            run(sign + [app / winupdate.PROGRAM])              # the others are signed by their publishers
        if not setup:
            return app
        make_zip(app, out / winupdate.ZIP)
        return make_setup(app, version, out, work, sign)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--certificate", help="the thumbprint (SHA-1) of the code-signing certificate in this account's store")
    parser.add_argument("--timestamp", default=TIMESTAMP, help="the timestamp service of the certificate's authority (default %(default)s)")
    parser.add_argument("--release", action="store_true", help="for a published version: this app will replace itself with newer ones")
    parser.add_argument("--no-setup", action="store_true", help="only the app's folder, no installer")
    parser.add_argument("--dirty", action="store_true", help="build from changes that are not committed")
    parser.add_argument("--out", type=Path, help="where to put it (default dist/v<version>)")
    args = parser.parse_args()
    try:
        made = build(args.out or ROOT / "dist" / ("v%s" % releases.version_of(ROOT)), args.certificate, args.timestamp, args.release, args.dirty, not args.no_setup)
    except Stop as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("%s%s" % (made, "" if made.is_dir() else " (%.1f MB)" % (made.stat().st_size / 1e6)))
    if not args.certificate:
        print("Not signed: Windows warns before it runs this on other computers.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
