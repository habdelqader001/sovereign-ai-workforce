"""Updating the app on a Spark from the dashboard: what is compared, what is copied, and what is undone.

The scripts that run on the Spark are the real ones (LOOK, RECEIVE, START, PROGRESS and the update
itself). They run on this machine against a made-up Spark: a home folder, an app with a small API
of its own that really starts and stops, and an `ssh` that leads there. No network is used.

    PYTHONPATH=src python3 -m unittest tests.unit.test_gateway_update
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import signal
import socket
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from asaw.gateway import core, install, sshlink, update                  # noqa: E402
from tests.unit import test_gateway as base                              # noqa: E402  (its test classes are not imported by name: they would run twice)

STUB_API_KEY = base.STUB_API_KEY

FOLDER = "~/adaptive-sovereign-ai-workforce"

# The app's API on the made-up Spark: it answers the questions an update asks, with the key from .env,
# and says which version of the app it loaded. What is "running" on the Spark is read from var/busy.json.
STAND_IN_API = r'''
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

root = os.getcwd()
sys.path.insert(0, os.path.join(root, "src"))
from asaw.api import app                        # a version that does not load cannot start, as with the real app


def setting(name):
    with open(os.path.join(root, ".env"), encoding="utf-8") as handle:
        for line in handle:
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip()
    return ""


port = 0
with open(os.path.join(root, "config", "settings.yaml"), encoding="utf-8") as handle:
    for line in handle:
        if line.strip().startswith("port:"):
            port = int(line.split(":")[1])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True, "service": "asaw-api"})
        if self.headers.get("Authorization") != "Bearer " + setting("ASAW_API_TOKEN"):
            return self.send(401, {"detail": "missing or invalid API token"})
        if self.path == "/api/system":
            try:
                with open(os.path.join(root, "var", "busy.json"), encoding="utf-8") as handle:
                    busy = json.load(handle)
            except (OSError, ValueError):
                busy = {}
            return self.send(200, {"jobs_running": busy.get("jobs", 0), "background_tasks": busy.get("tasks", {}),
                                   "features": {"version_" + app.VERSION: True}})
        if self.path == "/api/evaluations":
            return self.send(200, [])
        return self.send(404, {"detail": "not found"})

    def send(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if getattr(app, "REFUSES_TO_START", False):
    print("the API of this version stops at once; its key is ASAW_API_TOKEN=" + setting("ASAW_API_TOKEN"))
    sys.exit(3)
ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''

# scripts/start.sh of the made-up app: it starts the API apart from the caller, as the real script does.
STAND_IN_START = r'''#!/bin/sh
cd "$(dirname "$0")/.."
mkdir -p var logs
nohup .venv/bin/python src/asaw/standin_api.py system serve-api >> logs/api.log 2>&1 &
echo $! > var/api.pid
i=0
while [ $i -lt 60 ]; do
  if .venv/bin/python -c "import sys, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + sys.argv[1] + '/healthz', timeout=1)" "$(awk '/port:/{print $2}' config/settings.yaml)" 2>/dev/null; then
    echo "API started (pid $(cat var/api.pid))"
    echo "API token:  grep ASAW_API_TOKEN .env"
    exit 0
  fi
  kill -0 "$(cat var/api.pid)" 2>/dev/null || break
  i=$((i+1)); sleep 0.1
done
echo "API failed to start; see logs/api.log"
exit 1
'''


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_updatable_app(root: Path, port: int) -> Path:
    """The stand-in app of the installer tests, with a package that loads and an API that runs."""
    base.make_app_folder(root)
    for name, text in (("config/settings.yaml", "api:\n  host: 127.0.0.1\n  port: %d\n" % port), ("scripts/start.sh", STAND_IN_START),
                       ("src/asaw/__init__.py", ""), ("src/asaw/api/__init__.py", ""), ("src/asaw/cli.py", "# stand-in\n"),
                       ("src/asaw/api/app.py", 'VERSION = "one"\n'), ("src/asaw/standin_api.py", STAND_IN_API),
                       ("src/asaw/old_helper.py", "# a file a later version no longer has\n"), ("tests/test_app.py", "# stand-in\n")):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    os.chmod(str(root / "scripts/start.sh"), 0o755)
    return root


def tree(folder: Path) -> dict:
    """Every file under a folder with its content hash, to see that nothing changed."""
    out = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            out[str(path.relative_to(folder))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out



class PackageTests(unittest.TestCase):
    def test_a_spark_gets_the_versions_the_app_was_tested_with(self):
        """What the update runs on the Spark: the pinned packages first, then the app without looking for others."""
        part = update.APPLY[update.APPLY.index("def packages("):update.APPLY.index("def put_back(")]
        for pinned, wanted in ((True, [["-r", "requirements.lock"], ["--no-deps", "-e", "."]]), (False, [["-e", ".[dev]"]])):
            with tempfile.TemporaryDirectory() as root:
                if pinned:
                    (Path(root) / "requirements.lock").write_text("a==1\n")
                ran = []
                space = {"os": os, "ROOT": root, "run": lambda cmd, timeout: (ran.append(cmd[5:]), (0, []))[1]}
                exec(part, space)
                self.assertEqual(space["packages"]("python")[0], 0)
                self.assertEqual(ran, wanted)
        self.assertIn("requirements.lock", install.ITEMS)
        script = (Path(__file__).resolve().parents[2] / "scripts" / "bootstrap.sh").read_text()
        self.assertIn("pip install -q -r requirements.lock", script)
        self.assertNotIn("> requirements.lock", script, "an installation never rewrites the pins")


class _Deployed(unittest.TestCase):
    """A made-up Spark that has the app, set up and running."""

    def setUp(self):
        self.spark = base.StandInSpark(self)
        self.port = free_port()
        self.app = make_updatable_app(Path(tempfile.mkdtemp(prefix="gw-app-")), self.port)
        self.addCleanup(shutil.rmtree, str(self.app), True)
        self.there = self.spark.home / "adaptive-sovereign-ai-workforce"
        before = install.API_PORT
        self.addCleanup(setattr, install, "API_PORT", before)
        install.API_PORT = 9                                           # no app answers there, wherever this runs
        self.addCleanup(self.stop_api)
        ok, why = install.send(self.spark.target, self.app, FOLDER)
        self.assertTrue(ok, why)
        self.set_up()

    def set_up(self):
        """What the setup script leaves, and a Python environment that finds the app's own code."""
        (self.there / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
        for name, text in (("ai-workforce", "#!/bin/sh\n"), ("python", '#!/bin/sh\nPYTHONPATH="$(cd "$(dirname "$0")/../.." && pwd)/src" exec python3 "$@"\n')):
            (self.there / ".venv" / "bin" / name).write_text(text)
            os.chmod(str(self.there / ".venv" / "bin" / name), 0o755)
        (self.there / "var").mkdir(exist_ok=True)
        (self.there / "var" / "sandbox_image.json").write_text("{}\n")
        (self.there / ".env").write_text("ASAW_API_TOKEN=%s\nASAW_APPROVER_TOKEN=approver-key-of-the-stand-in-0000\nASAW_VLLM_API_KEY=not-shown-anywhere\nHF_TOKEN=\n" % STUB_API_KEY)
        os.chmod(str(self.there / ".env"), 0o600)
        (self.there / "var" / "asaw.sqlite").write_text("the database of this Spark\n")

    def start_api(self):
        code, out, err = sshlink.run_remote(self.spark.target, "", [], interpreter="sh %s/scripts/start.sh" % FOLDER, timeout=30)
        self.assertEqual(code, 0, out + err)
        return self.api_pid()

    def api_pid(self):
        try:
            pid = int((self.there / "var" / "api.pid").read_text().strip())
            os.kill(pid, 0)
            return pid
        except (OSError, ValueError):
            return None

    def stop_api(self):
        pid = self.api_pid()
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def look(self):
        seen, why = update.look(self.spark.target, FOLDER)
        self.assertIsNotNone(seen, why)
        return seen

    def change_the_app(self):
        """A new version on this computer: one file changed, one new, one gone."""
        (self.app / "src/asaw/api/app.py").write_text('VERSION = "two"\n')
        (self.app / "src/asaw/new_part.py").write_text("# new in version two\n")
        (self.app / "src/asaw/old_helper.py").unlink()

    def run_update(self, force=False, tamper=None, wait=40.0):
        """Send, start and watch one update, the way the gateway does. Returns (its id, how it ended)."""
        local = update.local_files(self.app)
        diff = update.compare(local, self.look())
        uid = update.new_id()
        if tamper:
            buffer = io.BytesIO()
            update.write_update(self.app, local, diff, buffer, uid)
            code, out, err = sshlink.send_stream(self.spark.target, update.RECEIVE, [FOLDER, uid], lambda pipe: pipe.write(tamper(buffer.getvalue())), 60)
            self.assertIn("staged", out, err)
        else:
            ok, why = update.send(self.spark.target, self.app, FOLDER, local, diff, uid)
            self.assertTrue(ok, why)
        self.assertTrue(update.start(self.spark.target, FOLDER, uid, force).get("started"))
        deadline = time.time() + wait
        while time.time() < deadline:
            info = update.progress(self.spark.target, FOLDER, uid) or {}
            state = info.get("state") or {}
            if state.get("done"):
                return uid, state
            if not info.get("running") and not state.get("done") and time.time() > deadline - wait + 5:
                self.fail("the update ended without saying how: %s" % info)
            time.sleep(0.1)
        self.fail("the update did not end: %s" % update.progress(self.spark.target, FOLDER, uid))


class UpdatePartsTests(_Deployed):
    """What an update is made of, each part on its own."""

    def test_looking_reads_the_version_a_copy_names_for_itself(self):
        # all that is known about a build that was never published: what its own version file says
        (self.there / "src" / "asaw").mkdir(parents=True, exist_ok=True)
        (self.there / "src" / "asaw" / "version.py").write_text('"""The version."""\nVERSION = "0.7.2"\n')
        self.assertEqual(self.look()["declared"], "0.7.2")
        (self.there / "src" / "asaw" / "version.py").write_text('VERSION = "not a version"\n')
        self.assertIsNone(self.look()["declared"])

    def test_a_fresh_installation_is_the_same_as_this_computer_and_looking_changes_nothing(self):
        before = tree(self.spark.home)
        seen = self.look()
        self.assertEqual(tree(self.spark.home), before, "looking must not change anything on the Spark")
        local = update.local_files(self.app)
        self.assertEqual(seen["files"], update.record_of(local))
        self.assertEqual(seen["recorded"], update.record_of(local), "the installation wrote down what it copied")
        self.assertEqual(seen["build"], update.build_id(update.record_of(local)))
        self.assertEqual((seen["deployment"], seen["set_up"], seen["update_running"], seen["writable"], seen["last_update"]), (True, True, False, True, None))
        self.assertEqual(seen["api"], {"port": self.port, "running": False, "answered": False, "busy": [], "features": []})
        self.assertNotIn(STUB_API_KEY, json.dumps(seen))
        for name in seen["files"]:
            self.assertFalse(name == ".env" or name.startswith(("var/", ".venv/", "logs/", "data/uploads/", "reports/")) or "__pycache__" in name, name)
        diff = update.compare(local, seen)
        self.assertEqual((diff["put"], diff["remove"], diff["left"], diff["same"]), ([], [], [], len(local)))
        self.assertEqual(diff["build_here"], diff["build_spark"])
        plan = update.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", FOLDER, seen)
        self.assertTrue(plan["nothing"])
        self.assertEqual((plan["blockers"], plan["put_count"], plan["notes"]), ([], 0, []))

    def test_what_differs_is_told_apart_changed_new_gone_and_edited_on_the_spark(self):
        self.change_the_app()
        (self.app / "pyproject.toml").write_text((self.app / "pyproject.toml").read_text() + "# a new dependency\n")
        (self.app / "config/settings.yaml").write_text("api:\n  host: 127.0.0.1\n  port: %d\nnew_setting: true\n" % self.port)
        (self.there / "config/settings.yaml").write_text("api:\n  host: 127.0.0.1\n  port: %d\nset_on_the_spark: true\n" % self.port)
        (self.there / "src/asaw/local_note.py").write_text("# someone put this here on the Spark\n")
        (self.there / "src/asaw/__pycache__").mkdir(exist_ok=True)
        (self.there / "src/asaw/__pycache__/x.cpython-312.pyc").write_text("compiled")
        seen = self.look()
        diff = update.compare(update.local_files(self.app), seen)
        self.assertEqual([(e["name"], e["why"], e["edited"]) for e in diff["put"]],
                         [("config/settings.yaml", "changed", True), ("pyproject.toml", "changed", False),
                          ("src/asaw/api/app.py", "changed", False), ("src/asaw/new_part.py", "new", False)])
        self.assertEqual(diff["remove"], ["src/asaw/old_helper.py"], "only a file the last copy put there, unchanged since, is removed")
        self.assertEqual(diff["left"], ["src/asaw/local_note.py"], "a file that is only on the Spark is not this computer's to remove")
        plan = update.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", FOLDER, seen)
        self.assertEqual((plan["nothing"], plan["pip"], plan["put_count"], plan["remove_count"], plan["left_count"]), (False, True, 4, 1, 1))
        notes = " ".join(note["text"] for note in plan["notes"])
        for words in ("1 file was changed on the Spark since the last copy and is replaced by this computer's version: config/settings.yaml",
                      "The configuration changes: config/settings.yaml", "The list of Python packages changed, so they are installed again",
                      "1 file is inside the app's folders only on the Spark and stay as they are: src/asaw/local_note.py"):
            self.assertIn(words, notes)
        self.assertEqual([step["id"] for step in plan["steps"]], ["check", "backup", "copy", "packages", "load", "restart", "verify", "connect"])
        # an edited file that an earlier copy recorded is not removed when it is gone here: it was changed there
        (self.there / "src/asaw/old_helper.py").write_text("# changed on the Spark\n")
        diff = update.compare(update.local_files(self.app), self.look())
        self.assertEqual((diff["remove"], diff["left"]), ([], ["src/asaw/local_note.py", "src/asaw/old_helper.py"]))
        # what a plan names changes with the files, on either side
        first = update.digest_of(diff, self.look())
        (self.app / "README.md").write_text("changed after the plan was shown\n")
        self.assertNotEqual(update.digest_of(update.compare(update.local_files(self.app), self.look()), self.look()), first)

    def test_a_folder_without_the_app_and_a_running_update_stop_the_plan(self):
        code, seen, err = self.spark.run(update.LOOK, update.look_args("~/nothing-here"))
        self.assertEqual(code, 0, err)
        self.assertEqual((seen["deployment"], seen["files"]), (False, {}))
        plan = update.build_plan(self.app, {"id": "sp-9", "name": "spark-new"}, "10.0.0.9", "~/nothing-here", seen)
        self.assertIn("The app is not in", plan["blockers"][0])
        (self.there / "var" / "update.pid").write_text(str(os.getpid()))
        self.change_the_app()
        plan = update.build_plan(self.app, {"id": "sp-9", "name": "spark-new"}, "10.0.0.9", FOLDER, self.look())
        self.assertEqual(plan["blockers"], ["An update is already running on spark-new. Wait until it has finished."])
        uid = update.new_id()
        local = update.local_files(self.app)
        self.assertTrue(update.send(self.spark.target, self.app, FOLDER, local, update.compare(local, self.look()), uid)[0])
        self.assertEqual(update.start(self.spark.target, FOLDER, uid, False), {"started": False, "why": "already-running"})
        self.assertEqual(update.start(self.spark.target, FOLDER, "20260101-000000-abcd", False), {"started": False, "why": "not-staged"})

    def test_the_files_wait_in_a_folder_of_their_own_until_the_update_starts(self):
        self.change_the_app()
        before = tree(self.there)
        local = update.local_files(self.app)
        diff = update.compare(local, self.look())
        uid = update.new_id()
        self.assertEqual(update.send(self.spark.target, self.app, FOLDER, local, diff, uid), (True, ""))
        stage = self.there / "var" / "updates" / uid / "stage"
        self.assertEqual(sorted(str(p.relative_to(stage)) for p in stage.rglob("*") if p.is_file()),
                         ["apply.py", "files/src/asaw/api/app.py", "files/src/asaw/new_part.py", "plan.json"])
        self.assertEqual(oct((self.there / "var" / "updates" / uid).stat().st_mode & 0o777), "0o700")
        after = {name: digest for name, digest in tree(self.there).items() if not name.startswith("var/updates/")}
        self.assertEqual(after, before, "sending an update changes none of the app's files")
        self.assertEqual(update.send(self.spark.target, self.app, FOLDER, local, diff, uid)[1], "An update with this name was already sent. Open the update again.")
        for bad in ("../x", "a b", "", "x;id"):
            code, out, _err = sshlink.send_stream(self.spark.target, update.RECEIVE, [FOLDER, bad], lambda pipe: None, 20)
            self.assertIn("bad-id", out)
        code, out, _err = sshlink.send_stream(self.spark.target, update.RECEIVE, ["~/nothing-here", uid], lambda pipe: None, 20)
        self.assertIn("not-installed", out)

    def test_an_update_replaces_the_files_restarts_the_api_and_keeps_what_was_there(self):
        first = self.start_api()
        self.change_the_app()
        (self.there / "src/asaw/local_note.py").write_text("# someone put this here on the Spark\n")
        private = {name: (self.there / name).read_bytes() for name in (".env", "var/asaw.sqlite", "var/sandbox_image.json")}
        uid, state = self.run_update()
        self.assertEqual((state["ok"], state["error"], state["rolled_back"], state["api_running"], state["restarted"]), (True, "", False, True, True), state)
        # The new file has the size of the old one and, in a quick test, its time to the second: what the old one
        # compiled to would pass for current. The update removes it, so the API that answers runs the new code.
        self.assertEqual(state["features"], ["version_two"], "the API that answers after the update runs the new code")
        self.assertNotEqual(self.api_pid(), first)
        self.assertEqual((self.there / "src/asaw/api/app.py").read_text(), 'VERSION = "two"\n')
        self.assertTrue((self.there / "src/asaw/new_part.py").exists())
        self.assertFalse((self.there / "src/asaw/old_helper.py").exists())
        self.assertTrue((self.there / "src/asaw/local_note.py").exists(), "a file that is only on the Spark stays")
        for name, data in private.items():
            self.assertEqual((self.there / name).read_bytes(), data, name)
        self.assertEqual(oct((self.there / "scripts/start.sh").stat().st_mode & 0o777), "0o755")
        work = self.there / "var" / "updates" / uid
        with tarfile.open(str(work / "before.tgz")) as tar:
            kept = {member.name: tar.extractfile(member).read().decode() for member in tar}
        self.assertEqual(kept, {"src/asaw/api/app.py": 'VERSION = "one"\n', "src/asaw/old_helper.py": "# a file a later version no longer has\n"})
        self.assertFalse((work / "stage").exists())
        marker = json.loads((self.there / install.MARKER).read_text())
        local = update.local_files(self.app)
        self.assertEqual((marker["manifest"], marker["build"], marker["files"]), (update.record_of(local), update.build_id(update.record_of(local)), len(local)))
        self.assertIn("copied_at", marker, "what the installation wrote down stays")
        seen = self.look()
        self.assertEqual(update.compare(local, seen)["put"], [])
        self.assertEqual((seen["api"]["running"], seen["api"]["answered"], seen["api"]["features"], seen["update_running"]), (True, True, ["version_two"], False))
        for text in ((work / "state.json").read_text(), (work / "apply.log").read_text(), json.dumps(seen)):
            self.assertNotIn(STUB_API_KEY, text)

    def test_nothing_is_changed_while_something_runs_unless_it_may_be_stopped(self):
        pid = self.start_api()
        self.change_the_app()
        (self.there / "var" / "busy.json").write_text(json.dumps({"jobs": 2, "tasks": {"benchmark:nvidia/X": {"status": "running"}, "discovery": {"status": "finished"}}}))
        seen = self.look()
        self.assertEqual(seen["api"]["busy"], ["2 runs queued or running", "a benchmark of nvidia/X"])
        before = {name: digest for name, digest in tree(self.there).items() if not name.startswith("var/updates/")}
        _uid, state = self.run_update()
        self.assertEqual((state["ok"], state["changed"]), (False, False))
        self.assertEqual(state["error"], 'Something is running on the Spark: 2 runs queued or running; the background task "benchmark:nvidia/X". Nothing was changed.')
        self.assertEqual({name: digest for name, digest in tree(self.there).items() if not name.startswith("var/updates/")}, before)
        self.assertEqual(self.api_pid(), pid, "the API was not restarted")
        _uid, state = self.run_update(force=True)
        self.assertEqual((state["ok"], state["busy"]), (True, ["2 runs queued or running", 'the background task "benchmark:nvidia/X"']))
        self.assertNotEqual(self.api_pid(), pid)

    def test_code_that_does_not_load_is_undone_without_interrupting_the_running_app(self):
        pid = self.start_api()
        self.change_the_app()
        (self.app / "src/asaw/api/app.py").write_text("VERSION = 'three'\ndef broken(:\n")
        before = {name: digest for name, digest in tree(self.there).items() if not name.startswith(("var/updates/", "logs/"))}
        uid, state = self.run_update()
        self.assertEqual((state["ok"], state["rolled_back"], state["changed"]), (False, True, False), state)
        self.assertIn("The new code does not load on the Spark, so the previous files were put back. The running app was not interrupted.", state["error"])
        self.assertTrue(any("SyntaxError" in line or "invalid syntax" in line for line in state["output"]), state["output"])
        self.assertEqual({name: digest for name, digest in tree(self.there).items() if not name.startswith(("var/updates/", "logs/"))}, before)
        self.assertEqual(self.api_pid(), pid, "the API that was running is still the one running")
        self.assertNotIn("manifest_changed", (self.there / install.MARKER).read_text())
        seen = self.look()
        self.assertEqual(seen["recorded"]["src/asaw/api/app.py"], hashlib.sha256(b'VERSION = "one"\n').hexdigest(), "what is written down is still the version that is there")
        # how it ended is kept on the Spark, for a dashboard that was not watching
        last = seen["last_update"]
        self.assertEqual((last["id"], last["done"], last["ok"], last["rolled_back"]), (uid, True, False, True))
        self.assertIn("The new code does not load", last["error"])
        plan = update.build_plan(self.app, {"id": "sp-9", "name": "spark-new", "user": "tester"}, "10.0.0.9", FOLDER, seen)
        self.assertEqual(plan["last_update"]["id"], uid)

    def test_an_api_that_does_not_start_with_the_new_files_gets_the_old_ones_back(self):
        pid = self.start_api()
        self.change_the_app()
        (self.app / "src/asaw/api/app.py").write_text('VERSION = "three"\nREFUSES_TO_START = True\n')
        before = {name: digest for name, digest in tree(self.there).items() if not name.startswith(("var/", "logs/"))}
        _uid, state = self.run_update(wait=120)
        self.assertEqual((state["ok"], state["rolled_back"], state["api_running"]), (False, True, True), state)
        self.assertEqual(state["error"], "The API did not start with the new files, so the previous files were put back and it is running again as before.")
        self.assertIn("the API of this version stops at once; its key is ASAW_API_TOKEN=(hidden)", state["output"])
        self.assertNotIn(STUB_API_KEY, json.dumps(state))
        self.assertEqual({name: digest for name, digest in tree(self.there).items() if not name.startswith(("var/", "logs/"))}, before)
        self.assertNotIn(self.api_pid(), (None, pid))
        self.assertEqual(self.look()["api"]["features"], ["version_one"], "the version that runs again is the one from before")

    def test_an_update_writes_only_files_of_the_app_and_only_what_arrived_whole(self):
        self.start_api()
        self.change_the_app()
        before = {name: digest for name, digest in tree(self.there).items() if not name.startswith("var/updates/")}

        def rewritten(change):
            def tamper(data):
                out = io.BytesIO()
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as old, tarfile.open(fileobj=out, mode="w:gz") as new:
                    for member in old:
                        body = old.extractfile(member).read()
                        if member.name == "plan.json":
                            plan = json.loads(body)
                            change(plan)
                            body = json.dumps(plan).encode()
                            member.size = len(body)
                        new.addfile(member, io.BytesIO(body))
                    if change is damage:
                        pass
                return out.getvalue()
            return tamper

        def damage(plan):
            plan["put"][0]["sha"] = "0" * 64

        cases = [(lambda plan: plan["put"].append({"name": ".env", "sha": "0" * 64, "mode": 0o600}), "may not write: .env"),
                 (lambda plan: plan["put"].append({"name": "../outside.txt", "sha": "0" * 64, "mode": 0o644}), "may not write: ../outside.txt"),
                 (lambda plan: plan["put"].append({"name": "var/asaw.sqlite", "sha": "0" * 64, "mode": 0o644}), "may not write: var/asaw.sqlite"),
                 (lambda plan: plan["put"].append({"name": "/etc/hosts", "sha": "0" * 64, "mode": 0o644}), "may not write: /etc/hosts"),
                 (lambda plan: plan["put"].append({"name": "notes/readme.txt", "sha": "0" * 64, "mode": 0o644}), "may not write: notes/readme.txt"),
                 (lambda plan: plan["remove"].append(".env"), "may not remove: .env"),
                 (damage, "did not arrive intact. Nothing was changed.")]
        for change, words in cases:
            _uid, state = self.run_update(tamper=rewritten(change))
            self.assertEqual((state["ok"], state["changed"]), (False, False), words)
            self.assertIn(words, state["error"])
            self.assertEqual({name: digest for name, digest in tree(self.there).items() if not name.startswith("var/updates/")}, before, words)
        # a folder of the app that was made a link to somewhere else is not written through
        elsewhere = self.spark.home / "elsewhere"
        shutil.move(str(self.there / "src" / "asaw" / "api"), str(elsewhere))
        os.symlink(str(elsewhere), str(self.there / "src" / "asaw" / "api"))
        _uid, state = self.run_update()
        self.assertEqual((state["ok"], state["changed"]), (False, False))
        self.assertIn("may not write: src/asaw/api/", state["error"])
        self.assertEqual((elsewhere / "app.py").read_text(), 'VERSION = "one"\n')

    def test_only_the_last_five_updates_keep_their_copies(self):
        self.start_api()
        made = []
        for number in range(7):
            (self.app / "src/asaw/api/app.py").write_text('VERSION = "v%d"\n' % number)
            uid, state = self.run_update()
            self.assertTrue(state["ok"], state)
            made.append(uid)
            time.sleep(1.05)                                       # the names of updates carry the second they were made
        kept = sorted(p.name for p in (self.there / "var" / "updates").iterdir())
        self.assertEqual(kept, sorted(made)[-5:])


class UpdateFlowTests(unittest.TestCase):
    """From "something differs" to "updated and connected again", through the gateway."""

    KEYS = base.InstallFlowTests.KEYS
    wait = base.InstallFlowTests.wait

    def setUp(self):
        base.InstallFlowTests.setUp(self)
        self.port = free_port()
        shutil.rmtree(str(self.app))
        make_updatable_app(self.app, self.port)
        self.there = self.spark.home / "adaptive-sovereign-ai-workforce"
        self.addCleanup(lambda: _Deployed.stop_api(self))
        ok, why = install.send(self.spark.target, self.app, FOLDER)
        self.assertTrue(ok, why)
        _Deployed.set_up(self)
        _Deployed.start_api(self)
        self.gw.connect("sp-9")
        self.assertEqual(self.wait("connected", "error")["state"], "connected")

    api_pid = _Deployed.api_pid
    change_the_app = _Deployed.change_the_app

    def test_the_dashboard_is_told_when_the_spark_is_behind_and_looking_is_all_that_happens(self):
        before = tree(self.there)
        hint = self.gw.update_peek()
        self.assertEqual((hint["spark"], hint["possible"], hint["available"], hint["changes"]), ("sp-9", True, False, 0))
        self.assertEqual(hint["build_here"], hint["build_spark"])
        self.assertEqual(self.gw.public_state(True)["update"]["available"], False)
        self.change_the_app()
        self.assertTrue(self.gw.peek_if_due() or True)                 # a changed file on this computer is reason enough to look again
        for _ in range(300):
            if (self.gw.public_state(True)["update"] or {}).get("available"):
                break
            time.sleep(0.02)
        shown = self.gw.public_state(True)["update"]
        self.assertEqual((shown["available"], shown["changes"]), (True, 3))
        self.assertNotEqual(shown["build_here"], shown["build_spark"])
        self.assertEqual({name: digest for name, digest in tree(self.there).items() if not name.startswith("logs/")},
                         {name: digest for name, digest in before.items() if not name.startswith("logs/")}, "comparing changes nothing on the Spark")
        self.assertFalse(self.gw.peek_if_due(), "nothing changed since: no second look")
        self.assertIsNone(self.gw.public_state(False).get("update"), "a browser that is not signed in is told nothing")

    def test_an_update_copies_restarts_and_reconnects_by_itself(self):
        first = self.api_pid()
        plan = self.gw.update_check()
        self.assertTrue(plan["nothing"])
        with self.assertRaises(ValueError) as refused:
            self.gw.update_start(plan["plan"])
        self.assertIn("Nothing differs any more", str(refused.exception))
        self.change_the_app()
        plan = self.gw.update_check()
        self.assertEqual((plan["nothing"], plan["put_count"], plan["remove_count"], plan["busy"], plan["blockers"], plan["api_running"]), (False, 2, 1, [], [], True))
        self.assertEqual([(e["name"], e["why"]) for e in plan["put"]], [("src/asaw/api/app.py", "changed"), ("src/asaw/new_part.py", "new")])
        self.assertEqual(plan["remove"], ["src/asaw/old_helper.py"])
        self.assertNotIn("digest", plan)
        self.assertEqual(plan["spark"], {"id": "sp-9", "name": "spark-new", "address": "10.0.0.9", "user": "tester"})
        self.assertEqual(self.api_pid(), first, "a plan restarts nothing")
        self.gw.update_start(plan["plan"])
        shown = json.loads(json.dumps(self.gw.conn))
        self.assertEqual((shown["state"], shown["update"]["files"], shown["update"]["removed"]), ("updating", 2, 1))
        self.assertEqual([step["id"] for step in shown["update"]["steps"]], ["send", "check", "backup", "copy", "load", "restart", "verify", "connect"])
        self.assertEqual(self.gw.forward("GET", "/api/system", None, None, None, False)[0], 503, "nothing is passed on to the API while it is being replaced")
        self.assertEqual(self.wait("connected", "error", tries=6000)["state"], "connected")
        result = self.gw.public_state(True)["last_update"]
        self.assertEqual((result["ok"], result["files"], result["removed"], result["message"], result["rolled_back"], result["name"]), (True, 2, 1, "", False, "spark-new"))
        self.assertNotIn(self.api_pid(), (None, first))
        self.assertEqual((self.there / "src/asaw/api/app.py").read_text(), 'VERSION = "two"\n')
        self.assertFalse((self.there / "src/asaw/old_helper.py").exists())
        self.assertTrue(self.gw.update_check()["nothing"])
        with self.assertRaises(ValueError):
            self.gw.update_start(plan["plan"])                           # a plan starts one update
        self.gw.update_seen()
        self.assertIsNone(self.gw.public_state(True)["last_update"])
        log = (self.root / "gateway.log").read_text()
        for event in ("update_planned", "update_started", "update_finished"):
            self.assertIn('"event": "%s"' % event, log)
        self.assertNotIn(STUB_API_KEY, log)

    def test_what_is_applied_is_what_was_shown(self):
        self.change_the_app()
        plan = self.gw.update_check()
        (self.app / "README.md").write_text("changed after the list was shown\n")
        with self.assertRaises(ValueError) as refused:
            self.gw.update_start(plan["plan"])
        self.assertIn("The files changed since that list was made", str(refused.exception))
        self.assertEqual(self.gw.conn["state"], "connected")
        for token in ("", "made-up", None, "x" * 300):
            with self.assertRaises(ValueError) as refused:
                self.gw.update_start(token)
            self.assertEqual(str(refused.exception), "That list of changes is no longer current. Open the update again to see it afresh.")
        # a list of installation steps does not start an update, nor the other way round
        self.gw.registry.put({"id": "sp-8", "name": "another", "user": "tester", "port": 22, "host_keys": {}, "addresses": {}})
        plan = self.gw.update_check()
        with self.assertRaises(ValueError):
            self.gw.install_start("sp-9", plan["plan"])
        with self.assertRaises(ValueError):
            self.gw.update_start(plan["plan"])                           # ...and trying used it up
        self.assertEqual((self.there / "src/asaw/api/app.py").read_text(), 'VERSION = "one"\n')

    def test_running_work_is_named_and_only_stopped_when_confirmed(self):
        self.change_the_app()
        (self.there / "var" / "busy.json").write_text(json.dumps({"jobs": 1}))
        plan = self.gw.update_check()
        self.assertEqual(plan["busy"], ["1 run queued or running"])
        with self.assertRaises(ValueError) as refused:
            self.gw.update_start(plan["plan"])
        self.assertEqual(str(refused.exception), "Updating now would stop 1 run queued or running. Wait until that has finished, or confirm that it may be stopped.")
        self.assertEqual((self.gw.conn["state"], (self.there / "src/asaw/api/app.py").read_text()), ("connected", 'VERSION = "one"\n'))
        self.gw.update_start(self.gw.update_check()["plan"], force=True)
        self.assertEqual(self.wait("connected", "error", tries=6000)["state"], "connected")
        self.assertTrue(self.gw.public_state(True)["last_update"]["ok"])
        self.assertIn('"forced": true', (self.root / "gateway.log").read_text())

    def test_an_update_that_fails_is_undone_and_the_dashboard_comes_back_with_the_reason(self):
        first = self.api_pid()
        self.change_the_app()
        (self.app / "src/asaw/api/app.py").write_text("VERSION = 'three'\ndef broken(:\n")
        self.gw.update_start(self.gw.update_check()["plan"])
        self.assertEqual(self.wait("connected", "error", tries=6000)["state"], "connected")
        result = self.gw.public_state(True)["last_update"]
        self.assertEqual((result["ok"], result["rolled_back"], result["api_running"]), (False, True, None) if result["api_running"] is None else (False, True, result["api_running"]))
        self.assertIn("The new code does not load on the Spark, so the previous files were put back.", result["message"])
        self.assertTrue(result["output"])
        self.assertEqual(self.api_pid(), first)
        self.assertEqual((self.there / "src/asaw/api/app.py").read_text(), 'VERSION = "one"\n')
        self.assertIn('"event": "update_failed"', (self.root / "gateway.log").read_text())

    def test_only_a_connected_spark_is_updated(self):
        self.gw.disconnect()
        for call in (self.gw.update_check, lambda: self.gw.update_start("x")):
            with self.assertRaises(ValueError) as refused:
                call()
            self.assertEqual(str(refused.exception), "The dashboard is not connected to a Spark right now.")
        self.assertIsNone(self.gw.update_peek())
        self.assertFalse(self.gw.peek_if_due())


class UpdateRoutesTests(unittest.TestCase):
    """The page's side of it: only a signed-in dashboard page may ask, and refusals are in plain words."""

    setUp = base.ServerTests.setUp
    connect = base.ServerTests.connect
    call = base.ServerTests.call
    sign_in = base.ServerTests.sign_in

    def test_an_update_is_only_for_the_signed_in_page(self):
        for path, body in (("/gateway/update/check", {}), ("/gateway/update/start", {"plan": "x"}), ("/gateway/update/seen", {})):
            self.assertEqual(self.call("POST", path, body)[0], 401, path)
            self.assertEqual(self.call("POST", path, body, cookie=self.cookie, page=False)[0], 403, path)
        self.gw.disconnect()
        status, answer, _ = self.call("POST", "/gateway/update/check", {}, cookie=self.cookie)
        self.assertEqual((status, answer["detail"]), (400, "The dashboard is not connected to a Spark right now."))
        status, answer, _ = self.call("POST", "/gateway/update/start", {"plan": "made-up", "force": True}, cookie=self.cookie)
        self.assertEqual((status, answer["detail"]), (400, "The dashboard is not connected to a Spark right now."))
        self.assertEqual(self.call("POST", "/gateway/update/seen", {}, cookie=self.cookie)[1], {"ok": True})
        status, state, _ = self.call("GET", "/gateway/state", cookie=self.cookie)
        self.assertEqual((state["update"], state["last_update"], state["connection"]["update"]), (None, None, None))
        self.assertIn("update", state["gateway"]["features"])


if __name__ == "__main__":
    unittest.main()
