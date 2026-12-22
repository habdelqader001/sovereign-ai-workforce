"""Readable per-model cookbook report plus machine-readable metadata."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import settings
from ..schemas import ModelPromptProfile
from .sources import SourceBundle, slug


def _cell(value: Any, limit: int = 110) -> str:
    text = json.dumps(value, default=str) if not isinstance(value, str) else value
    text = text.replace("|", "\\|").replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "..."


def profile_markdown(profile: ModelPromptProfile) -> str:
    p = profile
    lines = [
        f"# Cookbook report: {p.model_id}",
        "",
        f"- Revision: `{p.model_revision}`",
        f"- Backend: {p.backend} {p.backend_version or '(version not pinned)'}",
        f"- Architecture: {p.architecture or 'unknown'} | Quantization: {p.quantization or 'unknown'} | License: {p.license or 'unknown'}",
        f"- Profile: version {p.profile_version}, status **{p.profile_status}**, last verified {p.last_verified_at or 'never'}",
        f"- Chat template: `{p.native_chat_template.get('identifier')}` sha256 `{p.native_chat_template.get('sha256')}` ({p.native_chat_template.get('format_family')})",
        "",
        "## Sources",
        "",
        "| Source | Kind | Trust | Status | Upstream revision | SHA-256 | Bytes | Changed | URL |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in p.sources:
        lines.append(f"| {s.key} | {s.kind} | {s.trust} | {s.status} | {(s.revision or '-')[:14]} | "
                     f"{(s.sha256 or '-')[:14]} | {s.bytes} | {'yes' if s.changed_since_last else 'no'} | {s.url} |")
    missing = [s for s in p.sources if s.status in ("unavailable", "skipped")]
    if missing:
        lines += ["", "### Sources that could not be used", ""]
        lines += [f"- `{s.key}`: {s.status} - {s.note or 'no detail'}" for s in missing]

    def val(x: Any) -> str:
        return _cell(x, 140)

    facts = [
        ("supports_system_role", p.supports_system_role), ("supports_developer_role", p.supports_developer_role),
        ("message_schema", p.message_schema), ("tool_calling.supported", p.tool_calling.supported),
        ("tool_calling.wire_format", p.tool_calling.wire_format), ("tool_calling.parser_name", p.tool_calling.parser_name),
        ("tool_calling.server_flags", p.tool_calling.server_flags), ("reasoning.supported", p.reasoning.supported),
        ("reasoning.default_enabled", p.reasoning.default_enabled), ("reasoning.parser_name", p.reasoning.parser_name),
        ("reasoning.response_field", p.reasoning.response_field),
        ("reasoning.toggle_and_kwargs", {k: v.get("values") for k, v in p.reasoning.toggle_and_kwargs.items()}),
        ("sampling.defaults", p.sampling.defaults), ("sampling.modes", p.sampling.modes),
        ("stop_sequences", p.stop_sequences), ("context_limit", p.context_limit),
        ("multimodal", p.multimodal), ("structured_output", p.structured_output),
    ]
    lines += ["", "## Profile fields", "", "| Field | Value |", "| --- | --- |"]
    lines += [f"| {k} | {val(v)} |" for k, v in facts]

    lines += ["", "## Field-level evidence", "", "| Field | Source | Kind | Confidence | Excerpt |", "| --- | --- | --- | --- | --- |"]
    for field in sorted(p.provenance):
        for ev in p.provenance[field]:
            lines.append(f"| {field} | {ev.source} | {ev.kind} | {ev.confidence} | {_cell(ev.excerpt, 150)} |")

    lines += ["", "## Conflicts between sources", ""]
    if not p.conflicts:
        lines.append("None detected.")
    for c in p.conflicts:
        lines += [f"- **{c.field}**: " + "; ".join(f"`{v.get('source')}` says `{_cell(v.get('value'), 60)}`" for v in c.values),
                  f"  - Resolution: {c.resolution}",
                  f"  - Chosen: `{_cell(c.chosen, 80)}`" + (f" | confirmed by test `{c.resolved_by_test}`" if c.resolved_by_test
                                                           else (" | **needs a live test**" if c.needs_live_test else ""))]

    rt = p.runtime
    lines += ["", "## Runtime the profile was derived for", "",
              f"- Recipe: `{rt.get('recipe_id')}` (status {rt.get('recipe_status')}, recipes commit `{(rt.get('recipes_commit') or '-')[:12]}`)",
              f"- Image: `{rt.get('image')}` digest `{rt.get('image_digest')}` (trust: {rt.get('image_trust')})",
              f"- Draft model for speculative decoding: {rt.get('draft_model') or 'none'}",
              f"- Server flags: `{_cell(rt.get('serve_flags'), 700)}`"]
    for lim in rt.get("limitations") or []:
        lines.append(f"- Recipe limitation: {_cell(lim, 400)}")

    lines += ["", "## Generated guidance (derived from verified facts)", ""]
    lines += [f"- {g}" for g in p.system_prompt_guidance] or ["- none"]
    lines += ["", "### Per-role settings", ""]
    lines += [f"- {t}" for t in p.recommended_task_instructions.values()]
    lines += ["", "## Security notes", ""]
    lines += [f"- {n}" for n in p.security_notes] or ["- none"]
    return "\n".join(lines) + "\n"


def write_cookbook_report(bundle: SourceBundle | None, profile: ModelPromptProfile) -> Path:
    out_dir = settings().root / "reports" / "cookbooks"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = slug(profile.model_id)
    md = out_dir / f"{name}.md"
    md.write_text(profile_markdown(profile))
    (out_dir / f"{name}.profile.json").write_text(profile.model_dump_json(indent=2))
    return md
