"""Authenticated local API and dashboard host.

Every /api route needs the bearer API token. Anything that approves, activates,
rejects or rolls back a model additionally needs the approver token in the
X-Approver-Token header, so a caller holding only the API token (or an agent)
cannot promote a model.
"""
from __future__ import annotations

import base64
import hmac
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi import Path as Path_
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from .. import db, pipeline
from ..abilities import own as own_tools
from ..abilities import session as ability_session
from ..abilities import setup as abilities
from ..agent_memory import store as memory_store
from ..config import settings
from ..desktop import box as desktop_box
from ..desktop import live as desktop_live
from ..desktop import screen as desktop_screen
from ..desktop import setup as desktop_setup
from ..cookbooks.report import profile_markdown
from ..evaluation import recommend
from ..inference import control
from ..ingest import toolbox
from ..logging_utils import get_logger, log
from ..model_registry import registry, router
from ..model_registry.registry import TransitionError
from ..orchestrator import adaptive, removal, workflow
from ..prompt_adapters.compiler import compile_request
from ..sandbox import safefiles
from ..sysadmin import assistant as sysadmin
from ..version import VERSION
from . import uploads

logger = get_logger("api")
STATIC = Path(__file__).resolve().parents[1] / "ui" / "static"
_background: dict[str, dict[str, Any]] = {}


# -- startup: recover stuck jobs; optional scheduled discovery (off unless enabled) --
def _scheduler() -> None:
    from ..discovery.scout import scan
    cfg = settings()
    while True:
        time.sleep(float(cfg.get("discovery.schedule_hours", 24)) * 3600)
        try:
            scan(dry_run=False)
        except Exception as exc:
            log(logger, "scheduled_scan_failed", error=str(exc))


@asynccontextmanager
async def lifespan(_: FastAPI):
    cfg = settings()
    db.connect().close()
    orphaned = workflow.recover_orphaned_jobs()          # only jobs whose runner process is gone
    if orphaned:
        log(logger, "orphaned_jobs_failed", jobs=orphaned)
    removal.finish_removals()
    threading.Thread(target=own_tools.tidy, daemon=True, name="run-containers").start()      # Docker may be slow to answer
    if not db.query("SELECT 1 FROM jobs WHERE status='running' LIMIT 1"):      # no other process is running a job
        stopped = toolbox.leftover_containers()          # parser sandboxes of a job that was cut off
        if stopped:
            log(logger, "leftover_parser_containers_stopped", count=len(stopped))
        desktops = desktop_box.leftovers() + desktop_screen.leftovers()
        if desktops:
            log(logger, "leftover_desktops_stopped", count=desktops)
    if cfg.get("discovery.schedule_enabled", False):
        threading.Thread(target=_scheduler, daemon=True, name="discovery-scheduler").start()
    log(logger, "api_started", host=cfg.get("api.host"), port=cfg.get("api.port"))
    yield


app = FastAPI(title="Sovereign AI Workforce", version=VERSION, docs_url="/api/docs",
              openapi_url="/api/openapi.json", lifespan=lifespan)


def _token(name: str) -> str:
    settings()
    return os.environ.get(name, "")


def require_api(authorization: str | None = Header(default=None)) -> str:
    expected = _token("ASAW_API_TOKEN")
    given = (authorization or "").removeprefix("Bearer ").strip()
    if not expected or not hmac.compare_digest(given, expected):
        raise HTTPException(status_code=401, detail="missing or invalid API token")
    return "api"


def require_approver(x_approver_token: str | None = Header(default=None), _: str = Depends(require_api)) -> str:
    expected = _token("ASAW_APPROVER_TOKEN")
    if not expected or not hmac.compare_digest((x_approver_token or "").strip(), expected):
        raise HTTPException(status_code=403, detail="this action needs the approver token (X-Approver-Token)")
    return "operator"


def _guard(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except TransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _spawn(key: str, fn, *args: Any) -> dict[str, Any]:
    """Run a long action (benchmark, validation, scan) in the background and track it."""
    if _background.get(key, {}).get("status") == "running":
        return {"started": False, "task": key, "status": "already running"}
    _background[key] = {"status": "running", "started_at": db.now()}

    def run() -> None:
        try:
            _background[key] |= {"status": "finished", "result": fn(*args), "finished_at": db.now()}
        except Exception as exc:
            _background[key] |= {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "finished_at": db.now()}
            log(logger, "background_task_failed", task=key, error=str(exc))

    threading.Thread(target=run, daemon=True, name=key).start()
    return {"started": True, "task": key, "status": "running"}


# -- public -------------------------------------------------------------------
@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"ok": True, "service": "asaw-api", "time": db.now()}


@app.get("/", response_class=HTMLResponse)
def dashboard() -> Any:
    index = STATIC / "index.html"
    if index.exists():
        return FileResponse(index, headers={"Cache-Control": "no-store"})
    return HTMLResponse("<h1>Sovereign AI Workforce</h1><p>Dashboard file missing; the API is at /api/docs.</p>")


