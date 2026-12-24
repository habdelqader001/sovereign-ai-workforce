"""The question about a missing tool, and what a run says about what it could not do. The page's own functions, run with node."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src" / "asaw" / "ui" / "app" / "js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

STUB = """
const flat = (n) => n === null || n === undefined ? "" : typeof n === "string" ? n : Array.isArray(n) ? n.map(flat).join(" ") : flat(n.kids);
const h = (tag, attrs, ...kids) => ({ tag, attrs: attrs || {}, kids });
const btn = (label, fn, o) => ({ tag: "button", attrs: o || {}, kids: ["[" + label + "]"], fn });
const iconBtn = btn, copyBtn = (t) => ({ kids: ["<" + (typeof t === "function" ? t() : t) + ">"] });
const callout = (k, parts, act) => ({ kids: ["{" + k + "}", parts, act] }), ul = (x) => ({ kids: x }), details = (k, s, b) => ({ kids: [s, b()] }), pre = (t) => ({ kids: [t] });
const fint = String, fsize = String, isNum = (n) => typeof n === "number", plural = (n, w) => n + " " + w + (n === 1 ? "" : "s"), tipped = (l) => l, st = (k, l) => l;
const runDocs = (j) => (j.result && j.result.documents) || [], jobActive = (j) => j.status === "running", locked = () => false;
let state = { mode: "gateway" };
"""


def _run(program: str) -> str:
    source = (APP / "428-abilities.js").read_text(encoding="utf-8")
    done = subprocess.run(["node", "-e", STUB + source + program], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _question(q: dict) -> str:
    return " ".join(_run("process.stdout.write(flat(abilityQuestion({id: 'job-1'}, %s, {})));" % json.dumps(q)).split())


def test_the_question_names_the_tool_its_source_and_its_size():
    text = _question({"kind": "add", "step": 1, "does": "open videos", "tool": "a video tool (ffmpeg)", "source": "Debian", "mb": 620, "why": "Among the files: clip.mov."})
    assert "I can't open videos yet. I can add a video tool (ffmpeg)." in text and "From Debian, about 620 MB" in text
    assert "[Add it and continue] [Finish without it] [Stop]" in text
    again = _question({"kind": "add", "step": 2, "does": "open videos", "tool": "x", "source": "Debian", "mb": 1, "error": "No internet."})
    assert "{bad} No internet." in again and "[Try again]" in again


def test_a_tool_it_wants_to_write_is_shown_with_its_code_and_its_limits():
    text = _question({"kind": "own", "step": 1, "tool": "reader", "why": "Reads the old format", "lines": 2, "code": "def read(): pass"})
    assert "Reads the old format" in text and "only in this run's own container, without network, and is deleted with the run" in text
    assert "def read(): pass" in text and "It may correct this code" in text and "[Allow and continue]" in text


def test_a_result_says_what_was_not_done_and_gives_a_report_for_a_developer():
    job = {"id": "job-1", "status": "completed_with_warnings", "objective": "Read the clip", "result": {"documents": [{"id": "Q3 secret.mov", "type": "quicktime file", "bytes": 5}],
           "stopped_early": {"kind": "budget", "why": "x"}, "abilities": {"missing": [{"what": "open videos", "why": "you chose to finish without it", "ability": "video"}], "added": [], "written": [{"name": "reader", "purpose": "Reads it"}]}}}
    text = _run("process.stdout.write(flat(abilityNotes(%s)));" % json.dumps(job))
    assert "best answer so far. It was not checked" in text and "open videos : you chose to finish without it" in text
    assert "- open videos [video]: you chose to finish without it" in text and "- reader: Reads it" in text and "- quicktime file, 5" in text
    assert "Q3 secret" not in text                                       # the report names kinds of files, not the files
    assert _run("process.stdout.write(String(abilityNotes({id: 'a', result: {}}).length));") == "0"
