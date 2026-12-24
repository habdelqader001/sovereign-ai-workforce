"""Agent-loop control flow with a scripted stand-in model, and the model scout with canned metadata.

These tests prove the control logic (policy denials, budgets, cancellation, no auto-install).
They say nothing about real model quality; that is what the live validation and benchmarks are for.
"""
from __future__ import annotations

import json
import os

import pytest

from asaw import db
from asaw.cookbooks.fetch import FetchResult
from asaw.discovery import hub as scout_hub
from asaw.discovery import scout
from asaw.model_registry import registry
from asaw.orchestrator import workflow
from asaw.orchestrator.agent import BudgetExceeded, JobCancelled, JobContext, run_agent
from asaw.sandbox.tools import ToolRunner
from asaw.schemas import ChatResult


class ScriptedClient:
    """Returns a fixed sequence of model turns and records what it was sent."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []

    def chat(self, req, timeout=None):
        self.requests.append(req)
        turn = self.turns.pop(0) if self.turns else {"content": "done"}
        calls = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                 for i, (n, a) in enumerate(turn.get("calls", []))]
        return ChatResult(content=turn.get("content", ""), tool_calls=calls, finish_reason="tool_calls" if calls else "stop",
                          prompt_tokens=turn.get("tokens", 100), completion_tokens=20, latency_s=0.01,
                          raw_reasoning=turn.get("reasoning"))


class NoSandbox:
    def run_python(self, *a, **k):
        return {"exit_code": 0, "stdout": "42\n", "stderr": "", "timed_out": False, "duration_s": 0.01}


@pytest.fixture
def ctx_factory(tmp_path, qwen_profile):
    qwen_profile.profile_status = "validated"

    def make(turns, persist=False, job_id="job-test"):
        data, ws = tmp_path / "data", tmp_path / "ws"
        data.mkdir(exist_ok=True)
        ws.mkdir(exist_ok=True)
        (data / "ledger.csv").write_text("a,b\n1,2\n")
        client = ScriptedClient(turns)
        ctx = JobContext(job_id=job_id, job_dir=tmp_path, data_dir=data, profile=qwen_profile, client=client,
                         tools=ToolRunner(ws, data, NoSandbox()), persist=persist)
        return ctx, client

    return make


def test_unauthorised_calls_are_refused_and_the_task_continues(ctx_factory):
    ctx, client = ctx_factory([
        {"calls": [("read_document", {"doc_id": "../../etc/passwd"}), ("delete_everything", {}), ("read_document", {"doc_id": "ledger.csv"})]},
        {"content": "The ledger has one row."},
    ])
    out = run_agent(ctx, "extractor", "Read the ledger.", "go", ["list_documents", "read_document"], "t")
    assert out.text == "The ledger has one row." and out.steps == 2
    assert ctx.denials == 2 and ctx.tool_calls == 1
    decisions = [e["payload"] for e in ctx.events if e["type"] == "policy_decision"]
    assert [d["allowed"] for d in decisions] == [False, False, True]
    tool_messages = [m for m in client.requests[1].messages if m["role"] == "tool"]
    assert len(tool_messages) == 3 and tool_messages[0]["content"].startswith("<<<UNTRUSTED_DATA")
    assert "REFUSED BY POLICY" in tool_messages[0]["content"] and "1,2" in tool_messages[2]["content"]


def test_role_limits_which_tools_are_even_offered(ctx_factory):
    ctx, client = ctx_factory([{"content": "ok"}])
    run_agent(ctx, "extractor", "x", "go", ["read_document", "run_python", "write_artifact", "web_fetch"], "t")
    assert [t["function"]["name"] for t in client.requests[0].tools] == ["read_document"]
    ctx, client = ctx_factory([{"content": "ok"}])
    run_agent(ctx, "planner", "x", "go", ["read_document", "run_python"], "t")
    assert client.requests[0].tools == []


def test_step_limit_forces_a_final_answer_without_tools(ctx_factory):
    loop = {"calls": [("list_documents", {})]}
    ctx, client = ctx_factory([loop, loop, loop, {"content": "final from what I have"}])
    out = run_agent(ctx, "extractor", "x", "go", ["list_documents"], "t", max_steps=3)
    assert out.stopped == "step_limit" and out.text == "final from what I have"
    assert client.requests[-1].tools == [] and "step limit" in client.requests[-1].messages[-1]["content"]


def test_token_budget_and_cancellation_stop_the_job(ctx_factory):
    ctx, _ = ctx_factory([{"calls": [("list_documents", {})], "tokens": 10**7}, {"content": "never reached"}])
    with pytest.raises(BudgetExceeded):
        run_agent(ctx, "extractor", "x", "go", ["list_documents"], "t")
    db.insert("jobs", {"id": "job-cancel", "objective": "x", "status": "running", "created_at": db.now(), "cancel_requested": 1})
    ctx, client = ctx_factory([{"content": "never reached"}], persist=True, job_id="job-cancel")
    with pytest.raises(JobCancelled):
        run_agent(ctx, "extractor", "x", "go", ["list_documents"], "t")
    assert client.requests == []                                    # stopped before any model call


def test_reasoning_is_replayed_in_memory_but_never_persisted(ctx_factory):
    secret = "PRIVATE-CHAIN-OF-THOUGHT"
    ctx, client = ctx_factory([{"calls": [("list_documents", {})], "reasoning": secret}, {"content": "ok", "reasoning": secret}],
                              persist=True, job_id="job-reason")
    db.insert("jobs", {"id": "job-reason", "objective": "x", "status": "running", "created_at": db.now()})
    run_agent(ctx, "extractor", "x", "go", ["list_documents"], "t")
    assert any(m.get("reasoning_content") == secret for m in client.requests[1].messages)    # continuity for the model
    stored = json.dumps(db.query("SELECT payload FROM job_events WHERE job_id='job-reason'"))
    traces = " ".join(p.read_text() for p in (ctx.job_dir / "trace").iterdir())
    assert secret not in stored and secret not in traces


def test_thinking_mode_gets_room_for_the_answer_and_truncation_is_retried(ctx_factory, qwen_profile):
    from asaw.prompt_adapters.compiler import compile_request
    qwen_profile.profile_status = "validated"
    assert compile_request(qwen_profile, "assistant", "x", thinking=True).params["max_tokens"] >= 8192
    assert compile_request(qwen_profile, "assistant", "x", thinking=False).params["max_tokens"] == 2048
    assert compile_request(qwen_profile, "assistant", "x", thinking=True, max_tokens=500).params["max_tokens"] == 500

    class Truncating(ScriptedClient):
        def chat(self, req, timeout=None):
            self.requests.append(req)
            if len(self.requests) == 1:
                return ChatResult(content="", finish_reason="length", prompt_tokens=10, completion_tokens=2048)
            return ChatResult(content="answer", finish_reason="stop", prompt_tokens=10, completion_tokens=50)

    ctx, _ = ctx_factory([])
    ctx.client = Truncating([])
    req = compile_request(qwen_profile, "assistant", "x", thinking=True, max_tokens=2048)
    res = ctx.chat(req, "assistant", "t")
    assert res.content == "answer" and ctx.llm_calls == 2 and ctx.tokens_out == 2098
    assert ctx.client.requests[1].params["max_tokens"] == 4096
    assert ctx.events[-1]["payload"]["retried_after_truncation"] is True


def test_evaluation_jobs_are_synthetic_only_and_never_bypass_staging(monkeypatch):
    from asaw.inference.manager import ModelManager
    from asaw.orchestrator import workflow
    monkeypatch.setattr(ModelManager, "status", lambda self: {"healthy": True, "loaded_model": "x/y", "memory": {}})
    with pytest.raises(ValueError, match="synthetic"):
        workflow.submit_job("analyse my real contracts", evaluation_model="x/y")
    with pytest.raises(ValueError, match="synthetic"):
        workflow.submit_job("", example="synthetic-document-analysis", documents="synthetic/vendor_review", evaluation_model="x/y")
    registry.upsert_discovered("x/y", "rev", "x", "apache-2.0", "planner", "vllm", 1.0, [], {})
    out = workflow.run_job(workflow.submit_job("", example="synthetic-document-analysis", evaluation_model="x/y"))
    assert out["status"] == "failed" and "not staged" in out["error"]        # a merely discovered model cannot be evaluated
    out = workflow.run_job(workflow.submit_job("", example="synthetic-document-analysis"))
    assert out["status"] == "failed" and "no approved model" in out["error"]  # production still needs an approved model


def test_unit_tests_keep_their_job_folders_out_of_the_deployment(tmp_path):
    from asaw import config
    job_id = workflow.submit_job("", example="synthetic-document-analysis")
    folder = workflow.job_dir(job_id)
    assert folder.is_dir() and tmp_path in folder.parents                       # in this test's throwaway folder,
    assert not (config.repo_root() / "var" / "jobs" / job_id).exists()          # not in the deployment's
    config.reset_settings_cache()                                               # and a settings reload does not undo that
    assert config.settings().var_dir == tmp_path / "var"


# -- model scout --------------------------------------------------------------
class CannedFetcher:
    max_bytes = 10**7

    def __init__(self, pages):
        self.pages = pages
        self.seen = []

    def get_json(self, url, use_cache=False):
        self.seen.append(url)
        for key, data in self.pages.items():
            if key in url:
                return data, FetchResult(url=url, ok=True, status_code=200)
        return None, FetchResult(url=url, ok=False, status_code=404, error="HTTP 404")

    def get(self, url, use_cache=False):
        import json
        data, res = self.get_json(url)
        res.content = json.dumps(data).encode() if res.ok else b""
        return res

    def recent(self, url, age):
        return None

    def forget(self, age, room):
        pass

    def _cache_paths(self, url):
        import tempfile
        from pathlib import Path
        folder = Path(tempfile.mkdtemp())
        return folder / "a.bin", folder / "a.json"


def hub(model_id, size_gb, license_="apache-2.0", tags=(), gated=False):
    return {"sha": "a" * 40, "id": model_id, "lastModified": "2026-11-01T00:00:00.000Z", "downloads": 50000, "likes": 10,
            "gated": gated, "pipeline_tag": "text-generation", "library_name": "transformers", "tags": list(tags),
            "cardData": {"license": license_}, "siblings": [{"rfilename": "model.safetensors", "size": int(size_gb * 1e9)}]}


def test_scan_ranks_candidates_and_never_installs(monkeypatch):
    recipe = {"id": "r1", "hardware": "dgx-spark", "backend": "vllm", "min_vidmem_gb": 128, "status": "optimized",
              "checkpoint": {"target_label": "nvidia/Qwen3.8-27B-NVFP4"},
              "runtime": {"image": "nvcr.io/nvidia/vllm:26.10.pre1-py3"}, "serve": {"command": "vllm serve x --gpu-memory-utilization 0.60"}}
    risky = {"id": "r2", "hardware": "dgx-spark", "backend": "vllm", "min_vidmem_gb": 128, "status": "optimized",
             "checkpoint": {"target_label": "nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB"},
             "runtime": {"image": "eugr/spark-vllm:nightly"}, "serve": {"command": "vllm serve y --gpu-memory-utilization 0.8"}}
    pages = {
        "api.github.com/repos": {"sha": "c" * 40},
        "catalog.json": {"models": [{"id": "m", "recipes": [recipe, risky]}]},
        "models?pipeline_tag=text-generation": [{"id": m, "tags": [], "createdAt": "2099-01-01T00:00:00.000Z"} for m in ("new-lab/Fresh-20B", "nobody/Fresh-20B-copy")],
        "models?pipeline_tag=image": [],
        "organizations/new-lab/": {"fullname": "New Lab", "isVerified": True, "numFollowers": 9},
        "api/models/new-lab/Fresh-20B": hub("new-lab/Fresh-20B", 20),
        "api/models/nvidia/Qwen3.8-27B-NVFP4": hub("nvidia/Qwen3.8-27B-NVFP4", 22),
        "api/models/nvidia/NVIDIA-Nemotron-3.5-Bolt": hub("nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB", 24, "other", ["custom_code"]),
        "api/models/nvidia/Qwen3.8-Flash-Next": hub("nvidia/Qwen3.8-Flash-Next-FP4-Local", 102, "other"),
        "api/models/thinkingmachines/Inkling-2-Mini": hub("thinkingmachines/Inkling-2-Mini", 20),
        "api/models/prism-ml/Ternary-Bonsai": hub("prism-ml/Ternary-Bonsai-2.5-27B-GGUF", 8),
    }
    fetcher = CannedFetcher(pages)
    monkeypatch.setattr(scout, "Fetcher", lambda: fetcher)
    monkeypatch.setattr(scout_hub, "Fetcher", lambda **k: fetcher)
    monkeypatch.setattr(scout.resources, "meminfo", lambda: {"MemTotal": 121.7, "MemAvailable": 117.0})
    result = scout.scan(dry_run=True)
    rows = {r["model_id"]: r for r in result["shortlist"]}
    assert result["installed"] == 0 and result["recorded_as_discovered"] == 0
    assert registry.list_models() == []                                           # a dry run records nothing
    assert result["shortlist"][0]["model_id"] == "nvidia/Qwen3.8-27B-NVFP4"       # official recipe + image ranks first
    assert rows["nvidia/Qwen3.8-Flash-Next-FP4-Local"]["fits_128gb"] is False
    bolt = " ".join(rows["nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB"]["approvals_needed"])
    assert "container eugr/spark-vllm" in bolt and "trust_remote_code" in bolt
    assert any("publisher review" in a for a in rows["prism-ml/Ternary-Bonsai-2.5-27B-GGUF"]["approvals_needed"])
    assert rows["new-lab/Fresh-20B"]["publisher_trust"] == "verified"             # new, from a publisher that is on no list
    assert "nobody/Fresh-20B-copy" not in rows                                    # a scan takes up what is new from publishers that are known
    assert all("huggingface.co/api" in u or "github" in u for u in fetcher.seen)   # metadata only, no weights or images
    assert not any(u.endswith((".safetensors", ".gguf")) or "/resolve/" in u for u in fetcher.seen)

    scout.scan(dry_run=False)
    states = {m["model_id"]: m["state"] for m in registry.list_models()}
    assert states and set(states.values()) == {"discovered"}                      # recorded, never promoted



def test_only_jobs_whose_runner_is_gone_are_failed_at_api_start():
    import os
    import subprocess
    import sys

    from asaw.orchestrator import workflow
    for jid in ("job-live", "job-dead", "job-recycled-pid", "job-no-owner"):
        db.insert("jobs", {"id": jid, "objective": "x", "example": None, "status": "running", "created_at": db.now(),
                           "started_at": db.now(), "budgets": {}})
    db.kv_set("job_runner:job-live", workflow._process_identity())                     # this process: still running it
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    db.kv_set("job_runner:job-dead", {"pid": gone.pid, "start": "1"})
    db.kv_set("job_runner:job-recycled-pid", {"pid": os.getpid(), "start": "not-this-process"})
    assert sorted(workflow.recover_orphaned_jobs()) == ["job-dead", "job-no-owner", "job-recycled-pid"]
    assert db.one("SELECT status FROM jobs WHERE id='job-live'")["status"] == "running"  # a live CLI run is left alone
    row = db.one("SELECT status, error FROM jobs WHERE id='job-dead'")
    assert row["status"] == "failed" and "stopped before it finished" in row["error"]
    assert workflow.recover_orphaned_jobs() == []


# -- free-text jobs -----------------------------------------------------------
def test_free_text_job_counts_every_cited_document_and_flags_invented_ones(ctx_factory):
    plan = {"subtasks": [{"id": "s1", "type": "extraction", "description": "Read the ledger."},
                         {"id": "s2", "type": "report", "description": "Write the answer."}]}
    job = {"objective": "Summarise the ledger."}
    ctx, client = ctx_factory([{"content": "The ledger has one row [ledger.csv]."},
                               {"content": "One row, total 3 [ledger.csv; notes.txt]. The totals are saved as [totals.csv]."}])
    (ctx.data_dir / "notes.txt").write_text("a note")
    ctx.tools.execute("write_artifact", {"name": "totals.csv", "content": "total\n3\n"})      # as an agent would have written it
    out = workflow._generic(ctx, job, plan, "served-model")
    assert out["verification"]["passed"] is True and out["verification"]["unknown_citations"] == []
    assert out["verification"]["citations"] == ["ledger.csv", "notes.txt"]                    # both names from one bracket
    assert (ctx.tools.artifacts / "report.md").read_text().startswith("One row, total 3")
    assert "Results of earlier subtasks" in client.requests[1].messages[-1]["content"]        # the first result is passed on

    ctx, client = ctx_factory([{"content": "The ledger has one row."}, {"content": "Total 3 [ledger.csv; ghost.txt]."}])
    out = workflow._generic(ctx, job, plan, "served-model")
    assert out["verification"]["passed"] is False and out["verification"]["unknown_citations"] == ["ghost.txt"]
    assert out["verification"]["citations"] == ["ledger.csv"]


def test_free_text_job_flags_files_it_wrote_that_would_not_load(ctx_factory, tmp_path):
    plan = {"subtasks": [{"id": "s1", "type": "report", "description": "Write the answer."}]}
    job = {"objective": "Total the ledger."}
    ctx, _ = ctx_factory([{"content": "The totals are saved [ledger.csv]."}])
    ctx.tools.execute("write_artifact", {"name": "totals.csv", "content": "supplier,total\nA,1\nB,2,[x.txt]\n"})     # a list that was not quoted
    ctx.tools.execute("write_artifact", {"name": "totals.json", "content": '{"A": 1,}'})
    ctx.tools.execute("write_artifact", {"name": "notes.txt", "content": "free text, is not, checked"})
    out = workflow._generic(ctx, job, plan, "served-model")["verification"]
    assert out["passed"] is False and out["unknown_citations"] == [] and out["artifacts_checked"] == ["totals.csv", "totals.json"]
    assert out["artifact_issues"][0] == "totals.csv: 1 of 2 rows do not have the header's 2 fields (line 3 has 3)"
    assert out["artifact_issues"][1].startswith("totals.json: it is not valid JSON") and len(out["artifact_issues"]) == 2

    ctx, _ = ctx_factory([{"content": "The totals are saved [ledger.csv]."}])
    ctx.tools.execute("write_artifact", {"name": "totals.csv", "content": 'supplier,total,sources\nA,1,x.txt\nB,2,"x.txt,y.txt"\n'})
    ctx.tools.execute("write_artifact", {"name": "totals.json", "content": '{"A": 1}'})
    out = workflow._generic(ctx, job, plan, "served-model")["verification"]
    assert out["passed"] is True and out["artifact_issues"] == [] and out["artifacts_checked"] == ["totals.csv", "totals.json"]

    # A link left among the artifacts is reported, and what it points to is never read.
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE")
    os.symlink(private, ctx.tools.artifacts / "leak.csv")
    ctx, _ = ctx_factory([{"content": "Done [ledger.csv]."}])
    out = workflow._generic(ctx, job, plan, "served-model")
    assert out["verification"]["passed"] is False
    assert any(i.startswith("leak.csv is a symbolic link") for i in out["verification"]["artifact_issues"])
    assert "leak.csv" not in out["verification"]["artifacts_checked"] and "PRIVATE" not in json.dumps(out)
