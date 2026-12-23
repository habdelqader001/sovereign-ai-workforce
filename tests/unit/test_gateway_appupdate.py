"""The Mac app updating itself: which downloads are taken, when the new app is put in place, and the helper
that swaps the apps (with real processes standing in for the app and its gateway, and a stand-in for `open`).

    PYTHONPATH=src python3 -m unittest tests.unit.test_gateway_appupdate
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from asaw.gateway import appupdate, install, releases                     # noqa: E402

TEAM, BUNDLE_ID = "ABCDE12345", "ai.sovereign.workforce.dashboard"


def make_app(place: Path, version: str, name: str = appupdate.APP_NAME) -> Path:
    """A folder shaped like the app: its Info.plist and the dashboard files of this project."""
    app = place / name
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": BUNDLE_ID, "CFBundleShortVersionString": version,
                                                                    "CFBundleExecutable": "Sovereign AI Workforce"}))
    for item, path, _size, mode in install.manifest(ROOT):
        target = app / "Contents" / "Resources" / "app" / item
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(path), str(target))
        target.chmod(mode)
    return app


def doc_for(version: str, mac: dict = None) -> dict:
    files = {item: {"sha": hashlib.sha256(path.read_bytes()).hexdigest(), "size": size, "mode": mode} for item, path, size, mode in install.manifest(ROOT)}
    doc = {"version": version, "files": files}
    if mac is not None:
        doc["mac"] = mac
    return doc


class FakeReleases:
    def __init__(self, docs: dict) -> None:
        self.docs = docs

    def known(self):
        return [{"version": v} for v in sorted(self.docs, key=releases.key, reverse=True)]

    def manifest(self, version):
        return self.docs.get(version)


class FakeTools:
    """codesign, spctl, ditto and ps as the updater calls them. `team` None: a test build."""

    def __init__(self, team=TEAM, accepted=True, whole=True, pid=4242, executable="") -> None:
        self.team, self.accepted, self.whole, self.pid, self.executable = team, accepted, whole, pid, executable
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        out, code = "", 0
        if cmd[:2] == ["codesign", "-dv"]:
            out = "Identifier=%s\nTeamIdentifier=%s\n" % (BUNDLE_ID, self.team or "not set")
        elif cmd[:2] == ["codesign", "--verify"]:
            code = 0 if self.whole and self.team and ('"%s"' % self.team) in " ".join(cmd) else 1
        elif cmd[0] == "spctl":
            code = 0 if self.accepted else 3
        elif cmd[0] == "ditto":
            with zipfile.ZipFile(cmd[3]) as z:
                z.extractall(cmd[4])
        elif cmd[0] == "ps":
            out = "  1 /sbin/launchd\n%5d %s\n" % (self.pid, self.executable)
        return SimpleNamespace(returncode=code, stdout=out, stderr="")


def zip_app(app: Path, target: Path) -> bytes:
    with zipfile.ZipFile(target, "w") as z:
        for path in sorted(app.rglob("*")):
            if path.is_file():
                z.write(str(path), str(Path(app.name) / path.relative_to(app)))
    return target.read_bytes()


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-appupdate-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home, self.apps, self.web = self.tmp / "home", self.tmp / "Applications", self.tmp / "web"
        for d in (self.home, self.apps, self.web):
            d.mkdir()
        self.app = make_app(self.apps, "0.4.0")
        made = make_app(self.web, "0.5.0")
        data = zip_app(made, self.web / appupdate.ZIP)
        shutil.rmtree(str(made))
        self.mac = {"name": appupdate.ZIP, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "bundle_id": BUNDLE_ID}
        self.kept = FakeReleases({"0.5.0": doc_for("0.5.0", self.mac), "0.4.0": doc_for("0.4.0")})
        self.tools = FakeTools(executable=str(self.app / "Contents" / "MacOS" / "Sovereign AI Workforce"))
        self.spawned, self.logged, self.fetched = [], [], []

    def get(self, url, target, most):
        self.fetched.append(url)
        shutil.copyfile(str(self.web / appupdate.ZIP), str(target))

    def updater(self, **kw) -> appupdate.AppUpdater:
        return appupdate.AppUpdater(self.home, kw.pop("kept", self.kept), lambda event, **f: self.logged.append((event, f)), app=kw.pop("app", self.app),
                                    run=kw.pop("run", self.tools), spawn=lambda *a, **k: self.spawned.append((a, k)), get=self.get)

    def wait_state(self, up: appupdate.AppUpdater, *states: str) -> None:
        end = time.time() + 10
        while up.state not in states and time.time() < end:
            time.sleep(0.02)
        self.assertIn(up.state, states)


class DescriptionTests(unittest.TestCase):
    def test_only_a_complete_mac_part_counts(self) -> None:
        good = {"name": appupdate.ZIP, "sha256": "a" * 64, "size": 10, "bundle_id": BUNDLE_ID}
        self.assertEqual(appupdate.mac_part({"mac": good}), good)
        self.assertIsNone(appupdate.mac_part({}))
        for bad in ({"name": "other.zip"}, {"sha256": "A" * 64}, {"size": 0}, {"size": appupdate.MAX_ZIP + 1}, {"size": "10"}, {"bundle_id": "a b"}):
            self.assertIsNone(appupdate.mac_part({"mac": dict(good, **bad)}), bad)

    def test_the_app_is_found_from_its_python(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            app = make_app(Path(name), "0.4.0")
            python = app / "Contents" / "Resources" / "python" / "bin" / "python3"
            python.parent.mkdir(parents=True)
            python.write_text("")
            with mock.patch.dict(os.environ, {"ASAW_GATEWAY_APP": "0.4.0"}):
                self.assertEqual(appupdate.running_app(str(python)), Path(os.path.realpath(str(app))))
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertIsNone(appupdate.running_app(str(python)), "a gateway started from a folder is not the app")


@unittest.skipIf(os.name == "nt", "the Mac app; test_gateway_windows.py has the Windows app")
class DecisionTests(Case):
    def test_not_from_the_app_nothing_happens(self) -> None:
        up = appupdate.AppUpdater(self.home, self.kept, lambda *a, **k: None, from_app=False)
        self.assertEqual(up.status(), {"app": False})
        up.tick(False, True, 8780)
        self.assertEqual(self.fetched, [])

    def test_a_test_build_does_not_replace_itself(self) -> None:
        up = self.updater(run=FakeTools(team=None))
        state = up.status()
        self.assertFalse(state["can"])
        self.assertIn("test build", state["why_not"])
        up.tick(False, True, 8780)
        self.assertEqual(self.fetched, [])
        with self.assertRaises(ValueError):
            up.now(False, 8780)

    def test_an_app_on_the_disk_image_does_not_replace_itself(self) -> None:
        up = self.updater(app=Path("/Volumes/Sovereign AI Workforce/Sovereign AI Workforce.app"))
        self.assertIn("disk image", up.why_not())

    def test_an_app_this_user_may_not_change_does_not_replace_itself(self) -> None:
        with mock.patch("os.access", return_value=False):
            self.assertIn("may not change", self.updater().why_not())

    def test_the_newer_version_is_downloaded_checked_and_kept_ready(self) -> None:
        up = self.updater()
        self.assertEqual(up.status()["available"], "0.5.0")
        up.tick(False, False, 8780)                       # somebody uses the dashboard: download, but do not restart
        self.wait_state(up, "ready")
        self.assertEqual(self.fetched, [releases.FILE_URL % ("0.5.0", appupdate.ZIP)])
        self.assertTrue((self.home / "app-update" / "0.5.0" / appupdate.APP_NAME / "Contents" / "Info.plist").is_file())
        requirement = [c for c in self.tools.calls if c[:2] == ["codesign", "--verify"]][0]
        self.assertIn('certificate leaf[subject.OU] = "%s"' % TEAM, requirement[-2])
        self.assertIn('identifier "%s"' % BUNDLE_ID, requirement[-2])
        self.assertEqual(self.spawned, [])
        up.tick(True, True, 8780)                         # the Spark is busy
        self.assertEqual(self.spawned, [])
        up.tick(False, True, 8780)                        # nobody uses it, nothing under way: now
        self.assertEqual(up.state, "installing")
        (args, kw), = self.spawned
        cmd = args[0]
        self.assertEqual(cmd[:2], ["/bin/sh", "-c"])
        self.assertEqual(cmd[4:], ["4242", str(os.getpid()), str(self.app), str(self.home / "app-update" / "0.5.0" / appupdate.APP_NAME),
                                   str(self.home / "app-update" / "previous"), "8780", "0.5.0", str(self.home / "app-update" / "failed-0.5.0")])
        self.assertTrue(kw["start_new_session"])
        self.assertFalse([k for k in kw["env"] if k.startswith("PYTHON") or k == "ASAW_GATEWAY_APP"])

    def test_a_ready_version_is_remembered_by_the_next_gateway(self) -> None:
        up = self.updater()
        up.prepare("0.5.0")
        again = self.updater()
        self.assertEqual((again.state, again.ready), ("ready", "0.5.0"))

    def test_turned_off_it_waits_to_be_asked(self) -> None:
        up = self.updater()
        up.set_auto(False)
        up.tick(False, True, 8780)
        self.assertEqual(self.fetched, [])
        self.assertEqual(up.now(False, 8780), "downloading")
        self.wait_state(up, "installing")                 # asked for: put in place as soon as it is ready
        self.assertEqual(len(self.spawned), 1)
        self.assertFalse(self.updater().auto)

    def test_now_refuses_while_the_spark_is_busy(self) -> None:
        with self.assertRaises(ValueError):
            self.updater().now(True, 8780)

    def check_refused(self, tools: FakeTools = None, kept: FakeReleases = None, words: str = "") -> None:
        up = self.updater(run=tools or self.tools, kept=kept or self.kept)
        up.tick(False, True, 8780)
        self.wait_state(up, "failed")
        self.assertIn(words, up.error)
        self.assertEqual(self.spawned, [])
        self.assertTrue((self.home / "app-update" / "failed-0.5.0").is_file())
        self.assertIsNone(self.updater(run=tools or self.tools, kept=kept or self.kept).status()["available"], "a refused version is not tried again")
        self.assertFalse([p for p in (self.home / "app-update").iterdir() if p.name.startswith(".get-") or p.name == "0.5.0"])

    def test_a_download_that_is_not_the_signed_file_is_refused(self) -> None:
        self.check_refused(kept=FakeReleases({"0.5.0": doc_for("0.5.0", dict(self.mac, sha256="0" * 64))}), words="not the file that was signed")

    def test_another_developer_is_refused(self) -> None:
        tools = FakeTools(executable=self.tools.executable)
        real = tools.__call__

        def other(cmd, **kw):
            if cmd[:2] == ["codesign", "--verify"]:
                return SimpleNamespace(returncode=3, stdout="", stderr="test-requirement: code failed to satisfy specified code requirement(s)")
            return real(cmd, **kw)
        self.check_refused(tools=other, words="same developer")

    def test_an_app_apple_did_not_check_is_refused(self) -> None:
        self.check_refused(tools=FakeTools(accepted=False), words="Apple")

    def test_other_dashboard_files_are_refused(self) -> None:
        doc = doc_for("0.5.0", self.mac)
        first = sorted(doc["files"])[0]
        doc["files"][first] = dict(doc["files"][first], sha="0" * 64)
        self.check_refused(kept=FakeReleases({"0.5.0": doc}), words="dashboard files")

    def test_a_download_that_did_not_work_is_tried_again_later(self) -> None:
        up = self.updater()

        def offline(url, target, most):
            raise releases.ReleaseError("GitHub could not be reached from this computer.")
        up.get = offline
        up.tick(False, True, 8780)
        self.wait_state(up, "failed")
        self.assertIn("could not be downloaded", up.error)
        self.assertFalse((self.home / "app-update" / "failed-0.5.0").exists())
        up.tick(False, True, 8780)
        self.assertEqual(up.state, "failed", "not again at once")
        up._next_try = 0
        up.get = self.get
        up.tick(False, True, 8780)
        self.wait_state(up, "ready")

    def test_the_old_app_is_kept_while_the_helper_may_still_need_it(self) -> None:
        previous = self.home / "app-update" / "previous"
        kept = make_app(previous.parent, "0.3.0", "aside.app")
        installed = time.time() - 90 * 86400
        os.utime(str(kept), (installed, installed))
        os.rename(str(kept), str(previous))                # what the helper does: the folder is as old as it was, but it was moved just now
        self.updater()
        self.assertTrue(previous.is_dir(), "the new version starts while the helper still waits to see that it works")
        with mock.patch("time.time", return_value=time.time() + 2 * 86400):
            self.updater()
        self.assertFalse(previous.exists(), "left by a helper that was stopped half way")

    def test_an_app_that_could_not_be_replaced_is_left_alone_for_hours(self) -> None:
        up = self.updater()
        up.prepare("0.5.0")
        self.updater().tick(False, True, 8780)             # the helper found the app in use, changed nothing and opened it again
        self.assertEqual(len(self.spawned), 1)
        again = self.updater()
        self.assertEqual((again.state, again.ready), ("ready", "0.5.0"))
        self.assertIn("tried again later", again.status()["error"])
        for _ in range(3):
            again.tick(False, True, 8780)
        self.assertEqual(len(self.spawned), 1, "it does not quit and open again and again")
        with mock.patch("time.time", return_value=time.time() + appupdate.RETRY_SWAP + 5):
            self.updater().tick(False, True, 8780)
            self.assertEqual(len(self.spawned), 2, "hours later it is")
        self.assertEqual(self.updater().now(False, 8780), "installing", "and at once when the person asks for it")
        self.assertEqual(len(self.spawned), 3)

    def test_a_refused_download_gets_another_chance_and_a_version_that_did_not_start_does_not(self) -> None:
        up, mark = self.updater(), self.home / "app-update" / "failed-0.5.0"
        up._mark_failed("0.5.0", "the download is not the file that was signed")
        self.assertIsNone(up.wanted())
        with mock.patch("time.time", return_value=time.time() + appupdate.RETRY_REFUSED + 5):
            self.assertEqual(up.wanted()[0], "0.5.0")
            mark.write_text(appupdate.DID_NOT_START + "\n")
            self.assertIsNone(up.wanted())
        self.assertIn('echo "%s" > "$failed"' % appupdate.DID_NOT_START, appupdate.HELPER)

    def test_an_app_that_did_not_quit_is_tried_again_later(self) -> None:
        up = self.updater()
        up.prepare("0.5.0")
        up.state, up.ready = "ready", "0.5.0"
        up.tick(False, True, 8780)
        self.assertEqual(up.state, "installing")
        up._installing_since -= appupdate.GIVE_UP_AFTER + 1
        up.tick(False, True, 8780)
        self.assertEqual(up.state, "ready")
        up.tick(False, True, 8780)
        self.assertEqual(len(self.spawned), 1, "not again at once")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


SERVER = """
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok": true, "service": "asaw-gateway", "version": "x", "app": "0.5.0"}'
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


