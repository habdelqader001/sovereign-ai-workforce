#!/usr/bin/env python3
"""Start the built Windows app the way a person does, look at what it started, quit it, and look again.

    python packaging/windows/check_app.py "dist/v1.0.0/Sovereign AI Workforce"         the app's folder
    python packaging/windows/check_app.py dist/v1.0.0/Sovereign-AI-Workforce-Setup.exe
                                       the installer: installs, does the same checks, installs again over it, uninstalls

It uses a folder, a port and a key store of its own and a stand-in for the browser, so a dashboard that is in use on
this PC is not touched. The installer is only tried where the app is not installed.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import winreg
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import windows, winupdate                     # noqa: E402

NAME = winupdate.APP_NAME
UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{8A9D6AE4-FB12-4521-904A-C15D047A17F0}_is1"
OTHERS = ("Python Software Foundation", "Microsoft")            # who signed the programs that are not ours


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def healthy(port: int):
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:%d/healthz" % port, timeout=2) as answer:
            return json.loads(answer.read())
    except OSError:
        return None


def wait(what, seconds: float = 40):
    end = time.time() + seconds
    while time.time() < end:
        found = what()
        if found:
            return found
        time.sleep(0.2)
    return None


def check(ok, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        raise SystemExit(1)


def content(app: Path) -> dict:
    return {str(path.relative_to(app)): hashlib.sha256(path.read_bytes()).hexdigest() for path in app.rglob("*") if path.is_file() and not path.name.startswith("unins")}


def program_of(pid: int) -> str:
    """The file a process runs ("" for one that is not this person's, or has ended)."""
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype, kernel.OpenProcess.argtypes = wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    process = kernel.OpenProcess(0x1000, False, pid)
    if not process:
        return ""
    try:
        room, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        return room.value if kernel.QueryFullProcessImageNameW(process, 0, room, ctypes.byref(size)) else ""
    finally:
        kernel.CloseHandle(process)


def of_the_app(app: Path) -> list:
    """The names of the programs that run from the app's folder."""
    pids, used = (wintypes.DWORD * 8192)(), wintypes.DWORD()
    ctypes.WinDLL("kernel32").K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used))
    running = [program_of(pid) for pid in pids[:used.value // 4] if pid]
    return sorted(Path(path).name for path in running if path.lower().startswith(str(app).lower() + "\\"))


def signatures(app: Path) -> None:
    unknown = []
    for path in sorted(p for p in app.rglob("*") if p.suffix.lower() in (".exe", ".dll", ".pyd")):
        who = windows.publisher(path) or ""
        if path.name != winupdate.PROGRAM and not path.name.startswith("unins") and not who.startswith(OTHERS):
            unknown.append("%s (%s)" % (path.name, who or "not signed"))
    check(not unknown, "Python and OpenSSH in it are signed by their publishers" + "".join("\n        " + name for name in unknown))
    ours = windows.publisher(app / winupdate.PROGRAM)
    print("      the app itself: %s" % ("signed by " + ours if ours else "not signed"))


def with_more_rights(home: Path) -> list:
    """The signs of a running app that this program may not touch, as when an administrator opened it."""
    name = "Local\\ai.sovereign.workforce.dashboard.%s." + "-".join("%02X" % byte for byte in hashlib.sha256(str(home).lower().encode("utf-8")).digest()[:6])
    rules = ctypes.pointer(windows._SecurityAttributes(ctypes.sizeof(windows._SecurityAttributes), windows._descriptor("D:P(A;;GA;;;SY)"), False))
    mutex = windows._call("kernel32", "CreateMutexW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)(rules, True, name % "Running")
    event = windows._call("kernel32", "CreateEventW", wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)(rules, False, False, name % "Quit")
    return [mutex, event]


def look(app: Path) -> None:
    """Start it, look, quit it. As packaging/mac/check_app.py does on a Mac."""
    program, python = app / winupdate.PROGRAM, app / "python" / "python.exe"
    version = json.loads((app / winupdate.ABOUT).read_text(encoding="utf-8"))["version"]
    before = content(app)
    with tempfile.TemporaryDirectory(prefix="asaw app ä ", ignore_cleanup_errors=True) as name:      # a space and a letter that is not English, as in many names
        root, port = Path(name).resolve(), free_port()
        home, opened, browser = root / "home", root / "opened", root / "browser.cmd"
        browser.write_text('@echo %*>>"%ASAW_TEST_OPENED%"\n')
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "ASAW_"))}
        env.update(ASAW_GATEWAY_HOME=str(home), ASAW_GATEWAY_SECRETS="file", ASAW_GATEWAY_PORT=str(port), ASAW_TEST_OPENED=str(opened), BROWSER=str(browser))
        theirs = dict(env, PYTHONPATH=str(app / "app" / "src"), PYTHONDONTWRITEBYTECODE="1")

        def links():
            return opened.read_text().splitlines() if opened.exists() else []

        def leave() -> int:
            return subprocess.run([str(program), "--quit"], env=env, timeout=90).returncode

        running = subprocess.Popen([str(program)], env=env, cwd=str(root))
        try:
            check(wait(links), "it opens the dashboard")
            check(links()[0].startswith("http://localhost:%d/#launch=" % port), "with a sign-in link")
            check((healthy(port) or {}).get("app") == version, "the gateway runs as version %s" % version)
            info = json.loads((home / "gateway.json").read_text())
            check(program_of(info["pid"]).lower() == str(python).lower(), "on the Python inside the app")
            check(windows.access_rules(home).count("(A;") == 3, "its private folder is open to this account, the system and administrators only")
            check(subprocess.run([str(program)], env=env, timeout=30).returncode == 0 and wait(lambda: len(links()) == 2), "opened again, it opens the dashboard again")
            check(leave() == 0 and running.poll() is not None, "it quits")
            check(healthy(port) is None, "and the gateway with it")

            subprocess.run([sys.executable, "-m", "asaw.gateway", "start"], env=theirs, cwd=str(root), check=True, stdout=subprocess.DEVNULL)
            check(healthy(port), "a gateway that was started from a project folder runs")
            running = subprocess.Popen([str(program)], env=env, cwd=str(root))
            check(wait(lambda: len(links()) == 3), "the app uses it")
            time.sleep(1)
            check(leave() == 0 and running.poll() is not None, "quits")
            check(healthy(port), "and leaves it running")
            subprocess.run([sys.executable, "-m", "asaw.gateway", "stop"], env=theirs, cwd=str(root), stdout=subprocess.DEVNULL)

            with socket.socket() as taken:                      # another program has the port
                taken.bind(("127.0.0.1", port))
                taken.listen()
                done = subprocess.run([str(python), "-m", "asaw.gateway", "open"], env=theirs, cwd=str(root), stdout=subprocess.PIPE, text=True)
            check(done.returncode != 0 and "could not listen" in (home / "gateway.out").read_text(encoding="utf-8"), "a port that is taken is reported")

            signs = with_more_rights(home)
            check(all(signs) and subprocess.run([str(program)], env=env, timeout=60).returncode == 0 and len(links()) == 4, "next to one that it may not talk to, it opens the dashboard all the same")
            check(leave() == 1, "and says that it cannot quit that one")
            for sign in signs:
                windows._call("kernel32", "CloseHandle", wintypes.BOOL, wintypes.HANDLE)(sign)
            subprocess.run([sys.executable, "-m", "asaw.gateway", "stop"], env=theirs, cwd=str(root), stdout=subprocess.DEVNULL)

            running = subprocess.Popen([str(program)], env=env, cwd=str(root))
            check(wait(lambda: len(links()) == 5), "it starts again")
            check(subprocess.run([str(program), "--forget"], env=env, timeout=90).returncode == 0 and not home.exists(), "asked to, it removes what it saved")
        finally:
            leave()
            subprocess.run([sys.executable, "-m", "asaw.gateway", "stop"], env=theirs, cwd=str(root), stdout=subprocess.DEVNULL)
    after = content(app)
    changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
    check(not changed, "nothing in the app changed" + ("" if not changed else ": " + ", ".join(changed[:12])))