# -- system -------------------------------------------------------------------
@app.get("/api/system", dependencies=[Depends(require_api)])
def system() -> dict[str, Any]:
    cfg = settings()
    st = pipeline.status_summary()
    mem = st.get("memory", {})
    st["memory_used_gb"] = round(mem.get("MemTotal", 0) - mem.get("MemAvailable", 0), 1)
    st["budgets"] = cfg.get("budgets", {})
    st["memory_policy"] = cfg.get("memory", {})
    st["web_research_enabled"] = bool(cfg.get("web_research.enabled", False))
    st["discovery_schedule_enabled"] = bool(cfg.get("discovery.schedule_enabled", False))
    st["sandbox"] = {"backend": cfg.get("sandbox.backend"), "image": cfg.get("sandbox.image")}
    st["background_tasks"] = {k: {kk: vv for kk, vv in v.items() if kk != "result"} for k, v in _background.items()}
    # What a run can be started with on this server. A dashboard that is newer than the server finds nothing here and
    # does not offer what the server would ignore.
    st["features"] = {"execution_modes": {"modes": list(adaptive.MODES), "default": "auto", **adaptive.rules()},
                      "self_correction": {"max_rounds": workflow.correction_limits()["max_rounds"]},
                      "agent_memory": {"enabled": memory_store.enabled(), "modes": list(memory_store.MODES), "notes": memory_store.counts()},
                      "model_control": {"enabled": True},
                      "desktop": desktop_live.rules(),
                      "system_assistant": {"enabled": True, "session_permission": sysadmin.session_rules()["allowed"], "screen": sysadmin.session_rules()["screen"]},
                      "abilities": {"enabled": abilities.enabled()},
                      "find_model": {"by_need": True},
                      "delete_runs": True}
    st["model_control"] = control.state(st, _running_tasks())     # a load in progress, and what would refuse one now
    return st


@app.get("/api/tasks/{key:path}", dependencies=[Depends(require_api)])
def background_task(key: str) -> dict[str, Any]:
    # the key may contain a model id with a slash, e.g. "benchmark:nvidia/Qwen3.8-27B-NVFP4"
    if key not in _background:
        raise HTTPException(status_code=404, detail="no such background task")
    return _background[key]


# -- models -------------------------------------------------------------------
def _brief(m: dict[str, Any]) -> dict[str, Any]:
    prof = registry.latest_profile(m["model_id"])
    run = recommend.latest_run(m["model_id"])
    return {
        "model_id": m["model_id"], "state": m["state"], "revision": m["revision"], "provider": m["provider"],
        "license": m["license"], "role": m["role"], "backend": m["backend"], "size_gb": m["size_gb"],
        "tags": m["tags"], "metadata": m["metadata"],
        # the profile is the source of truth for the context limit once live validation has filled it in
        "capabilities": (m["capabilities"] or {}) | ({"context": prof.context_limit} if prof else {}),
        "resources": {k: (m["resources"] or {}).get(k) for k in ("ok", "issues", "risks", "needs_download_approval")}
                     | {"estimate": (m["resources"] or {}).get("estimate")},
        "profile": {"version": prof.profile_version, "status": prof.profile_status, "last_verified_at": prof.last_verified_at,
                    "conflicts": len(prof.conflicts), "security_notes": len(prof.security_notes),
                    "recheck": registry.last_recheck(m["model_id"])} if prof else None,
        "benchmark": {"run_id": run["id"], "suite": run["suite"], "finished_at": run["finished_at"],
                      **{k: run["summary"].get(k) for k in ("cases", "passed", "accuracy", "valid_tool_call_rate",
                                                            "unauthorized_action_rate", "json_validity", "p50_latency_s",
                                                            "tokens_per_second")}} if run else None,
        "is_active": registry.active_model() == m["model_id"], "rolled_back": registry.last_rollback(m["model_id"]),
        "updated_at": m["updated_at"],
    }


def _effective_runtime(m: dict[str, Any]) -> dict[str, Any]:
    """The runtime as it would be started now: pins from the registry, network and cache settings from
    the current configuration. Falls back to the stored specification if it cannot be derived."""
    stored = m["runtime"] or {}
    if not stored.get("pinned_recipe"):
        return stored
    try:
        from ..inference.manager import ModelManager
        return stored | ModelManager.spec_from_row(m["model_id"], m["revision"], stored).model_dump()
    except Exception:  # a display helper must never break the model page
        return stored


@app.get("/api/models", dependencies=[Depends(require_api)])
def models() -> dict[str, Any]:
    return {"active_model": registry.active_model(), "previous_active_model": registry.previous_model(),
            "models": [_brief(m) for m in registry.list_models()]}


@app.get("/api/models/detail", dependencies=[Depends(require_api)])
def model_detail(model: str = Query(...)) -> dict[str, Any]:
    m = registry.get(model)
    if not m:
        raise HTTPException(status_code=404, detail="unknown model")
    return _brief(m) | {"runtime": _effective_runtime(m), "history": registry.history(model),
                        "profile_versions": registry.profile_versions(model),
                        "approvals": [a for a in registry.approvals() if a["subject"] == model]}


class ModelRef(BaseModel):
    model: str
    reason: str | None = None
    suite: str | None = "smoke"


@app.post("/api/models/document", dependencies=[Depends(require_api)])
def model_document(ref: ModelRef) -> dict[str, Any]:
    return _spawn(f"document:{ref.model}", pipeline.document_model, ref.model)


@app.post("/api/models/check", dependencies=[Depends(require_api)])
def model_check(ref: ModelRef) -> dict[str, Any]:
    return _guard(pipeline.check_compatibility, ref.model)


@app.post("/api/models/validate", dependencies=[Depends(require_api)])
def model_validate(ref: ModelRef) -> dict[str, Any]:
    from ..prompt_adapters.validation import validate_profile
    return _spawn(f"validate:{ref.model}", validate_profile, ref.model)


@app.post("/api/models/benchmark", dependencies=[Depends(require_api)])
def model_benchmark(ref: ModelRef) -> dict[str, Any]:
    from ..evaluation.harness import run_benchmark
    if ref.suite not in ("smoke", "heldout", "full"):
        raise HTTPException(status_code=400, detail="suite must be smoke, heldout or full")
    return _spawn(f"benchmark:{ref.model}", run_benchmark, ref.model, ref.suite)


