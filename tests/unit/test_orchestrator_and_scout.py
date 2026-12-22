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
        return None, FetchResult(url=url, ok=False, error="HTTP 404")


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
        "api/models?author=": [],
        "api/models/nvidia/Qwen3.8-27B-NVFP4": hub("nvidia/Qwen3.8-27B-NVFP4", 22),
        "api/models/nvidia/NVIDIA-Nemotron-3.5-Bolt": hub("nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB", 24, "other", ["custom_code"]),
        "api/models/nvidia/Qwen3.8-Flash-Next": hub("nvidia/Qwen3.8-Flash-Next-FP4-Local", 102, "other"),
        "api/models/thinkingmachines/Inkling-2-Mini": hub("thinkingmachines/Inkling-2-Mini", 20),
        "api/models/prism-ml/Ternary-Bonsai": hub("prism-ml/Ternary-Bonsai-2.5-27B-GGUF", 8),
    }
    fetcher = CannedFetcher(pages)
    monkeypatch.setattr(scout, "Fetcher", lambda: fetcher)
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
    assert all("huggingface.co/api" in u or "github" in u for u in fetcher.seen)   # metadata only, no weights or images
    assert not any(u.endswith((".safetensors", ".gguf")) or "/resolve/" in u for u in fetcher.seen)

    scout.scan(dry_run=False)
    states = {m["model_id"]: m["state"] for m in registry.list_models()}
    assert states and set(states.values()) == {"discovered"}                      # recorded, never promoted



# -- a model added by name --------------------------------------------------------
def files(*sized, sha="b"):
    return {"sha": sha * 40, "lastModified": "2026-11-01T00:00:00.000Z", "downloads": 9000, "likes": 3, "gated": False,
            "pipeline_tag": "text-generation", "library_name": "transformers", "tags": [], "cardData": {"license": "mit"},
            "siblings": [{"rfilename": name, "size": int(gb * 1e9)} for name, gb in sized]}


class MadeUpHub:
    """Stands in for the Hub and the recipe catalog: one model family in several versions, under trusted publishers
    and others. Its search works like the Hub's own: no notice is taken of capital letters, dashes or spaces."""
    max_bytes = 10**7
    MODELS = {
        "deepseek-ai/DeepSeek-V4.1-Flash": files(("model-00001-of-00002.safetensors", 30), ("model-00002-of-00002.safetensors", 30)),
        "deepseek-ai/DeepSeek-V4.1-Flash-Base": files(("model.safetensors", 140)),
        "deepseek-ai/DeepSeek-V4.1-Pro-480B": files(("model.safetensors", 500)),
        "deepseek-ai/deepseek-coder-9": files(("model.safetensors", 9)),
        "nvidia/DeepSeek-V4.1-Flash-NVFP4": files(("model.safetensors", 31)),
        "unsloth/DeepSeek-V4.1-Flash-GGUF": files(("DeepSeek-V4.1-Flash-Q4_K_M.gguf", 18), ("UD-Q8_0/DeepSeek-V4.1-Flash-UD-Q8_0-00001-of-00002.gguf", 16),
                                                  ("UD-Q8_0/DeepSeek-V4.1-Flash-UD-Q8_0-00002-of-00002.gguf", 16), ("DeepSeek-V4.1-Flash-F16.gguf", 130),
                                                  ("mmproj-F16.gguf", 1), ("imatrix_unsloth.gguf", 0.01), ("DeepSeek-V4.1-Flash-imatrix.gguf", 0.01),
                                                  ("MTP/mtp-DeepSeek-V4.1-Flash-Q4_0.gguf", 1.4), ("dspark/dspark-DeepSeek-V4.1-Flash-BF16.gguf", 8.5),
                                                  ("README.md", 0.00001)),
        "someone-else/DeepSeek-V4.1-Flash-GGUF": files(("x.gguf", 20)),
        "random-user/DeepSek-V4.1-Flash-merge": files(("model.safetensors", 60)),
    }

    def __init__(self, answers=True):
        self.seen = []
        self.answers = answers

    def get_json(self, url, use_cache=False):
        from urllib.parse import parse_qs, urlsplit
        self.seen.append(url)
        parts = urlsplit(url)
        ok, gone = FetchResult(url=url, ok=True, status_code=200), FetchResult(url=url, ok=False, error="HTTP 404")
        if not self.answers:
            return None, FetchResult(url=url, ok=False, error="ConnectError: no route")
        if parts.netloc == "api.github.com":
            return {"sha": "c" * 40}, ok
        if parts.path.endswith("catalog.json"):
            here = {"id": "r-flash", "hardware": "dgx-spark", "backend": "vllm", "min_vidmem_gb": 128, "status": "optimized",
                    "checkpoint": {"target_label": "nvidia/DeepSeek-V4.1-Flash-NVFP4"},
                    "runtime": {"image": "nvcr.io/nvidia/vllm:26.10.pre1-py3"}, "serve": {"command": "vllm serve x --gpu-memory-utilization 0.60"}}
            elsewhere = {"id": "r-other", "hardware": "rtx-pro-6000", "backend": "vllm", "checkpoint": {"target_label": "deepseek-ai/DeepSeek-V4.1-Flash"},
                         "runtime": {"image": "nvcr.io/nvidia/vllm:26.10.pre1-py3"}, "serve": {"command": "vllm serve y"}}
            one_file = {"id": "r-gguf", "hardware": "dgx-spark", "backend": "llamacpp", "min_vidmem_gb": 128, "status": "validated",
                        "checkpoint": {"target_label": "unsloth/DeepSeek-V4.1-Flash-GGUF/DeepSeek-V4.1-Flash-Q4_K_M.gguf"},
                        "runtime": {"image": "ghcr.io/ggml-org/llama.cpp:server"}, "serve": {"command": "llama-server -m x"}}
            return {"models": [{"id": "m", "recipes": [here, elsewhere, one_file]}]}, ok
        if parts.path == "/api/models":
            q = {k: v[0] for k, v in parse_qs(parts.query).items()}
            if "search" not in q:                                    # the scan's question: recent releases of a publisher
                return [], ok
            want = scout.name_key(q["search"])
            hits = [mid for mid in self.MODELS if want in scout.name_key(mid.split("/")[1]) and ("author" not in q or mid.lower().startswith(q["author"].lower() + "/"))]
            return [{"id": mid, "pipeline_tag": "text-generation"} for mid in hits[: int(q.get("limit", 100))]], ok
        if parts.path.startswith("/api/models/"):
            info = self.MODELS.get(parts.path[len("/api/models/"):])
            return (dict(info, id=parts.path[len("/api/models/"):]), ok) if info else (None, gone)
        return None, gone


