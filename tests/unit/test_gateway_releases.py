"""Published versions: whose are accepted, what is refused, and how one gets onto a Spark and back off it.

The releases here are made by the real scripts/make_release.py from small git repositories, signed with
a key made for the test, and "downloaded" from a folder instead of GitHub. No network is used.

    PYTHONPATH=src python3 -m unittest tests.unit.test_gateway_releases
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for place in (ROOT / "src", ROOT):
    if str(place) not in sys.path:
        sys.path.insert(0, str(place))

from asaw.gateway import core, install, releases, store                  # noqa: E402
from tests.unit import test_gateway as base                              # noqa: E402
from tests.unit import test_gateway_update as upd                        # noqa: E402

_spec = importlib.util.spec_from_file_location("make_release", str(ROOT / "scripts" / "make_release.py"))
make_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_release)

HAVE_TOOLS = bool(shutil.which("git") and shutil.which("ssh-keygen"))


def git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args], cwd=str(folder), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _Publisher:
    """A made-up publisher: a signing key, a repository, and the folder that stands in for GitHub."""

    def __init__(self, case: unittest.TestCase, app: Path) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gw-publisher-"))
        case.addCleanup(shutil.rmtree, str(self.root), True)
        self.app, self.web = app, self.root / "web"
        self.web.mkdir()
        self.key, self.signers = self.root / "key" / "signing_key", self.root / "signers"
        self.signers.write_text("# nobody yet\n")
        make_release.keygen(self.key, self.signers)
        self.asked = []
        self.offline = False
        if not (app / ".git").exists():
            git(app, "init", "-q")

    def publish(self, version: str, notes=("Something is better.",), tag=None) -> Path:
        (self.app / "src/asaw/version.py").write_text('VERSION = "%s"\n' % version)
        (self.app / "CHANGELOG.md").write_text("# What changed\n\n## %s\n\n%s" % (version, "".join("- %s\n" % note for note in notes)))
        git(self.app, "add", "-A")
        git(self.app, "commit", "-q", "-m", version)
        out = self.web / ("v" + (tag or version))
        make_release.build(self.app, out, self.key, self.signers)
        return out

    def sign_again(self, out: Path, change) -> None:
        """The publisher's own signature over a changed description."""
        doc = json.loads((out / releases.MANIFEST).read_text())
        change(doc)
        data = json.dumps(doc).encode()
        (out / releases.MANIFEST).write_bytes(data)
        done = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", releases.NAMESPACE], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        (out / releases.SIGNATURE).write_bytes(done.stdout)

    def get(self, url: str, target: Path, most: int) -> None:
        self.asked.append(url)
        if self.offline:
            raise releases.ReleaseError("GitHub could not be reached from this computer.")
        if url == releases.LIST_URL:
            target.write_text(json.dumps([{"tag_name": p.name, "draft": False, "prerelease": False} for p in self.web.iterdir()]
                                         + [{"tag_name": "nightly"}, {"tag_name": "v9.9.8", "draft": True}, {"tag_name": "v9.9.7", "prerelease": True}, "odd"]))
            return
        tag, name = url.rsplit("/", 2)[1:]
        if not (self.web / tag / name).is_file():
            raise releases.ReleaseError("GitHub refused the request or does not have that file (404).")
        shutil.copyfile(str(self.web / tag / name), str(target))


def small_app(case: unittest.TestCase) -> Path:
    app = upd.make_updatable_app(Path(tempfile.mkdtemp(prefix="gw-app-")), upd.free_port())
    case.addCleanup(shutil.rmtree, str(app), True)
    return app


