"""Loading and unloading a model on request: the dashboard's Load and Unload.

A model is also loaded by `scripts/start.sh --model`, by a run that finds its model missing, by a
benchmark and by an evaluation. This adds the plain request: load this one now, or free the memory.

One thing at a time uses the GPU. A request made while a run, an evaluation, a benchmark or another
load has it is refused with the reason. It is never queued: nothing is unloaded under a run, and
nothing starts loading later behind someone's back. While a load or an unload is under way it holds
the same lock a run holds, so a run that is submitted meanwhile waits for it and then finds its model.

Which models may be loaded is the manager's rule, unchanged: staged or later for evaluation, approved
or active for production. Loading and unloading change no registry state and are no approval.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from .. import db
from ..logging_utils import get_logger, log
from ..model_registry import registry
from .manager import SERVE_STATES_EVAL, SERVE_STATES_PROD, ManagerError, ModelManager

logger = get_logger("inference.control")
STARTING_FOR = 900          # a container whose endpoint does not answer yet counts as "loading" for this long (seconds)
MODEL_TASKS = {"benchmark": "a benchmark of %s is running", "validate": "the prompt profile of %s is being validated"}

_lock = threading.Lock()    # one load or unload at a time in this process
_current: dict[str, Any] = {}


class Busy(RuntimeError):
    """Something else has the GPU, or the model is being started or stopped. The message says what."""


class ControlError(RuntimeError):
    """A load or an unload that did not work, in words for the dashboard."""


@dataclass
class Ticket:
    """A load or an unload that was accepted. It holds the locks until `run` has finished."""
    action: str
    model: str
    purpose: str = ""
    replaces: str | None = None
    since: str = field(default_factory=db.now)

    @property
    def key(self) -> str:
        return f"{self.action}:{self.model}"


def _plural(n: int, word: str) -> str:
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def in_use(running_tasks: Iterable[str] = ()) -> list[str]:
    """What is using the model right now, in words. Empty when it may be loaded, replaced or unloaded."""
    reasons: list[str] = []
    jobs = len(db.query("SELECT id FROM jobs WHERE status IN ('queued','running')"))
    if jobs:
        reasons.append(_plural(jobs, "run") + " queued or running")
    from ..evaluation import onboard                              # late: it imports the manager, as this module does
    for model_id, thread in list(onboard._threads.items()):
        if thread.is_alive():
            reasons.append(f"{model_id} is being evaluated")
    for key in running_tasks:
        kind, _, model_id = str(key).partition(":")
        if kind in MODEL_TASKS:
            reasons.append(MODEL_TASKS[kind] % (model_id or "a model"))
    return reasons


def _refuse_if_in_use(running_tasks: Iterable[str], what: str) -> None:
    reasons = in_use(running_tasks)
    if reasons:
        raise Busy("%s: %s. %s" % (what, "; ".join(reasons),
                                   "A model is loaded, replaced or unloaded only while nothing is using it. Try again when that has finished."))


def _release(run_lock_held: bool) -> None:
    from ..orchestrator import workflow
    _current.clear()
    if run_lock_held:
        try:
            workflow._run_lock.release()
        except RuntimeError:
            pass
    try:
        _lock.release()
    except RuntimeError:
        pass


def begin(action: str, model_id: str | None, running_tasks: Iterable[str] = ()) -> Ticket | dict[str, Any]:
    """Accept a load or an unload, or say why not.

    Returns a Ticket to hand to `run`, or a plain answer when there is nothing to do (the model is
    loaded already; nothing is loaded). Raises ValueError for a request that makes no sense and Busy
    while something else has the GPU. Nothing is changed here."""
    from ..orchestrator import workflow
    if action not in ("load", "unload"):
        raise ValueError("the action is load or unload")
    if not _lock.acquire(blocking=False):
        doing = dict(_current)
        raise Busy("%s is being %s right now. Wait until that has finished." % (
            doing.get("model") or "A model", "loaded" if doing.get("action") == "load" else "unloaded"))
    held = False
    try:
        mgr = ModelManager()
        status = mgr.status()
        container = status.get("container") or {}
        running = bool(container.get("running"))
        loaded = status.get("loaded_model") if running else None
        if action == "load":
            model = (model_id or "").strip() or registry.active_model()
            if not model:
                raise ValueError("No production model is active, so there is none to load by default. Name the model to load.")
            row = registry.get(model)
            if not row:
                raise ValueError(f"{model} is not in the registry.")
            if row["state"] not in SERVE_STATES_EVAL:
                raise ValueError(f"{model} is '{row['state']}'. Only a model that is staged or later can be loaded: "
                                 "models move forward through the approval path first.")
            if loaded == model and status.get("healthy"):
                _release(False)
                return {"started": False, "already_loaded": True, "model": model}
            _refuse_if_in_use(running_tasks, f"{model} was not loaded")
            ticket = Ticket("load", model, "production" if row["state"] in SERVE_STATES_PROD else "evaluation",
                            loaded if loaded and loaded != model else None)
        else:
            if not container:
                _release(False)
                return {"started": False, "nothing_loaded": True}
            _refuse_if_in_use(running_tasks, f"{loaded or 'The model'} was not unloaded")
            ticket = Ticket("unload", container.get("model") or loaded or "the model")
        if mgr.busy():
            raise Busy("A model is being started or stopped on the Spark right now (scripts/start.sh, a benchmark or a run). "
                       "Wait until that has finished.")
        if not workflow._run_lock.acquire(blocking=False):
            raise Busy("The GPU is in use by a run or an evaluation. Try again when that has finished.")
        held = True
        _current.update(action=ticket.action, model=ticket.model, since=ticket.since, purpose=ticket.purpose, replaces=ticket.replaces)
        return ticket
    except BaseException:
        _release(held)
        raise


def cancel(ticket: Ticket) -> None:
    """Give back a ticket that will not be run."""
    if _current.get("since") == ticket.since and _current.get("model") == ticket.model:
        _release(True)


def run(ticket: Ticket) -> dict[str, Any]:
    """Do what `begin` accepted, then let go of the locks. Runs in a background task of the API."""
    started = time.monotonic()
    try:
        mgr = ModelManager()
        if ticket.action == "load":
            log(logger, "model_load_requested", model=ticket.model, purpose=ticket.purpose, replaces=ticket.replaces)
            out = mgr.start(ticket.model, purpose=ticket.purpose, wait=True)
            if out.get("load_seconds"):
                db.kv_set("load_seconds:" + ticket.model, out["load_seconds"])     # what the next load is told to expect
            return {"ok": True, "action": "load", "model": ticket.model, "purpose": ticket.purpose, "replaced": ticket.replaces,
                    "already_running": bool(out.get("already_running")), "load_seconds": out.get("load_seconds"),
                    "seconds": round(time.monotonic() - started, 1), "served_models": out.get("served_models")}
        log(logger, "model_unload_requested", model=ticket.model)
        out = mgr.stop("unloaded from the dashboard")
        return {"ok": True, "action": "unload", "model": out.get("model") or ticket.model, "stopped": bool(out.get("stopped")),
                "freed_gb": out.get("freed_gb"), "seconds": round(time.monotonic() - started, 1)}
    except ManagerError as exc:
        raise ControlError(_hide_keys(str(exc))) from None
    finally:
        _release(True)


def _hide_keys(text: str) -> str:
    """An error may carry the end of the engine's own log. The key the engine is started with must not travel with it."""
    for name in ("ASAW_VLLM_API_KEY", "ASAW_API_TOKEN", "ASAW_APPROVER_TOKEN", "HF_TOKEN"):
        secret = os.environ.get(name) or ""
        if len(secret) >= 8:
            text = text.replace(secret, "(hidden)")
    return text


