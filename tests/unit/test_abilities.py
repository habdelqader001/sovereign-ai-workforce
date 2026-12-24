"""What a run does when it lacks something: it asks once, waits off the clock, goes on without it or stops, and says what it could not do.
Tools it writes for itself live in its own container and go with the run."""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from asaw import db
from asaw.abilities import catalog, own, session, setup
from asaw.config import settings
from asaw.orchestrator import adaptive, engine, questions, removal, workflow
from asaw.orchestrator.agent import JobCancelled, JobContext
from asaw.sandbox import safefiles
from asaw.sandbox.runner import SandboxRunner
from asaw.sandbox.tools import ToolRunner, as_jfif, header_size

sys.path.insert(0, str(Path(__file__).parent))
from test_self_correction_and_memory import READY, Cast, NoSandbox, events, labels, offered, said, verdict  # noqa: E402

WORD = "Put the points into a Word document with a screenshot for each"


@pytest.fixture
def shelf(monkeypatch):
    """The sandbox image as a list: what is added is there at once, unless `fails` says why not."""
    state = {"have": [], "fails": [], "ok": (True, "")}

    def add(key, actor, cancelled=None):
        if state["fails"]:
            raise setup.AbilityError(state["fails"].pop(0))
        state["have"].append(key)
        return {"key": key, "packages": [key + "==1"]}
    monkeypatch.setattr(setup, "installed", lambda: list(state["have"]))
    monkeypatch.setattr(setup, "can_add", lambda: state["ok"])
    monkeypatch.setattr(setup, "add", add)
    monkeypatch.setattr(setup, "remove", lambda key, actor: state["have"].remove(key))
    return state


@pytest.fixture
def run(tmp_path, qwen_profile, shelf):
    qwen_profile.profile_status = "validated"

    def make(files=None, **turns):
        root = tmp_path / "run"
        (root / "data").mkdir(parents=True)
        (root / "ws").mkdir()
        for name, text in (files or {"notes.txt": "The gate was open."}).items():
            (root / "data" / name).write_text(text)
        cast = Cast(**turns)
        ctx = JobContext(job_id="job-20260101-000000-abcdef", job_dir=root, data_dir=root / "data", profile=qwen_profile, client=cast,
                         tools=ToolRunner(root / "ws", root / "data", NoSandbox()), persist=False)
        ctx.tools.abilities, ctx.tools.looks = session.RunAbilities(ctx, JobCancelled), root / "looks"
        return ctx, cast
    return make


def replies(ctx, *answers):
    """A person who answers each question of the run in turn. Returns the questions as they were put."""
    asked = []

    def person():
        for n, choice in enumerate(answers, 1):
            for _ in range(400):
                q = session.waiting(ctx.job_id)
                if q and q["step"] == n:
                    asked.append(q)
                    session.answer(ctx.job_id, n, choice, "operator")
                    break
                time.sleep(0.01)
    threading.Thread(target=person, daemon=True).start()
    return asked


def job(objective, **budgets):
    return {"id": "job-20260101-000000-abcdef", "objective": objective, "budgets": {"self_correction": None, "execution_mode": "auto", **budgets}}


# -- the catalog ----------------------------------------------------------------------------------------
def test_everything_that_can_be_added_is_pinned_and_comes_from_a_named_source():
    for a in catalog.CATALOG.values():
        assert a.source in ("Debian", "PyPI") and a.check and a.usable and (a.apt or a.lock)
        text = a.lock_text()
        if a.lock:
            entries = [e for e in re.split(r"\n(?=\S)", text) if "==" in e.split(" ")[0]]
            assert entries and all("--hash=sha256:" in e for e in entries) and not re.search(r"https?://|git\+|-e ", text)
    recipe = catalog.dockerfile("python@sha256:" + "0" * 64, ["documents", "video"])
    assert "--require-hashes --only-binary :all:" in recipe and recipe.startswith("FROM python@sha256:")
    assert catalog.recipe_id("x", ["video"]) != catalog.recipe_id("x", ["video", "pdf"])
    assert catalog.for_module("PIL.Image") == "documents" and catalog.for_module("cv2") == "video" and catalog.for_module("requests") is None


