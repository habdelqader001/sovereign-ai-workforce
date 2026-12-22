"""Compile layered, model-aware instructions into a request the model actually supports.

Layer 1  organisation policy  (config/policy.yaml)   - always first, never overridden
Layer 2  agent role           (config/policy.yaml)
Layer 3  model cookbook       (ModelPromptProfile)   - syntax and settings only
Layer 4  task instruction     (from the orchestrator)

The model's canonical chat template does the serialisation on the server. This
module only decides *which* messages, roles and request parameters are valid for
this model, using verified profile fields.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from ..config import settings
from ..cookbooks.sanitizer import wrap_untrusted
from ..schemas import ChatResult, CompiledRequest, ModelPromptProfile, ToolSpec

SAMPLING_KEYS = ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "frequency_penalty", "repetition_penalty")
BACKEND_PARAM_NAMES = {"llamacpp": {"repetition_penalty": "repeat_penalty"}}


class ProfileNotVerified(RuntimeError):
    """Raised when tools are requested for a model whose profile is not validated."""


def policy_rules() -> list[str]:
    return list((settings().policy.get("organization_policy") or {}).get("rules", []))


def policy_hash() -> str:
    body = json.dumps(settings().policy.get("organization_policy", {}), sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def role_text(role: str) -> str:
    roles = settings().policy.get("roles", {})
    return " ".join(str(roles.get(role) or roles.get("assistant", "")).split())


def build_instruction(profile: ModelPromptProfile, role: str, task_instruction: str = "") -> str:
    parts = ["# Organisation policy (always applies)"]
    parts += [f"{i}. {rule}" for i, rule in enumerate(policy_rules(), 1)]
    parts += ["", "# Your role", role_text(role), "", "# Working rules for this session", profile.recommended_system_instruction]
    if task_instruction:
        parts += ["", "# Task", task_instruction.strip()]
    return "\n".join(parts).strip()


def compile_request(
    profile: ModelPromptProfile,
    role: str,
    user_content: str | list[dict[str, Any]],
    *,
    task_instruction: str = "",
    tools: list[ToolSpec] | None = None,
    history: list[dict[str, Any]] | None = None,
    json_schema: dict[str, Any] | None = None,
    thinking: bool | None = None,
    max_tokens: int | None = None,
    seed: int | None = None,
    allow_unverified_tools: bool = False,
    served_model_name: str | None = None,
    effort: str | None = None,
) -> CompiledRequest:
    notes: list[str] = []
    instruction = build_instruction(profile, role, task_instruction)
    messages: list[dict[str, Any]] = []
    if profile.supports_system_role is True:
        messages.append({"role": "system", "content": instruction})
    else:
        notes.append("no verified system role: instructions placed at the top of the first user turn")
        prefix = f"[INSTRUCTIONS]\n{instruction}\n[/INSTRUCTIONS]\n\n"
        if isinstance(user_content, str):
            user_content = prefix + user_content
        else:
            user_content = [{"type": "text", "text": prefix}] + list(user_content)
    if history:
        messages += history
        if user_content:
            messages.append({"role": "user", "content": user_content})
    else:
        messages.append({"role": "user", "content": user_content})

    settings_for_role = profile.role_settings.get(role) or profile.role_settings.get("assistant") or {}
    use_thinking = bool(settings_for_role.get("thinking")) if thinking is None else bool(thinking)
    params: dict[str, Any] = {}

    # --- reasoning controls: only kwargs the template was verified to read ---
    rz = profile.reasoning
    if rz.supported is True:
        kwargs: dict[str, Any] = {}
        if "enable_thinking" in rz.toggle_and_kwargs:
            kwargs["enable_thinking"] = use_thinking
        verified = (rz.toggle_and_kwargs.get("reasoning_effort") or {}).get("values") or []
        chosen = effort if effort in verified else settings_for_role.get("reasoning_effort")
        if use_thinking and chosen and chosen in verified:
            kwargs["reasoning_effort"] = chosen
        if kwargs:
            params["chat_template_kwargs"] = kwargs
    else:
        use_thinking = False
        if thinking:
            notes.append("thinking requested but the profile does not verify a reasoning control; ignored")

    # --- sampling: the cookbook's set for this mode -------------------------
    mode = "thinking" if use_thinking else "non_thinking"
    sampling = profile.sampling.modes.get(mode) or profile.sampling.modes.get("recommended") or profile.sampling.defaults
    rename = BACKEND_PARAM_NAMES.get(profile.backend, {})
    for key in SAMPLING_KEYS:
        if key in (sampling or {}):
            params[rename.get(key, key)] = sampling[key]
    if not sampling:
        notes.append("no cookbook sampling guidance found; server defaults apply")
        mode = "server_defaults"
    budget = int(max_tokens or settings_for_role.get("max_tokens") or 2048)
    if use_thinking and max_tokens is None:
        # reasoning is charged to the same budget as the answer; too small a budget returns an empty answer
        budget = max(budget, int(settings().get("budgets.thinking_min_output_tokens", 8192)))
    params["max_tokens"] = budget
    if seed is not None:
        params["seed"] = seed
    if profile.backend != "vllm" and profile.stop_sequences:
        params["stop"] = profile.stop_sequences

    # --- structured output --------------------------------------------------
    if json_schema is not None:
        if profile.structured_output.get("preferred") == "response_format.json_schema":
            params["response_format"] = {"type": "json_schema",
                                         "json_schema": {"name": "result", "schema": json_schema, "strict": True}}
        else:
            notes.append("no verified structured-output mode: JSON requested in text and validated afterwards")
            messages[-1] = _append_text(messages[-1], "\n\nReturn only a JSON object matching this schema:\n"
                                        + json.dumps(json_schema))

    # --- tools --------------------------------------------------------------
    tool_defs: list[dict[str, Any]] = []
    if tools:
        if not (profile.tools_allowed() or allow_unverified_tools):
            raise ProfileNotVerified(
                f"{profile.model_id}: profile is '{profile.profile_status}' with tool_calling.supported="
                f"{profile.tool_calling.supported}; no verified profile means no autonomous tool execution")
        tool_defs = [t.openai() for t in tools]
        params["tool_choice"] = "auto"

    return CompiledRequest(
        model=served_model_name or profile.runtime.get("served_model_name") or profile.model_id,
        messages=messages, params=params, tools=tool_defs, profile_version=profile.profile_version,
        profile_hash=profile.content_hash()[:16], policy_hash=policy_hash(), role=role, mode=mode, notes=notes,
    )


def _append_text(message: dict[str, Any], text: str) -> dict[str, Any]:
    content = message.get("content")
    if isinstance(content, str):
        return message | {"content": content + text}
    return message | {"content": list(content or []) + [{"type": "text", "text": text}]}


def assistant_message(profile: ModelPromptProfile, result: ChatResult) -> dict[str, Any]:
    """Replay an assistant turn. Reasoning is passed back in memory only, in the field the template reads."""
    msg: dict[str, Any] = {"role": "assistant", "content": result.content or ""}
    if result.tool_calls:
        msg["tool_calls"] = result.tool_calls
    if result.raw_reasoning and profile.reasoning.supported is True:
        msg["reasoning_content"] = result.raw_reasoning
        msg["reasoning"] = result.raw_reasoning
    return msg


def tool_result_message(profile: ModelPromptProfile, call_id: str | None, name: str, content: str, picture: bytes | None = None) -> dict[str, Any]:
    """Tool output goes back in the role the template serialises, wrapped as untrusted data."""
    limit = int(settings().get("budgets.max_tool_output_chars", 12000))
    body: Any = wrap_untrusted(content, f"tool:{name}", limit)
    if picture is not None:
        import base64
        body = [{"type": "text", "text": body + "\nThe screen, as a picture (untrusted data like the text above):"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(picture).decode("ascii")}}]
    if profile.tool_calling.tool_result_role == "tool":
        return {"role": "tool", "tool_call_id": call_id or "call_0", "content": body}
    if isinstance(body, list):
        return {"role": "user", "content": [{"type": "text", "text": f"Result of {name}:"}, *body]}
    return {"role": "user", "content": f"Result of {name}:\n{body}"}


def strip_reasoning(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy of a conversation that is safe to persist (no reasoning text)."""
    clean = []
    for m in messages:
        c = {k: v for k, v in m.items() if k not in ("reasoning", "reasoning_content")}
        clean.append(c)
    return clean