@unittest.skipUnless(sys.platform == "darwin" or os.name == "posix" and shutil.which("curl"), "needs sh, ps and curl")
class HelperTests(unittest.TestCase):
    """The helper script itself, with sleeping processes for the app and its gateway."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gw-helper-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.app, self.new = self.tmp / "Applications" / "Their Name.app", self.tmp / "update" / "0.5.0" / appupdate.APP_NAME
        for folder, word in ((self.app, "old"), (self.new, "new")):
            folder.mkdir(parents=True)
            (folder / "which").write_text(word)
        self.previous, self.failed, self.port = self.tmp / "update" / "previous", self.tmp / "update" / "failed-0.5.0", free_port()
        self.opened, self.bin = self.tmp / "opened", self.tmp / "bin"
        self.bin.mkdir()
        self.children = []
        self.addCleanup(self.stop_children)

    def stop_children(self) -> None:
        for child in self.children:
            try:
                os.killpg(child.pid, signal.SIGKILL)               # with what it started
            except OSError:
                pass
            child.wait()
        if self.opened.exists():
            for line in self.opened.read_text().splitlines():
                if line.startswith("server "):
                    try:
                        os.kill(int(line.split()[1]), signal.SIGKILL)
                    except OSError:
                        pass

    def stand_in_open(self, starts: bool) -> None:
        """`open -n -a APP --args --updated`: noted, and (when the new app works) a gateway starts answering."""
        script = '#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\n' % self.opened   # not echo: a Linux sh takes -n as its own
        if starts:
            script += '%s -c \'%s\' %d >/dev/null 2>&1 &\necho "server $!" >> "%s"\n' % (sys.executable, SERVER.replace("'", "'\\''"), self.port, self.opened)
        (self.bin / "open").write_text(script)
        (self.bin / "open").chmod(0o755)

    def detached(self, script: str) -> int:
        """A process that is not this test's child, like the real app and gateway: once it ends, it is gone."""
        out = subprocess.run(["/bin/sh", "-c", "(%s) >/dev/null 2>&1 & echo $!" % script], stdout=subprocess.PIPE, text=True).stdout
        pid = int(out.strip())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(pid)], stderr=subprocess.DEVNULL))
        return pid

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def run_helper(self, app_pid: int, gw_pid: int, wait: str = "120") -> subprocess.CompletedProcess:
        env = {"PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin, "ASAW_APP_UPDATE_WAIT": wait}
        return subprocess.run(["/bin/sh", "-c", appupdate.HELPER, "asaw-app-update", str(app_pid), str(gw_pid), str(self.app), str(self.new),
                               str(self.previous), str(self.port), "0.5.0", str(self.failed)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=120)

    def test_the_app_quits_and_the_new_one_takes_its_place(self) -> None:
        self.stand_in_open(starts=True)
        app, gw = self.detached("exec sleep 300"), self.detached("exec sleep 300")
        self.detached("while kill -0 %d; do sleep 0.1; done; kill %d" % (app, gw))      # the app stops its gateway when it quits
        done = self.run_helper(app, gw)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertFalse(self.alive(app), "the app was told to quit")
        self.assertFalse(self.alive(gw))
        self.assertEqual((self.app / "which").read_text(), "new")
        self.assertFalse(self.previous.exists(), "the old app is gone once the new one answers")
        self.assertFalse(self.new.parent.exists())
        self.assertEqual(self.opened.read_text().splitlines()[0], "-n -a %s --args --updated" % self.app)
        self.assertIn("done", done.stdout)
        self.assertFalse(self.failed.exists())

    def test_a_new_app_that_does_not_start_is_undone(self) -> None:
        self.stand_in_open(starts=False)
        done = self.run_helper(0, 0, wait="2")
        self.assertEqual(done.returncode, 1)
        self.assertEqual((self.app / "which").read_text(), "old", "the old app is back")
        self.assertFalse(self.previous.exists())
        self.assertTrue(self.failed.is_file(), "and this version is not tried again")
        self.assertEqual(self.opened.read_text().splitlines(), ["-n -a %s --args --updated" % self.app] * 2, "the old one is opened again")

    def test_an_app_that_does_not_quit_is_left_alone(self) -> None:
        self.stand_in_open(starts=True)
        stubborn = self.detached("trap '' TERM; while :; do sleep 1; done")
        time.sleep(0.3)
        started = time.time()
        done = self.run_helper(stubborn, 0)
        self.assertEqual(done.returncode, 1)
        self.assertGreater(time.time() - started, 50)
        self.assertIn("did not quit", done.stdout)
        self.assertEqual((self.app / "which").read_text(), "old")
        self.assertTrue(self.new.is_dir(), "the new app stays ready for the next try")
        self.assertFalse(self.opened.exists())


if __name__ == "__main__":
    unittest.main()
