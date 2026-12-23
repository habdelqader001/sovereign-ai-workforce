#!/usr/bin/env python3
"""Two people use one PC, each with a dashboard of their own: the second one does not end up in the first one's.

    python packaging/windows/check_two_people.py first "dist/app/Sovereign AI Workforce"        the app starts and stays open
    packaging/windows/as_another_person.ps1 python packaging/windows/check_two_people.py second "dist/app/Sovereign AI Workforce"
    python packaging/windows/check_two_people.py leave "dist/app/Sovereign AI Workforce"        it quits again

The app runs with its usual settings here, except for a stand-in for the browser. For a machine that is only there for tests.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[0:0] = [str(Path(__file__).resolve().parent), str(ROOT / "src")]

from asaw.gateway import store, winupdate                      # noqa: E402
from check_app import check, healthy, of_the_app, wait         # noqa: E402

USUAL = 8780


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")                    # type: ignore[attr-defined]
    who, app = sys.argv[1], Path(sys.argv[2]).resolve()
    program, python = app / winupdate.PROGRAM, app / "python" / "python.exe"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "ASAW_"))}
    if who == "leave":
        check(healthy(USUAL), "the first one's dashboard still runs")
        check(subprocess.run([str(program), "--quit"], env=env, timeout=90).returncode == 0 and healthy(USUAL) is None, "and quits when that person wants it to")
        return
    folder = Path(tempfile.mkdtemp(prefix="asaw-two-"))
    opened, browser, home = folder / "opened", folder / "browser.cmd", store._place()
    browser.write_text('@echo %*>>"%ASAW_TEST_OPENED%"\n')
    env.update(ASAW_TEST_OPENED=str(opened), BROWSER=str(browser))
    subprocess.Popen([str(program)], env=env, cwd=str(folder))
    link = wait(lambda: opened.exists() and opened.read_text().strip(), 60) or ""
    if who == "first":
        check(link.startswith("http://localhost:%d/#launch=" % USUAL), "the first one's dashboard opens")
        return
    port = json.loads((home / "gateway.json").read_text())["port"] if (home / "gateway.json").exists() else 0
    if not port:
        for name in ("gateway.out", "gateway.log"):
            print("---- %s\n%s" % (name, (home / name).read_text(encoding="utf-8", errors="replace")[-2000:] if (home / name).exists() else "none"))
        print("of the app: %s" % of_the_app(app))
    check(healthy(USUAL) and port not in (0, USUAL), "the second one gets a gateway of their own, next to the first one's (port %d)" % port)
    check(link.startswith("http://localhost:%d/#launch=" % port), "and their browser opens that one")
    alone = dict(env, PYTHONPATH=str(app / "app" / "src"), ASAW_GATEWAY_APP="test")
    said = subprocess.run([str(python), "-m", "asaw.gateway", "status"], env=alone, stdout=subprocess.PIPE, text=True, timeout=60).stdout
    check("localhost:%d" % port in said and "Windows Credential Manager" in said, "it answers to this person only")
    check(subprocess.run([str(program), "--quit"], env=env, timeout=90).returncode == 0 and healthy(port) is None and healthy(USUAL), "their app quits, and the first one's goes on")
    subprocess.Popen([str(program), "--updated"], env=env, cwd=str(folder))
    check(wait(lambda: healthy(port), 60), "started again, it is where their browser was")
    subprocess.run([str(program), "--quit"], env=env, timeout=90)


if __name__ == "__main__":
    main()
