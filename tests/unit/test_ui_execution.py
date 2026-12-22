"""How the page reads an execution path from a run's events, and how it shows text a model wrote. Runs the page's own
functions with node, where node is installed."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src" / "asaw" / "ui" / "app" / "js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

STUB = """
const h = (tag, attrs, ...kids) => ({ tag, kids: kids.flat(Infinity).filter((k) => k !== null && k !== undefined) });
const own = (o, k) => (o && Object.prototype.hasOwnProperty.call(o, k) ? o[k] : undefined);
const human = (s) => String(s);
const flat = (n) => (typeof n === "string" ? n : n.tag + "(" + n.kids.map(flat).join("|") + ")");
"""


def _cut(source: str, first: str, last: str) -> str:
    return source[source.index(first):source.index(last)]


def _node(program: str) -> str:
    done = subprocess.run(["node", "-e", STUB + program], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_text_a_model_wrote_becomes_elements_and_never_markup():
    source = _cut((APP / "425-execution.js").read_text(encoding="utf-8"), "  function richInline(", "  function runAnswer(")
    text = "## Total\nIt is **80** [a.csv].\n\n- one\n- `two`\n\n| Item | Amount |\n|---|---:|\n| <img src=x> | 80 |\n\n1. first\n2. second\n|not a table\n#5 is an item"
    out = _node(source + "process.stdout.write(flat(richText(%s)));" % json.dumps(text))
    assert out == ("div(h4(Total)|p(It is |strong(80)| |[a.csv]|.)|ul(li(one)|li(|code(two)|))|"
                   "div(table(thead(tr(th(Item)|th(Amount)))|tbody(tr(td(<img src=x>)|td(80)))))|ol(li(first)|li(second))|p(|not a table)|p(#5 is an item))")
    cited = _node(source + "process.stdout.write(flat(richText('*Why:* 2*3*4 [a.csv, page 2] [other]', {names: ['a.csv'], open: () => 0})));")
    assert cited == "div(p(|em(Why:)| 2*3*4 |span(button(a.csv)|span(page 2))| |[other]|))"
    # any text ends: nothing a model writes may hold the page in a loop
    for odd in ("|", "| a |", "```", "- ", "#", "1.", "|---|", "\n\n", "* * *", "| a |\n| - |"):
        _node(source + "process.stdout.write(flat(richText(%s)));" % json.dumps(odd))


def test_the_chosen_path_is_read_from_the_job_and_old_runs_have_none():
    source = (APP / "425-execution.js").read_text(encoding="utf-8")
    source = _cut(source, "  const EXEC_MODES", "  function execFeature(") + _cut(source, "  function execOf(", "  // The pill that shows")
    jobs = [{"budgets": {}}, {"budgets": {"execution_mode": "auto"}}, {"budgets": {"execution_mode": "auto", "execution_path": "fast"}},
            {"budgets": {"execution_mode": "auto"}, "result": {"execution": {"requested": "auto", "path": "deep"}}},
            {"example": "x", "execution_mode": "auto"}, {"execution_mode": "standard", "execution_path": "standard"}]
    out = json.loads(_node(source + "process.stdout.write(JSON.stringify(%s.map(execBit)));" % json.dumps(jobs)))
    assert out == [None, "auto", "fast", "deep", None, "standard"]


def test_a_run_that_moved_up_is_drawn_in_the_order_things_happened():
    source = (APP / "41-runmodel.js").read_text(encoding="utf-8")
    core = (APP / "00-core.js").read_text(encoding="utf-8")
    source = _cut(core, "  const MIRROR = {", "  const STATE_PATH") + source[:source.index("  function stageTitle(")]
    stub = "const isNum = (n) => typeof n === 'number'; const parseTime = (t) => new Date(t); const jobActive = (j) => j.status === 'running'; const compact = String;"
    call = lambda label, role, n: {"seq": n, "ts": f"2026-12-22T10:00:{n:02d}Z", "type": "llm_call", "actor": role, "payload": {"label": label, "latency_s": 1}}      # noqa: E731
    chosen = {"seq": 1, "ts": "2026-12-22T10:00:01Z", "type": "execution", "actor": "engine", "payload": {"action": "chosen", "requested": "auto", "path": "fast", "why": ["Simple."]}}
    said = {"seq": 2, "ts": "2026-12-22T10:00:02Z", "type": "plan_accepted", "actor": "engine", "payload": {"subtasks": [{"id": "s1", "type": "analysis"}]}}
    up = {"seq": 4, "ts": "2026-12-22T10:00:04Z", "type": "execution", "actor": "engine", "payload": {"action": "escalated", "from": "fast", "to": "deep", "why": "Open."}}
    simple = [chosen, said, call("s1_analysis_step1", "executor", 3)]
    moved = simple + [up, call("plan", "planner", 5), call("s2_verification", "verifier", 6)]

    def keys(events, status):
        job = {"id": "j", "status": status, "events": events, "budgets": {}}
        return json.loads(_node(stub + source + "const r = deriveRun(%s); process.stdout.write(JSON.stringify([r.stages.map(s => s.key), r.execution.path, r.execution.escalations.length]));" % json.dumps(job)))

    assert keys(simple, "running") == keys(simple, "completed") == [["s1"], "fast", 0]
    assert keys(moved, "completed") == [["s1", "plan", "s2"], "deep", 1]
