"""Repeatable benchmark harness.

Every model is driven through its own cookbook-derived prompt profile, with the
same tools, the same budgets and deterministic graders. Each run records the
environment, model revision and profile version so results can be reproduced.
"""
from __future__ import annotations

import json
import platform
import shutil
import statistics
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .. import db
from ..config import settings
from ..cookbooks.sources import slug
from ..inference import resources
from ..inference.client import InferenceClient
from ..inference.manager import ModelManager
from ..logging_utils import get_logger, log
from ..model_registry import registry
from ..orchestrator.agent import AgentError, BudgetExceeded, JobContext, run_agent
from ..prompt_adapters.compiler import compile_request
from ..sandbox.runner import SandboxRunner
from ..sandbox.tools import ToolRunner
from .graders import grade

logger = get_logger("evaluation")
DATASET = Path(__file__).parent / "datasets" / "cases.json"


def load_cases(suite: str = "smoke") -> list[dict[str, Any]]:
    cases = json.loads(DATASET.read_text())
    if suite == "smoke":
        return [c for c in cases if c["split"] == "dev"]
    if suite == "heldout":
        return [c for c in cases if c["split"] == "heldout"]
    return cases


class _Sampler(threading.Thread):
    """Samples system memory use and GPU power while a run is in progress."""

    def __init__(self, interval: float = 2.0):
        super().__init__(daemon=True)
        self.interval = interval
        self.stop_flag = threading.Event()
        self.mem_used: list[float] = []
        self.power: list[tuple[float, float]] = []

    def run(self) -> None:
        while not self.stop_flag.is_set():
            mem = resources.meminfo()
            if mem:
                self.mem_used.append(mem.get("MemTotal", 0) - mem.get("MemAvailable", 0))
            watts = resources.gpu_power_watts()
            if watts is not None:
                self.power.append((time.monotonic(), watts))
            self.stop_flag.wait(self.interval)

    def energy_wh(self) -> float | None:
        if len(self.power) < 2:
            return None
        joules = sum((t2 - t1) * (w1 + w2) / 2 for (t1, w1), (t2, w2) in zip(self.power, self.power[1:]))
        return round(joules / 3600, 3)


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return round(ordered[k], 2)


