"""Model registry: an explicit state machine with human-only promotion gates.

discovered -> documented -> compatibility_checked -> staged -> benchmarked
           -> awaiting_approval -> approved -> active
with rejection / quarantine from any state. Rolling back the active model withdraws its approval
(active -> awaiting_approval); activating another model merely supersedes it (active -> approved).
Agents and background jobs can never perform a human-only transition.
"""
from __future__ import annotations

import json
from typing import Any

from .. import db
from ..logging_utils import get_logger, log
from ..schemas import MODEL_STATES, ModelPromptProfile

logger = get_logger("registry")

ALLOWED: dict[str, set[str]] = {
    "discovered": {"documented", "rejected", "quarantined"},
    "documented": {"compatibility_checked", "discovered", "rejected", "quarantined"},
    "compatibility_checked": {"staged", "documented", "rejected", "quarantined"},
    "staged": {"benchmarked", "rejected", "quarantined"},
    "benchmarked": {"awaiting_approval", "staged", "rejected", "quarantined"},
    "awaiting_approval": {"approved", "benchmarked", "rejected", "quarantined"},
    "approved": {"active", "awaiting_approval", "rejected", "quarantined"},
    "active": {"approved", "awaiting_approval", "quarantined"},   # superseded | rolled back | quarantined
    "rejected": {"discovered"},
    "quarantined": {"discovered"},
}
# Transitions only a human operator may perform (API/CLI with the approver token).
HUMAN_ONLY: set[tuple[str, str]] = {
    ("compatibility_checked", "staged"),     # staging means downloading / trusting artifacts
    ("awaiting_approval", "approved"),
    ("approved", "active"),
    ("active", "approved"),                  # superseded by another activation
    ("active", "awaiting_approval"),         # rollback withdraws the approval
    ("rejected", "discovered"),
    ("quarantined", "discovered"),
}
REVISION_FROZEN = {"staged", "benchmarked", "awaiting_approval", "approved", "active"}


class TransitionError(RuntimeError):
    pass


def _row(model_id: str) -> dict[str, Any] | None:
    row = db.one("SELECT * FROM models WHERE model_id=?", [model_id])
    if row:
        for col in ("tags", "resources", "runtime", "capabilities", "metadata"):
            row[col] = db.loads(row[col], {} if col != "tags" else [])
    return row


def get(model_id: str) -> dict[str, Any] | None:
    return _row(model_id)


def list_models(states: list[str] | None = None) -> list[dict[str, Any]]:
    rows = db.query("SELECT model_id FROM models ORDER BY model_id")
    out = [_row(r["model_id"]) for r in rows]
    return [m for m in out if m and (not states or m["state"] in states)]


def upsert_discovered(model_id: str, revision: str, provider: str, license_: str | None, role: str,
                      backend: str, size_gb: float, tags: list[str], metadata: dict[str, Any],
                      actor: str = "discovery") -> dict[str, Any]:
    """Record or refresh a candidate. An approved/staged revision is never rewritten in place."""
    existing = _row(model_id)
    ts = db.now()
    if existing is None:
        db.insert("models", {
            "model_id": model_id, "revision": revision, "provider": provider, "license": license_, "role": role,
            "backend": backend, "state": "discovered", "size_gb": size_gb, "tags": tags, "resources": {},
            "runtime": {}, "capabilities": {}, "metadata": metadata, "created_at": ts, "updated_at": ts,
        })
        db.insert("model_transitions", {"model_id": model_id, "from_state": None, "to_state": "discovered",
                                        "actor": actor, "actor_type": "system", "reason": "first seen",
                                        "evidence": {"revision": revision}, "ts": ts})
        return _row(model_id)  # type: ignore[return-value]
    meta = existing["metadata"] | metadata
    if existing["revision"] != revision and existing["state"] in REVISION_FROZEN:
        meta["upstream_revision_available"] = revision
        db.execute("UPDATE models SET metadata=?, updated_at=? WHERE model_id=?", [meta, ts, model_id])
        log(logger, "upstream_revision_changed", model=model_id, pinned=existing["revision"], upstream=revision)
    else:
        db.execute("UPDATE models SET revision=?, provider=?, license=?, backend=?, size_gb=?, tags=?, metadata=?, "
                   "updated_at=? WHERE model_id=?",
                   [revision, provider, license_, backend, size_gb, tags, meta, ts, model_id])
    return _row(model_id)  # type: ignore[return-value]


