"""The dashboard is one generated file. These tests keep it honest: it is exactly what its sources
produce, it keeps its same-origin promises, and the tables it mirrors from the server (for hints
and labels only) still match the server's own rules."""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "src" / "asaw" / "ui" / "app"
INDEX = ROOT / "src" / "asaw" / "ui" / "static" / "index.html"


def _build_ui():
    spec = importlib.util.spec_from_file_location("build_ui", ROOT / "scripts" / "build_ui.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _script() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted((APP / "js").glob("*.js")))


def test_dashboard_is_what_its_sources_produce():
    build_ui = _build_ui()
    assert build_ui.problems() == []
    assert INDEX.read_text(encoding="utf-8") == build_ui.build(), "static/index.html is out of date: run scripts/build_ui.py"


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is needed to read JavaScript (GitHub's test machines have it)")
def test_the_script_of_the_built_page_can_be_read(tmp_path):
    """One misplaced line in any part leaves an empty page, and nothing else here would notice."""
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", INDEX.read_text(encoding="utf-8"), re.S)
    assert scripts
    for number, text in enumerate(scripts):
        path = tmp_path / ("part%d.js" % number)
        path.write_text(text, encoding="utf-8")
        done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr


def test_build_refuses_markup_injection_constructs(tmp_path, monkeypatch):
    build_ui = _build_ui()
    fake = tmp_path / "app"
    (fake / "js").mkdir(parents=True)
    (fake / "css").mkdir()
    (fake / "js" / "00-bad.js").write_text('el.innerHTML = serverText;\nel.insertAdjacentHTML("beforeend", x);\n')
    monkeypatch.setattr(build_ui, "APP", fake)
    monkeypatch.setattr(build_ui, "ROOT", tmp_path)
    found = build_ui.problems()
    assert any("innerHTML" in p for p in found) and any("insertAdjacentHTML" in p for p in found)


def test_dashboard_only_talks_to_its_own_origin():
    html = INDEX.read_text(encoding="utf-8")
    csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
    for rule in ("default-src 'none'", "connect-src 'self'", "img-src data:", "base-uri 'none'", "form-action 'none'"):
        assert rule in csp
    assert not re.search(r"""<(script|link|img|iframe|audio|video|source|embed|object)\b[^>]*\b(src|href|data)\s*=\s*["']?\s*(https?:)?//""", html, re.I)
    assert "@import" not in html
    js = _script()
    # two request functions, both for this page's own origin: api() for the Spark's API and
    # gwCall() for the local gateway that may sit in front of it
    assert len(re.findall(r"\bfetch\(", js)) == 2, "every request goes through api() or gwCall()"
    assert re.search(r'fetch\(path, \{[^}]*credentials: "same-origin"[^}]*redirect: "error"', js)
    assert re.search(r'credentials: "same-origin", redirect: "error", referrerPolicy: "no-referrer" \};\s*if \(body !== undefined\)', js), "gwCall keeps the same limits"
    for path in re.findall(r'\bapi\(\s*"([^"]*)"', js):
        assert path.startswith("/api/"), path
    for path in re.findall(r'\bgwCall\(\s*"([^"]*)"', js):
        assert path.startswith("/gateway/"), path
    assert not re.search(r"\bgwCall\(\s*[^\"\s]", js.replace("async function gwCall(path", "")), "gwCall is only ever given a literal path"
    for banned in ("XMLHttpRequest", "WebSocket(", "EventSource(", "sendBeacon", "importScripts"):
        assert banned not in js, banned


def test_tokens_stay_out_of_persistent_storage():
    js = _script()
    # the API token: session storage only; the approver token: never stored at all
    assert re.findall(r"localStorage\.setItem\(([A-Z_]+)", js) == ["PREF_KEY", "THEME_KEY"]
    assert re.findall(r"sessionStorage\.setItem\(([A-Z_]+)", js) == ["TOKEN_KEY"]
    assert "approverToken" in js and not re.search(r"(state|prefs)\.approver", js)
    assert re.search(r"#signin=", js), "the Mac launcher signs in through the address fragment"


def test_behind_the_local_gateway_the_page_holds_no_key():
    gateway = (APP / "js" / "25-gateway.js").read_text(encoding="utf-8")
    api = (APP / "js" / "20-api.js").read_text(encoding="utf-8")
    # the gateway part keeps nothing in the browser and never builds a key header
    for word in ("sessionStorage", "localStorage", "Authorization", "X-Approver-Token", "document.cookie"):
        assert word not in gateway, word
    # a launcher link carries a one-time code, which is taken out of the address before anything else
    assert re.search(r"#launch=\(\[A-Za-z0-9_-\]", gateway)
    # behind the gateway a request carries the page marker and, for approver actions, a one-time
    # confirmation; the key headers exist only on the direct (token) path
    branch = re.search(r"if \(viaGateway\) \{(.*?)\} else \{(.*?)\}", api, re.S)
    assert branch and '"X-ASAW-Gateway"' in branch.group(1) and "gwConfirm(" in branch.group(1)
    assert "Authorization" not in branch.group(1) and "X-Approver-Token" not in branch.group(1)
    assert "Authorization" in branch.group(2) and "X-Approver-Token" in branch.group(2)
    # the approver dialog has no token field behind the gateway, and the safe choice has the focus
    assert re.search(r"const tok = viaGateway \? null :", api) and "focusLater(tok || cancel)" in api


def test_files_are_uploaded_in_parts_through_the_one_request_function():
    runs = (APP / "js" / "42-runs.js").read_text(encoding="utf-8")
    api = (APP / "js" / "20-api.js").read_text(encoding="utf-8")
    js = _script()
    # a file, or a part of one, travels as the raw body of an ordinary same-origin request made by api()
    assert re.search(r'else if \(o\.raw !== undefined\) \{ headers\["Content-Type"\] = "application/octet-stream"; body = o\.raw; \}', api)
    assert 'raw: size > part ? e.file.slice(0, part) : e.file' in runs and 'raw: e.file.slice(at, end)' in runs
    assert '"/parts?offset=" + at' in runs and "part = lim.part_bytes || Infinity" in runs
    assert "if (!lim.part_bytes) r.complete = true;" in runs                # an earlier server's answer to a whole file is final
    for other_way in ("FormData", "XMLHttpRequest", "FileReader", "sendBeacon", "arrayBuffer("):
        assert other_way not in js, other_way                              # a file is never read into the page's memory
    # the one exception goes the other way: a file a run wrote, saved to this computer with the page's own sign-in
    assert js.count("createObjectURL") == 1 and "createObjectURL" in (APP / "js" / "428-abilities.js").read_text(encoding="utf-8")
    # a part that fails is asked about and continued from what arrived; a refusal is not retried
    assert "(!err.status || err.status === 409 || err.status === 502 || err.status === 503 || err.status === 504) && tries <= 4" in runs and "seen.received" in runs
    # the run is created only after every file was taken; a refused, failed or abandoned upload is discarded
    assert runs.index("sent = await uploadAll()") < runs.index("const ok = await submitJob(body")
    assert runs.count("discardUpload(") >= 4
    # files that cannot be sent hold the run back instead of being left out silently
    assert "marked as not usable, then start the run" in runs
    # any type is taken: no list of accepted or refused extensions is left in the page
    assert "accept:" not in runs and "NOT_TEXT_EXT" not in js and "Not a text file" not in js
    # folders: chosen or dropped, walked without opening what is left out anyway
    assert "dirPicker.webkitdirectory = true" in runs and "webkitGetAsEntry" in runs and "MIRROR.skip_dirs.indexOf(entry.name) >= 0" in runs
    # a server without the upload address still gets the folder field
    assert re.search(r"err\.status !== 404 && err\.status !== 405", runs) and "state.uploads = null" in runs
    # a Spark that still runs the earlier upload code is told apart by its limits and is not promised more than it takes
    assert "const early = !!sup && !lim.part_bytes;" in runs and "takes text files only" in runs and "lim.max_total_bytes" in runs


def test_run_settings_and_the_memory_page_are_offered_only_by_a_server_that_has_them():
    runs = (APP / "js" / "42-runs.js").read_text(encoding="utf-8")
    memory = (APP / "js" / "485-memory.js").read_text(encoding="utf-8")
    model = (APP / "js" / "41-runmodel.js").read_text(encoding="utf-8")
    # The two settings of a run are sent only when /api/system lists them: a server that runs the earlier code would
    # ignore them without a word, so the page does not offer them there and says why.
    assert "if (feat.maxRounds > 0 && opt.rounds !== null) body.self_correction = opt.rounds;" in runs and "if (feat.memory) body.memory = opt.memory;" in runs
    assert "state.system.features" in runs and "this Spark runs an earlier version of the software that does not have them" in runs
    # The memory page: an earlier server has no such address, which is said plainly instead of being retried as an error.
    assert "err.status === 404 || err.status === 405" in memory and "This Spark has no agent memory yet" in memory
    # Every change is a POST through api() (the local gateway passes nothing else), to the memory's own addresses.
    assert set(re.findall(r'method: "([A-Z]+)"', memory)) == {"POST"}
    paths = re.findall(r'\bapi\(\s*(?:note \? )?"([^"]*)"', memory)
    assert len(paths) >= 5 and all(path.startswith("/api/memory") for path in paths)
    # Releasing and deleting a note ask first; the safe choice has the focus (confirmDialog).
    assert memory.count("confirmDialog({") == 2 and "Release it only if you have read it" in memory
    # What the page names exists on the server: the modes of a run, the role of the last step, the steps of a correction.
    from asaw.agent_memory import store
    from asaw.config import settings
    from asaw.orchestrator import workflow
    assert re.search(r"const MEMORY_MODE = \{ off: [^}]*read: [^}]*read_write: ", runs) and list(store.MODES) == ["off", "read", "read_write"]
    assert "memory_keeper" in settings().policy["roles"] and 'memory_keeper: "Memory keeper"' in model
    assert settings().policy["tool_permissions"]["memory_keeper"] == ["recall_memory", "remember"]
    for kind in ("rework", "recheck", "repair", "rewrite"):
        assert f'"{kind}"' in model and f'type="{kind}"' in pathlib_text(workflow)
    for status in (store.ACTIVE, store.DISABLED, store.FLAGGED):
        assert re.search(r"note: \{[^}]*\b" + status + r": \[", (APP / "js" / "00-core.js").read_text(encoding="utf-8"))


def pathlib_text(module) -> str:
    return Path(module.__file__).read_text(encoding="utf-8")


def test_mirrored_tables_match_the_server():
    from asaw.model_registry import registry, router
    from asaw.orchestrator import workflow
    from asaw.schemas import MODEL_STATES

    core = (APP / "js" / "00-core.js").read_text(encoding="utf-8")
    block = re.search(r"// <mirror>\s*const MIRROR = (\{.*?\});\s*// </mirror>", core, re.S).group(1)
    mirror = json.loads(block)
    assert {k: sorted(v) for k, v in mirror["allowed"].items()} == {k: sorted(v) for k, v in registry.ALLOWED.items()}
    assert sorted(mirror["human_only"]) == sorted(f"{a}>{b}" for a, b in registry.HUMAN_ONLY)
    assert mirror["state_path"] == [s for s in MODEL_STATES if s not in ("rejected", "quarantined")]
    assert mirror["type_role"] == workflow.TYPE_ROLE
    assert mirror["vendor_review_phases"] == list(workflow.TYPE_ROLE)
    assert mirror["default_plan"] == workflow.DEFAULT_PLAN["subtasks"]
    assert mirror["role_category"] == router.ROLE_CATEGORY
    assert mirror["router_weights"] == router.WEIGHTS
    # what is left out of an uploaded folder: the page skips it before sending, the server refuses it anyway
    from asaw.ingest.box import names
    assert mirror["skip_dirs"] == sorted(names.SKIP_DIRS)
    assert mirror["skip_files"] == sorted(names.SKIP_FILES)


def test_load_unload_and_updating_are_offered_only_where_they_can_work():
    control = (APP / "js" / "26-modelcontrol.js").read_text(encoding="utf-8")
    upd = (APP / "js" / "27-update.js").read_text(encoding="utf-8")
    # Load and Unload exist only when /api/system lists them: a server that runs the earlier code has no such route,
    # and the page then says so instead of showing a button that cannot work.
    assert "f.model_control && f.model_control.enabled" in control and "This Spark runs an earlier version of the app" in control
    assert set(re.findall(r'api\("(/api/models/[a-z]+)", \{ method: "POST"', control)) == {"/api/models/load", "/api/models/unload"}
    # Unloading asks first, and so does loading over another model or a model runs do not use. The safe choice has the focus.
    assert control.count("confirmDialog({") == 2
    # Both routes are on the server and take the API key alone: neither is an approval, so the gateway asks for no confirmation.
    from asaw.api import app as api
    from asaw.gateway import core, update
    paths = {getattr(route, "path", "") for route in api.app.routes}
    assert {"/api/models/load", "/api/models/unload"} <= paths
    assert not core.is_approver_route("/api/models/load") and not core.is_approver_route("/api/models/unload")
    # Updating is the gateway's work: the page offers it only when the gateway on this computer can do it and a Spark
    # is connected, and it talks to the gateway's own addresses only.
    assert 'state.mode === "gateway" && gwHas("update") && gwConn().state === "connected"' in upd
    assert set(re.findall(r'gwCall\("(/gateway/update/[a-z]+)"', upd)) == {"/gateway/update/check", "/gateway/update/start", "/gateway/update/seen"}
    assert "update" in core.FEATURES
    # The steps the confirmation lists are the steps the update reports from the Spark.
    for step, _title in update.STEPS:
        assert step == "check" or 'save(step="%s"' % step in update.APPLY, step
    assert '"step": "check"' in update.APPLY


def test_one_entry_point_for_updates_and_a_tour_that_changes_nothing():
    js = _script()
    shell = (APP / "js" / "30-shell.js").read_text(encoding="utf-8")
    tour = (APP / "js" / "60-tour.js").read_text(encoding="utf-8")
    # versions and updates are one thing for the person at the dashboard: one menu item, one dialog
    assert shell.count('label: "Software updates"') == 2 and "swOpen" in shell        # the gear menu and the command palette
    for old in ('"Versions…"', '"Update this Spark…"', "gwVersionsOpen", "gwUpdateOpen"):
        assert old not in js, old
    # an earlier version is installed as a rollback, behind the same plan and confirmation as an update
    versions = (APP / "js" / "28-versions.js").read_text(encoding="utf-8")
    assert '"Roll back…"' in versions and "gwUpdatePlan(version)" in versions and "gwUpdateStart(plan" in versions
    assert "focusLater(cancel)" in versions                                            # the safe choice has the focus
    # the guided tour teaches and does nothing else: it sends no request and is a modal layer over the page
    for call in ("api(", "gwCall(", "fetch(", "submitJob", "mcLoad", "swPlan"):
        assert call not in tour, call
    assert "el.showModal()" in tour and "prefers-reduced-motion" in (APP / "css" / "30-shell.css").read_text(encoding="utf-8")
    # where a tour stands is kept with the other preferences: no further storage key (see the test above)
    assert "tour: prefs.tour" in (APP / "js" / "00-core.js").read_text(encoding="utf-8")
    # every page of the tour exists
    views = set(re.findall(r'view: "([a-z]+)"', tour))
    assert views and all(re.search(r"VIEWS\.%s = " % v, js) for v in views)


def test_the_system_assistant_runs_a_change_only_after_the_approver_and_keeps_no_password():
    page = (APP / "js" / "496-sysadmin.js").read_text(encoding="utf-8")
    shell = (APP / "js" / "30-shell.js").read_text(encoding="utf-8")
    from asaw.gateway import core
    # a page under System, offered only by a server that has it
    assert '{ id: "sysadmin", label: "AI System Assistant"' in shell and "!!f.system_assistant" in page
    # allowing a command is an approver request made from the conversation itself; denying and revoking need nobody's key
    assert re.search(r'"/api/assistant/commands/" \+ encodeURIComponent\(item\.id\) \+ "/run", \{ method: "POST", body: \{ password: pw, scope: scope \}, approverToken: tok \}', page)
    assert "approverDialog" not in page and '"Allow once"' in page and '"Allow all for this session"' in page and '"Deny"' in page and '"Revoke"' in page
    assert core.is_approver_route("/api/assistant/commands/a0123456789ab/run")
    assert not core.is_approver_route("/api/assistant/commands/a0123456789ab/decline")
    # the password field is emptied as soon as it is read, and the password goes nowhere else
    assert "const pw = pass ? pass.el.value : null" in page and 'if (pass) pass.el.value = "";' in page and 'if (token) token.el.value = "";' in page
    assert "Storage" not in page and not re.search(r"\b(S|state\.sa|ui\.sysadmin)\.(password|pw|tok|token)\b", page)
    # the warnings of a change, and why it is asked about in spite of a permission, stand where it is decided
    ask = page[page.index("function saAsk("):page.index("async function saDecline(")]
    assert "v.warnings" in ask and "item.asks" in ask and "Still asked every time" in ask


def test_runs_are_deleted_only_by_a_server_that_can_and_through_the_approver():
    runs = (APP / "js" / "42-runs.js").read_text(encoding="utf-8")
    from asaw.gateway import core
    assert "state.system.features.delete_runs" in runs and core.is_approver_route("/api/jobs/job-20261222-101010-abc123/delete")
    one = runs[runs.index("function deleteRuns("):runs.index("function confirmCancel(")]
    assert "approverDialog(" in one and '"/delete", { method: "POST", body: {}, approverToken: token }' in one and "can't be undone" in one

def test_the_execution_mode_is_offered_only_by_a_server_that_has_modes_and_the_two_kinds_of_check_stay_apart():
    runs = (APP / "js" / "42-runs.js").read_text(encoding="utf-8")
    page = (APP / "js" / "425-execution.js").read_text(encoding="utf-8")
    assert "if (modes) body.execution_mode = opt.mode;" in runs
    assert "if (execFeature()) body.execution_mode = C.mode;" in page
    # a program's checks and a second agent's have their own cards, and "not performed" is said
    assert '"Checked by a program"' in page and '"Independent AI check"' in page and '"Not performed"' in page
    # text a model wrote never becomes markup
    assert "innerHTML" not in page