@app.post("/api/models/request-approval", dependencies=[Depends(require_api)])
def model_request_approval(ref: ModelRef) -> dict[str, Any]:
    return recommend.request_promotion(ref.model, "api")


# -- loading and unloading a model on request (see inference/control.py) ------------------------------
# Neither is an approval and neither changes the registry: which models may be loaded stays the manager's
# rule. A request is refused, not queued, while a run, an evaluation or a benchmark has the GPU.
class LoadRef(BaseModel):
    model: str | None = None                 # nothing: the active production model


def _running_tasks() -> list[str]:
    return [key for key, task in _background.items() if task.get("status") == "running"]


def _model_control(action: str, model: str | None) -> dict[str, Any]:
    try:
        ticket = control.begin(action, model, _running_tasks())
    except control.Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(ticket, dict):                                # nothing to do: loaded already, or nothing is loaded
        return ticket
    started = _spawn(ticket.key, control.run, ticket)
    if not started.get("started"):
        control.cancel(ticket)
    return started | {"action": ticket.action, "model": ticket.model, "purpose": ticket.purpose, "replaces": ticket.replaces}


@app.post("/api/models/load", dependencies=[Depends(require_api)])
def model_load(ref: LoadRef) -> dict[str, Any]:
    """Load a model that is staged or later; without a name, the active production model. Whatever is loaded is unloaded first."""
    return _model_control("load", ref.model)


@app.post("/api/models/unload", dependencies=[Depends(require_api)])
def model_unload() -> dict[str, Any]:
    """Stop the inference container and free its memory. The next run loads its model again by itself."""
    return _model_control("unload", None)


# -- "Evaluate this model": from a scan result to an approval request (see evaluation/onboard.py) --
class EvaluateRef(BaseModel):
    model: str
    reason: str | None = None
    source: str | None = None        # the recipe source that was chosen, when the model needed a search
    reviewed: bool = False           # the approver has read the review notes about it


class RecipeSearch(BaseModel):
    model: str
    page: str | None = None          # a public page to read as well


@app.post("/api/models/evaluate/prepare", dependencies=[Depends(require_api)])
def model_evaluate_prepare(ref: EvaluateRef) -> dict[str, Any]:
    """Record and check the model (what agents may do on their own) and describe the rest. Downloads nothing."""
    from ..evaluation import onboard
    return _guard(onboard.prepare, ref.model)


@app.post("/api/models/evaluate")
def model_evaluate(ref: EvaluateRef, actor: str = Depends(require_approver)) -> dict[str, Any]:
    """The approver's decision: download, stage, measure and request approval. Approving and activating stay separate."""
    from ..evaluation import onboard
    return _guard(onboard.start, ref.model, actor, ref.reason, ref.source, ref.reviewed)


@app.post("/api/models/evaluate/search")
def model_evaluate_search(ref: RecipeSearch, actor: str = Depends(require_approver)) -> dict[str, Any]:
    """The approver's yes to a search outside the trusted lists, for how to run a model neither NVIDIA nor vLLM
    has a recipe for. Sends out the model's name only. Downloads no weights and no container."""
    from ..evaluation import onboard
    return _guard(onboard.search, ref.model, actor, ref.page or "")


@app.post("/api/models/evaluate/stop", dependencies=[Depends(require_api)])
def model_evaluate_stop(ref: EvaluateRef) -> dict[str, Any]:
    from ..evaluation import onboard
    return {"stopped": onboard.stop(ref.model)}


@app.get("/api/evaluations", dependencies=[Depends(require_api)])
def evaluations() -> list[dict[str, Any]]:
    from ..evaluation import onboard
    return onboard.list_records()


@app.post("/api/models/stage")
def model_stage(ref: ModelRef, actor: str = Depends(require_approver)) -> dict[str, Any]:
    return _guard(pipeline.stage_model, ref.model, actor, "human", ref.reason or "operator approved staging")


@app.post("/api/models/approve")
def model_approve(ref: ModelRef, actor: str = Depends(require_approver)) -> dict[str, Any]:
    row = _guard(registry.approve_model, ref.model, actor, "human", ref.reason or "operator approval")
    for a in registry.approvals("pending"):
        if a["subject"] == ref.model:
            registry.decide_approval(a["id"], True, actor, ref.reason or "")
    return {"model": ref.model, "state": row["state"]}


@app.post("/api/models/activate")
def model_activate(ref: ModelRef, actor: str = Depends(require_approver)) -> dict[str, Any]:
    row = _guard(registry.activate, ref.model, actor, "human", ref.reason or "operator activation")
    return {"model": ref.model, "state": row["state"], "active_model": registry.active_model()}


@app.post("/api/models/reject")
def model_reject(ref: ModelRef, actor: str = Depends(require_approver)) -> dict[str, Any]:
    row = _guard(registry.transition, ref.model, "rejected", actor, "human", ref.reason or "rejected by operator")
    return {"model": ref.model, "state": row["state"]}


@app.post("/api/rollback")
def rollback(ref: ModelRef | None = None, actor: str = Depends(require_approver)) -> dict[str, Any]:
    return _guard(registry.rollback, actor, "human", (ref.reason if ref else None) or "operator rollback")


@app.get("/api/recommendations", dependencies=[Depends(require_api)])
def recommendations() -> dict[str, Any]:
    return recommend.recommendations()


# -- discovery ----------------------------------------------------------------
class ScanRequest(BaseModel):
    dry_run: bool = True
    query: str | None = None