def update_fields(model_id: str, **fields: Any) -> None:
    allowed = {"resources", "runtime", "capabilities", "metadata", "role", "size_gb", "backend"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    cols = ", ".join(f"{k}=?" for k in sets)
    db.execute(f"UPDATE models SET {cols}, updated_at=? WHERE model_id=?", [*sets.values(), db.now(), model_id])


def transition(model_id: str, to_state: str, actor: str, actor_type: str, reason: str,
               evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    if to_state not in MODEL_STATES:
        raise TransitionError(f"unknown state '{to_state}'")
    row = _row(model_id)
    if not row:
        raise TransitionError(f"{model_id} is not registered")
    frm = row["state"]
    if frm == to_state:
        return row
    if to_state not in ALLOWED.get(frm, set()):
        raise TransitionError(f"{model_id}: '{frm}' -> '{to_state}' is not a permitted transition")
    if (frm, to_state) in HUMAN_ONLY and actor_type != "human":
        raise TransitionError(f"{model_id}: '{frm}' -> '{to_state}' needs a human approver; requested by {actor_type} '{actor}'")
    ts = db.now()
    db.execute("UPDATE models SET state=?, updated_at=? WHERE model_id=?", [to_state, ts, model_id])
    db.insert("model_transitions", {"model_id": model_id, "from_state": frm, "to_state": to_state, "actor": actor,
                                    "actor_type": actor_type, "reason": reason, "evidence": evidence or {}, "ts": ts})
    log(logger, "model_transition", model=model_id, frm=frm, to=to_state, actor=actor, actor_type=actor_type)
    return _row(model_id)  # type: ignore[return-value]


def history(model_id: str) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM model_transitions WHERE model_id=? ORDER BY id", [model_id])
    for r in rows:
        r["evidence"] = db.loads(r["evidence"], {})
    return rows


def activate(model_id: str, actor: str, actor_type: str, reason: str) -> dict[str, Any]:
    """Make an approved model the production model. Human only. Remembers the previous one."""
    if actor_type != "human":
        raise TransitionError("activating a production model needs a human approver")
    row = _row(model_id)
    if not row or row["state"] not in ("approved", "active"):
        raise TransitionError(f"{model_id} must be 'approved' before activation (state: {row['state'] if row else 'missing'})")
    prof = latest_profile(model_id)
    if not prof or prof.profile_status != "approved":
        raise TransitionError(f"{model_id} has no approved prompt profile")
    previous = db.kv_get("active_model")
    if previous and previous != model_id:
        prev_row = _row(previous)
        if prev_row and prev_row["state"] == "active":
            transition(previous, "approved", actor, "human", f"superseded by {model_id}")
        db.kv_set("previous_active_model", previous)
    if row["state"] == "approved":
        transition(model_id, "active", actor, "human", reason)
    db.kv_set("active_model", model_id)
    if db.kv_get("previous_active_model") == model_id:      # re-activated after a rollback: it is not its own predecessor
        db.kv_set("previous_active_model", None)
    return _row(model_id)  # type: ignore[return-value]


def active_model() -> str | None:
    """The production model, or None. The registry row is the authority, not the pointer: a model that
    was quarantined while active stops counting immediately."""
    current = db.kv_get("active_model")
    row = _row(current) if current else None
    return current if row and row["state"] == "active" else None


def previous_model() -> str | None:
    """The production model before the current one, when that is a different model."""
    previous = db.kv_get("previous_active_model")
    return previous if previous and previous != active_model() else None


def last_rollback(model_id: str) -> dict[str, Any] | None:
    """If the model's most recent transition was an operator rollback, say when, by whom and why."""
    row = db.one("SELECT from_state, to_state, actor, reason, ts FROM model_transitions WHERE model_id=? "
                 "ORDER BY id DESC LIMIT 1", [model_id])
    if row and row["from_state"] == "active" and row["to_state"] == "awaiting_approval":
        return {"at": row["ts"], "by": row["actor"], "reason": row["reason"]}
    return None


def rollback(actor: str, actor_type: str, reason: str) -> dict[str, Any]:
    """Take the active model out of production and return to the previous one, if there is one.

    A rollback is a statement of no confidence, so the model rolled back from loses its approval: it
    goes back to 'awaiting_approval' and cannot serve production again until an operator approves and
    activates it. The previously active model becomes active again if it is still 'approved';
    otherwise no model is active and production jobs are refused.
    """
    if actor_type != "human":
        raise TransitionError("rollback needs a human approver")
    current = active_model()
    if not current:
        raise TransitionError("there is no active production model to roll back")
    previous = previous_model()
    target = previous if previous and (_row(previous) or {}).get("state") == "approved" else None
    transition(current, "awaiting_approval", actor, "human", f"rollback: {reason}",
               {"rollback_target": target})
    if target:
        transition(target, "active", actor, "human", f"rollback target: {reason}", {"rolled_back_from": current})
    db.kv_set("active_model", target)
    db.kv_set("previous_active_model", current)
    return {"active_model": target, "rolled_back_from": current, "rolled_back_state": "awaiting_approval"}


# -- approvals ----------------------------------------------------------------
def request_approval(kind: str, subject: str, requested_by: str, details: dict[str, Any]) -> int:
    open_ = db.one("SELECT id FROM approvals WHERE kind=? AND subject=? AND status='pending'", [kind, subject])
    if open_:
        # keep one pending request per subject, but always show the approver the latest evidence
        db.execute("UPDATE approvals SET details=?, requested_at=? WHERE id=?", [details, db.now(), open_["id"]])
        return int(open_["id"])
    return db.insert("approvals", {"kind": kind, "subject": subject, "requested_by": requested_by,
                                   "requested_at": db.now(), "status": "pending", "details": details})


def decide_approval(approval_id: int, approve: bool, decided_by: str, note: str = "") -> dict[str, Any]:
    row = db.one("SELECT * FROM approvals WHERE id=?", [approval_id])
    if not row:
        raise TransitionError("unknown approval")
    if row["status"] != "pending":
        raise TransitionError(f"approval already {row['status']}")
    db.execute("UPDATE approvals SET status=?, decided_by=?, decided_at=?, decision_note=? WHERE id=?",
               ["approved" if approve else "denied", decided_by, db.now(), note, approval_id])
    return db.one("SELECT * FROM approvals WHERE id=?", [approval_id])  # type: ignore[return-value]


def approvals(status: str | None = None) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM approvals" + (" WHERE status=?" if status else "") + " ORDER BY id DESC",
                    [status] if status else [])
    for r in rows:
        r["details"] = db.loads(r["details"], {})
    return rows


# -- prompt profiles (versioned, diffable) ------------------------------------
def save_profile(profile: ModelPromptProfile) -> ModelPromptProfile:
    """Persist as a new version when behaviour-relevant content changed; else update status in place."""
    digest = profile.content_hash()
    last = db.one("SELECT * FROM prompt_profiles WHERE model_id=? ORDER BY profile_version DESC LIMIT 1", [profile.model_id])
    ts = db.now()
    if last and last["profile_sha256"] == digest:
        profile.profile_version = last["profile_version"]
        db.execute("UPDATE prompt_profiles SET status=?, profile=?, validated_at=COALESCE(?, validated_at) WHERE id=?",
                   [profile.profile_status, profile.model_dump_json(), profile.last_verified_at, last["id"]])
        return profile
    profile.profile_version = (last["profile_version"] + 1) if last else 1
    db.insert("prompt_profiles", {
        "model_id": profile.model_id, "model_revision": profile.model_revision,
        "profile_version": profile.profile_version, "status": profile.profile_status,
        "profile": profile.model_dump_json(), "profile_sha256": digest, "created_at": ts,
        "validated_at": profile.last_verified_at,
    })
    return profile


def latest_profile(model_id: str, version: int | None = None) -> ModelPromptProfile | None:
    if version is None:
        row = db.one("SELECT profile FROM prompt_profiles WHERE model_id=? ORDER BY profile_version DESC LIMIT 1", [model_id])
    else:
        row = db.one("SELECT profile FROM prompt_profiles WHERE model_id=? AND profile_version=?", [model_id, version])
    return ModelPromptProfile.model_validate_json(row["profile"]) if row else None


def effective_profile(model_id: str) -> ModelPromptProfile | None:
    """The profile production work uses: the newest validated/approved version, else the newest draft."""
    row = db.one("SELECT profile FROM prompt_profiles WHERE model_id=? AND status IN ('approved','validated') "
                 "ORDER BY profile_version DESC LIMIT 1", [model_id])
    return ModelPromptProfile.model_validate_json(row["profile"]) if row else latest_profile(model_id)


def profile_versions(model_id: str) -> list[dict[str, Any]]:
    return db.query("SELECT profile_version, status, profile_sha256, created_at, validated_at, approved_by, approved_at "
                    "FROM prompt_profiles WHERE model_id=? ORDER BY profile_version", [model_id])


def approve_profile(model_id: str, actor: str, actor_type: str) -> ModelPromptProfile:
    if actor_type != "human":
        raise TransitionError("approving a prompt profile needs a human approver")
    prof = latest_profile(model_id)
    if not prof:
        raise TransitionError("no profile to approve")
    if prof.profile_status not in ("validated", "approved"):
        raise TransitionError(f"profile is '{prof.profile_status}'; only a validated profile can be approved")
    prof.profile_status = "approved"
    db.execute("UPDATE prompt_profiles SET status='approved', profile=?, approved_by=?, approved_at=? "
               "WHERE model_id=? AND profile_version=?",
               [prof.model_dump_json(), actor, db.now(), model_id, prof.profile_version])
    return prof


def approve_model(model_id: str, actor: str, actor_type: str, reason: str) -> dict[str, Any]:
    """Approve a model together with its validated prompt profile, or change nothing at all.

    Every precondition is checked before the first write, so a refused approval can never leave
    the profile approved while the model stays where it was.
    """
    if actor_type != "human":
        raise TransitionError("approving a model needs a human approver")
    row = _row(model_id)
    if not row:
        raise TransitionError(f"{model_id} is not registered")
    if row["state"] not in ("awaiting_approval", "approved"):
        raise TransitionError(f"{model_id} is '{row['state']}'; only a model that is awaiting approval can be approved")
    prof = latest_profile(model_id)
    if not prof or prof.profile_status not in ("validated", "approved"):
        raise TransitionError(f"{model_id}: the prompt profile is '{prof.profile_status if prof else 'missing'}'; "
                              "it must pass validation before the model can be approved")
    if row["state"] == "awaiting_approval":
        transition(model_id, "approved", actor, "human", reason)
    approve_profile(model_id, actor, "human")
    return _row(model_id)  # type: ignore[return-value]


def get_approval(approval_id: int) -> dict[str, Any] | None:
    row = db.one("SELECT * FROM approvals WHERE id=?", [approval_id])
    if row:
        row["details"] = db.loads(row["details"], {})
    return row


def _flatten(value: Any, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(value, dict):
        for k, v in value.items():
            out |= _flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(value, list) and value and all(isinstance(v, (dict, list)) for v in value):
        for i, v in enumerate(value):
            out |= _flatten(v, f"{prefix}[{i}]")
    else:
        out[prefix] = json.dumps(value, sort_keys=True, default=str)
    return out


def profile_differences(pa: ModelPromptProfile, pb: ModelPromptProfile,
                        skip: tuple[str, ...] = ("sources", "provenance")) -> list[dict[str, Any]]:
    """Field-by-field differences between two profiles, leaving out the top-level fields in `skip`."""
    fa = _flatten(pa.model_dump(exclude=set(skip)))
    fb = _flatten(pb.model_dump(exclude=set(skip)))
    changes = []
    for key in sorted(set(fa) | set(fb)):
        if fa.get(key) != fb.get(key):
            changes.append({"field": key, "from": fa.get(key), "to": fb.get(key)})
    return changes


def diff_profiles(model_id: str, a: int, b: int) -> list[dict[str, Any]]:
    pa, pb = latest_profile(model_id, a), latest_profile(model_id, b)
    if not pa or not pb:
        return []
    return profile_differences(pa, pb)


def last_recheck(model_id: str) -> dict[str, Any] | None:
    """Outcome of the most recent re-check of this model's approved profile, if there was one."""
    return db.kv_get(f"profile_recheck:{model_id}")