def test_a_record_that_was_tampered_with_is_not_an_image(monkeypatch):
    path = settings().var_dir / "abilities.json"
    for text in ('{"image": "evil:latest", "installed": []}', "{", "[]"):
        path.write_text(text)
        assert setup.record() == {"image": None, "installed": []} and setup.image() is None
    path.write_text('{"image": "sha256:%s", "installed": [{"key": "video"}]}' % ("a" * 64))
    monkeypatch.setattr(setup, "_docker", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "no such image"))
    assert setup.installed() == []                                     # Docker no longer has it: nothing is claimed, the base image is used
    assert SandboxRunner().image_ref() == SandboxRunner().base_ref()


def test_a_build_sees_nothing_but_the_recipe_and_a_failed_one_changes_nothing(monkeypatch):
    seen = {}

    def build(cmd, cancelled):
        seen["files"] = sorted(p.name for p in Path(cmd[-1]).iterdir())

    def docker(args, timeout, **more):
        if args[0] == "run" and "-c" in args:
            seen["test"] = args
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return subprocess.CompletedProcess(args, 0, "sha256:" + "b" * 64, "")
    monkeypatch.setattr(setup, "can_add", lambda: (True, ""))
    monkeypatch.setattr(setup, "_build", build)
    monkeypatch.setattr(setup, "_docker", docker)
    with pytest.raises(setup.AbilityError, match="did not pass its test"):
        setup.add("documents", "tester")
    assert seen["files"] == ["Dockerfile", "documents.txt"] and seen["test"][seen["test"].index("--network") + 1] == "none"
    assert setup.record()["installed"] == []


# -- asking ---------------------------------------------------------------------------------------------
def test_a_missing_tool_is_asked_for_and_the_wait_is_not_charged(run, shelf):
    ctx, _ = run()
    asked = replies(ctx, "add")
    before = time.monotonic() - ctx.started
    assert ctx.tools.abilities.need("video", "clip.mov")
    assert asked[0]["kind"] == "add" and asked[0]["source"] == "Debian" and asked[0]["mb"] == 620
    assert time.monotonic() - ctx.started - before < 0.4 and ctx.waited > 0
    assert ctx.tools.abilities.need("video") and ctx.tools.abilities.asked == 1             # it is there now
    assert [e["action"] for e in events(ctx, "ability")] == ["adding", "added"]


def test_no_means_without_it_and_is_not_asked_again(run, shelf):
    ctx, _ = run()
    replies(ctx, "without")
    a = ctx.tools.abilities
    assert not a.need("documents", "x") and not a.need("documents", "y") and a.asked == 1
    assert a.missing == [{"what": "make Word, Excel or PowerPoint files", "why": "you chose to finish without it", "ability": "documents"}]
    assert "do not list them as findings" in a.limits() and shelf["have"] == []


def test_stop_ends_the_run_and_silence_goes_on_without(run, monkeypatch):
    ctx, _ = run()
    replies(ctx, "stop")
    with pytest.raises(JobCancelled, match="You stopped the run"):
        ctx.tools.abilities.need("video")
    monkeypatch.setattr(session, "settings", lambda: type("S", (), {"get": staticmethod(lambda k, d=None: 0 if k.endswith("decision_wait_s") else d)})())
    assert not ctx.tools.abilities.need("documents")
    assert ctx.tools.abilities.missing[-1]["why"] == "nobody answered in time"


def test_a_download_that_fails_is_said_and_can_be_tried_again(run, shelf):
    ctx, _ = run()
    shelf["fails"] = ["This Spark could not reach the internet to download it."]
    asked = replies(ctx, "add", "add")
    assert ctx.tools.abilities.need("pdf") and "error" not in asked[0] and asked[1]["error"].startswith("This Spark could not reach")