@pytest.fixture
def by_name(monkeypatch):
    fetcher = MadeUpHub()
    monkeypatch.setattr(scout, "Fetcher", lambda: fetcher)
    monkeypatch.setattr(scout.resources, "meminfo", lambda: {"MemTotal": 121.7, "MemAvailable": 117.0})
    return fetcher


def test_a_model_added_by_name_is_found_whatever_the_capitals_dashes_and_spaces(by_name):
    versions = ["deepseek-ai/DeepSeek-V4.1-Flash", "deepseek-ai/DeepSeek-V4.1-Flash-Base", "nvidia/DeepSeek-V4.1-Flash-NVFP4", "unsloth/DeepSeek-V4.1-Flash-GGUF"]
    for typed in ("DeepSeek-V4.1-Flash", "deepseek v4.1 flash", "DEEPSEEK_V4.1_FLASH", "  DeepSeek V4.1-Flash  ", "deepseekv4.1flash"):
        result = scout.lookup(typed)
        assert sorted(r["model_id"] for r in result["shortlist"]) == versions, typed
        assert result["by_name"]["status"] == "found" and result["by_name"]["query"] == typed.strip()
    rows = {r["model_id"]: r for r in result["shortlist"]}
    info = result["by_name"]
    assert (info["evaluated"], info["fit"], info["do_not_fit"], info["suggestions"], info["not_evaluated"]) == (4, 3, 1, [], [])
    assert info["outside_trusted_list"] == ["someone-else/DeepSeek-V4.1-Flash-GGUF"]            # exists under a publisher that is not trusted: named, not evaluated
    assert "4 versions" in info["message"] and "3 fit this Spark's memory, 1 does not" in info["message"]
    # every version is there with its own answer, and the one that is too large is marked, not left out
    base = rows["deepseek-ai/DeepSeek-V4.1-Flash-Base"]
    assert base["fits_128gb"] is False and any("but the device has 121.7 GiB" in reason for reason in base["blocking"])
    assert any(w.startswith("does not fit") for w in base["why"]) and base["memory"]["device_gb"] == 121.7 and base["memory"]["headroom_gb"] < 0
    assert all(rows[m]["fits_128gb"] or rows[m].get("fits_some_packing") for m in versions if m != base["model_id"])
    assert result["shortlist"][0]["model_id"] == "nvidia/DeepSeek-V4.1-Flash-NVFP4"            # ranked as a scan ranks: the recipe for this device first
    assert rows["nvidia/DeepSeek-V4.1-Flash-NVFP4"]["recipe_image"] == "nvcr.io/nvidia/vllm:26.10.pre1-py3"
    assert rows["deepseek-ai/DeepSeek-V4.1-Flash"]["recipe_image"] is None                      # the catalog names it, but for other hardware
    # what kind of version each one is
    assert rows["deepseek-ai/DeepSeek-V4.1-Flash"]["version"] == ["original weights"]
    assert rows["deepseek-ai/DeepSeek-V4.1-Flash-Base"]["version"] == ["base (not tuned for chat)", "original weights"]
    assert rows["nvidia/DeepSeek-V4.1-Flash-NVFP4"]["version"] == ["NVFP4 quantization"]
    assert rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]["version"] == ["GGUF files (llama.cpp)"]
    # where each was found: the same three sources as the scan
    assert rows["nvidia/DeepSeek-V4.1-Flash-NVFP4"]["origin"] == "NVIDIA DGX Spark recipe catalog"
    assert rows["deepseek-ai/DeepSeek-V4.1-Flash"]["origin"] == "NVIDIA recipe catalog (no recipe for this hardware)"
    assert rows["deepseek-ai/DeepSeek-V4.1-Flash-Base"]["origin"] == "trusted publisher deepseek-ai on the Hugging Face Hub"
    assert rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]["publisher_trust"] == "third_party"
    assert not any("/DeepSeek-V4.1-Flash-Q4_K_M.gguf?blobs" in u for u in by_name.seen)          # a file the catalog names is not taken for a repository
    assert any("publisher review" in a for a in rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]["approvals_needed"])
    assert all(r["added_by_name"] for r in result["shortlist"])
    # the packings of a GGUF repository are versions too: each is listed with its own fit, a split one counts once
    packs = {p["label"]: p for p in rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]["packings"]}
    assert sorted(packs) == ["F16", "Q4_K_M", "UD-Q8_0"]                                        # not the projector, the matrices, the draft or the prediction head
    assert (packs["UD-Q8_0"]["size_gb"], packs["UD-Q8_0"]["parts"], packs["UD-Q8_0"]["fits"]) == (32.0, 2, True)
    assert packs["Q4_K_M"]["fits"] is True and packs["F16"]["fits"] is False and "121.7 GiB" in packs["F16"]["reasons"][0]
    assert packs["Q4_K_M"].get("recipe") is True and "recipe" not in packs["F16"]                # the catalog's recipe names this one packing
    assert rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]["recipe_image"] == "ghcr.io/ggml-org/llama.cpp:server"
    assert rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]["origin"] == "NVIDIA DGX Spark recipe catalog"
    gguf = rows["unsloth/DeepSeek-V4.1-Flash-GGUF"]
    assert gguf["fits_some_packing"] is True and "2 of 3 packings fit; the largest does not" in gguf["why"] and not any(w.startswith("does not fit") for w in gguf["why"])
    # nothing was installed, recorded or downloaded; what was asked for is public metadata
    assert result["installed"] == 0 and result["recorded_as_discovered"] == 0 and registry.list_models() == []
    assert all("huggingface.co/api" in u or "github" in u for u in by_name.seen)
    assert not any(u.endswith((".safetensors", ".gguf")) or "/resolve/" in u for u in by_name.seen)
    assert not any("/api/models/someone-else/" in u for u in by_name.seen)                      # a publisher that is not on the list is not evaluated
    assert not any("sort=lastModified" in u for u in by_name.seen)                              # and it is not a scan in disguise
    stored = db.query("SELECT params, results FROM discovery_scans ORDER BY id DESC LIMIT 1")[0]
    assert db.loads(stored["params"], {}) == {"query": "deepseekv4.1flash", "by_name": True}
    assert db.loads(stored["results"], {})["by_name"]["evaluated"] == 4


