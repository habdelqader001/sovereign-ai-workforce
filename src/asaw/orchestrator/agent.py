"""Bounded agent loop: model -> policy gate -> sandboxed tool -> validated result -> model.

Budgets (steps, wall clock, tokens) and cancellation are checked before every
step. Each model call and tool call is recorded as an audit event; hidden
reasoning is never persisted.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import db, jsonschema_lite
from ..config import settings
from ..inference.client import InferenceClient
from ..logging_utils import get_logger, log, redact
from ..prompt_adapters.compiler import assistant_message, compile_request, strip_reasoning, tool_result_message
from ..sandbox.tools import EndsRun, ToolRunner
from ..schemas import ChatResult, ModelPromptProfile
from .policy import allowed_tools_for, check_tool_call

logger = get_logger("orchestrator.agent")
LAST_WORD = 0.06                          # the share of the budgets an agent keeps for giving its answer


class JobCancelled(EndsRun):
    pass


class BudgetExceeded(Exception):
    pass


class AgentError(Exception):
    pass


@dataclass
class JobContext:
    job_id: str
    job_dir: Path
    data_dir: Path
    profile: ModelPromptProfile
    client: InferenceClient
    tools: ToolRunner
    started: float = field(default_factory=time.monotonic)
    tokens_in: int = 0
    tokens_out: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    denials: int = 0
    seq: int = 0
    seed: int | None = None
    persist: bool = True                      # False for benchmark cases: events stay in memory
    events: list[dict[str, Any]] = field(default_factory=list)
    latency_s: float = 0.0
    lock: Any = field(default_factory=threading.RLock, repr=False)      # pages are read by several threads at once
    shared: Any = None                        # what the agents of this run share (orchestrator.shared.Shared); None: each reads for itself
    marks: tuple = (0, 0, 0, 0, 0.0)          # the counters when the last phase ended, for the cost of each phase
    waited: float = 0.0                       # seconds a person took to answer a question of this run: not the agents' time
    waited_mark: float = 0.0
    signals: Any = None                       # what is known about the request (adaptive.Signals)
    work_hint: str = ""                       # what the working agents are told about the files they are to make
    partial: Any = None                       # gives the best result so far when the run ends in the middle (engine.Engine.salvage)
    opened: dict[Any, Any] = field(default_factory=dict, repr=False)       # files the run wrote, as a program found them
    reserve: float = 0.0                      # the share of the budgets kept back for later steps while an optional step runs

    def __post_init__(self) -> None:
        cfg = settings()
        self.max_tokens = int(cfg.get("budgets.job_token_budget", 600000))
        self.max_seconds = float(cfg.get("budgets.job_wall_clock_s", 2400))
        (self.job_dir / "trace").mkdir(parents=True, exist_ok=True)

    def event(self, kind: str, actor: str, payload: dict[str, Any]) -> None:
        clean = redact(payload, max_str=3000)
        with self.lock:
            self.seq += 1
            self.events.append({"seq": self.seq, "type": kind, "actor": actor, "payload": clean})
            if self.persist:
                db.insert("job_events", {"job_id": self.job_id, "seq": self.seq, "ts": db.now(), "type": kind, "actor": actor,
                                         "payload": clean})

    def cancelled(self) -> bool:
        """Has the operator asked to stop this job? (Budgets are not looked at here.)"""
        if not self.persist:
            return False
        row = db.one("SELECT cancel_requested FROM jobs WHERE id=?", [self.job_id])
        return bool(row and row["cancel_requested"])

    def room(self) -> float:
        """The share of this run's time and token budgets that is still unused (the smaller of the two), 0 to 1."""
        seconds = 1.0 - (time.monotonic() - self.started) / self.max_seconds if self.max_seconds > 0 else 1.0
        tokens = 1.0 - (self.tokens_in + self.tokens_out) / self.max_tokens if self.max_tokens > 0 else 1.0
        return max(0.0, min(1.0, seconds, tokens))

    def spent(self) -> bool:
        """So little is left that the next step should be the answer: one call, not another look."""
        return self.room() <= LAST_WORD + min(max(self.reserve, 0.0), 0.95)

    def check(self) -> None:
        if self.cancelled():
            raise JobCancelled("cancelled by operator")
        keep = min(max(self.reserve, 0.0), 0.95)
        if time.monotonic() - self.started > self.max_seconds * (1 - keep):
            raise BudgetExceeded(f"wall-clock budget of {self.max_seconds:.0f}s used up" + (f" but for the {keep:.0%} kept for the steps that follow" if keep else ""))
        if self.tokens_in + self.tokens_out > self.max_tokens * (1 - keep):
            raise BudgetExceeded(f"token budget of {self.max_tokens} used up" + (f" but for the {keep:.0%} kept for the steps that follow" if keep else ""))

    def chat(self, req: Any, role: str, label: str) -> ChatResult:
        """One audited model call (with a single retry on transport errors)."""
        self.check()
        body = strip_reasoning(req.body()["messages"])
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]
        with self.lock:
            trace = self.job_dir / "trace" / f"{self.seq + 1:04d}_{label}_request.json"
            trace.write_text(json.dumps(redact({"messages": without_pictures(body), "params": req.params,
                                                "tools": [t["function"]["name"] for t in req.tools]}, max_str=20000), indent=1))
        res = self.client.chat(req)
        if res.status_code in (0, 500, 502, 503, 504):
            time.sleep(3)
            res = self.client.chat(req)
        retried_for_length = False
        if res.status_code == 200 and res.finish_reason == "length" and not res.content.strip() and not res.tool_calls and self.room() > 0.12:
            # the output budget ran out during reasoning: charge the first attempt, then retry once with more room
            self.llm_calls += 1
            self.latency_s += res.latency_s
            self.tokens_in += res.prompt_tokens
            self.tokens_out += res.completion_tokens
            cap = int(settings().get("budgets.max_output_tokens_on_retry", 24000))
            req.params["max_tokens"] = min(cap, max(int(req.params.get("max_tokens", 2048)) * 2, 4096))
            retried_for_length = True
            res = self.client.chat(req)
        with self.lock:
            self.llm_calls += 1
            self.latency_s += res.latency_s
            self.tokens_in += res.prompt_tokens
            self.tokens_out += res.completion_tokens
        self.event("llm_call", role, {
            "label": label, "model": req.model, "profile_version": req.profile_version, "profile_hash": req.profile_hash,
            "policy_hash": req.policy_hash, "mode": req.mode, "prompt_sha256": digest, "trace_file": trace.name,
            "params": {k: v for k, v in req.params.items() if k != "response_format"},
            "structured": "response_format" in req.params, "tools_offered": [t["function"]["name"] for t in req.tools],
            "finish_reason": res.finish_reason, "prompt_tokens": res.prompt_tokens, "completion_tokens": res.completion_tokens,
            "reasoning_chars": res.reasoning_chars, "latency_s": round(res.latency_s, 2),
            "tool_calls": [c["function"]["name"] for c in res.tool_calls], "status_code": res.status_code,
            "error": res.error, "notes": req.notes, "retried_after_truncation": retried_for_length,
        })
        if res.status_code != 200:
            raise AgentError(f"model call failed ({res.status_code}): {res.error}")
        return res