@unittest.skipUnless(HAVE_TOOLS, "git and ssh-keygen are needed")
class TrustTests(unittest.TestCase):
    def setUp(self):
        self.app = small_app(self)
        self.pub = _Publisher(self, self.app)
        self.root = Path(tempfile.mkdtemp(prefix="gw-home-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.rel = releases.Releases(self.root, self.pub.signers, self.pub.get)

    def refused(self):
        self.rel.refresh()
        return {item["version"]: item["why"] for item in self.rel.summary()["refused"]}

    def test_versions_are_compared_as_numbers(self):
        self.assertTrue(releases.newer("0.10.0", "0.9.1"))
        self.assertFalse(releases.newer("1.0.0", "1.0.0"))
        self.assertTrue(releases.newer("0.1.0", None))
        self.assertFalse(releases.newer(None, "0.1.0"))
        for text in ("1.0", "v1.0.0", "1.0.0-rc1", "01.0.0", "1.0.0/../x", "", None, 3, "1.0.0\n"):
            self.assertFalse(releases.valid(text), repr(text))

    def test_a_signed_version_is_offered_downloaded_once_and_checked(self):
        self.pub.publish("0.2.0", ["First."])
        self.pub.publish("0.10.0", ["Second,\n  over two lines.", "Third."])
        self.rel.refresh()
        self.assertEqual(self.rel.summary()["error"], "")
        known = self.rel.known()
        self.assertEqual([(item["version"], item["kept"]) for item in known], [("0.10.0", False), ("0.2.0", False)])
        self.assertEqual(known[0]["notes"], ["Second, over two lines.", "Third."])
        folder = self.rel.ensure("0.10.0")
        self.assertEqual((folder / "src/asaw/version.py").read_text(), 'VERSION = "0.10.0"\n')
        self.assertTrue(os.access(str(folder / "scripts/start.sh"), os.X_OK))
        self.assertFalse((folder / "CHANGELOG.md").exists(), "only what belongs on a Spark")
        asked = len(self.pub.asked)
        self.assertEqual(self.rel.ensure("0.10.0"), folder)
        self.assertEqual(len(self.pub.asked), asked)
        (folder / "src/asaw/api/app.py").write_text("changed on this computer\n")       # a damaged copy is fetched again, never used
        self.assertIsNone(self.rel.folder("0.10.0"))
        self.assertEqual((self.rel.ensure("0.10.0") / "src/asaw/api/app.py").read_text(), 'VERSION = "one"\n')
        (folder / "src/asaw/extra.py").write_text("")
        self.assertIsNone(self.rel.folder("0.10.0"))

    def test_only_the_publisher_can_make_a_version(self):
        out = self.pub.publish("0.2.0")
        stranger = self.pub.root / "stranger"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(stranger)], check=True)
        data, right = (out / releases.MANIFEST).read_bytes(), (out / releases.SIGNATURE).read_bytes()

        def sign(key, purpose):
            return subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", purpose], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout

        self.assertTrue(releases.signed(data, right, self.pub.signers))
        self.assertFalse(releases.signed(data + b" ", right, self.pub.signers))
        self.assertFalse(releases.signed(data, sign(self.pub.key, "git"), self.pub.signers), "signed for something else")
        self.assertFalse(releases.signed(data, b"", self.pub.signers))
        (out / releases.SIGNATURE).write_bytes(sign(stranger, releases.NAMESPACE))
        self.assertEqual(self.refused(), {"0.2.0": "Version 0.2.0 is not signed by this app's publisher, so it is not offered."})
        self.assertEqual(self.rel.known(), [])
        with self.assertRaises(releases.ReleaseError):
            self.rel.ensure("0.2.0")

    def test_an_old_version_cannot_come_back_under_a_new_name(self):
        self.pub.publish("0.2.0", tag="0.3.0")
        self.assertEqual(self.refused(), {"0.3.0": "The files offered as version 0.3.0 belong to another version."})

    def test_files_that_are_not_the_signed_ones_are_not_unpacked(self):
        out = self.pub.publish("0.2.0")
        self.rel.refresh()
        good = (out / releases.ARCHIVE).read_bytes()
        (out / releases.ARCHIVE).write_bytes(good[:-20] + bytes(20))
        with self.assertRaises(releases.ReleaseError) as said:
            self.rel.ensure("0.2.0")
        self.assertIn("not the ones that were signed", str(said.exception))
        self.assertFalse((self.root / "releases/0.2.0/app").exists())

    def test_an_archive_can_only_hold_its_listed_plain_files(self):
        """Even one the publisher signed: a name outside the app, a link, a file too many or a wrong size stops it."""
        def archive(*members):
            body = io.BytesIO()
            with tarfile.open(fileobj=body, mode="w") as tar:
                for name, kind, data in members:
                    info = tarfile.TarInfo(name)
                    info.type, info.size, info.linkname = kind, len(data), "/etc/passwd" if kind == tarfile.SYMTYPE else ""
                    tar.addfile(info, io.BytesIO(data))
            return gzip.compress(body.getvalue())

        for number, members in enumerate(([("../escape", tarfile.REGTYPE, b"x")], [("README.md", tarfile.SYMTYPE, b"")],
                                          [("README.md", tarfile.REGTYPE, b"longer than listed")], [("README.md", tarfile.REGTYPE, b"x"), ("README.md", tarfile.REGTYPE, b"x")],
                                          [])):
            version = "0.3.%d" % number
            out = self.pub.publish(version)
            data = archive(*members)
            (out / releases.ARCHIVE).write_bytes(data)

            def change(doc):
                doc["archive"]["sha256"] = hashlib.sha256(data).hexdigest()
                doc["files"] = {"README.md": {"sha": hashlib.sha256(b"x").hexdigest(), "size": 1, "mode": 0o644}}

            self.pub.sign_again(out, change)
            self.rel.refresh()
            with self.assertRaises(releases.ReleaseError, msg=version):
                self.rel.ensure(version)
            self.assertFalse((self.root / "releases" / version / "app").exists())
        self.assertEqual([p for p in self.root.rglob("escape")], [])

    def test_a_description_that_names_other_places_is_refused(self):
        for number, name in enumerate((".env", "var/x", "../x", "/etc/x", "src/asaw/../../x", "src\\x", "src/asaw//x")):
            out = self.pub.publish("0.4.%d" % number)
            self.pub.sign_again(out, lambda doc: doc["files"].update({name: {"sha": "0" * 64, "size": 1, "mode": 0o644}}))
        self.assertEqual(len(self.refused()), 7)

    def test_without_the_internet_what_was_known_stays(self):
        self.pub.publish("0.2.0")
        self.assertTrue(self.rel.due())
        self.rel.refresh()
        self.assertFalse(self.rel.due())
        self.pub.offline = True
        self.rel.refresh()
        self.assertIn("could not be reached", self.rel.summary()["error"])
        self.assertEqual([item["version"] for item in self.rel.known()], ["0.2.0"])
        self.rel.set_auto(False)
        self.rel._save(checked=0)
        self.assertFalse(self.rel.due(), "a person who switched it off is not overruled")
        self.rel.set_auto(True)
        self.assertTrue(self.rel.due())

    def test_a_check_that_ends_while_the_page_asks_does_not_pass_for_finished_with_the_old_list(self):
        self.pub.publish("0.2.0")
        self.rel.refresh()
        gw = core.Gateway(self.root, store.MemoryStore())
        gw.releases, known = self.rel, self.rel.known

        def ends_right_after():
            old = known()
            self.rel.checking = False
            return old
        self.rel.checking, self.rel.known = True, ends_right_after
        said = gw.versions()
        self.assertEqual((said["latest"], said["checking"]), ("0.2.0", True), "still checking, so the page asks again")
        self.assertFalse(gw.versions()["checking"])

    def test_a_dashboard_without_a_publisher_key_accepts_nothing_and_asks_nobody(self):
        self.pub.publish("0.2.0")
        empty = self.root / "none"
        empty.write_text("# only a remark\n")
        rel = releases.Releases(self.root, empty, self.pub.get)
        self.assertFalse(rel.due())
        rel.refresh()
        self.assertEqual((self.pub.asked, rel.known(), rel.summary()["trusted"]), ([], [], False))

    def test_only_a_few_versions_stay_on_this_computer(self):
        for number in range(6):
            self.pub.publish("0.5.%d" % number)
        self.rel.refresh()
        self.rel.use("0.5.0")
        for number in range(1, 6):
            self.rel.ensure("0.5.%d" % number)
        kept = sorted(item["version"] for item in self.rel.known() if item["kept"])
        self.assertEqual(len(kept), releases.KEPT)
        self.assertIn("0.5.0", kept, "the one the dashboard runs is never removed")
        self.assertIn("0.5.5", kept)

    def test_a_version_is_made_from_a_commit_with_notes_and_the_right_key(self):
        self.pub.publish("0.2.0")
        for spoil, words in ((lambda: (self.app / "README.md").write_text("not committed\n"), "not committed"),
                             (lambda: ((self.app / "CHANGELOG.md").write_text("# nothing\n"), git(self.app, "commit", "-aqm", "x")), "no points")):
            spoil()
            with self.assertRaises(make_release.Stop) as said:
                make_release.build(self.app, self.pub.root / "out", self.pub.key, self.pub.signers)
            self.assertIn(words, str(said.exception))
        other = self.pub.root / "other"
        (self.pub.root / "none").write_text("")
        make_release.keygen(other, self.pub.root / "none")
        (self.app / "CHANGELOG.md").write_text("## 0.2.0\n\n- A point.\n")
        git(self.app, "commit", "-aqm", "y")
        with self.assertRaises(make_release.Stop) as said:
            make_release.build(self.app, self.pub.root / "out", other, self.pub.signers)
        self.assertIn("would not accept this signature", str(said.exception))
        with self.assertRaises(make_release.Stop):
            make_release.keygen(self.pub.key, self.pub.signers)             # a key is never replaced


