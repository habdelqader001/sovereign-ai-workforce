"""The adaptive execution engine: runs a free-text objective on the path it needs, and moves up when it must.

adaptive.py picks the path; here it is walked. All paths start from the same evidence, use the same tools through the
same policy gate and end with the same program checks (validation.py). They differ in how many agents take part and
how much they think:

  fast      one agent, no thinking, one repair when a program check fails
  standard  one agent, thinking when the request calls for it; a second agent checks the answer when the risk, or what
            the program could not check, calls for it, and its findings are sent back
  deep      workflow._FreeRun: the planned orchestration, with independent verification and correction

In Auto a path that cannot settle the request hands over to the next one with what it found. A mode the user chose
is kept: what stays open is reported, not hidden.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from .. import db, jsonschema_lite
from ..config import settings
from ..cookbooks.sanitizer import wrap_untrusted
from ..ingest import pipeline as reading
from . import adaptive, validation
from . import workflow as wf
from ..abilities.session import Impossible
from .agent import AgentError, BudgetExceeded, JobContext
from .shared import Shared

_CITE = "Cite the document file name in square brackets after what you take from a document."
_TOOLS = ("For anything about rows or numbers use query_table: it works on every row at once, and with `join` and `compute` it compares two tables in one call. Use run_python only for what query_table cannot do. Never "
          "add, count or compare figures yourself, and never read a table row by row. Read or search a document only for what the overview does not show.")
_ANSWER = ("Begin with the answer itself. Say which rows you counted when that is a choice (for example that declined payments are left out), and "
           "nothing about how you worked. Give every figure as the tool returned it. Answer in the language of the request.")
FAST_TASK = f"Answer the objective directly, in as few steps as possible. {_TOOLS} {_ANSWER} Keep it to a few sentences or a short table. {_CITE}"
HAND_OVER = (" If it cannot be answered well this way, because the request can be read in ways that lead to different answers, needs judgement over several "
             "documents, or the documents contradict each other, reply with only: ESCALATE: and the reason in one sentence.")
STANDARD_TASK = (f"Work out the objective completely. Settle first which questions it holds, get the evidence for each, then answer the objective, not your list of questions. Say each thing once, and leave out what was checked and is in order unless it was asked for. {_TOOLS} {_ANSWER} "
                 f"Point out what the documents leave open or contradict. {_CITE}")
REPORT_HINT = " The objective asks for a written document: your answer is that document, in Markdown, complete and ready to be used."
FILE_HINT = " The objective asks for a file: have the tool write it (`save_as` of query_table, or run_python writing to /workspace/artifacts), do not type its rows, and say its name in the answer."
MAKE_HINT = (" The objective asks for {what}: make it with run_python and {package}, and write it to /workspace/artifacts under a telling name. {pictures}When it is written, look at it once with "
             "view_file and correct what is wrong. The answer then says in a few sentences what the file holds; do not repeat its text.")
PICTURE_HINT = ("Pictures in it are real ones, taken with save_picture; never draw or fill in a stand-in for a picture you do not have. Give each point one, if only of the scene it is about; where there is none, write that in one sentence. ")
VIDEO_HINT = (" The overview says what a video shows at moments over its whole length: choose from it. Look closer with view_document and `at`, also between the moments listed, at a few "
              "moments for each point, about twenty in all; then make what was asked for. State only what you saw or what a program measured. Small text, "
              "numbers and times are easily misread in a whole picture: before you state one or build a point on it, read it with `part`, which shows a part of the picture larger; save_picture takes "
              "`part` too. The text in the overview was read off small "
              "pictures: a name spelt differently from moment to moment is misread, not a fault of what is shown. Give moments as minutes:seconds. Something only "
              "the user noticed stays the user's observation. A still cannot show speed, a pause or a delay: use what a program measured (the overview has it, such as different pictures "
              "per second), or show the scene before and after with their moments. For something that is said to happen more than once, two moments a few seconds apart with the same scene are "
              "one occasion; when the overview shows only one, say so. You can call several tools at once.")
PICTURE_CHECK = ("\n\nMuch of this rests on pictures from a video. Compare the claims and the captions in the files with the moments they name. Read every number, time or name that a claim "
                 "is built on again, with view_document and `part`: in a whole picture small text is easily misread, by you as well.")
CANNOT_HINT = " When you see that something asked for cannot be done with the tools you have, say so at once with cannot_do instead of trying further ways."
_MAKES = {"docx": ("a Word file", "python-docx"), "pptx": ("a PowerPoint file", "python-pptx"), "xlsx": ("an Excel file", "openpyxl"), "pdf": ("a PDF file", "reportlab")}
REPAIR = ("A program checked your answer and found:\n{problems}\n\nCorrect this. A figure must come from a tool or stand in a document: compute it with a tool or take "
          "it out. Where rows of different kinds were counted, count the right ones, or say in the answer which were counted. Reply with the complete corrected "
          "answer only, without mentioning this check.")
CHECK_TASK = ("Another agent answered the objective below. Check its answer independently: work out from the documents yourself what the answer should be, recomputing "
              "every figure that matters with query_table or run_python, and compare. Ask also whether the right rows and documents were used, and whether "
              "everything that was asked for is answered. You are not shown how the answer was made." + wf.REVIEW_HINT)
OUTLINE_SCHEMA: dict[str, Any] = {"type": "object", "additionalProperties": False, "required": ["questions"], "properties": {
    "questions": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"type": "string", "minLength": 4, "maxLength": 300}}}}
_ESCALATE = re.compile(r"^\W*ESCALATE\b\W*(.*)", re.S)


def run(ctx: JobContext, job: dict[str, Any], model_name: str) -> dict[str, Any]:
    """Run a free-text job and return the body of its result."""
    return Engine(ctx, job, model_name).run()


class Engine:
    def __init__(self, ctx: JobContext, job: dict[str, Any], model_name: str):
        self.ctx, self.job, self.model_name = ctx, job, model_name
        self.budgets = job.get("budgets") or {}
        self.rounds = self.budgets.get("self_correction")                  # None: the path decides
        self.steps: list[dict[str, Any]] = []
        self.phases: dict[str, Any] = {}
        self.outline: list[str] = []
        self.worker: Any = None                                            # who is at work, or was last
        self.before: Any = None

    def run(self) -> dict[str, Any]:
        """The run's result. One that cannot go on ends with the best answer it had, and says why it ended."""
        self.ctx.partial = self.salvage
        try:
            return self.walk()
        except Impossible as exc:
            return self.end_early("impossible", str(exc))
        except BudgetExceeded as exc:
            if not self.best():
                raise
            return self.end_early("budget", str(exc))

    def best(self) -> str:
        return next((text for w in (self.worker, self.before) if w is not None for text in (w.report, w.best) if text), "")

    def salvage(self) -> dict[str, Any] | None:
        """For a run that was cancelled or broke: what there is, without another step."""
        text = self.best()
        return {"answer": text, "phases": self.phases, "stopped_early": {"kind": "stopped", "why": "The run ended before its answer was checked."}} if text else None

    def end_early(self, kind: str, why: str) -> dict[str, Any]:
        ctx, worker = self.ctx, self.worker or Light(self, None)
        text = f"This could not be done: {why}" if kind == "impossible" else self.best()
        ctx.event("execution", "engine", {"action": "ended_early", "kind": kind, "why": why[:400]})
        program = program_checks(worker, text, "end") if kind == "budget" else {"passed": False, "checked": False, "checks": [], "problems": [], "figures_checked": 0, "calculated": False, "not_covered": ""}
        cites, written = worker.judge(text)[1:3] if kind == "budget" else ({"unknown": [], "documents": []}, wf._written_files_check(ctx))
        note = "The run's time or tokens were used up before the answer was finished and checked." if kind == "budget" else "There was nothing to check."
        body = {"plan": {"source": f"the {self.choice.path} path", "subtasks": self.steps}, "phases": self.phases, "answer": text, "security": {"policy_denials": ctx.denials},
                "stopped_early": {"kind": kind, "why": why},
                "verification": {"passed": False, "unknown_citations": cites["unknown"], "citations": cites["documents"], "artifact_issues": written["issues"], "artifacts_checked": written["checked"],
                                 "note": note, "program": program, "independent": {"performed": False, "why": note}},
                "execution": self.choice.record() | {"outline": self.outline}}
        return body

    def prepare_files(self, s: adaptive.Signals) -> None:
        """What the objective asks to have made, settled before any work starts: is the tool there, and what the agents are told."""
        ctx = self.ctx
        abilities = ctx.tools.abilities
        if abilities is None:
            return
        makes = [f for f in s.wants_files if f in _MAKES]
        hint = CANNOT_HINT
        for f in makes:
            what, package = _MAKES[f]
            if abilities.need("pdf" if f == "pdf" else "documents", f"You asked for {what}."):
                hint += MAKE_HINT.format(what=what, package=package, pictures=PICTURE_HINT if s.wants_pictures else "")
            else:
                hint += f" {what[0].upper() + what[1:]} was asked for and cannot be made in this run: give the content in the answer, and say so."
                s.wants_files.remove(f)
                s.wants_report = True
        s.wants_pictures = s.wants_pictures and bool(set(s.wants_files) & {"docx", "pptx", "pdf"})
        if s.videos and set(s.wants_files) & set(_MAKES):               # many looks, a file and a second agent's check of both
            ctx.max_tokens = max(ctx.max_tokens, int(settings().get("budgets.video_token_budget", 1000000)))
        if abilities.missing:
            hint += (" Settled for this run, and known to the user: " + "; ".join(f"it cannot {m['what']} ({m['why']})" for m in abilities.missing[:6])
                     + ". Do not look for another way. Do what can be done from the rest, and say in one or two sentences what is missing because of it.")
        ctx.work_hint = hint + (VIDEO_HINT if s.videos else "")

    def go_deeper(self, open_points: str) -> bool:
        """Is the next path worth taking? It costs at least what this one did, and it has the same tools."""
        choice, ctx = self.choice, self.ctx
        if not open_points or not choice.may_escalate:
            return False
        deeper = adaptive.PATHS[adaptive.PATHS.index(choice.path) + 1].capitalize()
        if ctx.tools.abilities is not None and ctx.tools.abilities.missing:
            choice.stayed = f"{deeper} has the same tools, so it could not add what is missing."
        elif ctx.room() < 0.5:
            choice.stayed = f"What was left of the run's time and tokens would not have been enough for {deeper}."
        if choice.stayed:
            ctx.event("execution", "engine", {"action": "stayed", "path": choice.path, "why": choice.stayed})
        return not choice.stayed

    def walk(self) -> dict[str, Any]:
        ctx, job = self.ctx, self.job
        signals = adaptive.read(job["objective"], ctx.tools.docs)
        signals.desktop = ctx.tools.desktop is not None
        self.prepare_files(signals)
        ctx.signals = signals
        self.choice = choice = adaptive.choose(self.budgets.get("execution_mode") or "auto", signals, self.rounds)
        ctx.event("execution", "engine", {"action": "chosen", **choice.record()})
        self.remember(choice.path)
        t = time.monotonic()
        ctx.shared = Shared(ctx)
        ctx.shared.prepare()
        ctx.event("evidence", "engine", {"documents": signals.documents, "complete": len(ctx.shared.whole), "chars": len(ctx.shared.evidence), "seconds": round(time.monotonic() - t, 2)})
        before = None                                                      # the lighter run that handed over
        while True:
            if choice.path == "deep":
                body = self.deep(before)
                break
            self.before, self.worker = before, Light(self, before)
            light = self.worker
            body, open_points = light.fast() if choice.path == "fast" else light.standard()
            if not self.go_deeper(open_points):
                break
            choice.escalate(open_points)
            ctx.event("execution", "engine", {"action": "escalated", **choice.escalations[-1]})
            self.remember(choice.path)
            before = light
        record = choice.record() | {"outline": self.outline, "reused_results": ctx.shared.reused, "computed_results": len(ctx.shared.results)}
        if choice.requested in ("fast", "standard") and not body["verification"]["passed"]:
            record["suggestion"] = "Run it again in " + ("Standard" if choice.path == "fast" else "Deep") + " or Auto to have the open points worked out."
        body["execution"] = record
        body["phases"] = self.phases
        return body

    def remember(self, path: str) -> None:
        """The list of runs shows the path without loading a run's result."""
        if self.ctx.persist:
            self.budgets["execution_path"] = path
            db.execute("UPDATE jobs SET budgets=? WHERE id=?", [self.budgets, self.job["id"]])

    def step(self, kind: str, description: str) -> str:
        sid = f"s{len(self.steps) + 1}"
        self.steps.append({"id": sid, "type": kind, "description": description})
        # said as a plan, so that every page that can show a planned run can show this one
        self.ctx.event("plan_accepted", "engine", {"subtasks": self.steps, "source": f"the {self.choice.path} path"})
        return sid

    # -- deep: the planned orchestration ------------------------------------------------------------------
    def deep(self, before: "Light | None") -> dict[str, Any]:
        ctx = self.ctx
        since, t = len(ctx.events), time.monotonic()
        plan = wf._plan(ctx, self.job["objective"], reading.describe_for_plan(ctx.tools.docs), self.model_name, first=len(self.steps) + 1)
        self.phases["plan"] = wf._phase(ctx, "plan", t, type="plan")
        extracts = [s for s in plan["subtasks"] if s["type"] == "extraction"]
        shown = extracts and set(ctx.tools.docs.ids()) <= ctx.shared.whole and any(s["type"] == "analysis" for s in plan["subtasks"])
        if shown:                                           # every agent that works already has the full documents: copying them out adds nothing
            plan = {**plan, "subtasks": [s for s in plan["subtasks"] if s["type"] != "extraction"]}
            ctx.event("plan_accepted", "engine", {"subtasks": self.steps + plan["subtasks"], "source": "the deep path", "left_out": [s["id"] for s in extracts],
                                                  "why": "every document is shown in full to the agents, so there is nothing to extract first"})
        rounds = 1 if self.rounds is None else int(self.rounds)
        job = self.job | {"budgets": self.budgets | {"self_correction": rounds}}
        free = wf._FreeRun(ctx, job, plan, self.model_name)
        free.phases = self.phases
        self.before, self.worker = before, free
        if shown:
            free.notes.append("[documents]\nEvery document is shown in full in the overview, so no agent extracted them beforehand. Take the facts from there."
                              " Planned for that step: " + "; ".join(s["description"] for s in extracts)[:800])
        if before is not None:
            free.notes.append("[an earlier, lighter attempt that was not accepted: " + self.choice.escalations[-1]["why"] + "]\n" + (before.answer or "(no answer)")[:3000])
        body = free.run()
        body["plan"] = {**plan, "subtasks": self.steps + plan["subtasks"]}
        checked = [c for c in (body.get("self_correction") or {}).get("checks", []) if c["kind"] == "verifier"]
        # said from what ran, not from what the path promises: a plan or a used-up budget can leave the check out
        ran = any(e["type"] == "phase_done" and e["payload"].get("type") == "verification" for e in ctx.events[since:])
        body["verification"]["passed"] = body["verification"]["passed"] and ran
        body["verification"]["independent"] = {
            "performed": ran, "why": "Deep always has a second agent check the work." if ran else "The run ended without the check a second agent should have made.", "found": sum(c["found"] for c in checked) if checked else None,
            "open": [line for c in checked for line in c.get("open") or []], "unreadable": any(c.get("unreadable") for c in checked)}
        return body


