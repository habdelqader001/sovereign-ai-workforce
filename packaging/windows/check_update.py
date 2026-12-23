#!/usr/bin/env python3
"""The Windows app replaces itself: with a version that works, with one that does not start, while somebody uses its folder,
and from another disk.

    python packaging/windows/check_update.py "dist/app/Sovereign AI Workforce"

It works on copies of the built app in a folder of its own, with a signing key and "releases" made for this test: in the
copies, the publisher's public key is the test's, and a stand-in for curl takes the files from a folder instead of from
GitHub. The programs, the gateway, the checks and the helper that swaps the folders are the real ones.
"""
from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[0:0] = [str(HERE), str(HERE.parents[1] / "src"), str(HERE.parents[1] / "scripts")]

import build_windows_app                                       # noqa: E402
import make_release                                            # noqa: E402
from asaw.gateway import install, releases, update, windows, winupdate       # noqa: E402
from check_app import check, free_port, healthy, of_the_app, wait      # noqa: E402
from check_spark import Page                                   # noqa: E402

CURL = r"""
using System;
using System.IO;
static class Curl
{
    static int Main(string[] args)
    {
        string url = args[args.Length - 1], target = null;
        for (int i = 0; i < args.Length - 1; i++) if (args[i] == "--output") target = args[i + 1];
        string name = url.Contains("per_page") ? "list" : url.Substring(url.IndexOf("/download/") + 10).Replace('/', '\\');
        string file = Path.Combine(Environment.GetEnvironmentVariable("ASAW_TEST_WEB"), name);
        if (!File.Exists(file)) return 22;
        File.Copy(file, target, true);
        return 0;
    }
}
"""


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")                    # type: ignore[attr-defined]
    built = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(prefix="asaw update ", ignore_cleanup_errors=True) as folder:
        root, port = Path(folder).resolve(), free_port()     # the long form of the name, as Windows reports it
        windows.private_folder(root)                            # ssh-keygen wants that for the key
        home, web, opened, browser, apps = root / "home", root / "web", root / "opened", root / "browser.cmd", root / "Programs"
        web.mkdir()
        key, signers = root / "signing_key", root / "signers"
        signers.write_text("")
        make_release.keygen(key, signers)
        (root / "Curl.cs").write_text(CURL)
        compiler = build_windows_app.tool("csc", ["SYSTEMROOT|Microsoft.NET/Framework64/v4*/csc.exe"])
        build_windows_app.run([compiler, "/nologo", "/out:" + str(root / "curl.exe"), root / "Curl.cs"])

        def version(place: Path, number: str, spoil: bool = False) -> Path:
            """A copy of the built app that is this version."""
            app = place / winupdate.APP_NAME
            shutil.copytree(str(built), str(app), ignore=shutil.ignore_patterns("unins*"))
            (app / "app/src/asaw/version.py").write_text('VERSION = "%s"\n' % number, newline="\n")
            (app / "app/src/asaw/gateway/release_signers").write_text(signers.read_text(), newline="\n")
            if spoil:
                (app / "app/src/asaw/gateway/server.py").write_text("raise SystemExit('this version does not start')\n", newline="\n")
            about = json.loads((app / winupdate.ABOUT).read_text(encoding="utf-8"))
            (app / winupdate.ABOUT).write_text(json.dumps(dict(about, version=number, release=True)), encoding="utf-8")
            shutil.copyfile(str(root / "curl.exe"), str(app / "python" / "curl.exe"))       # Windows looks next to the program that starts it first
            return app

        def publish(number: str, spoil: bool = False) -> None:
            app = version(root / ("made-" + number), number, spoil)
            out = web / ("v" + number)
            out.mkdir()
            files, body = {}, io.BytesIO()
            with tarfile.open(fileobj=body, mode="w") as tar:
                for item, path, size, mode in install.manifest(app / "app"):
                    files[item] = {"sha": hashlib.sha256(path.read_bytes()).hexdigest(), "size": size, "mode": mode}
                    tar.add(str(path), item)
            archive = gzip.compress(body.getvalue(), 1)
            (out / releases.ARCHIVE).write_bytes(archive)
            build_windows_app.make_zip(app, out / winupdate.ZIP)
            packed = (out / winupdate.ZIP).read_bytes()
            doc = {"app": "asaw", "schema": releases.SCHEMA, "version": number, "commit": "0" * 40, "created": "2026-01-01T00:00:00+00:00", "notes": ["For a test."],
                   "build": update.build_id({item: entry["sha"] for item, entry in files.items()}), "files": files,
                   "archive": {"name": releases.ARCHIVE, "sha256": hashlib.sha256(archive).hexdigest(), "size": len(archive)},
                   "windows": {"name": winupdate.ZIP, "sha256": hashlib.sha256(packed).hexdigest(), "size": len(packed), "app_id": winupdate.APP_ID}}
            make_release.sign_manifest(out, doc, key, signers)
            (web / "list").write_text(json.dumps([{"tag_name": path.name} for path in web.iterdir() if path.is_dir()]))
            shutil.rmtree(str(app.parent))

        app = version(apps, "98.0.0")
        (app / "unins000.exe").write_text("what Windows removes the app with")
        publish("99.0.0")
        browser.write_text('@echo %*>>"%ASAW_TEST_OPENED%"\n')
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "ASAW_"))}
        env.update(ASAW_GATEWAY_HOME=str(home), ASAW_GATEWAY_SECRETS="file", ASAW_GATEWAY_PORT=str(port), ASAW_TEST_OPENED=str(opened), BROWSER=str(browser),
                   ASAW_TEST_WEB=str(web), ASAW_APP_UPDATE_WAIT="12")
        page, kept = Page(port), home / "app-update"
        print("      the app is %s" % ("signed by " + str(windows.publisher(app / winupdate.PROGRAM)) if windows.publisher(app / winupdate.PROGRAM) else "not signed, as far as this machine can tell"))

        def now(number: str) -> dict:
            page.call("/gateway/releases", {"refresh": True})
            state = page.state()["app_update"]
            check(state["can"] and state["available"] == number, "version %s is offered%s" % (number, "" if state["can"] else ": " + state["why_not"]))
            check(page.call("/gateway/app-update/now", {})[1].get("next") in ("downloading", "installing"), "asked to, the app replaces itself")
            return state

        try:
            subprocess.Popen([str(app / winupdate.PROGRAM)], env=env, cwd=str(root))
            check(wait(lambda: opened.exists() and opened.read_text()), "the app of version 98.0.0 opens the dashboard")
            page.call("/gateway/session/launch", {"code": opened.read_text().split("#launch=")[1].strip()})
            tabs = [http.client.HTTPConnection(address, port, timeout=10) for address in ("127.0.0.1", "::1")]      # a page that stays open keeps its connections
            for tab in tabs:
                tab.request("GET", "/healthz", headers={"Host": "localhost:%d" % port})
                tab.getresponse().read()
            now("99.0.0")
            check(wait(lambda: (healthy(port) or {}).get("app") == "99.0.0", 90), "version 99.0.0 takes its place")
            for tab in tabs:
                tab.close()
            for address in ("127.0.0.1", "::1"):
                socket.create_connection((address, port), 5).close()
            check(True, "at both addresses of localhost, also with a page open")
            check(wait(lambda: not (kept / "previous").exists() and not (kept / "99.0.0").exists(), 30), "the old app is gone once the new one answers")
            check(json.loads((app / winupdate.ABOUT).read_text())["version"] == "99.0.0" and winupdate.PROGRAM in of_the_app(app), "it runs from the same folder, with its icon")
            check((app / "unins000.exe").is_file(), "Windows can still remove it")
            check(page.state()["session"] and len(opened.read_text().splitlines()) == 1, "the browser stays signed in, and no second one opens")

            publish("99.1.0", spoil=True)
            now("99.1.0")
            check(wait(lambda: (kept / "failed-99.1.0").exists(), 120), "a version that does not start is noticed")
            check(wait(lambda: (healthy(port) or {}).get("app") == "99.0.0", 60), "and version 99.0.0 is back and runs")
            check(wait(lambda: not (kept / "previous").exists(), 20) and json.loads((app / winupdate.ABOUT).read_text())["version"] == "99.0.0", "in its folder")
            state = page.state()["app_update"]
            check(state["available"] is None and state["can"], "the version that failed is not offered again")

            publish("99.2.0")
            terminal = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=str(app))      # a terminal that is open in the app's folder
            try:
                now("99.2.0")
                check(wait(lambda: "so nothing was changed" in (home / "gateway.out").read_text(encoding="utf-8", errors="replace"), 90), "a folder that somebody uses cannot be replaced")
                check(wait(lambda: (healthy(port) or {}).get("app") == "99.0.0", 60) and winupdate.PROGRAM in of_the_app(app), "the app is as it was, and open again")
                state = page.state()["app_update"]
                check((state["state"], state["ready"]) == ("ready", "99.2.0") and "later" in state["error"], "it does not try again at once")
            finally:
                terminal.kill()
                terminal.wait()
            now("99.2.0")
            check(wait(lambda: (healthy(port) or {}).get("app") == "99.2.0", 90), "asked again, version 99.2.0 takes its place")
            check(wait(lambda: not (kept / "previous").exists(), 30), "and that is done")

            check(subprocess.run([str(app / winupdate.PROGRAM), "--quit"], env=env, timeout=90).returncode == 0, "the app quits")
            disk = next("%s:" % letter for letter in "XYWVU" if not Path("%s:/" % letter).exists())
            subprocess.run(["subst", disk, str(root / "Programs")], check=True)
            try:
                away = Path(disk + "\\") / winupdate.APP_NAME
                publish("99.3.0")
                subprocess.Popen([str(away / winupdate.PROGRAM), "--updated"], env=env, cwd=str(root))
                check(wait(lambda: healthy(port), 60), "the same app runs from a disk of its own (%s)" % disk)
                now("99.3.0")
                check(wait(lambda: (healthy(port) or {}).get("app") == "99.3.0", 90), "version 99.3.0 takes its place there")
                check(wait(lambda: not (kept / "previous").exists(), 30) and sorted(path.name for path in Path(disk + "\\").iterdir()) == [winupdate.APP_NAME], "and nothing is left next to it")
                check((away / "unins000.exe").is_file(), "Windows can still remove it")
                check(winupdate.PROGRAM in of_the_app(app), "it is open, with its icon")       # Windows names a program by its place on the real disk
            finally:
                subprocess.run([str(away / winupdate.PROGRAM), "--quit"], env=env, timeout=90)
                subprocess.run(["subst", disk, "/D"])
        except BaseException:
            for log in ("gateway.out", "gateway.log"):
                if (home / log).exists():
                    print("---- %s\n%s" % (log, (home / log).read_text(encoding="utf-8", errors="replace")[-3000:]))
            raise
        finally:
            subprocess.run([str(app / winupdate.PROGRAM), "--quit"], env=env, timeout=90)
    print("All checks passed.")


if __name__ == "__main__":
    main()
