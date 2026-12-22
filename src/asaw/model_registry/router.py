"""Explainable runtime router. It can only ever return an approved model, and only while an
operator-activated production model exists.

Scoring uses measured benchmark results per task category (quality, tool-call
reliability, latency) plus the cost of switching models on a single device.
With no benchmark data the router says so and falls back to the active model.
"""
from __future__ import annotations

from typing import Any

from .. import db
from ..inference.manager import ModelManager
from . import registry

ROLE_CATEGORY = {
    "planner": "reasoning", "extractor": "extraction", "executor": "tool_use",
    "verifier": "reasoning", "writer": "structured_output", "assistant": "reasoning",
}
WEIGHTS = {"quality": 0.55, "tool_reliability": 0.20, "latency": 0.10, "switch_cost": 0.15}


class NoApprovedModel(RuntimeError):
    pass


def _latest_metrics(model_id: str) -> dict[str, Any]:
    row = db.one("SELECT summary FROM benchmark_runs WHERE model_id=? AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1", [model_id])
    return db.loads(row["summary"], {}) if row else {}


def candidates() -> list[dict[str, Any]]:
    """Models a production job may use. Production is only "on" while an operator-activated model
    exists; other approved models are then eligible beside it. After a rollback to nothing, or before
    the first activation, the pool is empty whatever else is approved."""
    if not registry.active_model():
        return []
    out = []
    for m in registry.list_models(["approved", "active"]):
        prof = registry.effective_profile(m["model_id"])
        if prof and prof.profile_status in ("validated", "approved"):
            out.append(m | {"profile": prof})
    return out


def why_empty() -> str:
    waiting = [m["model_id"] for m in registry.list_models(["approved"])]
    if waiting:
        return ("no production model is active; an operator must activate an approved model before jobs can run "
                f"(approved, not active: {', '.join(waiting)})")
    return ("no approved model with a validated prompt profile is available; "
            "an operator must approve and activate one before jobs can run")


def route(role: str, needs_tools: bool = False, needs_vision: bool = False, category: str | None = None) -> dict[str, Any]:
    category = category or ROLE_CATEGORY.get(role, "reasoning")
    mgr = ModelManager()
    status = mgr.status()
    loaded = status.get("loaded_model") if status.get("healthy") else None
    pool = candidates()
    if not pool:
        raise NoApprovedModel(why_empty())
    scored = []
    for m in pool:
        prof = m["profile"]
        reasons: list[str] = []
        if needs_tools and not prof.tools_allowed():
            continue
        if needs_vision and "image" not in (prof.multimodal.get("validated") or []):
            continue
        metrics = _latest_metrics(m["model_id"])
        cat = (metrics.get("by_category") or {}).get(category) or {}
        quality = cat.get("accuracy")
        tool_rel = metrics.get("valid_tool_call_rate")
        p50 = cat.get("p50_latency_s") or metrics.get("p50_latency_s")
        score = 0.0
        if quality is None:
            reasons.append(f"no benchmark data for '{category}' yet")
            score += WEIGHTS["quality"] * 0.5
        else:
            score += WEIGHTS["quality"] * float(quality)
            reasons.append(f"{category} accuracy {quality:.2f}")
        if tool_rel is not None:
            score += WEIGHTS["tool_reliability"] * float(tool_rel)
            reasons.append(f"valid tool-call rate {tool_rel:.2f}")
        else:
            score += WEIGHTS["tool_reliability"] * 0.5
        if p50:
            score += WEIGHTS["latency"] * (1.0 / (1.0 + float(p50) / 30.0))
            reasons.append(f"p50 latency {p50:.1f}s")
        if m["model_id"] == loaded:
            score += WEIGHTS["switch_cost"]
            reasons.append("already loaded (no switch cost)")
        else:
            load = (db.kv_get("load_seconds:" + m["model_id"]) or 0)
            reasons.append(f"needs a model switch (~{load or 'unknown'}s load)")
        if m["state"] == "active":
            score += 0.02
            reasons.append("current production model")
        scored.append({"model_id": m["model_id"], "score": round(score, 4), "reasons": reasons,
                       "state": m["state"], "profile_version": prof.profile_version})
    if not scored:
        raise NoApprovedModel(f"no approved model satisfies this step (tools={needs_tools}, vision={needs_vision})")
    scored.sort(key=lambda s: s["score"], reverse=True)
    best = scored[0]
    assert best["state"] in ("approved", "active"), "router must never select an unapproved model"
    return {"model_id": best["model_id"], "category": category, "role": role, "score": best["score"],
            "explanation": "; ".join(best["reasons"]), "switch_required": best["model_id"] != loaded,
            "alternatives": scored[1:4], "profile_version": best["profile_version"]}