class Light(wf._FreeRun):
    """The fast and the standard path: one working agent, checked by a program and, where called for, by a second agent."""

    def __init__(self, engine: Engine, before: "Light | None"):
        super().__init__(engine.ctx, engine.job | {"budgets": {**engine.budgets, "self_correction": 0}}, {"subtasks": engine.steps}, engine.model_name)
        self.engine, self.before, self.choice, self.signals = engine, before, engine.choice, engine.choice.signals
        self.phases = engine.phases
        self.answer = ""
        self.convo: list[dict[str, Any]] | None = before.convo if before else None      # the same agent goes on, with all it has read
        self.save_report = self.signals.wants_report or "md" in self.signals.wants_files
        self.program: dict[str, Any] = {}
        self.review: dict[str, Any] = {"performed": False}

    def task(self, text: str) -> str:
        s = self.signals
        return (text + (REPORT_HINT if s.wants_report else "") + (FILE_HINT if [f for f in s.wants_files if f in ("csv", "json")] or ("xlsx" in s.wants_files and self.ctx.tools.abilities is None) else "") + self.ctx.work_hint
                + (HAND_OVER if self.choice.path == "fast" and self.choice.may_escalate else "") + (wf.MEMORY_HINT if self.memory is not None else ""))

    def work(self, task: str, content: str, label: str, think: tuple[bool, str | None], steps: int) -> Any:
        res = self.agent("executor", task, content, wf._tools_for("executor", self.memory, self.ctx.shared), label, max_steps=steps, thinking=think[0], effort=think[1], resume=self.convo)
        self.convo, self.answer = res.convo, res.text.strip() or self.answer
        return res

    def begin(self) -> str:
        if self.memory is not None:
            self.recalled = self.before.recalled if self.before else self.memory.at_start(self.job["objective"], self.docs)
        if self.before is not None:
            return (f"Objective: {self.job['objective']}\n\nYour first attempt was not accepted: {self.choice.escalations[-1]['why']}\nStart again from what you know, "
                    "look at what you may have overlooked, and work it out properly.")
        return (self.ctx.shared.evidence + "\n\n" if self.ctx.shared.evidence else "") + f"Objective: {self.job['objective']}" + (f"\n\n{self.recalled}" if self.recalled else "")

    def uncalled(self) -> str:
        if self.ctx.room() < 0.15:
            return "Left out: too little of the run's time and tokens was left for it."
        if self.ctx.tools.desktop is not None and self.ctx.tools.desktop.steps and not self.program["checked"]:
            return "Not called for at this risk. The answer was read on the desktop's screen: its steps and pictures show where."
        return ("Not called for: the risk is low, and a program could check what the answer rests on." if self.program["checked"]
                else "Not called for at this risk. No program could check the answer either: it is the model's own knowledge.")

    # -- fast -------------------------------------------------------------------------------------------
    def fast(self) -> tuple[dict[str, Any], str]:
        sid, t = self.engine.step("analysis", "Answer directly with tools; a program checks the answer."), time.monotonic()
        res = self.work(self.task(FAST_TASK), self.begin(), f"{sid}_analysis", (False, None), 6)
        gave_up = _ESCALATE.match(self.answer) if self.choice.may_escalate else None
        if gave_up is None:
            self.settle(sid, self.task(FAST_TASK), (False, None))
        self.phases[sid] = wf._phase(self.ctx, sid, t, type="analysis", steps=res.steps, tool_calls=len(res.tool_trace), thinking=False)
        if gave_up is not None:
            why = " ".join(gave_up.group(1).split())[:300] or "the agent asked for a closer look"
            self.answer = ""
            return self.body(), "The agent asked for a closer look: " + why
        self.review["why"] = self.uncalled()
        if self.choice.requested == "fast":
            self.review["why"] = "Fast has no second agent."
        problems = self.program["problems"] + (["the agent used up its steps"] if res.stopped == "step_limit" else [])
        return self.finish(), "A program check failed: " + "; ".join(problems[:3]) if problems else ""

    # -- standard ---------------------------------------------------------------------------------------
    def standard(self) -> tuple[dict[str, Any], str]:
        ctx, s = self.ctx, self.signals
        content = self.begin()
        if (s.asks >= 3 or s.documents > 6) and self.before is None:
            self.plan_questions()
            if self.engine.outline:
                content += "\n\nQuestions to settle on the way (a checklist for your work, not the outline of the answer):\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(self.engine.outline, 1))
        think = adaptive.thinking("standard", s, failed=self.before is not None)
        sid, t = self.engine.step("analysis", "Work out the answer with tools; a program checks it."), time.monotonic()
        task = self.task(STANDARD_TASK)
        res = self.work(task, content, f"{sid}_analysis", think, int(settings().get("execution.standard_steps", 12)) + (10 if s.videos or set(s.wants_files) & set(_MAKES) else 0))
        self.settle(sid, task, think)
        self.phases[sid] = wf._phase(ctx, sid, t, type="analysis", steps=res.steps, tool_calls=len(res.tool_trace), thinking=think[0])
        why = self.second_look()
        if why is None:
            self.review["why"] = self.uncalled()
        else:
            self.independent(why, task)
        body = self.finish()
        open_points = self.program["problems"] + list(self.review.get("open") or []) + (["the check by the second agent could not be read"] if self.review.get("unreadable") else [])
        return body, "Still open after Standard: " + "; ".join(open_points[:3]) if open_points else ""

    def plan_questions(self) -> None:
        """A short planner call, without thinking, when a request holds several questions or many documents."""
        t = time.monotonic()
        content = f"Objective: {self.job['objective']}\n\nDocuments available: {reading.describe_for_plan(self.ctx.tools.docs)}"
        req = wf.compile_request(self.ctx.profile, "planner", content, json_schema=OUTLINE_SCHEMA, thinking=False, max_tokens=800, seed=self.ctx.seed, served_model_name=self.model_name,
                                 task_instruction="List the separate questions that must be answered to complete the objective, in order, each in one sentence.")
        try:
            got = json.loads(self.ctx.chat(req, "planner", "plan").content)
            self.engine.outline = got["questions"] if not jsonschema_lite.validate(got, OUTLINE_SCHEMA) else []
        except (AgentError, ValueError, TypeError):
            self.engine.outline = []                        # the agent works from the objective alone
        self.phases["plan"] = wf._phase(self.ctx, "plan", t, type="plan", questions=len(self.engine.outline))

    def second_look(self) -> str | None:
        """Why a second agent has to check this answer. None when nothing calls for it, or when too little is left: then the answer counts as not checked."""
        why = self.called_for()
        if why is not None and self.ctx.room() < 0.15:
            self.review["left_out"] = True
            return None
        return why

    def called_for(self) -> str | None:
        s = self.signals
        if self.engine.rounds:
            return "Correction rounds were asked for."
        if self.choice.independent_required:
            return "The policy asks for it at this risk."
        if s.risk != "low":
            return f"The risk is {s.risk}."
        if self.program["problems"]:
            return "The program checks left points open."
        if self.ctx.tools.desktop is not None and any("asked" in s for s in self.ctx.tools.desktop.steps):
            return "Something was sent or changed on a site."
        if self.before is not None:
            return "A lighter attempt was not accepted."
        if s.complexity >= 3 and not self.program["calculated"]:
            return "The answer rests on reasoning that a program cannot check."
        return None

    def on_the_desktop(self) -> str:
        """For the agent that checks: what really happened on the desktop. It has none itself, so it can change nothing there."""
        desk = self.ctx.tools.desktop
        if desk is None or not desk.steps:
            return ""
        return ("\n\nThe work was done on a desktop that you cannot see. This is the record of its steps, made by a program; check the answer against it, and each value that was entered or read "
                "against the objective and the documents. A step marked NOT DONE did not happen.\n" + wrap_untrusted(desk.record(), "desktop record", 14000))

    def independent(self, why: str, task: str) -> None:
        """A second agent works the answer out for itself. What it finds goes back, and it looks again."""
        ctx = self.ctx
        rounds = 1 if self.engine.rounds is None else int(self.engine.rounds)
        self.sc = sc = wf._Correction(ctx, rounds)
        sid, t = self.engine.step("verification", "A second agent checks the answer independently."), time.monotonic()
        tools = wf._tools_for("verifier", self.memory, ctx.shared)
        content = f"{ctx.shared.evidence}\n\nObjective: {self.job['objective']}\n\nThe answer to check:\n{self.answer[:16000]}{self.on_the_desktop()}{PICTURE_CHECK if self.signals.videos else ''}"
        # a record of steps is compared, not worked out: with no documents to open there is nothing to look up and little to think about
        plain = bool(self.on_the_desktop()) and not self.docs
        res = self.agent("verifier", CHECK_TASK, content, [] if plain else tools, f"{sid}_verification", final_schema=wf.REVIEW_SCHEMA, final_instruction=wf.REVIEW_FINAL, direct=plain,
                         **({"thinking": False} if self.on_the_desktop() and self.signals.risk != "high" else {"effort": "low" if self.signals.risk == "low" else None}))
        found = wf._findings(res)
        self.phases[sid] = wf._phase(ctx, sid, t, type="verification", steps=res.steps, tool_calls=len(res.tool_trace), **({"findings": len(found)} if found is not None else {}))
        entry: dict[str, Any] = {"after": sid, "kind": "verifier", "target": "work", "found": len(found or []), "findings": [wf._say(f) for f in found or []], "rounds": [], "open": [], "resolved": False}
        sc.checks.append(entry)
        still, done, unreadable = found, 0, found is None
        while True:
            stop = sc.why_not(done) if still else None
            ctx.event("verification", "verifier", {"stage": sid, "round": done, "issues": [wf._say(f) for f in still or []],
                                                   "action": "none: the verdict could not be read" if still is None else "none needed" if not still else f"none: {stop}" if stop else f"rework, round {done + 1} of {rounds}"})
            if not still:
                break
            if stop:
                entry["stopped"] = stop
                break
            done += 1
            listing = "\n".join(f"{i}. {wf._say(f)}" for i, f in enumerate(still, 1))
            rework, recheck = f"{sid}r{done}", f"{sid}c{done}"
            if ctx.tools.desktop is not None:
                ctx.tools.desktop.correct()
            kept, files, corrected = (self.answer, self.program), ctx.tools.files_now(), False
            try:
                with sc.charged():
                    t = time.monotonic()
                    fixed = self.work(task, "A second agent checked your answer and found:\n" + listing + "\n\nGo through these points one by one with the tools. Correct what is wrong; where the finding "
                                      "is mistaken, keep what you had. Reply with the complete answer only, as if it were the first, without mentioning this check." + (" Look first at what is really there now. Do not send or save anything a second time unless what was saved is wrong." if ctx.tools.desktop is not None else ""), f"{rework}_rework", (True, "medium"), 8)
                    self.settle(sid, task, (True, "low"), f"{rework}_repair")
                    self.phases[rework] = wf._phase(ctx, rework, t, type="rework", of=sid, round=done, steps=fixed.steps, tool_calls=len(fixed.tool_trace))
                    corrected = not self.program["problems"] and ctx.tools.files_now() != files
                    t = time.monotonic()
                    res = self.agent("verifier", CHECK_TASK, f"The answer was corrected. Check the points you found again, and anything the correction changed. A point is resolved when the new answer agrees with "
                                     f"the documents, or when your finding was mistaken.\n\nThe corrected answer:\n{self.answer[:16000]}{self.on_the_desktop()}", tools, f"{recheck}_recheck", resume=res.convo,
                                     final_schema=wf.REVIEW_SCHEMA, final_instruction=wf.REVIEW_FINAL)
                    again = wf._findings(res)
                    self.phases[recheck] = wf._phase(ctx, recheck, t, type="recheck", of=sid, round=done, steps=res.steps, tool_calls=len(res.tool_trace), **({"findings": len(again)} if again is not None else {}))
            except BudgetExceeded as exc:                   # the correction was not finished: the answer that was checked stands, with its files
                if corrected:                               # it was, and a file with it: answer and file stay together; only the second look is missing
                    entry["rounds"].append({"round": done, "open_before": len(still), "open_after": None, "rework": rework, "recheck": recheck})
                    entry["stopped"] = f"the points were corrected, but there was not enough left to check them again ({exc})"
                    break
                self.answer, self.program = kept
                ctx.tools.put_back(files)
                entry["rounds"].append({"round": done, "open_before": len(still), "open_after": None, "rework": rework, "recheck": recheck})
                entry["stopped"] = f"round {done} did not finish ({exc}); what was found before it counts as open"
                break
            entry["rounds"].append({"round": done, "open_before": len(still), "open_after": None if again is None else len(again), "rework": rework, "recheck": recheck})
            if again is None:
                unreadable = True
                break
            still = again
        entry["open"], entry["resolved"] = [wf._say(f) for f in still or []], not still and not unreadable
        if unreadable:
            entry["unreadable"] = True
        self.review = {"performed": True, "why": why, "found": entry["found"], "open": entry["open"], "unreadable": unreadable}

    # -- the program checks ------------------------------------------------------------------------------
    def settle(self, sid: str, task: str, think: tuple[bool, str | None], label: str = "") -> None:
        """Check the answer by program, and give the agent one chance to mend what the program found."""
        self.program = program_checks(self, self.answer, sid)
        if self.program["problems"] and self.ctx.room() > 0.1:
            kept, before = self.answer, self.program
            self.work(task, REPAIR.format(problems="\n".join(f"- {p}" for p in before["problems"])), label or f"{sid}_analysis_repair", think, 5)
            self.program = program_checks(self, self.answer, sid)
            if len(self.program["problems"]) > len(before["problems"]):
                self.answer, self.program = kept, before

    def body(self) -> dict[str, Any]:
        return {"plan": {"source": f"the {self.choice.path} path", "subtasks": self.engine.steps}, "phases": self.phases, "answer": self.answer,
                "verification": {"passed": False}, "security": {"policy_denials": self.ctx.denials}}

    def finish(self) -> dict[str, Any]:
        body = self.body()
        _, cites, written, file_issues = self.judge(self.answer)
        review, program = self.review, self.program
        passed = program["passed"] and not file_issues and not review.get("open") and not review.get("unreadable") and not review.get("left_out")
        body["verification"] = {"passed": passed, "unknown_citations": cites["unknown"], "citations": cites["documents"], "artifact_issues": file_issues,
                                "artifacts_checked": written["checked"], "note": program["not_covered"], "program": program, "independent": review}
        if self.sc is not None:
            body["self_correction"] = self.sc.record()
            body["verification"]["verifier_findings"] = {"found": review["found"], "open": review["open"], "unreadable": int(review["unreadable"])}
        if self.memory is not None:
            self.notes = [f"[answer]\n{self.answer[:4000]}"]
            if passed or not self.choice.may_escalate:      # a run that goes on keeps its notes at the end
                self.keep_notes(self.answer, passed and program["checked"])
            body["memory"] = self.memory.summary(self.answer)
        return body