def test_one_version_is_evaluated_alone_and_a_publisher_can_be_named(by_name):
    one = scout.lookup("DeepSeek-V4.1-Flash-NVFP4")
    assert [r["model_id"] for r in one["shortlist"]] == ["nvidia/DeepSeek-V4.1-Flash-NVFP4"]
    assert one["by_name"]["message"] == 'One version of "DeepSeek-V4.1-Flash-NVFP4" found and evaluated: nvidia/DeepSeek-V4.1-Flash-NVFP4. It fits this Spark\'s memory.'
    theirs = scout.lookup("deepseek-ai/deepseek v4.1 flash")
    assert sorted(r["model_id"] for r in theirs["shortlist"]) == ["deepseek-ai/DeepSeek-V4.1-Flash", "deepseek-ai/DeepSeek-V4.1-Flash-Base"]
    pasted = scout.lookup("https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-Base/tree/main")
    assert [r["model_id"] for r in pasted["shortlist"]] == ["deepseek-ai/DeepSeek-V4.1-Flash-Base"]
    assert "It does not fit this Spark's memory" in pasted["by_name"]["message"]
    listed = scout.lookup("Qwen3.8-27B-NVFP4")                                                   # in the configured shortlist: no publisher search needed to find it
    assert listed["by_name"]["matched"] == 1 and listed["by_name"]["not_evaluated"][0]["model_id"] == "nvidia/Qwen3.8-27B-NVFP4"
    assert "could not be read from the Hugging Face Hub" in listed["by_name"]["not_evaluated"][0]["why"]   # ...and one that cannot be described is said, not dropped
    assert any("1 matching version was not evaluated" in note for note in listed["notes"])