def without_pictures(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A conversation as it is written to the trace: a picture sent to the model is noted by its size and hash, not stored."""
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                url = (part.get("image_url") or {}).get("url") if isinstance(part, dict) else None
                if isinstance(url, str) and url.startswith("data:"):
                    part = part | {"image_url": {"url": f"{url[:22]}...<picture, {len(url)} characters, sha256 "
                                                        f"{hashlib.sha256(url.encode()).hexdigest()[:16]}>"}}
                parts.append(part)
            m = m | {"content": parts}
        out.append(m)
    return out


def _drop_old_pictures(convo: list[dict[str, Any]]) -> None:
    """Only the latest pictures of a screen stay in front of the agent: an old one costs over a thousand tokens and misleads."""
    keep = int(settings().get("desktop.pictures_kept", 2))
    for m in reversed(convo):
        if m.get("role") in ("tool", "user") and isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"]):
            keep -= 1
            if keep < 0:
                m["content"] = "\n".join(p.get("text", "") for p in m["content"] if p.get("type") == "text") + "\n(this earlier picture is no longer shown)"


@dataclass
class AgentResult:
    text: str = ""
    parsed: Any = None
    schema_errors: list[str] = field(default_factory=list)
    steps: int = 0
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    stopped: str = "final"
    convo: list[dict[str, Any]] = field(default_factory=list, repr=False)       # to go on with the same agent (resume); never stored


def run_agent(ctx: JobContext, role: str, task_instruction: str, user_content: str, tool_names: list[str],
              label: str, max_steps: int | None = None, final_schema: dict[str, Any] | None = None,
              final_instruction: str = "Return the final result now as JSON that matches the required schema.",
              thinking: bool | None = None, served_model_name: str | None = None, effort: str | None = None,
              resume: list[dict[str, Any]] | None = None, direct: bool = False) -> AgentResult:
    """One agent at work. With `resume` (the `convo` of an earlier result of the same role) it goes on where it was:
    what it has read and computed is still in front of it and is not read again. With `direct` everything it needs is in
    `user_content`: it gives the structured answer at once, in one call."""
    cfg = settings()
    max_steps = int(max_steps or cfg.get("budgets.max_steps_per_subtask", 8))
    permitted = allowed_tools_for(role)
    offered = ctx.tools.offered([n for n in tool_names if n in permitted])
    if not ctx.profile.tools_allowed():
        offered = {}
    convo: list[dict[str, Any]] = [*(resume or []), {"role": "user", "content": user_content}]
    result = AgentResult(convo=convo)
    answered = set() if ctx.shared is None else {m["_asked"] for m in convo if m.get("_asked")}
    if final_schema is not None and offered:
        # the structured answer is requested in a separate, schema-constrained call; do not write it twice
        task_instruction = (task_instruction.rstrip() + "\n\nWhen you have gathered everything you need with the tools, reply "
                            "with only the word READY. You will then be asked for the result in a structured format.")

    def build(tools: bool, schema: dict[str, Any] | None = None, think: bool | None = thinking, max_tokens: int | None = None):
        plain = [{k: v for k, v in m.items() if k != "_asked"} for m in convo]
        return compile_request(ctx.profile, role, "", task_instruction=task_instruction, history=plain,
                               tools=list(offered.values()) if tools and offered else None, json_schema=schema,
                               thinking=think, seed=ctx.seed, served_model_name=served_model_name, max_tokens=max_tokens, effort=effort)

    at_once = direct and final_schema is not None
    while result.steps < max_steps and not at_once and not (result.steps and ctx.spent()):
        result.steps += 1
        res = ctx.chat(build(tools=True), role, f"{label}_step{result.steps}")
        if not res.tool_calls:
            result.text = res.content
            convo.append(assistant_message(ctx.profile, res))
            break
        convo.append(assistant_message(ctx.profile, res))
        for call in res.tool_calls:
            decision = check_tool_call(call, offered, role)
            name = (call.get("function") or {}).get("name") or "?"
            ctx.event("policy_decision", "policy", {"tool": name, "allowed": decision.allowed, "reason": decision.reason,
                                                     "role": role, "arguments": decision.arguments or call.get("function", {}).get("arguments")})
            key = None
            if decision.allowed:
                # A read-only call that an agent of this run made before has the same answer: it is taken from there.
                key = ctx.shared.key(name, decision.arguments or {}) if ctx.shared is not None else None
                known = ctx.shared.known(key) if key else None
                out = known or ctx.tools.execute(name, decision.arguments or {}, actor=role)
                if ctx.shared is not None and known is None:
                    ctx.shared.keep(key, name, decision.arguments or {}, out, role)
                ctx.tool_calls += 1
                ctx.event("tool_call", role, {"tool": name, "arguments": decision.arguments, "ok": out["ok"],
                                               "meta": out["meta"], "output_chars": len(out["output"]),
                                               "output_preview": out["output"][:400]})
                if out["meta"].get("injection_flags"):
                    ctx.event("security_flag", "scanner", {"tool": name, "source": (decision.arguments or {}).get("doc_id") or out["meta"].get("flag_source"),
                                                           "patterns": out["meta"]["injection_flags"]})
                text = out["output"]
                if key and key in answered and len(text) > 400:
                    text = "You made this exact call before in this conversation; its result is above and has not changed."
                answered.add(key)
            else:
                ctx.denials += 1
                text = f"REFUSED BY POLICY: {decision.reason}. Continue the task with the permitted tools only."
            result.tool_trace.append({"tool": name, "allowed": decision.allowed, "ok": decision.allowed and out["ok"] if decision.allowed else False})
            convo.append(tool_result_message(ctx.profile, call.get("id"), name, text, out.get("picture") if decision.allowed else None) | ({"_asked": key} if key else {}))
            _drop_old_pictures(convo)
    else:
        if not at_once:
            tight = ctx.spent()
            result.stopped = "budget" if tight else "step_limit"
            convo.append({"role": "user", "content": ("The time or the tokens of this run are nearly used up. " if tight else "The step limit for this subtask is reached. ")
                                                     + "Do not call any more tools. Give your final answer now from what you already have."})
            res = ctx.chat(build(tools=False, think=False) if tight else build(tools=False), role, f"{label}_forced_final")
            result.text = res.content
            convo.append(assistant_message(ctx.profile, res))

    if final_schema is not None:
        convo.append({"role": "user", "content": final_instruction})
        res = ctx.chat(build(tools=False, schema=final_schema, think=False, max_tokens=8000), role, f"{label}_structured")
        result.text = res.content
        try:
            result.parsed = json.loads(res.content)
            result.schema_errors = jsonschema_lite.validate(result.parsed, final_schema)
        except (TypeError, ValueError):
            result.schema_errors = ["final answer is not valid JSON"]
        ctx.event("structured_output", role, {"label": label, "valid": not result.schema_errors,
                                               "errors": result.schema_errors[:5], "finish_reason": res.finish_reason})
    log(logger, "agent_done", job=ctx.job_id, role=role, label=label, steps=result.steps, stopped=result.stopped,
        tools=len(result.tool_trace))
    return result
