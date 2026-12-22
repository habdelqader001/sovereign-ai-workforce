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
from .agent import AgentError, JobContext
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

    def run(self) -> dict[str, Any]:
        ctx, job = self.ctx, self.job
        signals = adaptive.read(job["objective"], ctx.tools.docs)
        signals.desktop = ctx.tools.desktop is not None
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
            light = Light(self, before)
            body, open_points = light.fast() if choice.path == "fast" else light.standard()
            if not open_points or not choice.may_escalate or ctx.room() < 0.3:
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
        return (text + (REPORT_HINT if s.wants_report else "") + (FILE_HINT if [f for f in s.wants_files if f != "md"] else "")
                + (HAND_OVER if self.choice.path == "fast" and self.choice.may_escalate else "") + (wf.MEMORY_HINT if self.memory is not None else ""))

    def work(self, task: str, content: str, label: str, think: tuple[bool, str | None], steps: int) -> Any:
        res = self.agent("executor", task, content, wf._tools_for("executor", self.memory, self.ctx.shared), label, max_steps=steps, thinking=think[0], effort=think[1], resume=self.convo)
        self.convo, self.answer = res.convo, res.text.strip()
        return res

    def begin(self) -> str:
        if self.memory is not None:
            self.recalled = self.before.recalled if self.before else self.memory.at_start(self.job["objective"], self.docs)
        if self.before is not None:
            return (f"Objective: {self.job['objective']}\n\nYour first attempt was not accepted: {self.choice.escalations[-1]['why']}\nStart again from what you know, "
                    "look at what you may have overlooked, and work it out properly.")
        return (self.ctx.shared.evidence + "\n\n" if self.ctx.shared.evidence else "") + f"Objective: {self.job['objective']}" + (f"\n\n{self.recalled}" if self.recalled else "")

    def uncalled(self) -> str:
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
        res = self.work(task, content, f"{sid}_analysis", think, int(settings().get("execution.standard_steps", 12)))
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
        """Why a second agent has to check this answer, or None when nothing calls for it."""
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
        content = f"{ctx.shared.evidence}\n\nObjective: {self.job['objective']}\n\nThe answer to check:\n{self.answer[:16000]}{self.on_the_desktop()}"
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
            with sc.charged():
                t = time.monotonic()
                fixed = self.work(task, "A second agent checked your answer and found:\n" + listing + "\n\nGo through these points one by one with the tools. Correct what is wrong; where the finding "
                                  "is mistaken, keep what you had. Reply with the complete answer only, as if it were the first, without mentioning this check." + (" Look first at what is really there now. Do not send or save anything a second time unless what was saved is wrong." if ctx.tools.desktop is not None else ""), f"{rework}_rework", (True, "medium"), 8)
                self.settle(sid, task, (True, "low"), f"{rework}_repair")
                self.phases[rework] = wf._phase(ctx, rework, t, type="rework", of=sid, round=done, steps=fixed.steps, tool_calls=len(fixed.tool_trace))
                t = time.monotonic()
                res = self.agent("verifier", CHECK_TASK, f"The answer was corrected. Check the points you found again, and anything the correction changed. A point is resolved when the new answer agrees with "
                                 f"the documents, or when your finding was mistaken.\n\nThe corrected answer:\n{self.answer[:16000]}{self.on_the_desktop()}", tools, f"{recheck}_recheck", resume=res.convo,
                                 final_schema=wf.REVIEW_SCHEMA, final_instruction=wf.REVIEW_FINAL)
                again = wf._findings(res)
                self.phases[recheck] = wf._phase(ctx, recheck, t, type="recheck", of=sid, round=done, steps=res.steps, tool_calls=len(res.tool_trace), **({"findings": len(again)} if again is not None else {}))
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
        passed = program["passed"] and not file_issues and not review.get("open") and not review.get("unreadable")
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


def program_checks(free: Any, text: str, stage: str) -> dict[str, Any]:
    """validation.validate for a run in progress, recorded as an event."""
    ctx = free.ctx
    shared = ctx.shared
    if not hasattr(shared, "texts"):
        shared.texts = list(wf._docs(ctx.data_dir).values())
    written = wf._written_files_check(ctx)
    files = [a["name"] for a in ctx.tools.list_artifacts()]
    signals = getattr(free, "signals", None) or adaptive.read(free.job["objective"], None)
    given = [getattr(free, "recalled", "") or ""]
    out = validation.validate(text, cites=free.cited(text), documents=free.docs, shared=shared, doc_texts=shared.texts, objective=free.job["objective"],
                              file_issues=written["issues"], files=files, wanted=[f for f in signals.wants_files if f != "md"], extra=given)
    ctx.event("verification", "program_checks", {"stage": stage, "passed": out["passed"], "issues": out["problems"],
                                                 "checks": [{k: c[k] for k in ("name", "passed", "detail")} for c in out["checks"]]})
    return out