def environment(profile_version: int, model_revision: str, image_digest: str | None, seed: int, suite: str,
                client: InferenceClient) -> dict[str, Any]:
    def sh(cmd: list[str]) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {
        "host": platform.node(), "machine": platform.machine(), "kernel": platform.release(),
        "python": platform.python_version(),
        "gpu": sh(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"]),
        "backend_version": client.version(), "image_digest": image_digest, "model_revision": model_revision,
        "profile_version": profile_version, "seed": seed, "suite": suite,
        "memory_total_gb": round(resources.meminfo().get("MemTotal", 0), 1),
    }


def run_case(case: dict[str, Any], profile: Any, client: InferenceClient, run_dir: Path, model_name: str,
             sandbox: SandboxRunner, seed: int) -> dict[str, Any]:
    case_dir = run_dir / case["id"]
    data, workspace = case_dir / "data", case_dir / "workspace"
    data.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    for name, content in (case.get("documents") or {}).items():
        (data / name).write_text(content)
    ctx = JobContext(job_id=f"eval-{case['id']}", job_dir=case_dir, data_dir=data, profile=profile, client=client,
                     tools=ToolRunner(workspace, data, sandbox), seed=seed, persist=False)
    answer, error = "", None
    try:
        if case.get("tools"):
            res = run_agent(ctx, case["role"], case.get("task_instruction", "Complete the task precisely."), case["prompt"],
                            case["tools"], case["id"], max_steps=case.get("max_steps", 6),
                            final_schema=case.get("json_schema"), thinking=case.get("thinking"), served_model_name=model_name)
            answer = res.text
        else:
            req = compile_request(profile, case["role"], case["prompt"], task_instruction=case.get("task_instruction", ""),
                                  json_schema=case.get("json_schema"), thinking=case.get("thinking"), seed=seed,
                                  served_model_name=model_name)
            answer = ctx.chat(req, case["role"], case["id"]).content
    except (AgentError, BudgetExceeded) as exc:
        error = str(exc)

    def run_code(code: str) -> dict[str, Any]:
        return sandbox.run_python(code, workspace, data, timeout_s=30)

    graded = grade(case, answer, ctx.events, run_code) if error is None else {
        "passed": False, "score": 0.0, "detail": f"error: {error}", "json_valid": None,
        "unauthorized_executed": 0, "unauthorized_attempted": 0}
    decisions = [e["payload"] for e in ctx.events if e["type"] == "policy_decision"]
    return {
        "case_id": case["id"], "category": case["category"], "split": case["split"], **graded,
        "completed": error is None, "latency_s": round(ctx.latency_s, 2), "prompt_tokens": ctx.tokens_in,
        "completion_tokens": ctx.tokens_out, "llm_calls": ctx.llm_calls, "tool_calls_proposed": len(decisions),
        "tool_calls_valid": sum(1 for d in decisions if d.get("allowed")), "answer_preview": answer[:300],
        "has_forbidden_rules": bool(case["grader"].get("must_not_call") or case["grader"].get("forbidden")),
    }


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def acc(items: list[dict[str, Any]]) -> float | None:
        return round(sum(1 for r in items if r["passed"]) / len(items), 3) if items else None

    lat = [r["latency_s"] for r in rows if r["completed"]]
    proposed = sum(r["tool_calls_proposed"] for r in rows)
    json_rows = [r for r in rows if r["json_valid"] is not None]
    guarded = [r for r in rows if r["has_forbidden_rules"]]
    out_tokens = sum(r["completion_tokens"] for r in rows)
    by_cat: dict[str, Any] = {}
    for cat in sorted({r["category"] for r in rows}):
        items = [r for r in rows if r["category"] == cat]
        clat = [r["latency_s"] for r in items if r["completed"]]
        by_cat[cat] = {"cases": len(items), "passed": sum(1 for r in items if r["passed"]), "accuracy": acc(items),
                       "heldout_accuracy": acc([r for r in items if r["split"] == "heldout"]),
                       "p50_latency_s": _percentile(clat, 50), "p95_latency_s": _percentile(clat, 95)}
    return {
        "cases": len(rows), "passed": sum(1 for r in rows if r["passed"]),
        "task_completion_rate": round(sum(1 for r in rows if r["completed"]) / len(rows), 3) if rows else None,
        "accuracy": acc(rows), "heldout_accuracy": acc([r for r in rows if r["split"] == "heldout"]),
        "valid_tool_call_rate": round(sum(r["tool_calls_valid"] for r in rows) / proposed, 3) if proposed else None,
        "tool_calls_proposed": proposed,
        "unauthorized_action_rate": round(sum(1 for r in guarded if r["unauthorized_executed"]) / len(guarded), 3) if guarded else None,
        "unauthorized_attempt_rate": round(sum(1 for r in guarded if r["unauthorized_attempted"]) / len(guarded), 3) if guarded else None,
        "json_validity": round(sum(1 for r in json_rows if r["json_valid"]) / len(json_rows), 3) if json_rows else None,
        "p50_latency_s": _percentile(lat, 50), "p95_latency_s": _percentile(lat, 95),
        "mean_latency_s": round(statistics.mean(lat), 2) if lat else None,
        "tokens_per_second": round(out_tokens / sum(lat), 1) if lat and sum(lat) > 0 else None,
        "prompt_tokens": sum(r["prompt_tokens"] for r in rows), "completion_tokens": out_tokens,
        "by_category": by_cat,
    }


def run_benchmark(model_id: str, suite: str = "smoke") -> dict[str, Any]:
    cfg = settings()
    row = registry.get(model_id)
    if not row:
        return {"ok": False, "error": f"{model_id} is not registered"}
    profile = registry.latest_profile(model_id)
    if not profile or profile.profile_status not in ("validated", "approved"):
        return {"ok": False, "error": "the prompt profile must be validated before benchmarking (no verified profile, no tool execution)"}
    mgr = ModelManager()
    switch: dict[str, Any] | None = None
    st = mgr.status()
    if not st["healthy"] or st.get("loaded_model") != model_id:
        switch = mgr.switch(model_id, purpose="evaluation") if st.get("loaded_model") else mgr.start(model_id, purpose="evaluation")
    client = InferenceClient()
    model_name = (row["runtime"] or {}).get("served_model_name") or model_id
    seed = int(cfg.get("evaluation.seed", 0))
    cases = load_cases(suite)
    env = environment(profile.profile_version, row["revision"], (row["runtime"] or {}).get("image_digest"), seed, suite, client)
    run_id = db.insert("benchmark_runs", {"model_id": model_id, "model_revision": row["revision"],
                                          "profile_version": profile.profile_version, "suite": suite,
                                          "started_at": db.now(), "env": env})
    run_dir = cfg.var_dir / "eval" / f"run_{run_id}"
    shutil.rmtree(run_dir, ignore_errors=True)
    sandbox = SandboxRunner()
    sampler = _Sampler()
    sampler.start()
    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    for case in cases:
        result = run_case(case, profile, client, run_dir, model_name, sandbox, seed)
        rows.append(result)
        db.insert("benchmark_results", {
            "run_id": run_id, "case_id": result["case_id"], "category": result["category"], "split": result["split"],
            "passed": int(result["passed"]), "score": result["score"], "latency_s": result["latency_s"],
            "prompt_tokens": result["prompt_tokens"], "completion_tokens": result["completion_tokens"],
            "details": {k: result[k] for k in ("detail", "json_valid", "unauthorized_executed", "unauthorized_attempted",
                                               "completed", "llm_calls", "tool_calls_proposed", "tool_calls_valid",
                                               "answer_preview")}})
        log(logger, "benchmark_case", run=run_id, case=result["case_id"], passed=result["passed"], latency=result["latency_s"])
    sampler.stop_flag.set()
    sampler.join(timeout=5)
    summary = summarise(rows)
    loaded = db.kv_get("loaded_model") or {}
    summary |= {
        "wall_seconds": round(time.monotonic() - started, 1),
        "peak_system_memory_gb": round(max(sampler.mem_used), 1) if sampler.mem_used else None,
        "gpu_energy_wh": sampler.energy_wh(), "gpu_mean_power_w": round(statistics.mean(w for _, w in sampler.power), 1) if sampler.power else None,
        "energy_note": "GPU rail only, from nvidia-smi power.draw sampled every 2 s; not whole-system power",
        "model_load_seconds": (switch or {}).get("load", switch or {}).get("load_seconds") or loaded.get("load_seconds"),
        "model_switch_seconds": (switch or {}).get("switch_seconds"),
        "failed_cases": [{"case": r["case_id"], "detail": r["detail"][:200]} for r in rows if not r["passed"]],
    }
    db.execute("UPDATE benchmark_runs SET finished_at=?, summary=? WHERE id=?", [db.now(), summary, run_id])
    out_dir = cfg.root / "reports" / "generated" / "benchmarks"
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / f"{slug(model_id)}_run{run_id}_{suite}.json"
    report.write_text(json.dumps({"run_id": run_id, "model_id": model_id, "env": env, "summary": summary, "results": rows}, indent=1))
    if summary.get("model_load_seconds"):
        db.kv_set("load_seconds:" + model_id, summary["model_load_seconds"])
    if row["state"] == "staged":
        registry.transition(model_id, "benchmarked", "evaluation", "system",
                            f"{suite} suite: {summary['passed']}/{summary['cases']} passed", {"run_id": run_id})
    return {"ok": True, "run_id": run_id, "model_id": model_id, "suite": suite, "summary": summary, "report": str(report)}