def test_a_tool_that_does_not_read_the_file_is_taken_away_again(run, shelf):
    ctx, _ = run()
    replies(ctx, "add")
    assert not ctx.tools.abilities.need("video", test=lambda: "no picture could be taken from it")
    assert shelf["have"] == [] and "removed again" in ctx.tools.abilities.missing[0]["why"]


def test_where_nothing_can_be_added_nobody_is_asked(run, shelf):
    ctx, _ = run()
    shelf["ok"] = (False, "adding tools is switched off on this Spark")
    assert not ctx.tools.abilities.need("video") and ctx.tools.abilities.asked == 0 and "switched off" in ctx.tools.abilities.missing[0]["why"]
    assert not {"request_ability", "build_tool"} & set(ctx.tools.offered(["request_ability", "build_tool", "cannot_do"]))


def test_an_answer_belongs_to_the_question_it_was_given_for(run):
    with pytest.raises(KeyError):
        session.answer("job-20260101-000000-abcdef", 1, "add", "operator")
    with pytest.raises(ValueError):
        session.answer("job-20260101-000000-abcdef", 1, "yes", "operator")
    assert not questions.anything("job-20260101-000000-abcdef")


# -- the agents' tools ----------------------------------------------------------------------------------
def test_a_script_that_lacks_a_package_leads_to_the_question(run, shelf):
    ctx, _ = run()
    ran = []

    class Box:
        def run_python(self, code, workspace, data_dir, timeout_s=None, **more):
            ran.append(code)
            fine = "documents" in shelf["have"]
            return {"exit_code": 0 if fine else 1, "stdout": "done" if fine else "", "stderr": "" if fine else "ModuleNotFoundError: No module named 'docx'", "duration_s": 0.1, "timed_out": False, "truncated": False}
    ctx.tools.sandbox = Box()
    replies(ctx, "add")
    out = ctx.tools.execute("run_python", {"code": "import docx"})
    assert out["ok"] and "done" in out["output"] and len(ran) == 2
    assert "python-docx" in ctx.tools.offered(["run_python"])["run_python"].description


def test_a_package_nobody_offers_is_said_to_be_missing(run):
    ctx, _ = run()
    again, note = ctx.tools.abilities.module("torch")
    assert not again and "cannot be added" in note and ctx.tools.abilities.asked == 0


def test_giving_up_is_questioned_once_and_then_taken(run):
    ctx, _ = run()
    first = ctx.tools.execute("cannot_do", {"what": "Listen to the sound", "why": "Nothing here hears."})
    assert "Not recorded yet" in first["output"] and ctx.tools.abilities.missing == []
    ctx.tools.execute("cannot_do", {"what": "Listen to the sound", "why": "Nothing here hears."})
    assert ctx.tools.abilities.missing[0]["said_by"] == "agent"
    with pytest.raises(session.Impossible, match="Nothing here hears"):
        ctx.tools.execute("cannot_do", {"what": "Listen to the sound", "why": "Nothing here hears.", "everything": True})


def test_a_tool_of_its_own_is_shown_first_and_asked_about_once(run, monkeypatch):
    ctx, _ = run()
    put = []
    monkeypatch.setattr(own.OwnTools, "put", lambda self, name, code: put.append((name, code)))
    ctx.tools.sandbox = type("B", (), {"run_python": lambda self, *a, **k: {"exit_code": 0, "stdout": "ok", "stderr": "", "duration_s": 0, "timed_out": False, "truncated": False}})()
    broken = ctx.tools.execute("build_tool", {"name": "reader", "purpose": "Reads the old format", "code": "def read(:\n    pass  # nothing", "test": "import reader"})
    assert "does not compile" in broken["output"] and ctx.tools.abilities.asked == 0
    asked = replies(ctx, "add")
    code = "def read(path):\n    return open(path).read()\n"
    for version in (1, 2):
        out = ctx.tools.execute("build_tool", {"name": "reader", "purpose": "Reads the old format", "code": code + "#" * version, "test": "import reader"})
        assert out["ok"], out
    assert asked[0]["code"].startswith("def read") and len(asked) == 1 and len(put) == 2
    assert ctx.tools.abilities.record()["written"][0]["versions"] == 2
    assert all("code" not in e for e in events(ctx, "ability_question"))


