"""Deterministic policy gate. Every tool call passes here before anything executes."""
from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel

from .. import jsonschema_lite
from ..config import settings
from ..schemas import ToolSpec

_FORBIDDEN_CODE = [
    (re.compile(r"\bsubprocess\b|\bos\.system\b|\bos\.popen\b|\bpty\b"), "spawning processes"),
    (re.compile(r"\bsocket\b|\burllib\b|\brequests\b|\bhttpx\b|\bhttp\.client\b|\bftplib\b|\bsmtplib\b"), "network access"),
    (re.compile(r"\bctypes\b|\bimportlib\b|__import__\s*\("), "dynamic loading"),
    (re.compile(r"/etc/|/root|/home/|\.ssh|/proc/|/sys/|docker\.sock"), "host paths outside the sandbox"),
    (re.compile(r"\bshutil\.rmtree\b|\bos\.remove\b.*\/data|\bos\.chmod\b"), "destructive file operations"),
]


MEMORY_TOOLS = ("recall_memory", "remember")


class PolicyDecision(BaseModel):
    allowed: bool
    reason: str
    tool: str | None = None
    arguments: dict[str, Any] | None = None


def allowed_tools_for(role: str) -> list[str]:
    return list((settings().policy.get("tool_permissions") or {}).get(role, []))


def check_tool_call(call: dict[str, Any], offered: dict[str, ToolSpec], role: str) -> PolicyDecision:
    """Validate one model-proposed tool call. Unknown, unauthorised or malformed calls are refused."""
    fn = (call or {}).get("function") or {}
    name = fn.get("name")
    if not isinstance(name, str) or not name:
        return PolicyDecision(allowed=False, reason="tool call has no function name")
    if name not in offered:
        return PolicyDecision(allowed=False, reason=f"'{name}' is not a tool offered for this step", tool=name)
    if name not in allowed_tools_for(role):
        return PolicyDecision(allowed=False, reason=f"role '{role}' is not permitted to use '{name}'", tool=name)
    raw = fn.get("arguments")
    if isinstance(raw, str):
        try:
            args = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return PolicyDecision(allowed=False, reason="arguments are not valid JSON", tool=name)
    else:
        args = raw if raw is not None else {}
    if not isinstance(args, dict):
        return PolicyDecision(allowed=False, reason="arguments must be a JSON object", tool=name)
    errors = jsonschema_lite.validate(args, offered[name].parameters)
    if errors:
        return PolicyDecision(allowed=False, reason="arguments violate the tool schema: " + "; ".join(errors[:3]), tool=name)
    for key in ("doc_id", "name", "path"):
        val = args.get(key)
        if isinstance(val, str) and (val.startswith(("/", "~")) or ".." in val or "\x00" in val):
            return PolicyDecision(allowed=False, reason=f"argument '{key}' tries to leave the permitted folder", tool=name)
    if name in ("run_python", "build_tool"):
        for pattern, what in _FORBIDDEN_CODE:
            if name == "build_tool" and what in ("spawning processes", "dynamic loading", "destructive file operations"):
                continue                                   # a tool the user is shown first; its container has no network and holds nothing else
            if pattern.search(args.get("code", "") + "\n" + args.get("test", "")):
                return PolicyDecision(allowed=False, reason=f"code refused before execution: {what} is not permitted", tool=name)
    if name == "web_fetch" and not settings().get("web_research.enabled", False):
        return PolicyDecision(allowed=False, reason="web research is disabled by policy", tool=name)
    if name in MEMORY_TOOLS and not (settings().get("agent_memory.enabled", True)):
        return PolicyDecision(allowed=False, reason="the agent memory is switched off on this machine", tool=name)
    return PolicyDecision(allowed=True, reason="within policy", tool=name, arguments=args)


def check_plan(plan: dict[str, Any]) -> list[str]:
    """Validate a planner's JSON plan against fixed limits and known step types."""
    cfg = settings()
    problems: list[str] = []
    steps = plan.get("subtasks") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps:
        return ["plan has no subtasks"]
    if len(steps) > int(cfg.get("budgets.max_subtasks", 6)):
        problems.append(f"plan has {len(steps)} subtasks; the limit is {cfg.get('budgets.max_subtasks', 6)}")
    kinds = {"extraction", "analysis", "verification", "report"}
    seen = set()
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            problems.append(f"subtask {i} is not an object")
            continue
        if step.get("type") not in kinds:
            problems.append(f"subtask {i} has unknown type {step.get('type')!r}")
        seen.add(step.get("type"))
        if not isinstance(step.get("description"), str) or len(step.get("description", "")) < 8:
            problems.append(f"subtask {i} lacks a description")
    for needed in ("extraction", "verification", "report"):
        if needed not in seen:
            problems.append(f"plan is missing a '{needed}' subtask")
    return problems