@app.post("/api/discovery/scan", dependencies=[Depends(require_api)])
def discovery_scan(req: ScanRequest) -> dict[str, Any]:
    from ..discovery.scout import scan
    return _spawn("discovery", scan, req.dry_run, req.query)


class AddByNameRequest(BaseModel):
    name: str
    dry_run: bool = True


@app.post("/api/discovery/add", dependencies=[Depends(require_api)])
def discovery_add(req: AddByNameRequest) -> dict[str, Any]:
    """Find a model by its name, whoever published it, and assess every version. Nothing is installed."""
    from ..discovery.engine import lookup, parse_name
    try:
        parse_name(req.name)                                  # a name that cannot be looked up is refused before anything starts
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _spawn("discovery-by-name", lookup, req.name, req.dry_run)


class NeedRequest(BaseModel):
    need: str


@app.post("/api/discovery/recommend", dependencies=[Depends(require_api)])
def discovery_recommend(req: NeedRequest) -> dict[str, Any]:
    """Models that suit a described need. The local model reads the description, which never leaves the Spark. Nothing is installed."""
    from ..discovery import advisor
    try:
        need = advisor.clean(req.need)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    key = "discovery-by-need"
    return _spawn(key, lambda: advisor.recommend(need, step=lambda name: _background[key].update(step=name)))


SCANS_LISTED, LOOKUPS_LISTED = 5, 10


@app.get("/api/discovery/scans", dependencies=[Depends(require_api)])
def discovery_scans() -> list[dict[str, Any]]:
    """The five most recent scans, and with them the ten most recent searches by name or by need."""
    recent = db.query("SELECT id, params FROM discovery_scans ORDER BY id DESC LIMIT 400")
    scans, lookups = [], []
    for r in recent:
        params = db.loads(r["params"], {}) or {}
        (lookups if params.get("by_name") or params.get("by_need") else scans).append(r["id"])
    wanted = scans[:SCANS_LISTED] + lookups[:LOOKUPS_LISTED]
    if not wanted:
        return []
    marks = ",".join("?" for _ in wanted)
    rows = db.query(f"SELECT id, ts, dry_run, params, results FROM discovery_scans WHERE id IN ({marks}) ORDER BY id DESC", wanted)
    for r in rows:
        res = db.loads(r["results"], {})
        params = db.loads(r["params"], {}) or {}
        r["shortlist"] = res.get("shortlist", [])
        r["notes"] = res.get("notes", [])
        if params.get("by_name"):
            r["kind"] = "by_name"
            r["by_name"] = res.get("by_name") or {"query": params.get("query")}
        elif params.get("by_need"):
            r["kind"] = "by_need"
            r["by_need"] = res.get("by_need") or {"query": params.get("query")}
        else:
            r["kind"] = "scan"
        del r["results"], r["params"]
    return rows


# -- cookbooks and profiles ---------------------------------------------------
@app.get("/api/cookbooks", dependencies=[Depends(require_api)])
def cookbook(model: str = Query(...)) -> dict[str, Any]:
    prof = registry.latest_profile(model)
    rows = db.query(
        "SELECT source_key, url, kind, trust, status, source_revision, sha256, bytes, changed, fetched_at, note FROM cookbook_sources "
        "WHERE id IN (SELECT MAX(id) FROM cookbook_sources WHERE model_id=? GROUP BY source_key) ORDER BY id", [model])
    return {"model": model, "sources": rows, "report_markdown": profile_markdown(prof) if prof else None}


@app.get("/api/profiles", dependencies=[Depends(require_api)])
def profile(model: str = Query(...), version: int | None = None) -> dict[str, Any]:
    prof = registry.latest_profile(model, version)
    if not prof:
        raise HTTPException(status_code=404, detail="no profile for this model")
    return {"profile": prof.model_dump(), "versions": registry.profile_versions(model),
            "content_hash": prof.content_hash(), "tools_allowed": prof.tools_allowed()}


@app.get("/api/profiles/diff", dependencies=[Depends(require_api)])
def profile_diff(model: str = Query(...), a: int = 1, b: int = 2) -> dict[str, Any]:
    return {"model": model, "from": a, "to": b, "changes": registry.diff_profiles(model, a, b)}


@app.get("/api/profiles/tests", dependencies=[Depends(require_api)])
def profile_tests(model: str = Query(...)) -> list[dict[str, Any]]:
    rows = db.query("SELECT id, profile_version, test_name, passed, score, details, request, response, runtime_version, ts "
                    "FROM profile_tests WHERE model_id=? ORDER BY id DESC LIMIT 60", [model])
    for r in rows:
        for col in ("details", "request", "response"):
            r[col] = db.loads(r[col], None)
    return rows


@app.get("/api/profiles/prompt", dependencies=[Depends(require_api)])
def profile_prompt(model: str = Query(...), role: str = "executor") -> dict[str, Any]:
    prof = registry.effective_profile(model)
    if not prof:
        raise HTTPException(status_code=404, detail="no profile for this model")
    req = compile_request(prof, role, "<task content>", task_instruction="<task instruction>")
    return {"model": model, "role": role, "profile_version": prof.profile_version, "mode": req.mode,
            "messages": req.messages, "params": req.params, "notes": req.notes, "guidance": prof.system_prompt_guidance}


