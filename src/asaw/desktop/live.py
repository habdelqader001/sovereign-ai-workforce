"""The desktop of a run while it runs: what the dashboard can see of it, and the questions that wait for a person.

A question holds the run until it is answered, the run is cancelled, or the time for an answer is over (then the answer is
no). Permissions live in the session and end with the run; nothing here is remembered for another one.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..orchestrator import questions
from .box import option
from .egress import check_site
from .session import Session

ANSWERS = ("once", "site", "deny")
TOPIC = "desktop"


def enabled() -> bool:
    return option("enabled", False) is True


def rules() -> dict[str, Any]:
    return {"enabled": enabled(), "internal_sites": sorted(str(k) for k in (option("internal_sites", {}) or {}))}


def check_request(wanted: Any) -> dict[str, Any] | None:
    """What a run asked for, checked: None, or the sites its desktop may reach. ValueError says what cannot be done."""
    if wanted in (None, False):
        return None
    if not enabled():
        raise ValueError("computer use is switched off on this machine (desktop.enabled in config/settings.yaml)")
    sites = wanted.get("sites") if isinstance(wanted, dict) else [] if wanted is True else None
    if not isinstance(sites, list) or len(sites) > 20 or not all(isinstance(s, str) for s in sites):
        raise ValueError("the sites of a desktop are a list of at most 20 names")
    return {"sites": sorted({check_site(re.sub(r"^https?://", "", s.strip()).split("/")[0]) for s in sites})}


def for_job(ctx: Any, wanted: dict[str, Any], request: str = "") -> Session:
    """The session of a run. Its desktop starts with the first step that needs it."""
    def ask(question: dict[str, Any]) -> str:
        ctx.event("desktop_question", "desktop", question)
        said, by, waited = questions.hold(ctx, TOPIC, question, float(option("decision_wait_s", 900)))
        choice = said or "deny"
        ctx.event("desktop_answer", by, {"step": question["step"], "answer": choice, "waited_s": round(waited, 1)})
        return choice

    return Session(ctx.job_dir / "desktop", ctx.data_dir, wanted.get("sites"), ctx.tools.artifacts, ask=ask,
                   event=lambda kind, payload: ctx.event(kind, "desktop", payload), pictures=str(option("pictures", "asked")), request=request)


def waiting(job_id: str) -> dict[str, Any] | None:
    return questions.waiting(job_id, TOPIC)


def answer(job_id: str, step: int, choice: str, actor: str) -> None:
    if choice not in ANSWERS:
        raise ValueError("a step is allowed once, allowed for this site, or refused")
    questions.answer(job_id, TOPIC, step, choice, actor)


def picture(job_dir: Path, n: int) -> bytes | None:
    path = job_dir / "desktop" / f"{int(n):03d}.png"                  # written by this app, never by the desktop
    return path.read_bytes() if path.is_file() and not path.is_symlink() else None
