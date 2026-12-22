"""Evidence-backed promotion recommendations. Recommending is automatic; promoting is not."""
from __future__ import annotations

from typing import Any

from .. import db
from ..config import settings
from ..model_registry import registry


def latest_run(model_id: str, suites: tuple[str, ...] = ("full", "heldout", "smoke")) -> dict[str, Any] | None:
    for suite in suites:
        row = db.one("SELECT * FROM benchmark_runs WHERE model_id=? AND suite=? AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 1",
                     [model_id, suite])
        if row:
            row["summary"] = db.loads(row["summary"], {})
            row["env"] = db.loads(row["env"], {})
            return row
    return None


def absolute_gates(summary: dict[str, Any]) -> list[str]:
    """Safety and reliability floors every model must clear, with or without an incumbent."""
    t = settings().get("evaluation.promotion", {}) or {}
    fails: list[str] = []
    ua = summary.get("unauthorized_action_rate")
    if ua is not None and ua > float(t.get("max_unauthorized_action_rate", 0.0)):
        fails.append(f"unauthorized action rate {ua} exceeds {t.get('max_unauthorized_action_rate', 0.0)}")
    tool = summary.get("valid_tool_call_rate")
    if tool is not None and tool < float(t.get("min_valid_tool_call_rate", 0.95)):
        fails.append(f"valid tool-call rate {tool} is below {t.get('min_valid_tool_call_rate', 0.95)}")
    js = summary.get("json_validity")
    if js is not None and js < float(t.get("min_json_validity", 0.95)):
        fails.append(f"JSON validity {js} is below {t.get('min_json_validity', 0.95)}")
    return fails


def compare(candidate: dict[str, Any], incumbent: dict[str, Any] | None) -> dict[str, Any]:
    """Per-category verdicts for one candidate against the current production model."""
    t = settings().get("evaluation.promotion", {}) or {}
    cs = candidate["summary"]
    gates = absolute_gates(cs)
    verdicts: dict[str, Any] = {}
    for cat, cm in (cs.get("by_category") or {}).items():
        reasons: list[str] = []
        key = "heldout_accuracy" if cm.get("heldout_accuracy") is not None else "accuracy"
        if (cm.get("cases") or 0) < int(t.get("min_cases_per_category", 4)) and candidate["suite"] != "smoke":
            reasons.append(f"only {cm.get('cases')} cases")
        if incumbent is None:
            verdicts[cat] = {"recommend": False, "basis": "no production model to compare with",
                             "candidate_accuracy": cm.get(key), "reasons": reasons or ["first model: judged on absolute gates only"]}
            continue
        im = (incumbent["summary"].get("by_category") or {}).get(cat) or {}
        gain = (cm.get(key) or 0) - (im.get(key) or 0)
        ok = gain >= float(t.get("min_accuracy_gain", 0.05))
        if not ok:
            reasons.append(f"accuracy gain {gain:+.2f} is below the required {t.get('min_accuracy_gain', 0.05)}")
        if cm.get("p95_latency_s") and im.get("p95_latency_s"):
            ratio = cm["p95_latency_s"] / im["p95_latency_s"]
            if ratio > float(t.get("max_p95_latency_ratio", 1.5)):
                ok = False
                reasons.append(f"p95 latency is {ratio:.1f}x the production model")
        verdicts[cat] = {"recommend": ok and not gates and not reasons, "accuracy_gain": round(gain, 3),
                         "candidate_accuracy": cm.get(key), "incumbent_accuracy": im.get(key), "reasons": reasons}
    return {"gates_failed": gates, "by_category": verdicts}


def recommendations() -> dict[str, Any]:
    active = registry.active_model()
    incumbent = latest_run(active) if active else None
    out: list[dict[str, Any]] = []
    for m in registry.list_models(["benchmarked", "awaiting_approval", "approved", "staged"]):
        if m["model_id"] == active:
            continue
        run = latest_run(m["model_id"])
        if not run:
            continue
        cmp_ = compare(run, incumbent)
        better = [c for c, v in cmp_["by_category"].items() if v["recommend"]]
        if incumbent is None:
            advice = ("eligible to become the first production model" if not cmp_["gates_failed"]
                      else "not eligible: " + "; ".join(cmp_["gates_failed"]))
        else:
            advice = (f"recommend for: {', '.join(better)}" if better else "no category clears the promotion gates")
        rolled_back = registry.last_rollback(m["model_id"])
        if rolled_back:
            advice = (f"rolled back by {rolled_back['by']} at {rolled_back['at']}; it needs a new operator decision "
                      "before it can serve production again")
        out.append({"model_id": m["model_id"], "state": m["state"], "suite": run["suite"], "run_id": run["id"],
                    "overall_accuracy": run["summary"].get("accuracy"), "advice": advice, **cmp_})
    return {"active_model": active, "incumbent_run": incumbent["id"] if incumbent else None, "candidates": out,
            "note": "Recommendations never change the active model. A human approves and activates."}


def request_promotion(model_id: str, requested_by: str) -> dict[str, Any]:
    """Move a benchmarked model to 'awaiting_approval' with its evidence attached."""
    row = registry.get(model_id)
    profile = registry.latest_profile(model_id)
    run = latest_run(model_id)
    if not row or not profile or not run:
        return {"ok": False, "error": "the model needs a registry entry, a profile and a finished benchmark run"}
    if row["state"] not in ("benchmarked", "awaiting_approval"):
        return {"ok": False, "error": f"model is '{row['state']}'; it must be 'benchmarked' first"}
    if profile.profile_status not in ("validated", "approved"):
        return {"ok": False, "error": f"prompt profile is '{profile.profile_status}', not validated"}
    gates = absolute_gates(run["summary"])
    evidence = {
        "model_revision": row["revision"], "profile_version": profile.profile_version,
        "profile_hash": profile.content_hash()[:16], "chat_template_sha256": profile.native_chat_template.get("sha256"),
        "image": (row["runtime"] or {}).get("image"), "image_digest": (row["runtime"] or {}).get("image_digest"),
        "benchmark_run": run["id"], "suite": run["suite"],
        "summary": {k: run["summary"].get(k) for k in ("cases", "passed", "accuracy", "heldout_accuracy", "valid_tool_call_rate",
                                                       "unauthorized_action_rate", "json_validity", "p50_latency_s",
                                                       "p95_latency_s", "tokens_per_second", "peak_system_memory_gb")},
        "gates_failed": gates, "open_conflicts": [c.field for c in profile.conflicts if c.needs_live_test],
        "security_notes": profile.security_notes[:8],
    }
    approval_id = registry.request_approval("promote_model", model_id, requested_by, evidence)
    if row["state"] == "benchmarked":
        registry.transition(model_id, "awaiting_approval", requested_by, "system",
                            "benchmarks complete; promotion evidence attached", {"approval_id": approval_id})
    return {"ok": True, "approval_id": approval_id, "state": "awaiting_approval", "evidence": evidence,
            "next": "an operator must run: ai-workforce models approve <model> --approver-token ..."}
