"""'Evaluate this model': the chain from a scan result to an approval request.

The registry, its state machine and the API are real; the network, Docker, the downloads, the GPU and
the benchmark are stand-ins that record what they were asked to do.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

MODEL = "nvidia/Candidate-9B-NVFP4"
PROD = "nvidia/Prod-27B-NVFP4"


class FakeManager:
    """The model manager: which model is loaded, and every load, switch and stop."""

    loaded: str | None = PROD
    calls: list = []
    images: dict = {}

    def spec_from_row(self, model_id, revision, runtime):
        return SimpleNamespace(image=runtime["image"], image_digest=runtime.get("image_digest"),
                               model_repos=[{"repo": model_id, "revision": revision}])

    def image_digest(self, image):
        return FakeManager.images.get(image)

    def status(self):
        return {"healthy": FakeManager.loaded is not None, "loaded_model": FakeManager.loaded}

    def switch(self, model_id, purpose="evaluation"):
        FakeManager.calls.append(("switch", model_id, purpose))
        FakeManager.loaded = model_id
        return {}

    def start(self, model_id, purpose="evaluation", wait=True):
        FakeManager.calls.append(("start", model_id, purpose))
        FakeManager.loaded = model_id
        return {}

    def stop(self, reason=""):
        FakeManager.calls.append(("stop", reason))
        FakeManager.loaded = None
        return {}


@pytest.fixture
def chain(monkeypatch):
    from asaw import pipeline
    from asaw.evaluation import harness, onboard, recommend
    from asaw.inference import manager, resources
    from asaw.model_registry import registry
    from asaw.prompt_adapters import validation

    FakeManager.loaded, FakeManager.calls, FakeManager.images = PROD, [], {}
    cached: dict = {}
    seen = {"downloads": [], "benchmarks": 0, "lock_held_in_benchmark": None, "validate": {"ok": True}, "risks": []}

    def document(model_id, revision=None):
        registry.upsert_discovered(model_id, "abc123" * 6 + "abcd", "nvidia", "apache-2.0", "planner", "vllm", 9.5, [], {"publisher_trust": "official"})
        registry.update_fields(model_id, runtime={"image": "nvcr.io/nvidia/vllm:26.10", "image_digest": "sha256:" + "1" * 64})
        registry.transition(model_id, "documented", "cookbooks", "system", "sources captured")
        return {"ok": True, "sources": 7, "profile_version": 1}

    def check(model_id):
        registry.update_fields(model_id, resources={"issues": [], "risks": list(seen["risks"]), "estimate": {"fits": True}})
        registry.transition(model_id, "compatibility_checked", "compatibility", "system", "fits")
        return {"ok": True, "issues": [], "risks": seen["risks"], "estimate": {"fits": True}}

    def stream(model_id, stop, rec, cmd, env, what, progress=None):
        seen["downloads"].append(cmd)
        if cmd[0] == "docker":
            FakeManager.images["nvcr.io/nvidia/vllm:26.10"] = "sha256:" + "1" * 64
        else:
            cached[cmd[2]] = cmd[4] if len(cmd) > 4 else "x"
        if (onboard.settings().root / "slow-download").exists():
            for _ in range(200):
                if stop.is_set():
                    raise onboard.Stopped()
                time.sleep(0.01)

    def benchmark(model_id, suite="smoke"):
        from asaw.orchestrator import workflow
        seen["benchmarks"] += 1
        seen["lock_held_in_benchmark"] = workflow._run_lock.locked()
        seen["loaded_in_benchmark"] = FakeManager.loaded
        registry.transition(model_id, "benchmarked", "evaluation", "system", "smoke 9/10")
        return {"ok": True, "run_id": 4, "summary": {"cases": 10, "passed": 9, "accuracy": 0.9, "tokens_per_second": 31.0}}

    def promote(model_id, requested_by):
        registry.transition(model_id, "awaiting_approval", requested_by, "system", "evidence attached")
        return {"ok": True, "approval_id": 12}

    monkeypatch.setattr(pipeline, "document_model", document)
    monkeypatch.setattr(pipeline, "check_compatibility", check)
    monkeypatch.setattr(pipeline, "verify_artifacts", lambda m: {"ok": True, "problems": [], "image_digest": "sha256:" + "1" * 64, "repos": [], "files": {}})
    monkeypatch.setattr(manager, "ModelManager", FakeManager)
    monkeypatch.setattr(resources, "cached_revision", lambda repo: cached.get(repo))
    monkeypatch.setattr(resources, "disk_free_gb", lambda path=None: 3400.0)
    monkeypatch.setattr(onboard, "_stream", stream)
    monkeypatch.setattr(validation, "validate_profile", lambda m: dict(seen["validate"]))
    monkeypatch.setattr(registry, "latest_profile", lambda m: SimpleNamespace(profile_status="validated" if seen["validate"].get("ok") else "draft", profile_version=2))
    monkeypatch.setattr(registry, "active_model", lambda: PROD)
    monkeypatch.setattr(harness, "run_benchmark", benchmark)
    monkeypatch.setattr(recommend, "request_promotion", promote)
    yield SimpleNamespace(onboard=onboard, registry=registry, seen=seen)
    for t in list(onboard._threads.values()):
        t.join(5)
    onboard._threads.clear()


def wait(onboard, model, phases, tries=500):
    for _ in range(tries):
        rec = onboard.get(model)
        if rec and rec["phase"] in phases:
            return rec
        time.sleep(0.01)
    raise AssertionError("still %s" % (onboard.get(model) or {}).get("phase"))


def test_looking_records_and_checks_but_downloads_nothing(chain):
    rec = chain.onboard.prepare(MODEL)
    assert rec["phase"] == "preparing"
    rec = wait(chain.onboard, MODEL, ("prepared", "blocked", "failed"))
    assert rec["phase"] == "prepared", rec
    assert [s["status"] for s in rec["steps"][:2]] == ["done", "done"]
    assert all(s["status"] == "pending" for s in rec["steps"][2:])
    f = rec["facts"]
    assert f["download_needed"] and not f["image"]["present"] and f["repos"] == [{"repo": MODEL, "revision": "abc123" * 6 + "abcd", "present": False}]
    assert (f["loaded_model"], f["active_model"]) == (PROD, PROD)
    assert chain.seen["downloads"] == []
    assert chain.registry.get(MODEL)["state"] == "compatibility_checked", "a check is all an agent may do on its own"
    with pytest.raises(ValueError):
        chain.onboard.prepare("not a model id")


def test_the_approvers_decision_takes_it_to_the_approval_request_and_puts_production_back(chain):
    chain.onboard.prepare(MODEL)
    wait(chain.onboard, MODEL, ("prepared",))
    chain.onboard.start(MODEL, "operator", "worth a look")
    rec = wait(chain.onboard, MODEL, ("done", "failed"))
    assert rec["phase"] == "done", rec
    assert [s["status"] for s in rec["steps"]] == ["done"] * 10
    assert [c[0] for c in chain.seen["downloads"]] == ["docker", chain.seen["downloads"][1][0]]
    assert chain.seen["downloads"][0][-1].endswith("@sha256:" + "1" * 64), "the image is pulled by its pinned digest"
    assert chain.seen["downloads"][1][1:] == ["download", MODEL, "--revision", "abc123" * 6 + "abcd"]
    history = chain.registry.history(MODEL)
    staged = [h for h in history if h["to_state"] == "staged"][0]
    assert (staged["actor"], staged["actor_type"]) == ("operator", "human"), "staging is the approver's decision"
    assert "worth a look" in staged["reason"]
    assert chain.registry.get(MODEL)["state"] == "awaiting_approval", "approving and activating stay with a person"
    assert chain.seen["lock_held_in_benchmark"] is True and chain.seen["loaded_in_benchmark"] == MODEL
    assert FakeManager.calls == [("switch", MODEL, "evaluation"), ("switch", PROD, "production")]
    assert FakeManager.loaded == PROD
    from asaw.orchestrator import workflow
    assert not workflow._run_lock.locked()
    assert rec["facts"]["approval_id"] == 12 and rec["facts"]["benchmark"]["passed"] == 9


def test_nothing_starts_without_a_fresh_look(chain):
    with pytest.raises(ValueError):
        chain.onboard.start(MODEL, "operator")
    chain.onboard.prepare(MODEL)
    rec = wait(chain.onboard, MODEL, ("prepared",))
    rec["prepared_at"] = time.time() - chain.onboard.PREPARED_FOR - 1
    chain.onboard._save(rec)
    with pytest.raises(ValueError, match="half an hour"):
        chain.onboard.start(MODEL, "operator")
    assert chain.seen["downloads"] == []


def test_a_model_without_a_recipe_or_with_issues_is_not_offered(chain, monkeypatch):
    from asaw import pipeline
    real = pipeline.document_model

    def no_recipe(model_id, revision=None):
        out = real(model_id, revision)
        chain.registry.update_fields(model_id, runtime={})
        return out

    monkeypatch.setattr(pipeline, "document_model", no_recipe)
    chain.onboard.prepare(MODEL)
    rec = wait(chain.onboard, MODEL, ("prepared", "blocked", "failed", "no_recipe"))
    assert rec["phase"] == "no_recipe", "the approver is asked whether to search elsewhere: see test_found_recipes"
    with pytest.raises(ValueError):
        chain.onboard.start(MODEL, "operator")


def test_a_failure_while_measuring_still_puts_production_back(chain):
    chain.seen["validate"] = {"ok": False, "error": "tool calls did not parse"}
    chain.onboard.prepare(MODEL)
    wait(chain.onboard, MODEL, ("prepared",))
    chain.onboard.start(MODEL, "operator")
    rec = wait(chain.onboard, MODEL, ("done", "failed"))
    assert rec["phase"] == "failed" and "tool calls did not parse" in rec["error"]
    assert [s["status"] for s in rec["steps"] if s["id"] == "validate"] == ["failed"]
    assert FakeManager.loaded == PROD and FakeManager.calls[-1] == ("switch", PROD, "production")
    assert chain.registry.get(MODEL)["state"] == "staged", "staged, not benchmarked, not promoted"
    from asaw.orchestrator import workflow
    assert not workflow._run_lock.locked()


def test_it_waits_for_runs_and_can_be_stopped(chain):
    from asaw.orchestrator import workflow
    chain.onboard.prepare(MODEL)
    wait(chain.onboard, MODEL, ("prepared",))
    workflow._run_lock.acquire()                                     # a run is using the GPU
    try:
        chain.onboard.start(MODEL, "operator")
        for _ in range(800):
            rec = chain.onboard.get(MODEL)
            if rec["current"] == "wait":
                break
            time.sleep(0.01)
        assert rec["current"] == "wait" and FakeManager.calls == [], "nothing is loaded while a run has the GPU"
        assert chain.onboard.stop(MODEL)
        rec = wait(chain.onboard, MODEL, ("stopped", "failed"), tries=1500)
    finally:
        workflow._run_lock.release()
    assert rec["phase"] == "stopped"
    assert FakeManager.loaded == PROD and FakeManager.calls == []
    assert not chain.onboard.stop(MODEL), "nothing is running any more"


def test_one_evaluation_at_a_time_and_an_interrupted_one_says_so(chain):
    chain.onboard.prepare(MODEL)
    wait(chain.onboard, MODEL, ("prepared",))
    rec = chain.onboard.get(MODEL)
    rec["phase"] = "running"                                         # as if the API had been restarted in the middle
    chain.onboard._save(rec)
    got = chain.onboard.get(MODEL)
    assert got["phase"] == "interrupted" and "restarted" in got["error"]
    gate = threading.Event()
    chain.onboard._threads["nvidia/Other"] = threading.Thread(target=gate.wait)
    chain.onboard._threads["nvidia/Other"].start()
    try:
        with pytest.raises(ValueError, match="One model at a time"):
            chain.onboard.prepare(MODEL)
    finally:
        gate.set()
        chain.onboard._threads["nvidia/Other"].join(2)
        chain.onboard._threads.pop("nvidia/Other", None)
    assert [r["model_id"] for r in chain.onboard.list_records()] == [MODEL]


def test_the_api_lets_only_the_approver_start_it(chain):
    from fastapi.testclient import TestClient
    from asaw.api import app as api
    client = TestClient(api.app)
    auth = {"Authorization": "Bearer test-api-token"}
    r = client.post("/api/models/evaluate/prepare", json={"model": MODEL}, headers=auth)
    assert r.status_code == 200 and r.json()["phase"] == "preparing"
    wait(chain.onboard, MODEL, ("prepared",))
    assert client.post("/api/models/evaluate", json={"model": MODEL}, headers=auth).status_code == 403
    assert chain.seen["downloads"] == []
    r = client.post("/api/models/evaluate", json={"model": MODEL, "reason": "ok"}, headers=dict(auth, **{"X-Approver-Token": "test-approver-token"}))
    assert r.status_code == 200, r.text
    wait(chain.onboard, MODEL, ("done", "failed"))
    listed = client.get("/api/evaluations", headers=auth).json()
    assert listed[0]["model_id"] == MODEL and listed[0]["phase"] == "done"
    assert client.post("/api/models/evaluate/prepare", json={"model": "bad id"}, headers=auth).status_code == 400


def test_what_there_is_to_review_is_confirmed_on_the_spark_and_recorded(chain):
    chain.seen["risks"] = ["publisher Some Lab: an account few know"]
    chain.onboard.prepare(MODEL)
    wait(chain.onboard, MODEL, ("prepared",))
    with pytest.raises(ValueError, match="review notes"):
        chain.onboard.start(MODEL, "operator")
    assert chain.seen["downloads"] == []
    chain.onboard.start(MODEL, "operator", reviewed=True)
    rec = wait(chain.onboard, MODEL, ("done",))
    assert rec["reviewed"]["by"] == "operator" and rec["reviewed"]["notes"] == chain.seen["risks"]
