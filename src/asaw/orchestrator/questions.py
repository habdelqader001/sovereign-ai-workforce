"""A question a run puts to a person, and the wait for the answer.

One question per run and topic at a time. It holds the run until it is answered, the run is cancelled, or the time for an
answer is over. A person's time is never charged to the run's budget.
"""
from __future__ import annotations

import threading
import time
from typing import Any

_lock = threading.Lock()
_waiting: dict[tuple[str, str], dict[str, Any]] = {}


def hold(ctx: Any, topic: str, question: dict[str, Any], wait_s: float) -> tuple[str | None, str, float]:
    """(the answer or None, who gave it, seconds waited)."""
    entry = {"question": question | {"since": time.time()}, "event": threading.Event(), "answer": None, "by": None}
    key = (ctx.job_id, topic)
    with _lock:
        _waiting[key] = entry
    started, by = time.monotonic(), ""
    try:
        while not entry["event"].wait(0.5):
            if ctx.cancelled():
                break
            if time.monotonic() - started > wait_s:
                by = "nobody in time"
                break
    finally:
        with _lock:
            _waiting.pop(key, None)
        waited = time.monotonic() - started
        ctx.started += waited
        ctx.waited += waited
    return entry["answer"], entry["by"] or by or "operator", waited


def waiting(job_id: str, topic: str) -> dict[str, Any] | None:
    with _lock:
        entry = _waiting.get((job_id, topic))
        return dict(entry["question"]) if entry and entry["answer"] is None else None


def anything(job_id: str) -> bool:
    with _lock:
        return any(k[0] == job_id and e["answer"] is None for k, e in _waiting.items())


def answer(job_id: str, topic: str, number: int, choice: str, actor: str) -> None:
    """KeyError when this question no longer waits."""
    with _lock:
        entry = _waiting.get((job_id, topic))
        if entry is None or entry["answer"] is not None or entry["question"].get("step") != number:
            raise KeyError(job_id)
        entry["answer"], entry["by"] = choice, actor
    entry["event"].set()
