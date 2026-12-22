"""Load and Unload from the dashboard: what is accepted, what is refused, and that nothing is left locked.

The control module, its locks and the API routes are real. Docker and the model are a stand-in that
records what it was asked to do, and the registry answers from a small table.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

PROD = "nvidia/Prod-27B-NVFP4"
STAGED = "nvidia/Candidate-9B-NVFP4"
DRAFT = "nvidia/Draft-1B"
STATES = {PROD: "active", STAGED: "staged", DRAFT: "documented"}


class FakeManager:
    """Which model is in the container, and every start and stop that was asked for."""

    loaded: str | None = None
    healthy = True
    started_at = "2026-12-10T09:30:00.531905123Z"
    locked = False
    calls: list = []
    fail: str | None = None
    during = None                                               # called while a start is under way

    def status(self):
        model = FakeManager.loaded
        container = {"running": True, "model": model, "started_at": FakeManager.started_at, "status": "running"} if model else None
        return {"container": container, "healthy": bool(model) and FakeManager.healthy,
                "loaded_model": model, "active_model": PROD, "served_models": [model] if model else []}

    def busy(self):
        return FakeManager.locked

    def start(self, model_id, purpose="evaluation", wait=True):
        FakeManager.calls.append(("start", model_id, purpose))
        if FakeManager.during:
            FakeManager.during()
        if FakeManager.fail:
            from asaw.inference.manager import ManagerError
            raise ManagerError(FakeManager.fail)
        FakeManager.loaded, FakeManager.healthy = model_id, True
        return {"started": True, "ready": True, "model": model_id, "load_seconds": 84.2, "served_models": [model_id]}

    def stop(self, reason=""):
        FakeManager.calls.append(("stop", reason))
        was, FakeManager.loaded = FakeManager.loaded, None
        return {"stopped": True, "model": was, "freed_gb": 31.4, "seconds": 9.0}


@pytest.fixture
def control(monkeypatch):
    from asaw.evaluation import onboard
    from asaw.inference import control as module
    from asaw.orchestrator import workflow
    FakeManager.loaded, FakeManager.healthy, FakeManager.locked = None, True, False
    FakeManager.calls, FakeManager.fail, FakeManager.during = [], None, None
    FakeManager.started_at = "2026-12-10T09:30:00.531905123Z"
    monkeypatch.setattr(module, "ModelManager", FakeManager)
    monkeypatch.setattr(module, "registry", SimpleNamespace(
        get=lambda model: {"model_id": model, "state": STATES[model]} if model in STATES else None, active_model=lambda: PROD))
    monkeypatch.setattr(onboard, "_threads", {})
    yield module
    assert not module._lock.locked(), "a load or an unload was left holding the control lock"
    assert not workflow._run_lock.locked(), "a load or an unload was left holding the lock that runs wait for"
    assert not module._current


def queue_a_run():
    from asaw import db
    db.execute("INSERT INTO jobs (id, objective, status, created_at) VALUES (?, ?, 'queued', ?)", ["job-x", "a run", db.now()])


def test_load_takes_the_production_model_when_none_is_named(control):
    from asaw import db
    from asaw.orchestrator import workflow
    ticket = control.begin("load", None)
    assert (ticket.action, ticket.model, ticket.purpose, ticket.replaces, ticket.key) == ("load", PROD, "production", None, "load:" + PROD)
    assert workflow._run_lock.locked(), "a run submitted while the model loads has to wait for it"
    FakeManager.during = lambda: FakeManager.calls.append(("lock held", workflow._run_lock.locked()))
    out = control.run(ticket)
    assert FakeManager.calls == [("start", PROD, "production"), ("lock held", True)]
    assert out["ok"] and out["model"] == PROD and out["load_seconds"] == 84.2 and out["replaced"] is None
    assert db.kv_get("load_seconds:" + PROD) == 84.2            # what the next load is told to expect


def test_a_staged_model_loads_for_evaluation_and_says_what_it_replaces(control):
    FakeManager.loaded = PROD
    ticket = control.begin("load", STAGED)
    assert (ticket.purpose, ticket.replaces) == ("evaluation", PROD)
    out = control.run(ticket)
    assert FakeManager.calls == [("start", STAGED, "evaluation")] and out["replaced"] == PROD and FakeManager.loaded == STAGED


def test_a_model_that_is_loaded_and_answers_is_left_alone(control):
    FakeManager.loaded = PROD
    assert control.begin("load", PROD) == {"started": False, "already_loaded": True, "model": PROD}
    assert control.begin("load", None)["already_loaded"]
    assert FakeManager.calls == []


def test_a_model_that_is_loaded_but_does_not_answer_can_be_loaded_again(control):
    FakeManager.loaded, FakeManager.healthy = PROD, False
    ticket = control.begin("load", PROD)
    assert ticket.replaces is None
    control.run(ticket)
    assert FakeManager.calls == [("start", PROD, "production")]


@pytest.mark.parametrize("model, words", [("nobody/unknown", "not in the registry"), (DRAFT, "staged or later")])
def test_only_a_model_the_approval_path_has_reached_can_be_loaded(control, model, words):
    with pytest.raises(ValueError, match=words):
        control.begin("load", model)
    assert FakeManager.calls == []


def test_without_a_production_model_a_name_is_needed(control, monkeypatch):
    monkeypatch.setattr(control.registry, "active_model", lambda: None)
    with pytest.raises(ValueError, match="No production model is active"):
        control.begin("load", "")
    assert control.begin("load", STAGED).model == STAGED
    control.cancel(control.Ticket("load", "another"))            # a ticket that is not the current one changes nothing
    assert control._lock.locked()
    control._release(True)


def test_nothing_is_loaded_or_unloaded_under_a_run(control):
    FakeManager.loaded = PROD
    queue_a_run()
    with pytest.raises(control.Busy, match="1 run queued or running"):
        control.begin("load", STAGED)
    with pytest.raises(control.Busy, match="was not unloaded: 1 run queued or running"):
        control.begin("unload", None)
    assert FakeManager.calls == []


def test_an_evaluation_a_benchmark_or_a_validation_refuses_it(control):
    from asaw.evaluation import onboard
    FakeManager.loaded = PROD
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, daemon=True)
    thread.start()
    onboard._threads[STAGED] = thread
    try:
        with pytest.raises(control.Busy, match=STAGED + " is being evaluated"):
            control.begin("unload", None)
    finally:
        stop.set()
        thread.join(2)
    with pytest.raises(control.Busy, match="a benchmark of " + STAGED + " is running"):
        control.begin("load", STAGED, ["benchmark:" + STAGED, "discovery"])
    with pytest.raises(control.Busy, match="the prompt profile of " + STAGED + " is being validated"):
        control.begin("unload", None, ["validate:" + STAGED])
    assert control.begin("load", STAGED, ["discovery", "document:" + STAGED]).model == STAGED     # tasks that do not use the model
    control._release(True)


def test_a_start_by_another_command_or_a_held_gpu_refuses_it(control):
    from asaw.orchestrator import workflow
    FakeManager.locked = True
    with pytest.raises(control.Busy, match="being started or stopped on the Spark"):
        control.begin("load", None)
    FakeManager.locked = False
    assert workflow._run_lock.acquire(blocking=False)
    try:
        with pytest.raises(control.Busy, match="The GPU is in use"):
            control.begin("load", None)
    finally:
        workflow._run_lock.release()


def test_one_load_or_unload_at_a_time(control):
    first = control.begin("load", None)
    with pytest.raises(control.Busy, match=PROD + " is being loaded right now"):
        control.begin("load", STAGED)
    with pytest.raises(control.Busy, match="is being loaded right now"):
        control.begin("unload", None)
    control.run(first)
    second = control.begin("unload", None)
    with pytest.raises(control.Busy, match=PROD + " is being unloaded right now"):
        control.begin("load", STAGED)
    control.run(second)


def test_a_load_that_fails_says_why_without_a_key_and_lets_go(control, monkeypatch):
    monkeypatch.setenv("ASAW_VLLM_API_KEY", "vllm-secret-0123456789")
    FakeManager.fail = "inference container exited during startup (exit 1):\nargs: api_key=vllm-secret-0123456789 port=8000"
    ticket = control.begin("load", None)
    with pytest.raises(control.ControlError) as failure:
        control.run(ticket)
    assert "exited during startup" in str(failure.value) and "vllm-secret" not in str(failure.value) and "(hidden)" in str(failure.value)
    assert control.begin("load", None).model == PROD             # the next attempt is not locked out
    control._release(True)


def test_unload_frees_the_memory_and_is_a_plain_answer_when_nothing_is_loaded(control):
    assert control.begin("unload", None) == {"started": False, "nothing_loaded": True}
    FakeManager.loaded = PROD
    ticket = control.begin("unload", None)
    assert (ticket.action, ticket.model, ticket.key) == ("unload", PROD, "unload:" + PROD)
    out = control.run(ticket)
    assert out == {"ok": True, "action": "unload", "model": PROD, "stopped": True, "freed_gb": 31.4, "seconds": out["seconds"]}
    assert FakeManager.calls == [("stop", "unloaded from the dashboard")] and FakeManager.loaded is None


def test_the_state_tells_a_load_in_progress_from_a_broken_endpoint(control):
    from datetime import datetime, timedelta, timezone
    status = FakeManager().status()
    assert control.state(status) == {"loading": None, "unloading": None, "in_use": [], "expected_load_seconds": None}
    ticket = control.begin("load", None)
    shown = control.state(FakeManager().status())
    assert shown["loading"] == {"model": PROD, "since": ticket.since, "by": "dashboard", "replaces": None}
    control.run(ticket)
    assert control.state(FakeManager().status())["expected_load_seconds"] == 84.2
    # started by scripts/start.sh or by a run: the container is there, its endpoint is not answering yet
    FakeManager.healthy = False
    FakeManager.started_at = (datetime.now(timezone.utc) - timedelta(seconds=40)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    assert control.state(FakeManager().status())["loading"] == {"model": PROD, "since": FakeManager.started_at, "by": "spark"}
    FakeManager.started_at = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.1Z")
    assert control.state(FakeManager().status())["loading"] is None          # two hours without an answer is not "loading"
    ticket = control.begin("unload", None)
    assert control.state(FakeManager().status())["unloading"]["model"] == PROD
    control.run(ticket)
    queue_a_run()
    assert control.state(FakeManager().status(), ["benchmark:" + STAGED])["in_use"] == ["1 run queued or running", "a benchmark of %s is running" % STAGED]


# ---------------------------------------------------------------------------- through the API
@pytest.fixture
def client(control, monkeypatch):
    from fastapi.testclient import TestClient

    from asaw import pipeline
    from asaw.api import app as api
    monkeypatch.setattr(api, "_background", {})
    monkeypatch.setattr(pipeline, "status_summary", lambda: FakeManager().status() | {"memory": {}, "jobs_running": 0, "pending_approvals": 0, "models": []})
    return SimpleNamespace(http=TestClient(api.app), api=api, key={"Authorization": "Bearer test-api-token"})


def finished(client, key, seconds=5.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        task = client.api._background.get(key) or {}
        if task.get("status") in ("finished", "failed"):
            return task
        time.sleep(0.01)
    raise AssertionError("the task %s did not end" % key)


def test_the_api_loads_and_unloads_with_the_api_key_alone(client):
    http, key = client.http, client.key
    assert http.post("/api/models/load", json={}).status_code == 401
    assert http.post("/api/models/unload").status_code == 401
    answer = http.post("/api/models/load", json={}, headers=key)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"started": True, "task": "load:" + PROD, "status": "running", "action": "load", "model": PROD,
                             "purpose": "production", "replaces": None}
    task = finished(client, "load:" + PROD)
    assert task["status"] == "finished" and task["result"]["load_seconds"] == 84.2
    assert http.post("/api/models/load", json={"model": PROD}, headers=key).json() == {"started": False, "already_loaded": True, "model": PROD}
    system = http.get("/api/system", headers=key).json()
    assert system["features"]["model_control"] == {"enabled": True}
    assert system["model_control"] == {"loading": None, "unloading": None, "in_use": [], "expected_load_seconds": 84.2}
    assert "result" not in system["background_tasks"]["load:" + PROD]

    answer = http.post("/api/models/unload", headers=key)
    assert answer.status_code == 200 and answer.json()["task"] == "unload:" + PROD and answer.json()["action"] == "unload"
    assert finished(client, "unload:" + PROD)["result"]["freed_gb"] == 31.4
    assert http.post("/api/models/unload", headers=key).json() == {"started": False, "nothing_loaded": True}
    assert FakeManager.calls == [("start", PROD, "production"), ("stop", "unloaded from the dashboard")]


def test_the_api_says_why_it_refuses(client):
    http, key = client.http, client.key
    assert http.post("/api/models/load", json={"model": DRAFT}, headers=key).status_code == 400
    assert "staged or later" in http.post("/api/models/load", json={"model": DRAFT}, headers=key).json()["detail"]
    FakeManager.loaded = PROD
    client.api._background["benchmark:" + STAGED] = {"status": "running", "started_at": "now"}
    answer = http.post("/api/models/unload", headers=key)
    assert answer.status_code == 409 and "a benchmark of " + STAGED in answer.json()["detail"]
    client.api._background.clear()
    queue_a_run()
    answer = http.post("/api/models/load", json={"model": STAGED}, headers=key)
    assert answer.status_code == 409 and "1 run queued or running" in answer.json()["detail"]
    assert FakeManager.calls == []


def test_a_failed_load_is_a_failed_task_with_its_reason(client):
    FakeManager.fail = "preflight failed: model files not cached: nvidia/Prod-27B-NVFP4 (download needs approval)"
    assert client.http.post("/api/models/load", json={}, headers=client.key).json()["started"] is True
    task = finished(client, "load:" + PROD)
    assert task["status"] == "failed" and "model files not cached" in task["error"]


def test_the_manager_says_when_a_start_or_a_stop_is_under_way_without_waiting():
    """The real lock file: held by this process or another, `busy` sees it and returns at once."""
    from asaw.inference.manager import ModelManager
    mgr = ModelManager()
    assert mgr.busy() is False
    inside, leave = threading.Event(), threading.Event()

    def hold():
        with mgr._lock():
            inside.set()
            leave.wait(5)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert inside.wait(5)
    try:
        started = time.monotonic()
        assert ModelManager().busy() is True
        assert time.monotonic() - started < 1.0
    finally:
        leave.set()
        thread.join(5)
    assert mgr.busy() is False
