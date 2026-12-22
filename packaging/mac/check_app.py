#!/usr/bin/env python3
"""Start the built Mac app the way a person does, look at what it started, quit it, and look again.

    packaging/mac/check_app.py "dist/v1.0.0/Sovereign AI Workforce.app" [--intel]

It uses a folder, a port and a key store of its own and a stand-in for `open`, so a dashboard that is in
use on this Mac is not touched and no browser opens.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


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


def wait(what, seconds: float = 30):
    end = time.time() + seconds
    while time.time() < end:
        found = what()
        if found:
            return found
        time.sleep(0.2)
    return None


def check(ok, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        raise SystemExit(1)


def main() -> None:
    app = Path(sys.argv[1]).resolve()
    program, version = app / "Contents" / "MacOS" / app.stem, (app / "Contents/Resources/app/src/asaw/version.py").read_text().split('"')[-2]
    sealed = ["codesign", "--verify", "--deep", "--strict", str(app)]
    check(subprocess.run(sealed).returncode == 0, "the signature covers everything in the app")
    with tempfile.TemporaryDirectory(prefix="asaw-app-") as name:
        root, port = Path(name), free_port()
        home, opened = root / "home", root / "opened"
        (root / "bin").mkdir()
        (root / "bin" / "open").write_text('#!/bin/sh\necho "$1" >> "%s"\n' % opened)
        (root / "bin" / "open").chmod(0o755)
        env = {"PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % (root / "bin"), "HOME": str(root), "ASAW_GATEWAY_HOME": str(home), "ASAW_GATEWAY_SECRETS": "file",
               "ASAW_GATEWAY_PORT": str(port), "TMPDIR": name}

        def start():
            return subprocess.Popen((["arch", "-x86_64"] if "--intel" in sys.argv else []) + [str(program)], env=env, cwd="/", start_new_session=True)

        def links():
            return opened.read_text().splitlines() if opened.exists() else []

        running = start()
        try:
            check(wait(lambda: links()), "it opens the dashboard")
            check(links()[0].startswith("http://localhost:%d/#launch=" % port), "with a sign-in link")
            check((healthy(port) or {}).get("app") == version, "the gateway runs as version %s" % version)
            info = json.loads((home / "gateway.json").read_text())
            command = subprocess.run(["ps", "-o", "command=", "-p", str(info["pid"])], stdout=subprocess.PIPE, text=True).stdout
            check("Contents/Resources/python/bin/python3" in command, "on the Python inside the app")
            os.kill(running.pid, signal.SIGTERM)
            check(wait(lambda: running.poll() is not None, 15), "it quits")
            check(healthy(port) is None, "and the gateway with it")

            other = subprocess.run([str(app / "Contents/Resources/python/bin/python3"), "-c", "import shutil,sys; print(shutil.which('python3', path='/usr/bin'))"],
                                   stdout=subprocess.PIPE, text=True).stdout.strip()
            theirs = dict(env, PYTHONPATH=str(app / "Contents/Resources/app/src"), PYTHONDONTWRITEBYTECODE="1")
            subprocess.run([other, "-m", "asaw.gateway", "start"], env=theirs, cwd="/", check=True, stdout=subprocess.DEVNULL)
            check(healthy(port), "a gateway that was started from a project folder runs")
            running = start()
            check(wait(lambda: len(links()) == 2), "the app uses it")
            time.sleep(1)
            os.kill(running.pid, signal.SIGTERM)
            check(wait(lambda: running.poll() is not None, 15), "quits")
            check(healthy(port), "and leaves it running")
            subprocess.run([other, "-m", "asaw.gateway", "stop"], env=theirs, cwd="/", stdout=subprocess.DEVNULL)

            with socket.socket() as taken:                     # another program has the port
                taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                taken.bind(("127.0.0.1", port))
                taken.listen()
                done = subprocess.run([str(app / "Contents/Resources/python/bin/python3"), "-m", "asaw.gateway", "open"], env=theirs, cwd="/", stdout=subprocess.PIPE, text=True)
            check(done.returncode != 0 and "could not listen" in (home / "gateway.out").read_text(), "a port that is taken is reported")
        finally:
            if running.poll() is None:
                running.kill()
            subprocess.run([str(app / "Contents/Resources/python/bin/python3"), "-m", "asaw.gateway", "stop"],
                           env=dict(env, PYTHONPATH=str(app / "Contents/Resources/app/src"), PYTHONDONTWRITEBYTECODE="1"), cwd="/", stdout=subprocess.DEVNULL)
    check(subprocess.run(sealed).returncode == 0, "nothing in the app changed")


if __name__ == "__main__":
    main()