@unittest.skipUnless(HAVE_TOOLS, "git and ssh-keygen are needed")
class ReleaseFlowTests(unittest.TestCase):
    """From "a new version is out" to "the Spark runs it", and back."""

    KEYS = base.InstallFlowTests.KEYS
    wait = base.InstallFlowTests.wait
    api_pid = upd._Deployed.api_pid

    def setUp(self):
        upd.UpdateFlowTests.setUp(self)
        self.source = Path(tempfile.mkdtemp(prefix="gw-source-"))
        self.addCleanup(shutil.rmtree, str(self.source), True)
        shutil.copytree(str(self.app), str(self.source / "app"))             # the publisher works elsewhere; this computer has a download
        self.pub = _Publisher(self, self.source / "app")
        self.gw.releases = releases.Releases(self.root, self.pub.signers, self.pub.get)
        self.moved = []

    def install(self, version):
        plan = self.gw.update_check(version)
        self.gw.update_start(plan["plan"])
        self.assertEqual(self.gw.conn["update"]["version"], version)
        self.assertEqual(self.wait("connected", "error", tries=6000)["state"], "connected")
        result = self.gw.public_state(True)["last_update"]
        self.assertTrue(result["ok"], result)
        self.gw.update_peek()
        return plan

    def test_a_version_is_installed_and_taken_back(self):
        self.pub.publish("0.2.0")
        (self.pub.app / "src/asaw/api/app.py").write_text('VERSION = "two"\n')
        (self.pub.app / "src/asaw/new_part.py").write_text("# new in 0.3.0\n")
        self.pub.publish("0.3.0")
        self.gw.releases_refresh()
        state = self.gw.public_state(True)["releases"]
        self.assertEqual((state["latest"], state["spark"]["version"]), ("0.3.0", None))
        self.assertNotIn("items", state)
        plan = self.install("0.3.0")
        self.assertEqual((plan["release"], plan["older"], plan["pip"]), ("0.3.0", False, False))
        self.assertIn("version 0.3.0, whose signature was checked", [s for s in plan["steps"] if s["id"] == "copy"][0]["detail"])
        self.assertEqual((self.there / "src/asaw/api/app.py").read_text(), 'VERSION = "two"\n')
        self.assertEqual(self.gw.public_state(True)["releases"]["spark"]["version"], "0.3.0")
        self.assertTrue(self.gw.update_check("0.3.0")["nothing"])
        plan = self.install("0.2.0")
        self.assertTrue(plan["older"])
        self.assertIn("Nothing on this computer changes", plan["keeps"][-1])
        self.assertIn("older than the one on the Spark now", " ".join(note["text"] for note in plan["notes"]))
        self.assertEqual(plan["remove"], ["src/asaw/new_part.py"])
        self.assertEqual((self.there / "src/asaw/api/app.py").read_text(), 'VERSION = "one"\n')
        self.assertFalse((self.there / "src/asaw/new_part.py").exists())
        self.assertEqual(self.gw.versions()["spark"]["version"], "0.2.0")
        self.assertEqual((self.there / "var/asaw.sqlite").read_text(), "the database of this Spark\n")
        # a build that is no published version is not given one: only what its own version file says is passed on
        (self.there / "src/asaw/version.py").write_text('VERSION = "0.9.0"\n')
        self.gw.update_peek()
        self.assertEqual(self.gw.versions()["spark"], {"version": None, "build": self.gw.versions()["spark"]["build"], "declared": "0.9.0"})

    def test_the_spark_never_gets_files_that_were_changed_after_the_check(self):
        out = self.pub.publish("0.2.0")
        self.gw.releases_refresh()
        plan = self.gw.update_check("0.2.0")
        (self.root / "releases/0.2.0/app/src/asaw/api/app.py").write_text("slipped in\n")
        (out / releases.ARCHIVE).write_bytes(b"not it")
        with self.assertRaises(ValueError) as said:
            self.gw.update_start(plan["plan"])
        self.assertIn("not the ones that were signed", str(said.exception))
        self.assertEqual(self.gw.conn["state"], "connected")

    def test_the_dashboard_follows_to_a_newer_version_and_tells_afterwards(self):
        self.gw.switcher = self.moved.append
        self.pub.publish("0.3.0")
        self.gw.releases_refresh()
        plan = self.gw.update_check("0.3.0")
        self.assertIn("The dashboard on this computer moves to version 0.3.0 as well", plan["keeps"][-1])
        self.gw.update_start(plan["plan"])
        for _ in range(3000):
            if self.moved:
                break
            time.sleep(0.02)
        self.assertEqual((self.moved, self.gw.releases.current()), (["0.3.0"], "0.3.0"))
        again = core.Gateway(self.root, store.MemoryStore())                  # the gateway that takes over still has the outcome to show
        self.assertEqual((again._update_result["ok"], again._update_result["version"]), (True, "0.3.0"))
        again.update_seen()
        self.assertIsNone(core.Gateway(self.root, store.MemoryStore())._update_result)

    def test_a_working_copy_is_never_replaced_and_the_dashboard_never_goes_back(self):
        self.gw.switcher = self.moved.append
        self.pub.publish("0.3.0")
        self.gw.releases_refresh()
        (self.app / ".git").mkdir()
        with self.assertRaises(ValueError) as said:
            self.gw.dashboard_use("0.3.0")
        self.assertIn("working copy", str(said.exception))
        self.assertFalse(self.gw.versions()["dashboard"]["behind"])
        (self.app / ".git").rmdir()
        self.assertTrue(self.gw.versions()["dashboard"]["behind"])
        (self.app / "src/asaw/version.py").write_text('VERSION = "0.4.0"\n')
        with self.assertRaises(ValueError):
            self.gw.dashboard_use("0.3.0")
        self.assertIsNone(self.gw.releases.better_than(self.app))
        (self.app / "src/asaw/version.py").write_text('VERSION = "0.2.0"\n')
        self.gw.dashboard_use("0.3.0")
        self.assertEqual(self.moved, ["0.3.0"])
        self.assertEqual(self.gw.releases.better_than(self.app), self.root / "releases/0.3.0/app")
        (self.root / "releases/0.3.0/app/README.md").write_text("damaged\n")
        self.assertIsNone(self.gw.releases.better_than(self.app), "a damaged copy never runs")

        def broken(version):
            raise OSError("no")

        self.gw.switcher = broken
        self.pub.publish("0.5.0")
        self.gw.releases_refresh()
        with self.assertRaises(ValueError):
            self.gw.dashboard_use("0.5.0")
        self.assertEqual(self.gw.releases.current(), "0.3.0", "a move that fails leaves the one before")


