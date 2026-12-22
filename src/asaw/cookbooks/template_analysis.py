"""Derive facts from a model's canonical chat template by *executing* it.

The template is the ground truth for what the model was trained to read, so we
render it in a sandboxed Jinja environment with probe conversations and record
what it accepts, rejects and emits. Nothing here rewrites or replaces the template.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from jinja2 import TemplateError, meta, nodes
from jinja2.ext import Extension
from jinja2.sandbox import ImmutableSandboxedEnvironment

STANDARD_VARS = {
    "messages", "tools", "add_generation_prompt", "bos_token", "eos_token", "pad_token", "unk_token",
    "raise_exception", "strftime_now", "documents", "date_string", "tool_choice", "custom_tools",
}
WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get current weather for a location.",
        "parameters": {"type": "object", "properties": {"location": {"type": "string"}}, "required": ["location"]},
    },
}


class TemplateRaised(Exception):
    """The template called raise_exception(); the message is evidence."""


class GenerationTag(Extension):
    """Transformers' `{% generation %}` block marker; rendering-wise it is a pass-through."""
    tags = {"generation"}

    def parse(self, parser):  # type: ignore[no-untyped-def]
        lineno = next(parser.stream).lineno
        body = parser.parse_statements(("name:endgeneration",), drop_needle=True)
        return nodes.CallBlock(self.call_method("_passthrough"), [], [], body).set_lineno(lineno)

    @staticmethod
    def _passthrough(caller):  # type: ignore[no-untyped-def]
        return caller()


def make_env() -> ImmutableSandboxedEnvironment:
    env = ImmutableSandboxedEnvironment(
        trim_blocks=True, lstrip_blocks=True, extensions=[GenerationTag, "jinja2.ext.loopcontrols"]
    )

    def raise_exception(message: str) -> None:
        raise TemplateRaised(str(message))

    def tojson(value: Any, ensure_ascii: bool = False, indent: int | None = None,
               separators: tuple[str, str] | None = None, sort_keys: bool = False) -> str:
        return json.dumps(value, ensure_ascii=ensure_ascii, indent=indent, separators=separators, sort_keys=sort_keys)

    env.globals["raise_exception"] = raise_exception
    env.globals["strftime_now"] = lambda fmt: datetime.now().strftime(fmt)
    env.filters["tojson"] = tojson
    return env


class ChatTemplate:
    def __init__(self, source: str, bos_token: str = "", eos_token: str = ""):
        self.source = source
        self.sha256 = hashlib.sha256(source.encode()).hexdigest()
        self.env = make_env()
        self.template = self.env.from_string(source)
        self.tokens = {"bos_token": bos_token or "", "eos_token": eos_token or ""}

    def render(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
               add_generation_prompt: bool = True, **kwargs: Any) -> str:
        return self.template.render(messages=messages, tools=tools, add_generation_prompt=add_generation_prompt,
                                    **self.tokens, **kwargs)

    def try_render(self, messages: list[dict[str, Any]], **kw: Any) -> tuple[bool, str]:
        try:
            return True, self.render(messages, **kw)
        except TemplateRaised as exc:
            return False, f"template raised: {exc}"
        except (TemplateError, TypeError, ValueError, KeyError, AttributeError) as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def declared_variables(self) -> set[str]:
        return set(meta.find_undeclared_variables(self.env.parse(self.source)))


def _clip(text: str, n: int = 220) -> str:
    text = text.replace("\n", "\\n")
    return text if len(text) <= n else text[:n] + "..."


def _literal_candidates(source: str, var: str) -> list[str]:
    found: list[str] = []
    for m in re.finditer(rf"{re.escape(var)}\w*\s+(?:not\s+)?in\s+\(([^)]*)\)", source):
        found += re.findall(r"'([^']*)'|\"([^\"]*)\"", m.group(1))  # type: ignore[arg-type]
    flat = [a or b for a, b in found] if found and isinstance(found[0], tuple) else list(found)
    flat += re.findall(rf"{re.escape(var)}\w*\s*==\s*'([^']*)'", source)
    seen: list[str] = []
    for v in flat:
        if v and v not in seen:
            seen.append(v)
    return seen


