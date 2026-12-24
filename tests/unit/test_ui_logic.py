"""What the dashboard says about versions is decided in the page (28-versions.js: swStatus). These
tests run that function with node, where node is installed, against the cases that matter: an older
published version is never called an update, and nothing is called up to date that was not verified."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src" / "asaw" / "ui" / "app" / "js"


def _function(source: str, name: str) -> str:
    start = re.search(r"^  function %s\(" % re.escape(name), source, re.M).start()
    end = source.index("\n  }\n", start) + 5
    return source[start:end]


def _status(case: dict) -> dict:
    source = (APP / "28-versions.js").read_text(encoding="utf-8")
    program = """
const input = %s;
const gw = { info: { releases: input.releases, update: input.update, app_update: input.app || null, connection: { state: input.connected === false ? "idle" : "connected" } } };
function gwVersions() { return gw.info.releases || {}; }
function gwUpdateHint() { return gw.info.update || null; }
function gwOwnApp() { const a = gw.info.app_update; return a && a.app ? a : null; }
function gwConn() { return gw.info.connection; }
function gwSparkName() { return "spark"; }
function gwCanUpdate() { return gwConn().state === "connected"; }
function gwHas() { return true; }
function gwFolderUpdates() { const v = gwVersions(); return !v.latest || !!(v.dashboard && v.dashboard.working_copy); }
%s
%s
process.stdout.write(JSON.stringify(swStatus()));
""" % (json.dumps(case), _function(source, "versionNewer"), _function(source, "swStatus"))
    done = subprocess.run(["node", "-e", program], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


COMPARED = {"possible": True, "available": False, "changes": 0}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_what_the_page_says_about_versions():
    def releases(latest, spark, dashboard):
        return {"latest": latest, "trusted": True, "error": "", "spark": spark, "dashboard": dashboard}

    published = {"version": "0.5.3", "working_copy": False, "behind": False}
    # a published version on both sides, nothing newer: up to date
    s = _status({"releases": releases("0.5.3", {"version": "0.5.3", "build": "a", "declared": "0.5.3"}, published), "update": COMPARED})
    assert (s["state"], s["target"], s["spark"]["verified"]) == ("current", None, True)
    # a newer published version: an update, to that version
    s = _status({"releases": releases("0.5.4", {"version": "0.5.3", "build": "a", "declared": "0.5.3"}, dict(published, behind=True)), "update": COMPARED})
    assert (s["state"], s["target"], s["spark"]["target"]) == ("available", "0.5.4", "0.5.4")
    # the Spark runs a build that names a NEWER version than the latest published one: never offered the older one
    s = _status({"releases": releases("0.5.2", {"version": None, "build": "x", "declared": "0.5.3"}, published), "update": COMPARED})
    assert (s["state"], s["target"], s["spark"]["install"], s["spark"]["dev"]) == ("dev", None, None, True)
    # an unpublished build that names an older version: the published one is an update
    s = _status({"releases": releases("0.5.2", {"version": None, "build": "x", "declared": "0.4.0"}, dict(published, version="0.5.2")), "update": COMPARED})
    assert (s["state"], s["spark"]["target"]) == ("available", "0.5.2")
    # nothing is known about what the Spark runs: not "up to date"; the published version is an install, not an update
    s = _status({"releases": releases("0.5.2", {"version": None, "build": "x", "declared": None}, dict(published, version="0.5.2")), "update": COMPARED})
    assert (s["state"], s["target"], s["spark"]["install"]) == ("unverified", None, "0.5.2")
    s = _status({"releases": releases("0.5.2", {"version": None, "build": None, "declared": None}, dict(published, version="0.5.2")), "update": {"possible": None, "available": False, "changes": 0}})
    assert s["state"] == "unverified"
    # somebody works on the app in this folder: differences are a sync for them, kept out of the standard update
    working = {"version": "0.5.3", "working_copy": True, "behind": False}
    s = _status({"releases": releases("0.5.2", {"version": None, "build": "x", "declared": "0.5.3"}, working), "update": {"possible": True, "available": True, "changes": 7}})
    assert (s["state"], s["target"], s["sync"]) == ("dev", None, {"changes": 7, "standard": False})
    # ... also when the Spark has exactly the published version: what is worked on here has to get there somehow
    s = _status({"releases": releases("0.5.3", {"version": "0.5.3", "build": "a", "declared": "0.5.3"}, working), "update": {"possible": True, "available": True, "changes": 7}})
    assert (s["target"], s["sync"]) == (None, {"changes": 7, "standard": False})
    s = _status({"releases": releases("0.5.3", {"version": "0.5.3", "build": "a", "declared": "0.5.3"}, published), "update": {"possible": True, "available": True, "changes": 7}})
    assert s["sync"] is None
    # no published version exists at all: this computer's copy is the update
    s = _status({"releases": releases(None, {"version": None, "build": "x", "declared": "0.5.3"}, published), "update": {"possible": True, "available": True, "changes": 3}})
    assert (s["state"], s["sync"]["standard"]) == ("available", True)
    # still comparing, and no Spark connected
    assert _status({"releases": releases("0.5.3", {"version": None, "build": None, "declared": None}, published), "update": None})["state"] == "checking"
    assert _status({"releases": releases("0.5.3", {}, published), "update": None, "connected": False})["state"] == "offline"
    # the Mac app has a newer version of its own
    s = _status({"releases": releases("0.5.3", {"version": "0.5.3", "build": "a", "declared": "0.5.3"}, published), "update": COMPARED,
                 "app": {"app": True, "version": "0.5.3", "can": True, "available": "0.5.4", "state": "idle"}})
    assert (s["state"], s["target"], s["own"]["kind"], s["own"]["problem"]) == ("available", "0.5.4", "app", "")
    # ... which could not be put in place: the dialog says so
    s = _status({"releases": releases("0.5.3", {"version": "0.5.3", "build": "a", "declared": "0.5.3"}, published), "update": COMPARED,
                 "app": {"app": True, "version": "0.5.3", "can": True, "available": "0.5.4", "state": "ready", "ready": "0.5.4", "error": "It is tried again later."}})
    assert (s["state"], s["own"]["problem"]) == ("available", "It is tried again later.")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_opening_software_updates_asks_github_unless_it_was_just_asked_or_switched_off():
    source = (APP / "28-versions.js").read_text(encoding="utf-8")
    line = re.search(r"^  function swDue\(.*$", source, re.M).group(0)
    cases = [({"checked": 1000 - 3600}, True), ({"checked": None}, True), ({"checked": 1000 - 5}, False),
             ({"checked": 1000 - 3600, "auto": False}, False), ({"checked": 1000 - 3600, "trusted": False}, False),
             ({"checked": 1000 + 7200}, True)]                      # the computer's clock was put back
    done = subprocess.run(["node", "-e", "%s\nprocess.stdout.write(JSON.stringify(%s.map(function (d) { return swDue(d, 1000000); })));"
                           % (line, json.dumps([case for case, _ in cases]))], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [due for _, due in cases]