def test_a_name_that_matches_nothing_says_so_and_names_what_comes_close(by_name):
    result = scout.lookup("DeepSek-V4.1-Flash")                                                  # a slip of the keyboard
    info = result["by_name"]
    assert (info["status"], result["shortlist"], result["candidates"]) == ("none", [], 0)
    assert info["message"].startswith('Nothing in the sources matches "DeepSek-V4.1-Flash". Looked in the configured shortlist, NVIDIA\'s recipe catalog and')
    assert "trusted publishers on the Hugging Face Hub" in info["message"]
    assert "deepseek-ai/DeepSeek-V4.1-Flash" in info["suggestions"] and "nvidia/DeepSeek-V4.1-Flash-NVFP4" in info["suggestions"]
    assert all("DeepSeek-V4.1" in s for s in info["suggestions"]) and len(info["suggestions"]) <= 6
    assert info["outside_trusted_list"] == ["random-user/DeepSek-V4.1-Flash-merge"]                # exists under a publisher that is not trusted: said, not evaluated
    assert not any("?blobs=true" in u for u in by_name.seen)                                     # nothing was described: no fallback to other models
    assert not any("sort=lastModified" in u for u in by_name.seen)                               # and no full scan instead
    assert registry.list_models() == []
    assert db.loads(db.query("SELECT results FROM discovery_scans ORDER BY id DESC LIMIT 1")[0]["results"], {})["by_name"]["status"] == "none"
    # a publisher that is not on the trusted list is not asked for
    foreign = scout.lookup("random-user/DeepSek-V4.1-Flash-merge")
    assert foreign["by_name"]["status"] == "none" and "random-user (which is not on the trusted publishers list" in foreign["by_name"]["message"]
    assert foreign["by_name"]["outside_trusted_list"] == ["random-user/DeepSek-V4.1-Flash-merge"] and foreign["shortlist"] == []
    nothing = scout.lookup("Zebra-9000")
    assert nothing["by_name"]["status"] == "none" and nothing["by_name"]["suggestions"] == [] and nothing["by_name"]["outside_trusted_list"] == []


def test_names_that_cannot_be_looked_up_are_refused_in_plain_words(by_name):
    for bad, part in (("", "Enter the name of a model"), ("   ", "Enter the name of a model"), ("ab", "at least three letters or digits"),
                      ("--", "A model name has letters"), ("x" * 121, "A model name has letters"), ("name|rm -rf", "A model name has letters"),
                      ("../../etc/passwd", "A model name has letters"), ("nvidia/ab", "at least three letters or digits"), ("a?b=c&d", "A model name has letters")):
        with pytest.raises(ValueError, match=part):
            scout.parse_name(bad)
    assert scout.parse_name("deepseek-ai/DeepSeek-V4.1-Flash") == ("deepseek-ai", "DeepSeek-V4.1-Flash")
    assert scout.parse_name("  DeepSeek   V4.1 Flash ") == (None, "DeepSeek V4.1 Flash")
    assert scout.name_key("DeepSeek-V4.1_Flash  GGUF") == scout.name_key("deepseek v4.1 flash-gguf") == "deepseekv4.1flashgguf"
    assert by_name.seen == [], "nothing was asked of any source"