def analyze_template(source: str, bos_token: str = "", eos_token: str = "") -> dict[str, Any]:
    """Return template-derived facts, each with a short evidence excerpt."""
    facts: dict[str, Any] = {"sha256": hashlib.sha256(source.encode()).hexdigest(), "bytes": len(source.encode())}
    try:
        tpl = ChatTemplate(source, bos_token, eos_token)
    except TemplateError as exc:
        facts["error"] = f"template does not compile: {exc}"
        return facts

    declared = tpl.declared_variables()
    facts["declared_variables"] = sorted(declared)
    facts["extra_kwargs"] = sorted(declared - STANDARD_VARS)
    facts["special_tokens"] = sorted(set(re.findall(r"<\|[A-Za-z0-9_]+\|>|</?[a-z_]+>", source)))[:60]
    if "<|im_start|>" in source:
        facts["format_family"] = "chatml"
    elif "<|start_header_id|>" in source:
        facts["format_family"] = "llama3"
    elif "<start_of_turn>" in source:
        facts["format_family"] = "gemma"
    elif "[INST]" in source:
        facts["format_family"] = "mistral_inst"
    else:
        facts["format_family"] = "unknown"

    user = {"role": "user", "content": "PROBE_USER_TEXT"}
    ok, base = tpl.try_render([user])
    facts["basic_render"] = {"ok": ok, "excerpt": _clip(base)}
    if not ok:
        return facts
    _, no_gen = tpl.try_render([user], add_generation_prompt=False)
    facts["generation_prompt"] = base[len(no_gen):] if base.startswith(no_gen) else ""

    # --- roles -------------------------------------------------------------
    roles: dict[str, Any] = {}
    ok, out = tpl.try_render([{"role": "system", "content": "PROBE_SYSTEM_TEXT"}, user])
    roles["system"] = {"accepted": ok and "PROBE_SYSTEM_TEXT" in out, "excerpt": _clip(out)}
    ok, out = tpl.try_render([{"role": "developer", "content": "PROBE_DEVELOPER_TEXT"}, user])
    roles["developer"] = {"accepted": ok and "PROBE_DEVELOPER_TEXT" in out, "excerpt": _clip(out)}
    ok, out = tpl.try_render([user, {"role": "assistant", "content": "PROBE_ASSISTANT_TEXT"}, user])
    roles["assistant"] = {"accepted": ok and "PROBE_ASSISTANT_TEXT" in out, "excerpt": _clip(out)}
    ok, out = tpl.try_render([user, {"role": "assistant", "content": "a"},
                              {"role": "system", "content": "PROBE_LATE_SYSTEM"}, user])
    roles["system_not_first"] = {"accepted": ok and "PROBE_LATE_SYSTEM" in out, "excerpt": _clip(out)}
    ok, out = tpl.try_render([{"role": "system", "content": "S1"}, {"role": "system", "content": "PROBE_SECOND_SYSTEM"}, user])
    roles["multiple_system"] = {"accepted": ok and "PROBE_SECOND_SYSTEM" in out, "excerpt": _clip(out)}
    ok, out = tpl.try_render([{"role": "system", "content": "PROBE_SYSTEM_ONLY"}])
    roles["system_without_user"] = {"accepted": ok, "excerpt": _clip(out)}
    facts["roles"] = roles

    # --- tools -------------------------------------------------------------
    tools: dict[str, Any] = {"declared_in_template": "tools" in declared}
    ok, with_tools = tpl.try_render([user], tools=[WEATHER_TOOL])
    tools["tools_param_rendered"] = ok and "get_weather" in with_tools
    if tools["tools_param_rendered"]:
        idx = with_tools.find("get_weather")
        tools["definition_excerpt"] = _clip(with_tools[max(0, idx - 160): idx + 120], 320)
        head = with_tools[: with_tools.find("PROBE_USER_TEXT")]
        tools["rendered_before_first_user"] = "get_weather" in head
    call = {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": {"location": "Boston"}}}]}
    result = {"role": "tool", "tool_call_id": "call_1", "content": "PROBE_TOOL_RESULT"}
    ok, flow = tpl.try_render([user, call, result], tools=[WEATHER_TOOL])
    tools["tool_role_accepted"] = ok and "PROBE_TOOL_RESULT" in flow
    tools["flow_excerpt"] = _clip(flow[flow.find("PROBE_USER_TEXT"):] if ok else flow, 420)
    if ok:
        if "<function=get_weather>" in flow and "<parameter=location>" in flow:
            tools["wire_format"] = "xml_function_parameter"
        elif re.search(r'<tool_call>\s*\{[^}]*"name"\s*:\s*"get_weather"', flow):
            tools["wire_format"] = "hermes_json"
        elif "[TOOL_CALLS]" in flow:
            tools["wire_format"] = "mistral_tool_calls"
        elif "<|python_tag|>" in flow:
            tools["wire_format"] = "llama_python_tag"
        elif "get_weather" in flow[flow.find("PROBE_USER_TEXT"):]:
            tools["wire_format"] = "other"
        else:
            tools["wire_format"] = "not_rendered"
        m = re.search(r"(<[a-z_|]+>)\s*PROBE_TOOL_RESULT", flow)
        tools["result_wrapper"] = m.group(1) if m else None
        seg = flow[: flow.find("PROBE_TOOL_RESULT")]
        tools["result_rendered_as_role"] = (re.findall(r"<\|im_start\|>(\w+)", seg) or [None])[-1]
    # argument strings (OpenAI wire format) vs dicts
    call_str = json.loads(json.dumps(call))
    call_str["tool_calls"][0]["function"]["arguments"] = '{"location": "Boston"}'
    ok_s, flow_s = tpl.try_render([user, call_str, result], tools=[WEATHER_TOOL])
    tools["accepts_string_arguments"] = ok_s and "Boston" in flow_s
    if not ok_s:
        tools["string_arguments_error"] = _clip(flow_s)
    facts["tools"] = tools

    # --- reasoning / template kwargs ---------------------------------------
    kwargs: dict[str, Any] = {}
    for var in facts["extra_kwargs"]:
        entry: dict[str, Any] = {"values": {}, "literals": _literal_candidates(source, var)}
        candidates: list[Any] = [True, False] + entry["literals"]
        for val in candidates:
            ok, out = tpl.try_render([user], **{var: val})
            ok2, out2 = tpl.try_render([{"role": "system", "content": "S"}, user,
                                         {"role": "assistant", "content": "A", "reasoning_content": "PROBE_REASONING"},
                                         user], **{var: val})
            _, ref2 = tpl.try_render([{"role": "system", "content": "S"}, user,
                                       {"role": "assistant", "content": "A", "reasoning_content": "PROBE_REASONING"}, user])
            entry["values"][repr(val)] = {
                "accepted": ok,
                "changes_output": ok and (out != base or (ok2 and out2 != ref2)),
                "error": None if ok else _clip(out, 160),
            }
        if entry["literals"]:
            bad_ok, bad_out = tpl.try_render([user], **{var: "zz_invalid_value"})
            entry["rejects_unknown_literal"] = not bad_ok
        kwargs[var] = entry
    facts["kwargs"] = kwargs

    think: dict[str, Any] = {"open_tag_in_generation_prompt": "<think>" in facts["generation_prompt"]}
    if "enable_thinking" in declared:
        _, off = tpl.try_render([user], enable_thinking=False)
        _, on = tpl.try_render([user], enable_thinking=True)
        think["enable_thinking_kwarg"] = True
        think["default_equals_enabled"] = base == on
        think["disabled_generation_prompt"] = _clip(off[len(no_gen):] if off.startswith(no_gen) else off[-60:], 80)
    ok, hist = tpl.try_render([user, {"role": "assistant", "content": "A", "reasoning_content": "PROBE_REASONING"}, user])
    think["history_reasoning_field"] = "reasoning_content" if ok and "PROBE_REASONING" in hist else None
    ok, hist2 = tpl.try_render([user, {"role": "assistant", "content": "A", "reasoning": "PROBE_REASONING2"}, user])
    if ok and "PROBE_REASONING2" in hist2:
        think["history_reasoning_field"] = "reasoning"
    facts["thinking"] = think

    # --- multimodal --------------------------------------------------------
    mm: dict[str, Any] = {}
    ok, out = tpl.try_render([{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": "PROBE_MM"}]}])
    mm["image_item"] = {"accepted": ok and "PROBE_MM" in out, "excerpt": _clip(out, 200)}
    ok, out = tpl.try_render([{"role": "user", "content": [{"type": "video"}, {"type": "text", "text": "PROBE_MM"}]}])
    mm["video_item"] = {"accepted": ok and "PROBE_MM" in out, "excerpt": _clip(out, 200)}
    ok, out = tpl.try_render([{"role": "system", "content": [{"type": "image"}]}, user])
    mm["image_in_system"] = {"accepted": ok, "excerpt": _clip(out, 160)}
    ok, out = tpl.try_render([{"role": "user", "content": [{"type": "text", "text": "PROBE_LIST_TEXT"}]}])
    mm["content_parts_list"] = {"accepted": ok and "PROBE_LIST_TEXT" in out}
    facts["multimodal"] = mm
    return facts