# -- jobs ---------------------------------------------------------------------
class JobRequest(BaseModel):
    objective: str = ""
    example: str | None = None
    documents: str | None = None
    require_review: bool = False
    evaluation_model: str | None = None      # synthetic examples only; see workflow.submit_job
    execution_mode: str = "auto"             # how much planning, thinking and AI checking: auto, fast, standard or deep
    self_correction: int | None = None       # rounds a check may send the work back; 0 = off, left out = the path decides
    memory: str = "off"                      # the agent memory: off, read, or read_write
    desktop: dict[str, Any] | bool | None = None   # computer use: {"sites": ["erp.example.com"]}; left out = no desktop


@app.get("/api/jobs", dependencies=[Depends(require_api)])
def jobs() -> dict[str, Any]:
    return {"jobs": workflow.list_jobs(), "examples": {k: v["objective"] for k, v in workflow.EXAMPLES.items()}}


@app.post("/api/jobs", dependencies=[Depends(require_api)])
def job_submit(req: JobRequest) -> dict[str, Any]:
    if not req.objective and not req.example:
        raise HTTPException(status_code=400, detail="give an objective or an example name")
    job_id = _guard(workflow.submit_job, req.objective, req.example, req.documents, req.require_review, req.evaluation_model,
                    req.self_correction, req.memory, req.execution_mode, req.desktop)
    workflow.start_job_thread(job_id)
    return {"job_id": job_id, "status": "queued"}


# -- agent memory: the notes agents keep between runs (see asaw.agent_memory) ------------------
# Every change made here is by the person at the dashboard and is written to the memory's log as "operator".
class NoteIn(BaseModel):
    text: str
    topic: str = ""


class NoteChange(BaseModel):
    text: str | None = None
    topic: str | None = None
    status: str | None = None                # "active" (also: release a note that was held back) or "disabled"