def test_a_refused_tool_of_its_own_ends_the_matter(run):
    ctx, _ = run()
    replies(ctx, "without")
    out = ctx.tools.execute("build_tool", {"name": "reader", "purpose": "Reads the old format", "code": "def read(path):\n    return 1\n", "test": "import reader"})
    assert "did not allow" in out["output"] and not ctx.tools.abilities.may_build() and "build_tool" not in ctx.tools.offered(["build_tool"])


def test_only_a_video_has_moments(run):
    ctx, _ = run()
    out = ctx.tools.execute("save_picture", {"doc_id": "notes.txt", "name": "a.jpg", "at": "0:10"})
    assert not out["ok"] and "no video" in out["output"]
    assert not ctx.tools.execute("save_picture", {"doc_id": "notes.txt", "name": "../a.jpg"})["ok"]
    assert not ctx.tools.execute("view_document", {"doc_id": "notes.txt", "question": "What time is it?", "part": "left"})["ok"]


def test_a_part_of_a_moment_is_a_picture_of_its_own():
    from asaw.ingest.box.clock import PARTS, picture_of
    names = {picture_of(135, part) for part in ("", *PARTS)}
    assert picture_of(135) == "moments/t-000135000.jpg" and picture_of(135, "top left") == "moments/t-000135000-top-left.jpg" and len(names) == len(PARTS) + 1
    assert all(x + w <= 2 and y + h <= 2 for x, y, w, h in PARTS.values())


# -- the request ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, files, pictures", [
    (WORD, ["docx"], True), ("Create an Excel workbook of the totals", ["xlsx"], False), ("Make a PDF report with pictures", ["pdf"], True),
    ("Prepare a PowerPoint about the plan", ["pptx"], False), ("What does the Word document say?", [], False), ("Compare the two PDF files", [], False),
    ("Compile it into a feedback word document with screenshots", ["docx"], True), ("Give me the total per month as a CSV file", ["csv"], False), ("Repeat it word for word", [], False)])
def test_which_files_are_asked_for(text, files, pictures):
    s = adaptive.read(text, None)
    assert (s.wants_files, s.wants_pictures) == (files, pictures)


# -- the run --------------------------------------------------------------------------------------------
def test_the_tool_for_the_file_is_asked_for_before_any_work(run, shelf):
    ctx, cast = run(executor=[{"content": "The gate was open [notes.txt]."}] * 4, verifier=[READY, verdict()])
    asked = replies(ctx, "without")
    out = engine.run(ctx, job("Make a Word document from the notes"), "served")
    assert asked[0]["key"] == "documents" and "cannot be made in this run" in said(cast.requests[0])
    assert out["answer"].startswith("The gate was open") and "docx" not in str(out["verification"]["program"]["problems"])


def test_nothing_useful_can_be_done_the_run_ends_at_once_with_the_reason(run):
    ctx, cast = run(executor=[{"calls": [("cannot_do", {"what": "Transcribe the sound", "why": "Nothing here hears.", "everything": True})]}] * 2)
    out = engine.run(ctx, job("Transcribe the sound"), "served")
    assert out["stopped_early"]["kind"] == "impossible" and "Nothing here hears" in out["answer"] and not out["verification"]["passed"]
    assert len(cast.requests) == 2 and out["execution"]["escalations"] == [] and not cast.asked("verifier")