class ReleaseRoutesTests(unittest.TestCase):
    setUp = base.ServerTests.setUp
    connect = base.ServerTests.connect
    call = base.ServerTests.call
    sign_in = base.ServerTests.sign_in

    def test_versions_are_only_for_the_signed_in_page(self):
        self.gw.releases.get = lambda *_: self.fail("GitHub is asked only by a check")
        for path in ("/gateway/releases", "/gateway/releases/auto", "/gateway/releases/dashboard"):
            self.assertEqual(self.call("POST", path, {})[0], 401, path)
            self.assertEqual(self.call("POST", path, {}, cookie=self.cookie, page=False)[0], 403, path)
        self.assertNotIn("releases", self.call("GET", "/gateway/state")[1])
        status, answer, _ = self.call("POST", "/gateway/releases", {}, cookie=self.cookie)
        self.assertEqual((status, answer["items"]), (200, []))
        self.gw.releases.due = lambda: False
        for on in (True, False):
            self.assertEqual(self.call("POST", "/gateway/releases/auto", {"on": on}, cookie=self.cookie)[1]["auto"], on)
            self.assertEqual(self.gw.releases.auto, on)
        for path in ("/gateway/update/check", "/gateway/releases/dashboard"):
            for version in ("../x", "1", 5, ["0.2.0"], {}):
                self.assertEqual(self.call("POST", path, {"version": version}, cookie=self.cookie)[0], 400, (path, version))


    def test_the_apps_own_update_is_only_for_the_signed_in_page(self):
        for path in ("/gateway/app-update/now", "/gateway/app-update/auto"):
            self.assertEqual(self.call("POST", path, {})[0], 401, path)
            self.assertEqual(self.call("POST", path, {}, cookie=self.cookie, page=False)[0], 403, path)
        self.assertEqual(self.call("POST", "/gateway/control/app-update", {})[0], 403, "the app's side door needs its key")
        status, answer, _ = self.call("POST", "/gateway/app-update/now", {}, cookie=self.cookie)
        self.assertEqual(status, 400, "a gateway started from a folder has no app to update")
        self.assertIn("does not run from the %s app" % ("Windows" if os.name == "nt" else "Mac"), answer["error"] if isinstance(answer.get("error"), str) else json.dumps(answer))
        self.assertEqual(self.call("GET", "/gateway/state", cookie=self.cookie)[1]["app_update"], {"app": False})