def registered():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL) as key:
            return {name: winreg.QueryValueEx(key, name)[0] for name in ("DisplayName", "DisplayVersion", "InstallLocation", "QuietUninstallString")}
    except OSError:
        return None


def try_setup(setup: Path) -> None:
    if registered():
        raise SystemExit("The app is installed on this PC. The installer is not tried over it.")
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs" / NAME
    menu = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / (NAME + ".lnk")
    log = Path(tempfile.gettempdir()) / "asaw-setup.log"

    def install() -> bool:
        done = subprocess.run([str(setup), "/CURRENTUSER", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=" + str(log)], timeout=300)
        if done.returncode != 0:
            print(log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.exists() else "no log")
        return done.returncode == 0

    who = windows.publisher(setup)
    print("      the installer: %s" % ("signed by " + who if who else "not signed"))
    start = time.time()
    check(install() and (app / winupdate.PROGRAM).is_file(), "it installs for this person, without administrator rights (%.0f s)" % (time.time() - start))
    said = json.loads((app / winupdate.ABOUT).read_text(encoding="utf-8"))
    entry = registered() or {}
    check(entry.get("DisplayName") == NAME and entry.get("DisplayVersion") == said["version"], "Windows lists it as installed, with its version")
    check(menu.is_file(), "it is in the Start menu")
    signatures(app)
    look(app)

    left = app / "app" / "src" / "asaw" / "left_over.py"        # a file of an earlier version
    left.write_text("")
    running = subprocess.Popen([str(app / winupdate.PROGRAM), "--updated"], cwd=tempfile.gettempdir())
    check(wait(lambda: healthy(8780)), "it runs with its usual settings")
    check(install() and running.wait(30) is not None, "a newer installer closes it first")
    check(not left.exists() and (app / winupdate.PROGRAM).is_file(), "and leaves nothing of the earlier version")
    home = Path(os.environ["LOCALAPPDATA"]) / NAME
    check(home.is_dir(), "what it saved is still there")

    running = subprocess.Popen([str(app / winupdate.PROGRAM), "--updated"], cwd=tempfile.gettempdir())
    check(wait(lambda: healthy(8780)), "it runs again")
    removed = subprocess.run(entry["QuietUninstallString"], timeout=120).returncode
    check(wait(lambda: not app.exists() and not registered(), 60) and removed == 0, "it can be removed while it runs, and says that this worked (%d)" % removed)
    check(running.wait(30) is not None and healthy(8780) is None and not menu.exists(), "nothing of it runs or is left in the Start menu")
    check(home.is_dir(), "removed without a question, it keeps what was saved")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")                    # type: ignore[attr-defined]
    what = Path(sys.argv[1]).resolve()
    if what.is_dir():
        signatures(what)
        look(what)
    else:
        try_setup(what)
    print("All checks passed.")


if __name__ == "__main__":
    main()