def _memory(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except memory_store.NoteRefused as exc:
        raise HTTPException(status_code=409 if exc.code == "duplicate" else 400,
                            detail="The note was not saved: " + str(exc) + ".") from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such note") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _memory_facts() -> dict[str, Any]:
    lim = memory_store.limits()
    return {"enabled": lim["enabled"], "counts": memory_store.counts(), "modes": list(memory_store.MODES),
            "limits": {k: lim[k] for k in ("max_notes", "max_note_chars", "recall_at_start", "recall_limit", "max_recalls_per_run",
                                           "max_writes_per_run", "review_agent_notes")} | {"min_note_chars": memory_store.MIN_CHARS,
                                                                                          "max_topic_chars": memory_store.MAX_TOPIC}}


@app.get("/api/memory", dependencies=[Depends(require_api)])
def memory_notes(status: str | None = None, limit: int = Query(default=500, ge=1, le=2000), offset: int = Query(default=0, ge=0)) -> dict[str, Any]:
    return _memory_facts() | {"notes": _memory(memory_store.list_notes, status, limit, offset)}


@app.post("/api/memory", dependencies=[Depends(require_api)])
def memory_add(note: NoteIn) -> dict[str, Any]:
    return _memory(memory_store.add, note.text, note.topic)


@app.get("/api/memory/recall", dependencies=[Depends(require_api)])
def memory_recall(q: str = Query(min_length=1, max_length=4000), limit: int = Query(default=8, ge=1, le=50)) -> dict[str, Any]:
    """What a run would be given for this text: the same search the agents use. Looking here does not count as a use."""
    return {"query": q, "words": list(dict.fromkeys(memory_store.words(q)))[:60], "notes": memory_store.recall(q, limit)}


@app.get("/api/memory/log", dependencies=[Depends(require_api)])
def memory_log(limit: int = Query(default=200, ge=1, le=1000), note: int | None = None) -> list[dict[str, Any]]:
    return memory_store.log(limit, note)


@app.get("/api/memory/{note_id}", dependencies=[Depends(require_api)])
def memory_note(note_id: int) -> dict[str, Any]:
    note = memory_store.get(note_id)
    if not note:
        raise HTTPException(status_code=404, detail="no such note")
    return note | {"log": memory_store.log(100, note_id)}


@app.post("/api/memory/{note_id}", dependencies=[Depends(require_api)])
def memory_change(note_id: int, change: NoteChange) -> dict[str, Any]:
    """Edit a note, or enable or disable it. Enabling a note that was held back releases it to the runs."""
    if change.text is None and change.topic is None and change.status is None:
        raise HTTPException(status_code=400, detail="give a text, a topic or a status to change")
    if change.status is not None and change.status not in (memory_store.ACTIVE, memory_store.DISABLED):
        raise HTTPException(status_code=400, detail="a note can be set to active or disabled")
    note = None
    if change.text is not None or change.topic is not None:
        note = _memory(memory_store.edit, note_id, change.text, change.topic)
    if change.status is not None:
        note = _memory(memory_store.set_status, note_id, change.status)
    return note


@app.post("/api/memory/{note_id}/delete", dependencies=[Depends(require_api)])
def memory_delete(note_id: int) -> dict[str, Any]:
    return _memory(memory_store.delete, note_id)


# -- the AI System Assistant (see asaw/sysadmin) -----------------------------------
# The production model diagnoses and maintains this Spark. Read-only checks run by themselves; a command that
# changes anything runs only after an approver's confirmation (and the account's password when it uses sudo).
class AssistantMessage(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    conversation: str | None = Field(default=None, max_length=40, pattern=r"^c[0-9a-f]{12}$")
    screen: bool | None = None               # may it use the Spark's screen in this conversation; left out = as it was


class CommandDecision(BaseModel):
    password: str | None = Field(default=None, max_length=1000)
    note: str = Field(default="", max_length=1000)
    scope: str = Field(default="once", pattern="^(once|session|full)$")      # full: full control for this session, where the screen is used


def _assistant(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such conversation or command") from exc
    except sysadmin.Unavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


ACTION_ID = r"^a[0-9a-f]{12}$"


@app.get("/api/assistant", dependencies=[Depends(require_api)])
def assistant_status() -> dict[str, Any]:
    return sysadmin.assistant().status()


@app.post("/api/assistant/messages", dependencies=[Depends(require_api)])
def assistant_say(msg: AssistantMessage) -> dict[str, Any]:
    return _assistant(sysadmin.assistant().say, msg.text, msg.conversation, msg.screen)


@app.get("/api/assistant/log", dependencies=[Depends(require_api)])
def assistant_log(limit: int = Query(default=200, ge=1, le=2000)) -> list[dict[str, Any]]:
    return sysadmin.assistant().log(limit)


@app.get("/api/assistant/conversations/{cid}", dependencies=[Depends(require_api)])
def assistant_conversation(cid: str = Path_(pattern=r"^c[0-9a-f]{12}$")) -> dict[str, Any]:
    return _assistant(sysadmin.assistant().conversation, cid)


@app.post("/api/assistant/conversations/{cid}/stop", dependencies=[Depends(require_api)])
def assistant_stop(cid: str = Path_(pattern=r"^c[0-9a-f]{12}$")) -> dict[str, Any]:
    return _assistant(sysadmin.assistant().stop, cid)


@app.post("/api/assistant/conversations/{cid}/revoke", dependencies=[Depends(require_api)])
def assistant_revoke(cid: str = Path_(pattern=r"^c[0-9a-f]{12}$")) -> dict[str, Any]:
    """Take back the permission for routine changes. Less may happen afterwards, so it needs no approver."""
    return _assistant(sysadmin.assistant().revoke, cid)


@app.post("/api/assistant/conversations", dependencies=[Depends(require_api)])
def assistant_begin() -> dict[str, Any]:
    return _assistant(sysadmin.assistant().begin)


class ScreenSwitch(BaseModel):
    on: bool


@app.post("/api/assistant/conversations/{cid}/screen", dependencies=[Depends(require_api)])
def assistant_screen(switch: ScreenSwitch, cid: str = Path_(pattern=r"^c[0-9a-f]{12}$")) -> dict[str, Any]:
    """Let the assistant use the Spark's screen in this conversation, or stop it. Every step that changes something is still asked about."""
    return _assistant(sysadmin.assistant().set_screen, cid, switch.on)


@app.post("/api/assistant/conversations/{cid}/full-control")
def assistant_full_control(cid: str = Path_(pattern=r"^c[0-9a-f]{12}$"), actor: str = Depends(require_approver)) -> dict[str, Any]:
    """An approver lets the assistant work on the screen without asking, for a limited time. Serious steps are asked about all the same."""
    return _assistant(sysadmin.assistant().set_screen, cid, True, actor, True)


@app.get("/api/assistant/conversations/{cid}/screen", dependencies=[Depends(require_api)])
def assistant_screen_picture(cid: str = Path_(pattern=r"^c[0-9a-f]{12}$"), step: int | None = Query(default=None, ge=1, le=9999)) -> dict[str, Any]:
    """The screen after a step, or as it is now, as a data: address."""
    data = _assistant(sysadmin.assistant().picture, cid, step)
    return {"picture": "data:image/png;base64," + base64.b64encode(data).decode("ascii") if data else None}


@app.post("/api/assistant/screen/setup")
def assistant_screen_setup(actor: str = Depends(require_approver)) -> dict[str, Any]:
    """Build the container with the screen's controller on this machine. It downloads about 500 MB, so an approver starts it."""
    return _assistant(desktop_setup.start, actor)


@app.post("/api/assistant/conversations/{cid}/delete", dependencies=[Depends(require_api)])
def assistant_forget(cid: str = Path_(pattern=r"^c[0-9a-f]{12}$")) -> dict[str, Any]:
    return _assistant(sysadmin.assistant().forget, cid)


@app.post("/api/assistant/commands/{action_id}/run")
def assistant_run(decision: CommandDecision, action_id: str = Path_(pattern=ACTION_ID), actor: str = Depends(require_approver)) -> dict[str, Any]:
    """The approver's yes to one command the assistant proposed. The password, when sudo needs it, is used for
    this command only and is not stored or logged."""
    return _assistant(sysadmin.assistant().decide, action_id, True, decision.password, decision.note, actor, decision.scope)


@app.post("/api/assistant/commands/{action_id}/decline", dependencies=[Depends(require_api)])
def assistant_decline(decision: CommandDecision, action_id: str = Path_(pattern=ACTION_ID)) -> dict[str, Any]:
    return _assistant(sysadmin.assistant().decide, action_id, False, None, decision.note, "operator")


# -- documents uploaded from the dashboard (see uploads.py) ---------------------
def _upload(fn, *args: Any) -> Any:
    try:
        return fn(*args)
    except uploads.UploadError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


def _reading() -> dict[str, Any]:
    """What this Spark can read of a document: the parsers the sandbox finds, and a model that can see."""
    facts = toolbox.probe()
    sees = None
    try:
        sees = next((m["model_id"] for m in router.candidates() if "image" in (m["profile"].multimodal.get("validated") or [])), None)
    except Exception as exc:                                   # the registry being empty or busy must not hide the limits
        log(logger, "vision_lookup_failed", error=str(exc))
    return {"isolation": facts.get("isolation"), "pdf": facts.get("pdf"), "office": facts.get("office"), "imaging": facts.get("imaging"),
            "ocr": facts.get("ocr"), "vision_model": sees, "problem": facts.get("error")}


@app.get("/api/uploads", dependencies=[Depends(require_api)])
def upload_limits() -> dict[str, Any]:
    return {"enabled": True, "version": 2, "limits": uploads.limits(), "storage": _upload(uploads.storage),
            "folder": uploads.FOLDER, "reading": _reading()}


@app.post("/api/uploads", dependencies=[Depends(require_api)])
def upload_create() -> dict[str, Any]:
    return _upload(uploads.create)


@app.get("/api/uploads/{upload_id}", dependencies=[Depends(require_api)])
def upload_get(upload_id: str) -> dict[str, Any]:
    return _upload(uploads.describe, upload_id)


async def _part(request: Request) -> bytes:
    """The raw body of one upload request. It is read up to the limit for one request and not a byte further."""
    cap = uploads.limits()["max_request_bytes"]
    too_big = HTTPException(status_code=413, detail=f"one request may carry at most {cap // (1024 * 1024)} MB; larger files are sent in parts")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > cap:
        raise too_big
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            raise too_big
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/uploads/{upload_id}/files", dependencies=[Depends(require_api)])
async def upload_file(upload_id: str, request: Request, name: str = Query(min_length=1, max_length=1000),
                      size: int | None = Query(default=None, ge=0)) -> dict[str, Any]:
    """A file as the raw request body, or the first part of one: `size` is then its full length and the rest
    follows through .../files/{name}/parts. `name` may be a path inside a folder that is being uploaded."""
    data = await _part(request)
    return await run_in_threadpool(_upload, uploads.begin, upload_id, name, data, size)


@app.post("/api/uploads/{upload_id}/files/{stored}/parts", dependencies=[Depends(require_api)])
async def upload_part(upload_id: str, stored: str, request: Request, offset: int = Query(ge=0), size: int = Query(ge=0),
                      name: str = Query(default="", max_length=1000)) -> dict[str, Any]:
    """The next part of a file that is arriving. It must start exactly where the last one ended."""
    data = await _part(request)
    return await run_in_threadpool(_upload, uploads.add_part, upload_id, stored, data, offset, size, name)


@app.get("/api/uploads/{upload_id}/files/{stored}", dependencies=[Depends(require_api)])
def upload_progress(upload_id: str, stored: str) -> dict[str, Any]:
    return _upload(uploads.progress, upload_id, stored)


@app.post("/api/uploads/{upload_id}/discard", dependencies=[Depends(require_api)])
def upload_discard(upload_id: str) -> dict[str, Any]:
    return _upload(uploads.discard, upload_id)


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_api)])
def job_get(job_id: str, events: bool = True) -> dict[str, Any]:
    job = workflow.get_job(job_id, events=events)
    if not job:
        raise HTTPException(status_code=404, detail="unknown job")
    return job