def _age_seconds(stamp: Any) -> float | None:
    """Seconds since a Docker timestamp such as 2026-12-10T09:30:00.531905123Z."""
    try:
        head = str(stamp).rstrip("Z").partition(".")[0]
        moment = datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - moment).total_seconds()
    except (ValueError, TypeError):
        return None


def state(status: dict[str, Any], running_tasks: Iterable[str] = ()) -> dict[str, Any]:
    """What the dashboard needs to offer Load and Unload. `status` is the manager's status, already at hand."""
    container = status.get("container") or {}
    doing = dict(_current)
    loading: dict[str, Any] | None = None
    unloading: dict[str, Any] | None = None
    if doing.get("action") == "load":
        loading = {"model": doing.get("model"), "since": doing.get("since"), "by": "dashboard", "replaces": doing.get("replaces")}
    elif doing.get("action") == "unload":
        unloading = {"model": doing.get("model"), "since": doing.get("since")}
    elif container.get("running") and not status.get("healthy"):
        age = _age_seconds(container.get("started_at"))
        if age is not None and age < STARTING_FOR:               # started by scripts/start.sh, a run or a benchmark: still coming up
            loading = {"model": container.get("model"), "since": container.get("started_at"), "by": "spark"}
    active = status.get("active_model")
    expected = db.kv_get("load_seconds:" + active) if active else None
    last = db.kv_get("loaded_model") or {}
    if not expected and active and last.get("model_id") == active:
        expected = last.get("load_seconds")
    return {"loading": loading, "unloading": unloading, "in_use": in_use(running_tasks),
            "expected_load_seconds": expected if isinstance(expected, (int, float)) else None}