def test_what_is_missing_is_not_sent_to_a_deeper_path(run):
    bad = {"content": "The value is 4711 [notes.txt]."}
    ctx, cast = run(executor=[bad] * 6, verifier=[READY, verdict()] * 2)
    ctx.tools.abilities.gap("open videos", "you chose to finish without it", ability="video")
    out = engine.run(ctx, job("What is the value?"), "served")
    assert out["execution"]["path"] == "fast" and "same tools" in out["execution"]["stayed"]
    assert out["answer"].startswith("The value is 4711") and not out["verification"]["passed"]


def test_a_deeper_path_that_cannot_be_paid_for_is_not_started(run):
    bad = {"content": "The value is 4711 [notes.txt]."}
    ctx, _ = run(executor=[bad] * 6)
    ctx.max_tokens = 350                                                  # a call of the stand-in costs 100
    out = engine.run(ctx, job("What is the value?"), "served")
    assert out["execution"]["path"] == "fast" and "would not have been enough" in out["execution"]["stayed"]


def test_the_best_answer_is_kept_when_the_budget_runs_out(run):
    ctx, cast = run(executor=[{"content": "The gate was open [notes.txt]."}] * 3)
    ctx.max_tokens = 150

    def over(*a, **k):
        from asaw.orchestrator.agent import BudgetExceeded
        raise BudgetExceeded("job token budget exceeded")
    light = engine.Light.settle
    engine.Light.settle = over
    try:
        out = engine.run(ctx, job("Was the gate open?"), "served")
    finally:
        engine.Light.settle = light
    assert out["answer"] == "The gate was open [notes.txt]." and out["stopped_early"]["kind"] == "budget" and not out["verification"]["passed"]


@pytest.mark.parametrize("finished", [True, False])
def test_an_answer_and_its_file_stay_together_when_the_budget_runs_out(run, monkeypatch, finished):
    from asaw.orchestrator.agent import BudgetExceeded
    ctx, cast = run(executor=[{"content": "Old answer [notes.txt]."}] * 3, verifier=[verdict("The caption is wrong")] * 4)
    ctx.tools.artifacts.mkdir(exist_ok=True)
    report = ctx.tools.artifacts / "report.md"
    report.write_text("old file")
    work, agent = engine.Light.work, engine.Light.agent

    def rework(self, task, more="", label="", *a, **k):
        if not label.endswith("_rework"):
            return work(self, task, more, label, *a, **k)
        report.write_text("new file")
        if not finished:
            raise BudgetExceeded("used up")
        self.answer = "New answer [notes.txt]."
        return SimpleNamespace(steps=1, tool_trace=[])

    def recheck(self, role, *a, **k):
        if any(str(x).endswith("_recheck") for x in a):
            raise BudgetExceeded("used up")
        return agent(self, role, *a, **k)
    monkeypatch.setattr(engine.Light, "work", rework)
    monkeypatch.setattr(engine.Light, "agent", recheck)
    out = engine.run(ctx, job("Was the gate open?", self_correction=1, execution_mode="standard"), "served")
    assert (out["answer"], report.read_text()) == (("New answer [notes.txt].", "new file") if finished else ("Old answer [notes.txt].", "old file"))
    assert not out["verification"]["passed"] and out["verification"]["independent"]["open"]


def test_an_answer_whose_check_was_left_out_does_not_count_as_checked(run, monkeypatch):
    ctx, _ = run(executor=[{"content": "The gate was open [notes.txt]."}] * 3)
    monkeypatch.setattr(engine.Light, "called_for", lambda self: "The risk is medium.")
    monkeypatch.setattr(ctx, "room", lambda: 0.14)
    out = engine.run(ctx, job("Was the gate open?", execution_mode="standard"), "served")
    assert not out["verification"]["passed"] and not out["verification"]["independent"]["performed"] and "Left out" in out["verification"]["independent"]["why"]