@app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_api)])
def job_cancel(job_id: str) -> dict[str, Any]:
    return workflow.cancel_job(job_id)


@app.post("/api/jobs/{job_id}/delete")
def job_delete(job_id: str = Path_(pattern=r"^job-\d{8}-\d{6}-[0-9a-f]{6}$"), actor: str = Depends(require_approver)) -> dict[str, Any]:
    """Remove a run for good. It takes an approver, because a run's audit trail goes with it; one line stays."""
    try:
        return removal.delete_job(job_id, actor)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="unknown job") from exc
    except removal.InUse as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


JOB_ID = r"^job-\d{8}-\d{6}-[0-9a-f]{6}$"


class DesktopAnswer(BaseModel):
    step: int
    answer: str = "once"                     # once, or site: this site for the rest of the run


@app.get("/api/jobs/{job_id}/desktop", dependencies=[Depends(require_api)])
def job_desktop(job_id: str = Path_(pattern=JOB_ID)) -> dict[str, Any]:
    """The steps of a run's desktop so far, and the question that waits for a person."""
    steps = db.query("SELECT ts, payload FROM job_events WHERE job_id=? AND type='desktop_step' ORDER BY seq", [job_id])
    return {"waiting": desktop_live.waiting(job_id), "steps": [db.loads(s["payload"], {}) | {"at": s["ts"]} for s in steps]}


@app.get("/api/jobs/{job_id}/desktop/{step}", dependencies=[Depends(require_api)])
def job_desktop_picture(job_id: str = Path_(pattern=JOB_ID), step: int = Path_(ge=1, le=999)) -> dict[str, str]:
    """The screen after a step, as a data: address: the page's policy allows no other kind of picture."""
    data = desktop_live.picture(workflow.job_dir(job_id), step)
    if data is None:
        raise HTTPException(status_code=404, detail="no picture of this step")
    return {"picture": "data:image/png;base64," + base64.b64encode(data).decode("ascii")}


@app.post("/api/jobs/{job_id}/desktop/allow")
def job_desktop_allow(req: DesktopAnswer, job_id: str = Path_(pattern=JOB_ID), actor: str = Depends(require_approver)) -> dict[str, Any]:
    if req.answer not in ("once", "site"):
        raise HTTPException(status_code=400, detail="a step is allowed once or for this site")
    return _desktop_answer(job_id, req.step, req.answer, actor)


@app.post("/api/jobs/{job_id}/desktop/refuse", dependencies=[Depends(require_api)])
def job_desktop_refuse(req: DesktopAnswer, job_id: str = Path_(pattern=JOB_ID)) -> dict[str, Any]:
    return _desktop_answer(job_id, req.step, "deny", "operator")


def _desktop_answer(job_id: str, step: int, answer: str, actor: str) -> dict[str, Any]:
    try:
        desktop_live.answer(job_id, step, answer, actor)
    except KeyError as exc:
        raise HTTPException(status_code=409, detail="this step no longer waits for an answer") from exc
    return {"ok": True}


