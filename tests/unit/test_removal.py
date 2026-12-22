"""Deleting a run: everything of it goes, what others need stays, and one line says it happened."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from asaw import db
from asaw.api import uploads
from asaw.config import settings
from asaw.orchestrator import removal, workflow

SECRET = "the takeover of Meridian"


@pytest.fixture
def made(tmp_path, monkeypatch):
    cfg = settings()
    monkeypatch.setattr(type(cfg), "var_dir", property(lambda self: tmp_path / "var"))
    monkeypatch.setattr(type(cfg), "data_dir", property(lambda self: tmp_path / "data"))
    (tmp_path / "data").mkdir()

    def make(status="completed", documents=None, text=b"a,b\n1,2\n"):
        job = workflow.submit_job(SECRET, documents=documents)
        sha = hashlib.sha256(text).hexdigest()
        folder = workflow.job_dir(job)
        (folder / "workspace" / "artifacts").mkdir(parents=True, exist_ok=True)
        (folder / "workspace" / "artifacts" / "report.md").write_text(SECRET)
        cache = tmp_path / "var" / "ingest-cache" / sha[:2] / f"{sha}-csv-v2"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "text.md").write_text(SECRET)
        db.execute("UPDATE jobs SET status=?, result=? WHERE id=?", [status, {"documents": [{"id": "a.csv", "sha256": sha}], "model": {"model_id": "m/x"}}, job])
        db.insert("job_events", {"job_id": job, "seq": 1, "ts": db.now(), "type": "llm_call", "actor": "executor", "payload": {"x": SECRET}})
        return job, folder, cache
    return make


def test_everything_of_a_run_goes_and_one_line_without_content_stays(made):
    job, folder, cache = made()
    out = removal.delete_job(job, "operator")
    assert out["deleted"] and out["events"] == 1 and out["files"] == 1 and out["left"] == []
    assert workflow.get_job(job) is None and not folder.exists() and not cache.exists() and not db.query("SELECT 1 FROM job_events WHERE job_id=?", [job])
    line = removal.deletions()[0]
    assert (line["job_id"], line["deleted_by"], line["status"], line["model"]) == (job, "operator", "completed", "m/x") and len(line["record_sha256"]) == 64
    assert SECRET not in json.dumps(line)
    with pytest.raises(KeyError):
        removal.delete_job(job)


@pytest.mark.parametrize("status, word", [("queued", "Cancel"), ("running", "Cancel"), ("awaiting_review", "Approvals")])
def test_a_run_somebody_is_dealing_with_is_not_deleted(made, status, word):
    job, folder, _ = made(status)
    with pytest.raises(removal.InUse, match=word):
        removal.delete_job(job)
    assert workflow.get_job(job) and folder.exists() and removal.deletions() == []


def test_a_run_a_pending_approval_points_to_stays_and_a_decided_approval_outlives_its_run(made):
    job, _, _ = made()
    db.insert("approvals", {"kind": "model_promotion", "subject": "m/x", "status": "pending", "requested_at": db.now(), "details": {"evidence": job}})
    with pytest.raises(removal.InUse):
        removal.delete_job(job)
    db.execute("UPDATE approvals SET status='approved'")
    removal.delete_job(job)
    assert db.one("SELECT status FROM approvals")["status"] == "approved"


def test_an_upload_and_a_reading_go_only_with_the_last_run_that_uses_them(made):
    up = uploads.create()["upload_id"]
    source = f"{uploads.FOLDER}/{up}"
    (settings().data_dir / source / "a.csv").write_bytes(b"a,b\n1,2\n")
    one, _, cache = made(documents=source)
    two, _, _ = made(documents=source)
    assert removal.delete_job(one)["upload_removed"] is False and (settings().data_dir / source).exists() and cache.exists()
    assert (workflow.job_dir(two) / "data" / "a.csv").exists()
    assert removal.delete_job(two)["upload_removed"] is True and not (settings().data_dir / source).exists() and not cache.exists()


def test_a_folder_the_operator_placed_by_hand_is_never_touched(made):
    mine = settings().data_dir / "mine"
    mine.mkdir()
    (mine / "a.csv").write_text("a\n1\n")
    job, _, _ = made(documents="mine")
    assert removal.delete_job(job)["upload_removed"] is False and (mine / "a.csv").exists()


def test_links_and_locked_folders_a_run_left_do_not_lead_outside(made, tmp_path):
    job, folder, _ = made()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine")
    os.symlink(outside, folder / "workspace" / "out")
    locked = folder / "workspace" / "locked"
    locked.mkdir()
    (locked / "f").write_text("x")
    os.chmod(locked, 0o500)
    assert removal.delete_job(job)["left"] == [] and (outside / "keep.txt").read_text() == "mine"
    assert not [p for p in folder.parent.iterdir()]


def test_what_an_interrupted_deletion_left_is_removed_at_the_next_start(made):
    _, folder, _ = made()
    aside = folder.parent / (removal.GONE + folder.name + "-abc123")
    os.rename(folder, aside)
    assert removal.finish_removals() == 1 and not aside.exists()


def test_a_queued_run_that_was_cancelled_and_deleted_does_not_start(made, monkeypatch):
    job, _, _ = made("queued")
    record = workflow.get_job(job)
    monkeypatch.setattr(workflow, "get_job", lambda *a, **k: record)            # read before it waited for its turn
    monkeypatch.setattr(workflow, "_run", lambda job: pytest.fail("it ran"))
    workflow.cancel_job(job)
    removal.delete_job(job)
    assert workflow.run_job(job)["status"] == "deleted"


def test_the_api_deletes_only_with_the_approver(made, monkeypatch):
    from fastapi.testclient import TestClient

    from asaw.api import app as api
    monkeypatch.setenv("ASAW_API_TOKEN", "test-api-token")
    monkeypatch.setenv("ASAW_APPROVER_TOKEN", "test-approver-token")
    http, key = TestClient(api.app), {"Authorization": "Bearer test-api-token"}
    job, _, _ = made()
    busy, _, _ = made("running")
    yes = key | {"X-Approver-Token": "test-approver-token"}
    assert http.post(f"/api/jobs/{job}/delete", headers=key).status_code == 403 and workflow.get_job(job)
    assert http.post(f"/api/jobs/{job}/delete", headers=yes).json()["deleted"] is True
    assert http.post(f"/api/jobs/{job}/delete", headers=yes).status_code == 404
    assert http.post(f"/api/jobs/{busy}/delete", headers=yes).status_code == 409
    assert http.post("/api/jobs/..%2f..%2fetc/delete", headers=yes).status_code in (404, 405, 422)
    assert [d["job_id"] for d in http.get("/api/deleted-jobs", headers=key).json()["deleted"]] == [job]