def test_what_was_settled_is_told_to_the_agent_that_works(run, shelf):
    shelf["have"].append("documents")
    ctx, _ = run()
    ctx.tools.abilities.gap("open videos", "you chose to finish without it", ability="video")
    engine.Engine(ctx, job(WORD), "served").prepare_files(adaptive.read(WORD, None))
    assert "it cannot open videos (you chose to finish without it)" in ctx.work_hint and "Do not look for another way" in ctx.work_hint


# -- the files a run wrote --------------------------------------------------------------------------------
def test_a_result_file_is_handed_out_byte_for_byte(monkeypatch):
    from fastapi.testclient import TestClient

    from asaw.api import app as api
    job_id = workflow.submit_job("x")
    folder = workflow.job_dir(job_id) / "workspace" / "artifacts"
    folder.mkdir(parents=True, exist_ok=True)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", "<a>" + "é" * 500 + "</a>")
    (folder / "report.docx").write_bytes(out.getvalue())
    api.app.dependency_overrides[api.require_api] = lambda: "operator"
    try:
        got = TestClient(api.app).get(f"/api/jobs/{job_id}/artifacts/report.docx?download=true")
    finally:
        api.app.dependency_overrides.clear()
    assert got.content == out.getvalue() and got.headers["content-disposition"] == 'attachment; filename="report.docx"' and got.headers["content-type"] == "application/octet-stream"


def _word(path, pictures=1, text="The gate was open."):
    """A small Word file, by hand: this machine need not have python-docx."""
    w, r, a = ("http://schemas.openxmlformats.org/" + x for x in ("wordprocessingml/2006/main", "officeDocument/2006/relationships", "drawingml/2006/main"))
    pics = "".join(f'<w:p><w:r><w:drawing><a:blip r:embed="p{n}"/></w:drawing></w:r></w:p>' for n in range(pictures))
    rels = "".join(f'<Relationship Id="p{n}" Type="{r}/image" Target="media/{n}.jpg"/>' for n in range(pictures))
    pkg = "http://schemas.openxmlformats.org/package/2006/"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", f'<Types xmlns="{pkg}content-types"><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", f'<Relationships xmlns="{pkg}relationships"><Relationship Id="a" Type="{r}/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/_rels/document.xml.rels", f'<Relationships xmlns="{pkg}relationships">{rels}</Relationships>')
        z.writestr("word/document.xml", f'<w:document xmlns:w="{w}" xmlns:r="{r}" xmlns:a="{a}"><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p>{pics}</w:body></w:document>')
        for n in range(pictures):
            z.writestr(f"word/media/{n}.jpg", b"x")


def test_a_word_file_the_run_wrote_is_opened_and_its_pictures_are_counted(run, shelf):
    shelf["have"] = ["documents"]
    ctx, _ = run()
    _word(ctx.tools.artifacts / "Feed back.docx", pictures=2)
    f = workflow._office_files(ctx)["Feed back.docx"]
    assert f["opens"] and f["pictures"] == 2 and "The gate was open." in f["text"], f
    assert workflow._written_files_check(ctx)["issues"] == [] and "2 pictures in it" in workflow._for_the_checker(ctx)
    _word(ctx.tools.artifacts / "Feed back.docx", pictures=0)
    assert engine.picture_problems(ctx) == ["Feed back.docx has no picture in it, and pictures were asked for"]
    (ctx.tools.artifacts / "Feed back.docx").write_bytes(b"PK\x03\x04 nothing")
    assert workflow._written_files_check(ctx)["issues"]


def test_the_summary_beside_a_word_file_needs_no_citation(run, shelf):
    shelf["have"] = ["documents"]
    ctx, _ = run(executor=[{"content": "The Word file holds the points."}] * 3, verifier=[READY, verdict()])
    _word(ctx.tools.artifacts / "points.docx")
    ctx.shared = None
    out = engine.run(ctx, job("Make a Word document with the points"), "served")
    program = out["verification"]["program"]
    assert program["problems"] == [] and next(c for c in program["checks"] if c["name"] == "citations")["passed"] is None
    assert "nor the text in points.docx" in program["not_covered"]


