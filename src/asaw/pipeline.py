"""End-to-end model onboarding steps, shared by the CLI and the API.

document -> check compatibility -> (approval) stage -> serve for evaluation ->
validate profile -> benchmark -> request approval. Promotion itself lives in the
registry and is human-only.
"""
from __future__ import annotations

from typing import Any

from . import db
from .config import settings
from .cookbooks.extractor import build_profile
from .cookbooks.report import write_cookbook_report
from .cookbooks.sources import SourceCollector
from .inference import resources
from .inference.manager import ModelManager
from .inference.recipe import runtime_from_recipe
from .logging_utils import get_logger, log
from .model_registry import registry

logger = get_logger("pipeline")
GB = 1e9


def _role_for(model_id: str) -> str:
    for c in settings().candidates:
        if c.get("model_id") == model_id:
            return str(c.get("intended_role", "other"))
    return "other"


def document_model(model_id: str, revision: str | None = None, found: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch authoritative sources, build a draft profile, register the model as 'documented'.

    `found`: a source of run settings from outside the trusted lists that an approver chose. It is used only
    where NVIDIA has no recipe, and it stays with the model when the documentation is read again."""
    collector = SourceCollector()
    if found is None:
        kept = (((registry.get(model_id) or {}).get("runtime") or {}).get("pinned_recipe")) or {}
        found = kept if (kept.get("origin") or {}).get("kind") not in (None, "vllm") else None
    bundle = collector.collect(model_id, revision, found)
    if not bundle.revision:
        return {"ok": False, "model_id": model_id, "errors": bundle.errors}
    hub = bundle.hub
    siblings = hub.get("siblings", [])
    needed, left_out = resources.needed_files(siblings)
    size_gb = needed / GB
    card = hub.get("cardData") or {}
    profile = build_profile(bundle, _role_for(model_id))
    gguf = [s for s in siblings if s["rfilename"].endswith(".gguf")]
    if gguf:
        # a GGUF repository holds alternative packings; only one file is ever loaded
        pick = profile.runtime.get("recommended_packing")
        chosen = [s for s in gguf if pick and s["rfilename"].endswith(f"-{pick}.gguf")] or gguf
        size_gb = max((s.get("size") or 0) for s in chosen) / GB
    assessed = _assess(model_id, hub, bool(bundle.recipe))
    row = registry.upsert_discovered(
        model_id, bundle.revision, model_id.split("/")[0], card.get("license_name") or card.get("license"),
        _role_for(model_id), profile.backend, round(size_gb, 2), [t for t in hub.get("tags", []) if ":" not in t][:20],
        {"downloads": hub.get("downloads"), "likes": hub.get("likes"), "gated": hub.get("gated"),
         "last_modified": hub.get("lastModified"), "pipeline_tag": hub.get("pipeline_tag"),
         "publisher_trust": assessed["publisher"]["level"], "assessment": assessed,
         "base_model": bundle.base_model_id, "custom_code": any("custom Python code" in x for x in assessed["review"]),
         "recipe_id": (bundle.recipe or {}).get("id"), "recipes_commit": bundle.recipes_commit,
         "file_count": len(siblings), "download_exclude": left_out},
    )
    frozen = row["state"] in registry.REVISION_FROZEN
    if frozen and row["revision"] != bundle.revision:
        return {"ok": True, "model_id": model_id, "note": "pinned revision kept; upstream moved",
                "pinned": row["revision"], "upstream": bundle.revision}
    previous = registry.latest_profile(model_id)
    if previous and previous.extraction_hash == profile.extraction_hash:
        profile = previous            # sources say the same thing: keep the profile and its test evidence
    else:
        if previous:
            log(logger, "profile_changed_after_refetch", model=model_id, previous_version=previous.profile_version)
        profile = registry.save_profile(profile)   # new draft version; needs validation before tools are allowed
    runtime: dict[str, Any] = {}
    if bundle.recipe and profile.backend == "vllm":
        draft = ((bundle.recipe.get("checkpoint") or {}).get("draft_label"))
        draft_rev = None
        if draft:
            info, _ = collector.fetcher.get_json(f"https://huggingface.co/api/models/{draft}")
            draft_rev = info.get("sha") if isinstance(info, dict) else None
        try:
            spec = runtime_from_recipe(bundle.recipe, model_id, bundle.revision, profile.runtime.get("image_digest"),
                                       bundle.recipes_commit, draft_rev)
            # keep the pinned recipe so the runtime is re-derived from it (plus operator settings) at every start
            runtime = spec.model_dump() | {"pinned_recipe": bundle.recipe, "draft_revision": draft_rev}
        except ValueError as exc:
            log(logger, "runtime_spec_failed", model=model_id, error=str(exc))
    if not frozen:
        registry.update_fields(model_id, runtime=runtime, backend=profile.backend,
                               capabilities={"tools": profile.tool_calling.supported, "reasoning": profile.reasoning.supported,
                                             "modalities": profile.multimodal.get("template_modalities"),
                                             "context": profile.context_limit})
        if row["state"] == "discovered":
            registry.transition(model_id, "documented", "cookbooks", "system",
                                f"{sum(1 for r in bundle.records if r.status in ('fetched', 'cached'))} sources captured",
                                {"profile_version": profile.profile_version})
    report = write_cookbook_report(bundle, profile)
    return {"ok": True, "model_id": model_id, "revision": bundle.revision, "profile_version": profile.profile_version,
            "profile_status": profile.profile_status, "sources": len(bundle.records),
            "unavailable": [r.key for r in bundle.records if r.status == "unavailable"],
            "recipe_note": bundle.recipe_note, "conflicts": [c.field for c in profile.conflicts], "report": str(report), "errors": bundle.errors}


def _assess(model_id: str, hub: dict[str, Any], recipe: bool) -> dict[str, Any]:
    """Who published it, its license, its files and the engine that runs it. When the Hub does not answer, nothing is
    known about the publisher, and that is what a person gets to see."""
    from .discovery import provenance
    from .discovery.hub import Limited, Sources
    try:
        return provenance.assess(Sources(), model_id, hub, recipe)
    except Limited:
        return provenance.assess(None, model_id, hub, recipe)


def check_compatibility(model_id: str) -> dict[str, Any]:
    """Hardware, license and security gate. Moves 'documented' -> 'compatibility_checked' or rejects."""
    cfg = settings()
    row = registry.get(model_id)
    profile = registry.latest_profile(model_id)
    if not row or not profile:
        return {"ok": False, "error": "document the model first"}
    runtime = row["runtime"] or {}
    weights_gb = float(row["size_gb"] or 0) * GB / resources.GIB
    estimate = resources.estimate_fit(weights_gb, runtime.get("gpu_memory_utilization"),
                                      engine_currently_resident_gb=1e6)  # judge against capacity, not current load
    estimate["reasons"] = [r for r in estimate["reasons"] if "free now" not in r]
    estimate["fits"] = not estimate["reasons"]
    issues: list[str] = []
    risks: list[str] = []
    if not estimate["fits"]:
        issues += [f"memory: {r}" for r in estimate["reasons"]]
    if profile.profile_status == "quarantined":
        issues.append("prompt profile is quarantined")
    origin = (runtime.get("pinned_recipe") or {}).get("origin") or {}
    if not runtime:
        risks.append("no verified NVIDIA DGX Spark recipe for this checkpoint and backend; a runtime must be reviewed by hand")
    elif origin:
        risks.append("how to run it comes from %s (%s), not from NVIDIA%s; risk of the source: %s" % (
            origin.get("site"), origin.get("url"), "" if origin.get("on_spark") else ", and was not tested on a DGX Spark", origin.get("level")))
    meta = row["metadata"] or {}
    if meta.get("custom_code"):
        risks.append("repository ships custom Python code (trust_remote_code review needed)")
    if profile.runtime.get("image_trust") in ("community", "unreviewed"):
        risks.append(f"recipe container is not an official image: {profile.runtime.get('image')}")
    assessed = meta.get("assessment") or {}
    issues += assessed.get("blocking") or []
    if meta.get("gated"):
        risks.append("gated repository: needs a Hugging Face token")
    lic = (row["license"] or "").lower()
    if lic not in ("apache-2.0", "mit", "bsd-3-clause"):
        risks.append(f"license '{row['license']}' needs review")
    if assessed:                                              # license, custom code and access are listed above in their own words
        risks += [x for x in assessed.get("review") or [] if not x.startswith(("license ", "no license", "ships custom", "its publisher gives access"))]
    elif meta.get("publisher_trust") != "official":
        risks.append(f"publisher trust tier: {meta.get('publisher_trust')}")
    disk_ok = resources.disk_free_gb() - float(row["size_gb"] or 0) > float(cfg.get("disk.min_free_gb", 100))
    if not disk_ok:
        issues.append("not enough free disk after download")
    result = {"ok": not issues, "issues": issues, "risks": risks, "estimate": estimate,
              "download_gb": row["size_gb"], "needs_download_approval":
                  float(row["size_gb"] or 0) > float(cfg.get("approvals.max_auto_download_gb", 5))}
    registry.update_fields(model_id, resources=result)
    if row["state"] == "documented":
        if issues:
            registry.transition(model_id, "rejected", "compatibility", "system", "; ".join(issues)[:400], result)
        else:
            registry.transition(model_id, "compatibility_checked", "compatibility", "system",
                                f"fits with {estimate['headroom_gb']} GiB headroom; {len(risks)} risk note(s)", result)
    return result


def verify_artifacts(model_id: str) -> dict[str, Any]:
    """Compare what is on disk with the pinned image digest and model revisions."""
    row = registry.get(model_id)
    if not row or not row["runtime"]:
        return {"ok": False, "problems": ["no runtime specification"]}
    mgr = ModelManager()
    spec = mgr.spec_from_row(model_id, row["revision"], row["runtime"])
    pre = mgr.preflight(spec)
    problems = [p for p in pre["problems"] if not p.startswith("memory:") and "port" not in p]
    files = {r["repo"]: resources.snapshot_files(r["repo"], r.get("revision") or None) for r in spec.model_repos}
    return {"ok": not problems, "problems": problems, "image": spec.image, "image_digest": pre["image_digest"],
            "pinned_digest": spec.image_digest, "repos": spec.model_repos,
            "weights_gb": round(mgr.weights_gb(spec), 2),
            "files": {k: [f for f in v if f["bytes"] > 1e6] for k, v in files.items()}}


def stage_model(model_id: str, actor: str, actor_type: str, reason: str) -> dict[str, Any]:
    """Human-approved: mark artifacts as staged once they verify against the pinned hashes."""
    check = verify_artifacts(model_id)
    if not check["ok"]:
        return {"ok": False, **check}
    row = registry.transition(model_id, "staged", actor, actor_type, reason,
                              {"image_digest": check["image_digest"], "repos": check["repos"], "files": check["files"]})
    return {"ok": True, "state": row["state"], **check}


def status_summary() -> dict[str, Any]:
    mgr = ModelManager()
    st = mgr.status()
    st["models"] = [{"model_id": m["model_id"], "state": m["state"], "revision": (m["revision"] or "")[:12],
                     "role": m["role"], "backend": m["backend"], "size_gb": m["size_gb"]} for m in registry.list_models()]
    st["pending_approvals"] = len(registry.approvals("pending"))
    st["jobs_running"] = len(db.query("SELECT id FROM jobs WHERE status IN ('queued','running')"))
    return st