def picture_problems(ctx: JobContext) -> list[str]:
    """Pictures were asked for: are there any in the files, and do they come from the documents?"""
    if ctx.tools.abilities is None:
        return []
    found = {n: f for n, f in wf._office_files(ctx).items() if n.lower().endswith((".docx", ".pptx")) and f["opens"]}
    known = any("picture" in m["what"].lower() or "screenshot" in m["what"].lower() or m.get("ability") == "video" for m in ctx.tools.abilities.missing)
    out = [f"{n} has no picture in it, and pictures were asked for" for n, f in found.items() if not f["pictures"] and not known]
    if ctx.shared is not None and not ctx.shared.saved and any(ctx.tools.docs.entry(i).get("kind") == "video" for i in ctx.tools.docs.ids()):
        out += [f"the pictures in {n} were not taken from the documents (save_picture was never used); a stand-in is worse than no picture" for n, f in found.items() if f["pictures"]]
    return out


def program_checks(free: Any, text: str, stage: str) -> dict[str, Any]:
    """validation.validate for a run in progress, recorded as an event."""
    ctx = free.ctx
    shared = ctx.shared
    if not hasattr(shared, "texts"):
        shared.texts = list(wf._docs(ctx.data_dir).values())
    written = wf._written_files_check(ctx)
    signals = getattr(free, "signals", None) or ctx.signals or adaptive.read(free.job["objective"], None)
    issues = written["issues"] + (picture_problems(ctx) if signals.wants_pictures else [])
    files = [a["name"] for a in ctx.tools.list_artifacts()]
    given = [getattr(free, "recalled", "") or ""]
    out = validation.validate(text, cites=free.cited(text), documents=free.docs, shared=shared, doc_texts=shared.texts, objective=free.job["objective"],
                              file_issues=issues, files=files, wanted=[f for f in signals.wants_files if f != "md"], extra=given)
    ctx.event("verification", "program_checks", {"stage": stage, "passed": out["passed"], "issues": out["problems"],
                                                 "checks": [{k: c[k] for k in ("name", "passed", "detail")} for c in out["checks"]]})
    return out