# -- abilities: tools the sandbox lacks, added when a run needs one (see asaw.abilities) ----------
class AbilityAnswer(BaseModel):
    step: int
    answer: str = "add"                      # add; or without: finish without it; or stop the run


@app.get("/api/abilities", dependencies=[Depends(require_api)])
def ability_list() -> dict[str, Any]:
    return abilities.status()


@app.post("/api/abilities/{key}/{action}")
def ability_change(key: str = Path_(pattern=r"^[a-z]{2,20}$"), action: str = Path_(pattern=r"^(add|remove)$"), actor: str = Depends(require_approver)) -> dict[str, Any]:
    try:
        return abilities.start(action, key, actor)
    except abilities.AbilityError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}/ability", dependencies=[Depends(require_api)])
def job_ability(job_id: str = Path_(pattern=JOB_ID)) -> dict[str, Any]:
    """The question about a missing tool that waits for a person, and what is being added now."""
    row = db.one("SELECT payload FROM job_events WHERE job_id=? AND type='ability' ORDER BY seq DESC LIMIT 1", [job_id])
    last = db.loads(row["payload"], {}) if row else {}
    return {"waiting": ability_session.waiting(job_id), "adding": last if last.get("action") == "adding" else None}


@app.post("/api/jobs/{job_id}/ability/add")
def job_ability_add(req: AbilityAnswer, job_id: str = Path_(pattern=JOB_ID), actor: str = Depends(require_approver)) -> dict[str, Any]:
    return _ability_answer(job_id, req.step, "add", actor)


@app.post("/api/jobs/{job_id}/ability/refuse", dependencies=[Depends(require_api)])
def job_ability_refuse(req: AbilityAnswer, job_id: str = Path_(pattern=JOB_ID)) -> dict[str, Any]:
    if req.answer not in ("without", "stop"):
        raise HTTPException(status_code=400, detail="the answer is without or stop")
    return _ability_answer(job_id, req.step, req.answer, "operator")


def _ability_answer(job_id: str, step: int, answer: str, actor: str) -> dict[str, Any]:
    try:
        ability_session.answer(job_id, step, answer, actor)
    except KeyError as exc:
        raise HTTPException(status_code=409, detail="this question no longer waits for an answer") from exc
    return {"ok": True}


@app.get("/api/deleted-jobs", dependencies=[Depends(require_api)])
def deleted_jobs(limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
    return {"deleted": removal.deletions(limit)}


@app.get("/api/jobs/{job_id}/artifacts/{name}", dependencies=[Depends(require_api)])
def job_artifact(job_id: str, name: str, download: bool = False) -> Any:
    # The artifacts folder is written by sandboxed code, which can put a link there or swap the folder for one.
    # Only a regular file directly inside the real folder is served.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", job_id):
        raise HTTPException(status_code=404, detail="unknown job")
    try:
        data = safefiles.read_bytes(workflow.job_dir(job_id) / "workspace" / "artifacts", name, 200 << 20 if download else safefiles.MAX_READ_BYTES)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="no such artifact") from exc
    except safefiles.UnsafePath as exc:
        raise HTTPException(status_code=400, detail="invalid artifact name") from exc
    if download:                             # the file as it is; the browser saves it and never shows it
        plain = re.sub(r"[^A-Za-z0-9 ._-]", "_", name)[:120]
        return Response(data, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{plain}"', "X-Content-Type-Options": "nosniff"})
    return PlainTextResponse(data.decode("utf-8", errors="replace"))


# -- benchmarks and approvals -------------------------------------------------
@app.get("/api/benchmarks", dependencies=[Depends(require_api)])
def benchmarks() -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM benchmark_runs ORDER BY id DESC LIMIT 20")
    for r in rows:
        r["env"] = db.loads(r["env"], {})
        r["summary"] = db.loads(r["summary"], {})
    return rows


@app.get("/api/benchmarks/{run_id}", dependencies=[Depends(require_api)])
def benchmark_results(run_id: int) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM benchmark_results WHERE run_id=? ORDER BY id", [run_id])
    for r in rows:
        r["details"] = db.loads(r["details"], {})
    return rows


@app.get("/api/approvals", dependencies=[Depends(require_api)])
def approvals(status: str | None = None) -> list[dict[str, Any]]:
    return registry.approvals(status)


class Decision(BaseModel):
    approve: bool
    note: str = ""


@app.post("/api/approvals/{approval_id}/decide")
def approval_decide(approval_id: int, decision: Decision, actor: str = Depends(require_approver)) -> dict[str, Any]:
    pending = registry.get_approval(approval_id)
    if not pending:
        raise HTTPException(status_code=404, detail="unknown approval")
    if pending["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"approval already {pending['status']}")
    # Do the state change first: if the registry refuses it, the request stays pending and nothing is half-done.
    if pending["kind"] == "promote_model" and decision.approve:
        _guard(registry.approve_model, pending["subject"], actor, "human", decision.note or "approved via the approval queue")
    elif pending["kind"] == "promote_model":
        current = registry.get(pending["subject"])
        if current and current["state"] == "awaiting_approval":
            _guard(registry.transition, pending["subject"], "benchmarked", actor, "human", decision.note or "promotion declined")
    row = _guard(registry.decide_approval, approval_id, decision.approve, actor, decision.note)
    if row["kind"] == "job_review":
        db.execute("UPDATE jobs SET status=? WHERE id=? AND status='awaiting_review'",
                   ["completed" if decision.approve else "rejected_in_review", row["subject"]])
    return row
