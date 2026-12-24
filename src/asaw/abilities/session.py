"""What a run does when it lacks an ability.

It is asked about once, in plain words, while the run's clock stands still: add it and go on, finish without it, or stop.
A script that fails because a package is missing leads here too, so nothing depends on the model knowing what exists.
What stays missing is recorded: the answer says so, no second agent is sent after it, and the record is what a developer
needs to add it to the app. A run never changes the app itself.
"""
from __future__ import annotations

import hashlib
import time
from typing import Any, Callable

from ..config import settings
from ..orchestrator import questions
from ..sandbox.tools import EndsRun
from . import setup
from .catalog import CATALOG, for_module
from .own import OwnTools

TOPIC = "ability"
ANSWERS = ("add", "without", "stop")


class Impossible(EndsRun):
    """Nothing useful can be delivered: the run ends here, with the reason."""


class RunAbilities:
    def __init__(self, ctx: Any, stopped: type[BaseException]):
        self.ctx, self.stopped = ctx, stopped
        self.added: list[str] = []
        self.missing: list[dict[str, Any]] = []
        self.written: dict[str, dict[str, Any]] = {}
        self.refused: set[str] = set()
        self.asked = 0
        self.warned = self.unanswered = False
        self.own = OwnTools(ctx.job_id, ctx.tools.sandbox, ctx.tools.workspace, ctx.tools.data_dir)

    # -- asking -------------------------------------------------------------------------------------------
    def ask(self, question: dict[str, Any]) -> str:
        self.asked += 1
        question = question | {"step": self.asked}
        self.ctx.event("ability_question", "orchestrator", {k: v for k, v in question.items() if k != "code"})
        said, by, waited = questions.hold(self.ctx, TOPIC, question, float(settings().get("abilities.decision_wait_s", 1800)))
        if said is None and self.ctx.cancelled():
            raise self.stopped("cancelled by operator")
        said = said or "without"
        self.ctx.event("ability_answer", by, {"step": self.asked, "answer": said, "waited_s": round(waited, 1)})
        if said == "stop":
            raise self.stopped("You stopped the run when it asked about " + (question.get("tool") or "a missing tool") + ".")
        self.unanswered = by == "nobody in time"
        return said

    def need(self, key: str, why: str = "", *, test: Callable[[], str | None] | None = None) -> bool:
        """Is this ability there, after asking for it if it was not? `test` tries it on the real file and says what is wrong."""
        a = CATALOG[key]
        if key in setup.installed():
            return True
        if key in self.refused:
            return False
        ok, reason = setup.can_add()
        if not ok:
            self.refused.add(key)
            self.gap(a.does, reason, ability=key)
            return False
        error = None
        while True:
            said = self.ask({"kind": "add", "key": key, "does": a.does, "tool": a.tool, "source": a.source, "mb": a.mb, "why": why[:300], **({"error": error} if error else {})})
            if said != "add":
                self.refused.add(key)
                self.gap(a.does, "nobody answered in time" if self.unanswered else "you chose to finish without it", ability=key)
                return False
            t = time.monotonic()
            self.ctx.event("ability", "orchestrator", {"action": "adding", "key": key, "tool": a.tool})
            try:
                line = setup.add(key, "operator", self.ctx.cancelled)
                wrong = test() if test else None
                if wrong:
                    setup.remove(key, "the run that added it")
                    self.refused.add(key)
                    self.ctx.event("ability", "orchestrator", {"action": "removed", "key": key, "tool": a.tool, "why": wrong[:300]})
                    self.gap(a.does, f"{a.tool} was added but did not work on this file, so it was removed again ({wrong[:200]})", ability=key)
                    return False
                self.own.renew()
            except setup.AbilityError as exc:
                if self.ctx.cancelled():
                    raise self.stopped("cancelled by operator") from exc
                error = str(exc)
                self.ctx.event("ability", "orchestrator", {"action": "failed", "key": key, "tool": a.tool, "why": error[:300]})
                continue
            finally:
                self.ctx.started += time.monotonic() - t          # a download is not the agents' time either
            self.added.append(key)
            self.ctx.event("ability", "orchestrator", {"action": "added", "key": key, "tool": a.tool, "packages": line.get("packages"), "seconds": round(time.monotonic() - t, 1)})
            return True

    def module(self, name: str) -> tuple[bool, str]:
        """A script asked for a Python module that is not there: (run it again?, what to tell the agent)."""
        key = for_module(name)
        if key == "video":                                      # its modules are not Python packages here: the tools do that work
            there = self.need("video", "A script needs to open a video.")
            return False, (CATALOG["video"].usable if there else "Videos cannot be opened in this run.")
        if key is None:
            return False, f"The package {name} is not in this sandbox and cannot be added. Do without it" + (", or write the part you need with build_tool." if self.may_build() else ".")
        if self.need(key, f"A script of this run needs {name}."):
            return True, ""
        return False, f"{name} is not available in this run. Do without it, and say in the answer what that leaves out."

    # -- what stays undone ---------------------------------------------------------------------------------
    def gap(self, what: str, why: str, **more: Any) -> None:
        entry = {"what": what[:300], "why": why[:500], **more}
        if entry not in self.missing:
            self.missing.append(entry)
            self.ctx.event("ability", "orchestrator", {"action": "missing", **entry})

    def cannot(self, what: str, why: str, everything: bool) -> str:
        """An agent says that something asked for cannot be done here."""
        have = setup.installed()
        ways = [f"request_ability {k}: {a.title}" for k, a in CATALOG.items() if k not in have and k not in self.refused] if setup.can_add()[0] else []
        if self.may_build():
            ways.append("build_tool: write a tool of your own for it")
        if ways and not self.warned:
            self.warned = True
            return ("Not recorded yet. Before giving up, see whether one of these would do it: " + "; ".join(ways)
                    + ". If none would, call cannot_do again with the same words.")
        self.gap(what, why, said_by="agent")
        if everything:
            raise Impossible(f"{what.rstrip('.')}. {why}")
        return "Recorded; the user is told. Do not try again and do not make a stand-in for it. Finish everything else, and say in one sentence of the answer what is missing."

    def limits(self) -> str:
        """For the agent that checks: what is already known to be missing is not a finding."""
        if not self.missing:
            return ""
        return ("\n\nKnown limits of this run, already told to the user. They cannot be mended here, so do not list them as findings:\n"
                + "\n".join(f"- {m['what']}: {m['why']}" for m in self.missing[:8]))

    # -- tools the run writes for itself ---------------------------------------------------------------------
    def may_build(self) -> bool:
        return settings().get("abilities.own_tools", True) is True and "own" not in self.refused and setup.can_add()[0]

    def build(self, name: str, purpose: str, code: str) -> str | None:
        """Put a tool into the run's own container, after asking when it is a new one. A text says why it was not done."""
        if not self.may_build():
            return "This run may not write tools of its own. Do without it, and say in the answer what that leaves out."
        known = name in self.written
        digest = hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()
        if not known:
            said = self.ask({"kind": "own", "tool": name, "why": purpose[:300], "lines": code.count("\n") + 1, "code": code[:30000]})
            if said != "add":
                self.refused.add("own")
                self.gap(purpose, "nobody answered in time" if self.unanswered else "you chose to finish without it")
                return "The user did not allow it. Do without it, and say in the answer what that leaves out."
        self.own.put(name, code)
        self.written[name] = {"name": name, "purpose": purpose[:300], "sha256": digest, "versions": self.written.get(name, {}).get("versions", 0) + 1}
        self.ctx.event("ability", "orchestrator", {"action": "written", "tool": name, "purpose": purpose[:300], "sha256": digest, "version": self.written[name]["versions"]})
        return None

    # -- the record ----------------------------------------------------------------------------------------
    def record(self) -> dict[str, Any]:
        return {"added": [{"key": k, "title": CATALOG[k].title, "tool": CATALOG[k].tool} for k in self.added], "written": list(self.written.values()), "missing": self.missing}

    def close(self) -> None:
        self.own.stop()


def waiting(job_id: str) -> dict[str, Any] | None:
    return questions.waiting(job_id, TOPIC)


def answer(job_id: str, number: int, choice: str, actor: str) -> None:
    if choice not in ANSWERS:
        raise ValueError("the answer is add, without or stop")
    questions.answer(job_id, TOPIC, number, choice, actor)