def test_sources_that_do_not_answer_and_too_many_versions_are_said(monkeypatch):
    silent = MadeUpHub(answers=False)
    monkeypatch.setattr(scout, "Fetcher", lambda: silent)
    monkeypatch.setattr(scout.resources, "meminfo", lambda: {"MemTotal": 121.7, "MemAvailable": 117.0})
    offline = scout.lookup("DeepSeek-V4.1-Flash")
    assert offline["by_name"]["status"] == "unreachable" and "could not be looked up" in offline["by_name"]["message"]
    assert offline["by_name"]["searched"]["hub_answers"].startswith("0 of ")
    assert any(note.startswith("unavailable:") for note in offline["notes"])
    many = MadeUpHub()
    monkeypatch.setattr(scout, "Fetcher", lambda: many)
    from asaw.config import settings
    settings().data.setdefault("discovery", {})["max_versions_by_name"] = 2
    try:
        capped = scout.lookup("DeepSeek-V4.1-Flash")
    finally:
        settings().data["discovery"].pop("max_versions_by_name")
    assert capped["by_name"]["matched"] == 4 and capped["by_name"]["evaluated"] == 2 and len(capped["by_name"]["not_evaluated"]) == 2
    assert all("more than 2 versions match" in item["why"] for item in capped["by_name"]["not_evaluated"])
    assert any("2 matching versions were not evaluated" in note for note in capped["notes"])


def test_the_scan_is_as_it_was_and_the_list_shows_both_kinds(by_name, monkeypatch):
    from fastapi.testclient import TestClient

    from asaw.api import app as api
    client, auth = TestClient(api.app), {"Authorization": "Bearer test-api-token"}
    scanned = scout.scan(dry_run=True)
    assert "by_name" not in scanned and not any("added_by_name" in row or "version" in row or "packings" in row for row in scanned["shortlist"])
    assert any("sort=lastModified" in u for u in by_name.seen)                                   # the scan still asks for recent releases
    assert set(scanned["shortlist"][0]) == {"model_id", "score", "size_gb", "license", "publisher_trust", "fits_128gb", "suggested_roles",
                                            "registry_state", "approvals_needed", "why", "recipe_image", "revision"}
    for n in range(7):
        scout.scan(dry_run=True, query="flash")
    for n in range(12):
        scout.lookup("DeepSeek-V4.1-Flash-NVFP4")
    listed = client.get("/api/discovery/scans", headers=auth).json()
    kinds = [row["kind"] for row in listed]
    assert kinds.count("scan") == 5 and kinds.count("by_name") == 10                             # the last five scans stay in view whatever is added by name
    assert [row["id"] for row in listed] == sorted((row["id"] for row in listed), reverse=True)
    lookup_row = next(row for row in listed if row["kind"] == "by_name")
    assert lookup_row["by_name"]["query"] == "DeepSeek-V4.1-Flash-NVFP4" and lookup_row["shortlist"][0]["added_by_name"] is True
    assert "by_name" not in next(row for row in listed if row["kind"] == "scan")
    assert not any("results" in row or "params" in row for row in listed)
    # the route: a bad name is refused before anything starts, a good one runs in the background under its own task
    assert client.post("/api/discovery/add", json={"name": "DeepSeek-V4.1-Flash"}).status_code == 401
    refused = client.post("/api/discovery/add", json={"name": "ab"}, headers=auth)
    assert refused.status_code == 400 and "at least three letters or digits" in refused.json()["detail"]
    assert client.post("/api/discovery/add", json={}, headers=auth).status_code == 422
    started = client.post("/api/discovery/add", json={"name": "deepseek v4.1 flash"}, headers=auth).json()
    assert started == {"started": True, "task": "discovery-by-name", "status": "running"}
    for _ in range(200):
        task = client.get("/api/tasks/discovery-by-name", headers=auth).json()
        if task["status"] != "running":
            break
        __import__("time").sleep(0.02)
    assert task["status"] == "finished" and task["result"]["by_name"]["evaluated"] == 4 and task["result"]["dry_run"] is True
    assert registry.list_models() == []
    recorded = scout.lookup("DeepSeek-V4.1-Flash-NVFP4", dry_run=False)                          # only when asked to, as for a scan
    assert recorded["recorded_as_discovered"] == 1
    model = registry.get("nvidia/DeepSeek-V4.1-Flash-NVFP4")
    assert model["state"] == "discovered" and model["metadata"]["origin"] == "added by name: NVIDIA DGX Spark recipe catalog"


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
