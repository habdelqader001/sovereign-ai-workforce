"""Deleting a run: what goes, what stays, and the line that says it happened.

Goes: the run's record and its audit events, its folder (documents, files it wrote, model traces), its own container
with every tool it wrote for itself, the upload it was made from when no other run uses it, and what the readers kept of
its documents when no other run has them.
Stays: decisions a person made (approvals), notes in the agent memory (they have a page of their own), and one line
in `job_deletions`: which run, when, by whom, how it had ended, how much was removed, and a hash of the record. The
line holds nothing of what the run was about, so deleting a run really removes its content.

A run that is queued or working is cancelled first, and one that waits for an approver is decided first: neither can be
made to disappear from under the person or the process that is dealing with it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from pathlib import Path
from typing import Any

from .. import db
from ..abilities import own
from ..config import settings
from ..ingest.store import DocumentSet
from ..logging_utils import get_logger, log
from . import workflow

logger = get_logger("removal")
JOB_ID = re.compile(r"^job-\d{8}-\d{6}-[0-9a-f]{6}$")
GONE = ".deleted-"


class InUse(RuntimeError):
    """The run cannot be deleted now. In words for the person who asked."""


def delete_job(job_id: str, actor: str = "operator") -> dict[str, Any]:
    if not JOB_ID.fullmatch(job_id):
        raise KeyError(job_id)
    row = db.one("SELECT * FROM jobs WHERE id=?", [job_id])
    if not row:
        raise KeyError(job_id)
    if row["status"] in ("queued", "running"):
        raise InUse("This run is still working. Cancel it, wait until it has stopped, then delete it.")
    if row["status"] == "awaiting_review" or db.one("SELECT 1 FROM approvals WHERE status='pending' AND (subject=? OR details LIKE ?) LIMIT 1", [job_id, f"%{job_id}%"]):
        raise InUse("This run waits for an approver's decision. Decide it under Approvals, then delete it.")

    events = db.query("SELECT seq, ts, type, actor, payload FROM job_events WHERE job_id=? ORDER BY seq", [job_id])
    digest = hashlib.sha256(json.dumps([dict(row), events], sort_keys=True, default=str).encode("utf-8", "replace")).hexdigest()
    budgets, result = db.loads(row["budgets"], {}) or {}, db.loads(row["result"], {}) or {}
    folder = workflow.job_dir(job_id)
    read = _contents(folder, result)
    files, size = _measure(folder)

    # Out of the way first: if the folder cannot be moved, nothing has been touched yet.
    aside = None
    if os.path.lexists(folder):
        aside = folder.parent / f"{GONE}{job_id}-{uuid.uuid4().hex[:6]}"
        os.rename(folder, aside)
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cut = conn.execute("DELETE FROM jobs WHERE id=? AND status NOT IN ('queued','running','awaiting_review')", [job_id]).rowcount
        if cut != 1:                                          # it was decided, started or deleted meanwhile
            raise InUse("This run changed while it was being deleted. Look at it again.")
        conn.execute("DELETE FROM job_events WHERE job_id=?", [job_id])
        conn.execute("DELETE FROM kv WHERE key=?", [f"job_runner:{job_id}"])
        conn.execute("INSERT INTO job_deletions (job_id, deleted_at, deleted_by, status, created_at, finished_at, model, events, files, bytes, record_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     [job_id, db.now(), actor, row["status"], row["created_at"], row["finished_at"], (result.get("model") or {}).get("model_id"), len(events), files, size, digest])
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        if aside is not None:
            os.rename(aside, folder)
        raise
    finally:
        conn.close()

    left = [] if aside is None or _remove(aside) else ["some files of the run"]
    asked = any(e["type"] == "ability_question" for e in events)              # without a question there never was a container
    if asked and not own.wipe(job_id):                        # tried again when the app starts
        left.append("the container with the tools it wrote")
    upload = _remove_upload(str(budgets.get("documents") or ""))
    _forget_reading(read)
    log(logger, "job_deleted", job=job_id, actor=actor, events=len(events), files=files, upload=upload)
    return {"job_id": job_id, "deleted": True, "events": len(events), "files": files, "bytes": size, "upload_removed": upload, "left": left}


def deletions(limit: int = 200) -> list[dict[str, Any]]:
    return db.query("SELECT job_id, deleted_at, deleted_by, status, created_at, finished_at, model, events, files, bytes, record_sha256 FROM job_deletions ORDER BY id DESC LIMIT ?", [limit])


def finish_removals() -> int:
    """Remove what an interrupted deletion moved aside. Called when the API starts."""
    root, done = settings().var_dir / "jobs", 0
    if root.is_dir():
        for path in root.glob(GONE + "*"):
            done += _remove(path)
    return done


def _measure(folder: Path) -> tuple[int, int]:
    files = size = 0
    for place, _, names in os.walk(folder, followlinks=False):
        for name in names:
            try:
                size += os.lstat(os.path.join(place, name)).st_size
                files += 1
            except OSError:
                continue
    return files, size


def _remove(path: Path) -> bool:
    """Delete a folder without following any link in it. A folder that sandboxed code made read-only is opened first."""
    def again(fn: Any, target: str, _: Any) -> None:
        try:
            parent = os.path.dirname(target)
            os.chmod(parent, os.stat(parent, follow_symlinks=False).st_mode | stat.S_IRWXU)
            if not os.path.islink(target) and os.path.isdir(target):
                os.chmod(target, stat.S_IRWXU)
                shutil.rmtree(target, ignore_errors=True)
            else:
                os.unlink(target)
        except OSError:
            pass
    if path.is_symlink():
        os.unlink(path)
        return True
    shutil.rmtree(path, onerror=again)
    return not os.path.lexists(path)


def _contents(folder: Path, result: dict[str, Any]) -> set[str]:
    """The hashes of the run's documents."""
    out = {str(d.get("sha256") or "") for d in result.get("documents") or [] if isinstance(d, dict)}
    try:
        docs = DocumentSet(folder / "data")
        out |= {str(docs.entry(i).get("sha256") or "") for i in docs.ids()}
    except Exception:                                         # a run that failed early has no list of documents
        pass
    return {h for h in out if re.fullmatch(r"[0-9a-f]{64}", h)}


def _forget_reading(hashes: set[str]) -> None:
    root = settings().var_dir / "ingest-cache"
    for sha in hashes:
        if db.one("SELECT 1 FROM jobs WHERE result LIKE ? LIMIT 1", [f"%{sha}%"]) or db.one("SELECT 1 FROM jobs WHERE status IN ('queued','running') LIMIT 1"):
            continue                                          # another run has this document, or one that is starting may
        for entry in (root / sha[:2]).glob(sha + "-*"):
            _remove(entry)


def _remove_upload(documents: str) -> bool:
    from ..api import uploads
    prefix, _, upload_id = documents.partition("/")
    if prefix != uploads.FOLDER or not upload_id or "/" in upload_id:
        return False                                          # a folder the operator placed under data/ is theirs
    if any(str((db.loads(r["budgets"], {}) or {}).get("documents") or "") == documents for r in db.query("SELECT budgets FROM jobs")):
        return False
    try:
        uploads.discard(upload_id)
        return True
    except Exception:
        return False