def test_bytes_are_read_with_the_same_care_as_text(tmp_path):
    (tmp_path / "a").write_bytes(b"\xff\x00")
    (tmp_path / "link").symlink_to(tmp_path / "a")
    assert safefiles.read_bytes(tmp_path, "a") == b"\xff\x00"
    with pytest.raises((safefiles.UnsafePath, OSError)):
        safefiles.read_bytes(tmp_path, "link")
    assert header_size(b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x0b\x08\x00\x64\x00\xc8") == (200, 100) and header_size(b"nothing") is None
    bare = b"\xff\xd8\xff\xfe\x00\x10Lavc61.19.101\x00\xff\xd9"                     # what ffmpeg writes; python-docx looks for the marker at byte 6
    assert as_jfif(bare)[6:10] == b"JFIF" and as_jfif(as_jfif(bare)) == as_jfif(bare) and as_jfif(b"x") == b"x"


# -- the run's own container ----------------------------------------------------------------------------
def test_deleting_a_run_removes_its_container_and_says_when_it_could_not(monkeypatch):
    wiped = []
    for answer, left in ((True, []), (False, ["the container with the tools it wrote"])):
        job_id = workflow.submit_job("x")
        db.execute("UPDATE jobs SET status='completed' WHERE id=?", [job_id])
        db.insert("job_events", {"job_id": job_id, "seq": 1, "ts": db.now(), "type": "ability_question", "actor": "orchestrator", "payload": {"kind": "own"}})
        monkeypatch.setattr(own, "wipe", lambda j, a=answer: wiped.append(j) or a)
        assert removal.delete_job(job_id)["left"] == left and wiped[-1] == job_id


def test_its_box_is_as_tight_as_the_sandbox(tmp_path):
    runner = SandboxRunner()
    plain, kept = runner.box("a", tmp_path, tmp_path), runner.box("a", tmp_path, tmp_path, keep=True, more=["--label", "x=y"])
    drop = {"--rm", "-d", "--label", "asaw.sandbox=true", "x=y"}
    assert [x for x in plain if x not in drop] == [x for x in kept if x not in drop]
    text = " ".join(kept)
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "no-new-privileges", "--user"):
        assert flag in text


def _docker_there() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return SandboxRunner().available(base=True)
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _docker_there(), reason="Docker and the sandbox image are not here")
def test_a_tool_lives_in_the_runs_container_and_nowhere_after_it(tmp_path):
    ws, data, job_id = tmp_path / "ws", tmp_path / "data", "job-20260101-000000-0000aa"
    (ws / "artifacts").mkdir(parents=True)
    data.mkdir()
    box = own.OwnTools(job_id, SandboxRunner(), ws, data)
    try:
        box.put("twice", "def of(x):\n    return 2 * x\n")
        res = box.sandbox.run_python("import twice, socket\nprint(twice.of(21))\ntry:\n    socket.create_connection(('1.1.1.1', 53), 2)\nexcept OSError:\n    print('no network')", ws, data, 20, inside=box.name)
        assert res["exit_code"] == 0 and res["stdout"].split("\n")[:2] == ["42", "no network"]
        slow = box.sandbox.run_python("import time; time.sleep(30)", ws, data, 2, inside=box.name)
        assert slow["timed_out"] and box.sandbox.run_python("import twice", ws, data, 20, inside=box.name)["exit_code"] == 0
        assert box.sandbox.run_python("import twice", ws, data, 20)["exit_code"] != 0             # no other container has it
        volume = subprocess.run(["docker", "inspect", "-f", "{{range .Mounts}}{{if eq .Destination \"/tools\"}}{{.Name}}{{end}}{{end}}", box.name], capture_output=True, text=True).stdout.strip()
        box.stop()
        assert volume and own.wipe(job_id)
        assert subprocess.run(["docker", "volume", "inspect", volume], capture_output=True).returncode != 0
    finally:
        own.wipe(job_id)