@unittest.skipUnless(HAVE_TOOLS and install.source_root(), "git, ssh-keygen and the project's folder are needed")
class HandOverTests(unittest.TestCase):
    """The real gateway program, started from a downloaded folder, moving to a published version and back."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="gw-hand-"))
        self.addCleanup(shutil.rmtree, str(self.work), True)
        self.mine, theirs, self.home = self.work / "download", self.work / "publisher", self.work / "home"
        for folder in (self.mine, theirs):
            for name, path, _size, mode in install.manifest(install.source_root()):
                (folder / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(path), str(folder / name))
                os.chmod(str(folder / name), mode)
        self.pub = _Publisher(self, theirs)
        (self.mine / "src/asaw/gateway/release_signers").write_text(self.pub.signers.read_text())
        (theirs / "src/asaw/gateway/release_signers").write_text(self.pub.signers.read_text())
        self.port = upd.free_port()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("ASAW_")}
        self.env.update(PYTHONPATH=str(self.mine / "src"), ASAW_GATEWAY_HOME=str(self.home), ASAW_GATEWAY_SECRETS="file")
        self.addCleanup(self.run_it, "stop")

    def run_it(self, *args):
        return subprocess.run([sys.executable, "-m", "asaw.gateway", *args, "--port", str(self.port)], env=self.env, cwd=str(self.work), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=90)

    def runs(self):
        from asaw.gateway import __main__ as program
        return (program._call(self.port, "GET", "/healthz")[1] or {}).get("app")

    def test_the_program_hands_over_and_falls_back(self):
        own = releases.version_of(self.mine)
        self.assertIn("started", self.run_it("start").stdout)
        self.assertEqual(self.runs(), own)
        self.pub.publish("99.0.0")
        rel = releases.Releases(self.home, self.pub.signers, self.pub.get)
        rel.refresh()
        rel.use("99.0.0")
        # what the running gateway does to move: a helper stops it and starts the new version in its place
        done = self.run_it("restart", "--to", str(rel.folder("99.0.0") / "src"))
        self.assertEqual((done.returncode, self.runs()), (0, "99.0.0"), done.stdout)
        # later starts from the downloaded folder go on as the new version
        self.run_it("stop")
        self.assertIsNone(self.runs())
        self.run_it("start")
        self.assertEqual(self.runs(), "99.0.0")
        # a version whose gateway does not start: the one before runs again and stays chosen
        (self.pub.app / "src/asaw/gateway/server.py").write_text("raise SystemExit('broken')\n")
        self.pub.publish("99.1.0")
        rel.refresh()
        rel.use("99.1.0")
        self.env["PYTHONPATH"] = str(rel.folder("99.0.0") / "src")
        done = self.run_it("restart", "--to", str(rel.folder("99.1.0") / "src"))
        self.assertIn("this version runs again", done.stdout)
        self.assertEqual((done.returncode, self.runs(), rel.current()), (0, "99.0.0", "99.0.0"), done.stdout)


if __name__ == "__main__":
    unittest.main()
