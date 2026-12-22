"""Typed contracts shared across modules. The ModelPromptProfile is the centre of the system."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

Tri = bool | Literal["unknown"]  # verified true / verified false / unknown
Confidence = Literal["high", "medium", "low"]
EvidenceKind = Literal[
    "official_docs",      # model developer documentation / cookbook
    "model_card",         # official Hugging Face model card
    "chat_template",      # derived by executing the canonical chat template
    "tokenizer_config",
    "generation_config",
    "model_config",
    "hardware_recipe",    # NVIDIA DGX Spark recipe for this exact model/backend/hardware
    "backend_docs",       # vLLM / SGLang / llama.cpp docs for the pinned version
    "hub_metadata",
    "test_result",        # measured against the live runtime
    "inference",          # reasoned from other facts; lowest standing
    "operator",
]
MODEL_STATES = [
    "discovered", "documented", "compatibility_checked", "staged", "benchmarked",
    "awaiting_approval", "approved", "active", "rejected", "quarantined",
]


class SourceRecord(BaseModel):
    key: str
    url: str
    kind: EvidenceKind
    trust: Literal["official", "hardware_vendor", "backend", "third_party", "community"]
    fetched_at: str
    revision: str | None = None
    sha256: str | None = None
    bytes: int = 0
    status: Literal["fetched", "unavailable", "stale", "skipped", "cached"]
    note: str = ""
    confidence: Confidence = "medium"
    review_status: Literal["unreviewed", "auto_checked", "human_reviewed"] = "auto_checked"
    changed_since_last: bool = False
    snapshot_path: str | None = None


class Evidence(BaseModel):
    source: str                      # SourceRecord.key, "test:<name>" or "inference"
    kind: EvidenceKind
    excerpt: str = ""
    confidence: Confidence = "medium"


class Conflict(BaseModel):
    field: str
    values: list[dict[str, Any]]     # [{"source": key, "value": ...}]
    resolution: str
    chosen: Any = None
    needs_live_test: bool = True
    resolved_by_test: str | None = None


class ToolCalling(BaseModel):
    supported: Tri = "unknown"
    request_schema: str = "unknown"          # e.g. "openai_tools_json_schema"
    wire_format: str = "unknown"             # what the chat template serialises
    parser_name: str | None = None
    server_flags: list[str] = Field(default_factory=list)
    tool_result_role: str | None = None
    example_request: dict[str, Any] | None = None
    example_response: dict[str, Any] | None = None


class Reasoning(BaseModel):
    supported: Tri = "unknown"
    default_enabled: Tri = "unknown"
    toggle_and_kwargs: dict[str, Any] = Field(default_factory=dict)
    parser_name: str | None = None
    response_field: str | None = None
    notes: list[str] = Field(default_factory=list)


class Sampling(BaseModel):
    defaults: dict[str, Any] = Field(default_factory=dict)
    modes: dict[str, dict[str, Any]] = Field(default_factory=dict)
    ranges: dict[str, Any] = Field(default_factory=dict)


class ModelPromptProfile(BaseModel):
    schema_version: int = 1
    profile_version: int = 0
    model_id: str
    model_revision: str
    backend: Literal["vllm", "sglang", "llamacpp", "other"] = "other"
    backend_version: str | None = None
    architecture: str | None = None
    quantization: str | None = None
    license: str | None = None
    model_role: Literal["planner", "executor", "extractor", "multimodal", "other"] = "other"
    supports_system_role: Tri = "unknown"
    supports_developer_role: Tri = "unknown"
    native_chat_template: dict[str, Any] = Field(default_factory=dict)
    message_schema: dict[str, Any] = Field(default_factory=dict)
    system_prompt_guidance: list[str] = Field(default_factory=list)
    recommended_system_instruction: str = ""
    recommended_task_instructions: dict[str, str] = Field(default_factory=dict)
    role_settings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    tool_calling: ToolCalling = Field(default_factory=ToolCalling)
    reasoning: Reasoning = Field(default_factory=Reasoning)
    multimodal: dict[str, Any] = Field(default_factory=dict)
    structured_output: dict[str, Any] = Field(default_factory=dict)
    sampling: Sampling = Field(default_factory=Sampling)
    stop_sequences: list[str] = Field(default_factory=list)
    eos_token_ids: list[int] = Field(default_factory=list)
    context_limit: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)
    security_notes: list[str] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    sources: list[SourceRecord] = Field(default_factory=list)
    provenance: dict[str, list[Evidence]] = Field(default_factory=dict)
    profile_status: Literal["draft", "validated", "approved", "quarantined"] = "draft"
    last_verified_at: str | None = None
    extraction_hash: str = ""        # hash of the source-derived draft, to detect documentation changes

    def content_hash(self) -> str:
        """Hash of everything that changes model behaviour (not timestamps or status)."""
        body = self.model_dump(exclude={"profile_version", "profile_status", "last_verified_at", "sources",
                                        "extraction_hash"})
        return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()

    def tools_allowed(self) -> bool:
        """No verified profile = no autonomous tool execution."""
        return self.profile_status in ("validated", "approved") and self.tool_calling.supported is True

    def add_evidence(self, field: str, ev: Evidence) -> None:
        """Append evidence; a repeated test result replaces its earlier entry instead of piling up."""
        items = self.provenance.setdefault(field, [])
        if ev.source.startswith("test:"):
            items[:] = [e for e in items if e.source != ev.source]
        if not any(e.source == ev.source and e.excerpt == ev.excerpt for e in items):
            items.append(ev)


class ToolSpec(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]

    def openai(self) -> dict[str, Any]:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                   "parameters": self.parameters}}


class CompiledRequest(BaseModel):
    """What the adapter sends to an OpenAI-compatible endpoint, plus audit metadata."""
    model: str
    messages: list[dict[str, Any]]
    params: dict[str, Any] = Field(default_factory=dict)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    profile_version: int = 0
    profile_hash: str = ""
    policy_hash: str = ""
    role: str = "assistant"
    mode: str = "default"
    notes: list[str] = Field(default_factory=list)

    def body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "messages": self.messages, **self.params}
        if self.tools:
            body["tools"] = self.tools
            body.setdefault("tool_choice", "auto")
        return body


class ChatResult(BaseModel):
    content: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    finish_reason: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_chars: int = 0          # length only; the text itself is never stored
    latency_s: float = 0.0
    status_code: int = 200
    error: str | None = None
    raw_reasoning: str | None = Field(default=None, exclude=True)  # in-memory only, for multi-turn continuity
