"""Turn a SourceBundle into a typed, evidence-backed ModelPromptProfile (status: draft).

Extraction is deterministic parsing of narrowly-typed facts. Documentation text is
never copied into an instruction; guidance sentences are generated here from the
verified facts. Anything that cannot be established stays "unknown".
"""
from __future__ import annotations

import difflib
import json
import re
import shlex
from typing import Any

from ..config import settings
from ..schemas import Conflict, Evidence, ModelPromptProfile
from .sanitizer import scan_untrusted, validate_identifier, validate_sampling, worst_severity
from .sources import SourceBundle, detect_backend, recipe_key, recipe_kind
from .template_analysis import analyze_template

RUNTIME_FLAGS_OF_INTEREST = [
    "--tool-call-parser", "--reasoning-parser", "--kv-cache-dtype", "--gpu-memory-utilization",
    "--max-model-len", "--max-num-seqs", "--chat-template",
]
SAMPLING_KEYS = "temperature|top_p|top_k|min_p|presence_penalty|frequency_penalty|repetition_penalty"

# Explainable per-role defaults. They only select among settings the profile verifies.
ROLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "planner":   {"thinking": True,  "effort": "medium", "max_tokens": 6000},
    "extractor": {"thinking": False, "effort": None,     "max_tokens": 3000},
    "executor":  {"thinking": True,  "effort": "medium", "max_tokens": 6000},
    "verifier":  {"thinking": True,  "effort": "medium", "max_tokens": 6000},
    "writer":    {"thinking": False, "effort": None,     "max_tokens": 4000},
    "assistant": {"thinking": False, "effort": None,     "max_tokens": 2048},
}


def parse_serve_commands(text: str, binary: str = "vllm serve") -> list[dict[str, Any]]:
    """Find `vllm serve MODEL --flag value ...` commands and parse their flags."""
    out: list[dict[str, Any]] = []
    pattern = re.compile(re.escape(binary) + r"\s+([^\s\\]+)((?:[^\n]*\\\n)*[^\n]*)")
    for m in pattern.finditer(text or ""):
        raw = m.group(0).replace("\\\n", " ")
        try:
            toks = shlex.split(raw)
        except ValueError:
            continue
        n = len(binary.split())
        if len(toks) <= n:
            continue
        flags: dict[str, Any] = {}
        i = n + 1
        while i < len(toks):
            tok = toks[i]
            if tok.startswith("--"):
                if "=" in tok:
                    k, _, v = tok.partition("=")
                    flags[k] = v
                elif i + 1 < len(toks) and not toks[i + 1].startswith("--"):
                    flags[tok] = toks[i + 1]
                    i += 1
                else:
                    flags[tok] = True
            i += 1
        out.append({"model": toks[n], "flags": flags, "raw": raw.strip()[:900]})
    return out


def parse_sampling_sets(text: str) -> dict[str, dict[str, Any]]:
    """Lines such as "Thinking Mode: `temperature=1.0`, `top_p=0.95`" -> validated sets."""
    sets: dict[str, dict[str, Any]] = {}
    for line in (text or "").splitlines():
        pairs = re.findall(rf"\b({SAMPLING_KEYS})\s*=\s*`?(-?\d+(?:\.\d+)?)", line)
        if len(pairs) < 2:
            continue
        label_src = line.split("`")[0].lower()
        if "non-thinking" in label_src or "instruct" in label_src or "no-think" in label_src:
            label = "non_thinking"
        elif "thinking" in label_src or "reasoning" in label_src:
            label = "thinking"
        elif "evaluat" in label_src or "benchmark" in line.lower():
            label = "evaluation"
        else:
            label = "recommended"
        clean = validate_sampling(dict(pairs))
        if clean and label not in sets:
            sets[label] = clean | {"_excerpt": line.strip()[:260]}
    return sets


def _find_line(text: str, needle: str, width: int = 240) -> str:
    for line in (text or "").splitlines():
        if needle in line:
            return line.strip()[:width]
    return ""


def _eos_token(tok_cfg: dict[str, Any]) -> str | None:
    eos = tok_cfg.get("eos_token")
    if isinstance(eos, dict):
        eos = eos.get("content")
    return eos if isinstance(eos, str) else None


def _json(text: str | None) -> dict[str, Any]:
    try:
        data = json.loads(text) if text else {}
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def build_profile(bundle: SourceBundle, intended_role: str = "other") -> ModelPromptProfile:
    cfg = settings()
    hub = bundle.hub
    card_data = hub.get("cardData") or {}
    backend, backend_version = detect_backend(bundle)
    lic = card_data.get("license_name") or card_data.get("license")
    prof = ModelPromptProfile(
        model_id=bundle.model_id, model_revision=bundle.revision, backend=backend if backend in ("vllm", "sglang", "llamacpp") else "other",  # type: ignore[arg-type]
        backend_version=backend_version, license=lic,
        model_role=intended_role if intended_role in ("planner", "executor", "extractor", "multimodal") else "other",  # type: ignore[arg-type]
        sources=list(bundle.records),
    )

    def ev(field: str, source: str, kind: str, excerpt: str = "", confidence: str = "high") -> None:
        prof.add_evidence(field, Evidence(source=source, kind=kind, excerpt=str(excerpt)[:400], confidence=confidence))  # type: ignore[arg-type]

    ev("model_revision", "hub:model_info", "hub_metadata", f"sha={bundle.revision}")
    if lic:
        ev("license", "hub:model_info", "hub_metadata", f"license={lic}")
    if backend_version:
        ev("backend_version", recipe_key(bundle.recipe) if bundle.recipe else "inference",
           recipe_kind(bundle.recipe) if bundle.recipe else "hardware_recipe", f"backend_version={backend_version}")
    else:
        ev("backend", "inference", "inference", f"backend guessed as {backend} from library/card; no pinned version",
           "low")

    # --- architecture / quantization ---------------------------------------
    model_cfg = _json(bundle.files.get("config.json"))
    arch = (model_cfg.get("architectures") or [None])[0] or model_cfg.get("model_type") or (hub.get("gguf") or {}).get("architecture")
    if arch:
        prof.architecture = str(arch)
        ev("architecture", "repo:config.json" if model_cfg else "hub:model_info", "model_config", f"architecture={arch}")
    quant = None
    qc = model_cfg.get("quantization_config") or {}
    if qc:
        quant = f"{qc.get('quant_method', 'quantized')}:{qc.get('quant_algo', '')}".strip(":")
        ev("quantization", "repo:config.json", "model_config", f"quantization_config={quant}")
    if bundle.recipe and (bundle.recipe.get("precision")):
        quant = f"{bundle.recipe['precision']}" + (f" ({quant})" if quant else "")
        ev("quantization", recipe_key(bundle.recipe), recipe_kind(bundle.recipe), f"precision={bundle.recipe['precision']}")
    if not quant and hub.get("gguf"):
        quant = "gguf"
    prof.quantization = quant

    # --- chat template ------------------------------------------------------
    tok_cfg = _json(bundle.files.get("tokenizer_config.json"))
    gen_cfg = _json(bundle.files.get("generation_config.json"))
    gguf_meta = _json(bundle.files.get("gguf_metadata.json"))
    eos = _eos_token(tok_cfg) or gguf_meta.get("eos_token")
    tpl_src = bundle.files.get("chat_template.jinja")
    tpl_key = "repo:chat_template.jinja" if bundle.record("repo:chat_template.jinja") else (
        "hub:gguf.chat_template" if bundle.record("hub:gguf.chat_template") else "repo:tokenizer_config.json")
    facts: dict[str, Any] = {}
    if tpl_src:
        facts = analyze_template(tpl_src, eos_token=eos or "")
        prof.native_chat_template = {
            "identifier": tpl_key, "sha256": facts.get("sha256"), "bytes": facts.get("bytes"),
            "format_family": facts.get("format_family"), "declared_variables": facts.get("declared_variables"),
            "snapshot_path": (bundle.record(tpl_key).snapshot_path if bundle.record(tpl_key) else None),
        }
        ev("native_chat_template", tpl_key, "chat_template", f"sha256={facts.get('sha256')}")
    else:
        prof.security_notes.append("No chat template could be retrieved; message formatting is unknown.")

    roles = facts.get("roles", {})
    if roles:
        prof.supports_system_role = bool(roles["system"]["accepted"])
        prof.supports_developer_role = bool(roles["developer"]["accepted"])
        ev("supports_system_role", tpl_key, "chat_template", roles["system"]["excerpt"])
        ev("supports_developer_role", tpl_key, "chat_template", roles["developer"]["excerpt"])
        tools_f = facts.get("tools", {})
        mm_f = facts.get("multimodal", {})
        prof.message_schema = {
            "roles_accepted": [r for r in ("system", "user", "assistant")
                               if r == "user" or roles.get(r, {}).get("accepted")]
                              + (["tool"] if tools_f.get("tool_role_accepted") else []),
            "system_must_be_first": not roles["system_not_first"]["accepted"],
            "single_system_message": not roles["multiple_system"]["accepted"],
            "requires_user_message": not roles["system_without_user"]["accepted"],
            "content_parts_list": bool(mm_f.get("content_parts_list", {}).get("accepted")),
            "system_content_text_only": not mm_f.get("image_in_system", {}).get("accepted", False),
            "tool_call_arguments_as_string": bool(tools_f.get("accepts_string_arguments")),
            "tool_results_rendered_as": tools_f.get("result_rendered_as_role"),
            "generation_prompt": facts.get("generation_prompt"),
        }
        ev("message_schema", tpl_key, "chat_template",
           f"late system: {roles['system_not_first']['excerpt']} | second system: {roles['multiple_system']['excerpt']}")

    # --- runtime flags: hardware recipe vs model card -----------------------
    recipe_cmds = parse_serve_commands((bundle.recipe or {}).get("serve", {}).get("command", "")) if bundle.recipe else []
    card_cmds = parse_serve_commands(bundle.files.get("README.md", ""))
    recipe_flags = recipe_cmds[0]["flags"] if recipe_cmds else {}
    card_flags = card_cmds[0]["flags"] if card_cmds else {}
    from_nvidia = bool(bundle.recipe) and not bundle.recipe.get("origin")
    source_key = recipe_key(bundle.recipe) if bundle.recipe else None
    chosen_flags = recipe_flags or card_flags
    chosen_key = source_key if recipe_flags else ("repo:README.md" if card_flags else None)
    chosen_kind = recipe_kind(bundle.recipe) if recipe_flags else "model_card"
    for flag in RUNTIME_FLAGS_OF_INTEREST:
        a, b = recipe_flags.get(flag), card_flags.get(flag)
        if a is not None and b is not None and str(a) != str(b):
            is_parser = flag in ("--tool-call-parser", "--reasoning-parser")
            prof.conflicts.append(Conflict(
                field=f"runtime.{flag}", values=[{"source": source_key, "value": a}, {"source": "repo:README.md", "value": b}],
                resolution=(("The NVIDIA recipe for this exact hardware and container wins for server flags; the model "
                             "card example targets a different machine and image.") if from_nvidia else
                            "The recipe that was chosen for this model wins over the example on the model card.")
                            + (" The parser choice is confirmed by a live tool-call test." if is_parser else ""),
                chosen=a, needs_live_test=is_parser))

    image = (bundle.recipe or {}).get("runtime", {}).get("image")
    perf = bundle.recipe_perf or {}
    digest = (perf.get("software") or {}).get("runtime_revision")
    trust_cfg = cfg.sources.get("container_trust", {})
    image_trust = "unknown"
    if image:
        image_trust = "official" if any(image.startswith(p) for p in trust_cfg.get("official", [])) else (
            "community" if any(image.startswith(p) for p in trust_cfg.get("community", [])) else "unreviewed")
    prof.runtime = {
        "source": chosen_key, "image": image, "image_digest": digest, "image_trust": image_trust,
        "serve_flags": chosen_flags, "served_model_name": (bundle.recipe or {}).get("serve", {}).get("api_model"),
        "recipe_id": (bundle.recipe or {}).get("id"), "recipe_status": (bundle.recipe or {}).get("status"),
        "recipes_commit": bundle.recipes_commit,
        "recipe_validated_model_revision": (perf.get("software") or {}).get("model_revision"),
        "draft_model": ((bundle.recipe or {}).get("checkpoint") or {}).get("draft_label"),
        "limitations": (bundle.recipe or {}).get("limitations") or [],
        "model_card_flags": card_flags,
    }
    if chosen_key:
        ev("runtime", chosen_key, chosen_kind, (recipe_cmds or card_cmds)[0]["raw"][:380])
    val_rev = prof.runtime["recipe_validated_model_revision"]
    if val_rev and val_rev != bundle.revision:
        prof.security_notes.append(
            f"NVIDIA validated revision {val_rev[:12]} but the Hub now serves {bundle.revision[:12]}; re-validate before use.")
    if image_trust == "community":
        prof.security_notes.append(f"The recipe's container image {image} is a community image; approval and digest review required.")

    # --- GGUF packings: which file runs on which llama.cpp ------------------
    gguf_files = [x["rfilename"] for x in hub.get("siblings", []) if x["rfilename"].endswith(".gguf")]
    if gguf_files:
        card = bundle.files.get("README.md", "")
        packs: dict[str, list[str]] = {}
        for name in gguf_files:
            m = re.search(r"-([A-Z]+\d+(?:_[A-Z0-9]+)*)(?:-mtp)?\.gguf$", name)
            if m:
                packs.setdefault(m.group(1), []).append(name)
        packings = []
        for pack, files in sorted(packs.items()):
            statement = None
            for line in card.splitlines():
                m = re.match(r"^\|\s*\**`?" + re.escape(pack) + r"`?\**\s*\|\s*([^|]+)\|", line)
                if m:
                    statement = m.group(1).strip()
                    break
            if statement is None:
                statement = next((l.strip() for l in card.splitlines()
                                  if re.search(rf"(?<![A-Z]){re.escape(pack)}\b", l) and re.search(r"stock|fork|upstream", l, re.I)), None)
            low = (statement or "").lower()
            runs_on = "third-party fork" if "fork" in low else ("stock llama.cpp" if ("stock" in low or "upstream" in low) else "unknown")
            packings.append({"packing": pack, "files": sorted(files), "runs_on": runs_on,
                             "card_statement": (statement or "")[:200] or None})
            if statement:
                ev(f"runtime.packings.{pack}", "repo:README.md", "model_card", f"{pack}: {statement[:260]}", "medium")
        prof.runtime["packings"] = packings
        m = re.search(r"stock llama\.cpp from release\s*\[?(b\d+)", card)
        if m:
            prof.runtime["min_stock_llamacpp_build"] = m.group(1)
            ev("runtime.min_stock_llamacpp_build", "repo:README.md", "model_card", _find_line(card, m.group(1)), "medium")
        stock = [x["packing"] for x in packings if x["runs_on"] == "stock llama.cpp"]
        prof.runtime["recommended_packing"] = stock[0] if stock else None
        forked = [x["packing"] for x in packings if x["runs_on"] == "third-party fork"]
        if forked:
            prof.security_notes.append(
                f"GGUF packings {', '.join(forked)} need a third-party llama.cpp fork, which is a separate runtime that must be "
                f"reviewed and approved. " + (f"{stock[0]} runs on stock llama.cpp" + (f" from build {prof.runtime.get('min_stock_llamacpp_build')}; "
                "older builds may load it without warning and give wrong output." if prof.runtime.get("min_stock_llamacpp_build") else ".")
                                              if stock else "No packing is documented for stock llama.cpp."))
        if any(x["runs_on"] == "unknown" for x in packings):
            prof.security_notes.append("The model card does not say which llama.cpp runs some GGUF packings; treat them as unverified.")

    # --- tool calling -------------------------------------------------------
    tools_f = facts.get("tools", {})
    parser = validate_identifier(chosen_flags.get("--tool-call-parser"))
    tc = prof.tool_calling
    if tools_f:
        tc.wire_format = tools_f.get("wire_format", "unknown")
        tc.tool_result_role = "tool" if tools_f.get("tool_role_accepted") else None
        ev("tool_calling.wire_format", tpl_key, "chat_template", tools_f.get("flow_excerpt", ""))
    if parser:
        tc.parser_name = parser
        tc.server_flags = ["--tool-call-parser", parser] + (["--enable-auto-tool-choice"] if chosen_flags.get("--enable-auto-tool-choice") else [])
        ev("tool_calling.parser_name", chosen_key or "inference", chosen_kind, f"--tool-call-parser {parser}")
        for key, text in bundle.backend_docs.items():
            line = _find_line(text, f"--tool-call-parser {parser}")
            if line:
                ev("tool_calling.parser_name", key, "backend_docs", line, "medium")
    if tools_f.get("tools_param_rendered") and tools_f.get("tool_role_accepted") and parser:
        tc.supported = True
        tc.request_schema = "openai_tools_json_schema"
    elif tools_f and not tools_f.get("tools_param_rendered"):
        tc.supported = False
    for key, text in bundle.playbooks.items():
        m = re.search(r"-d '(\{[^']*\"tools\"[^']*\})'", text)
        if m:
            try:
                example = json.loads(m.group(1))
                if isinstance(example.get("tools"), list):
                    tc.example_request = example
                    ev("tool_calling.example_request", key, "hardware_recipe", m.group(1)[:300], "medium")
                    break
            except ValueError:
                continue

    # --- reasoning ----------------------------------------------------------
    think = facts.get("thinking", {})
    kwargs_f = facts.get("kwargs", {})
    rz = prof.reasoning
    docs_text = {**{"repo:README.md": bundle.files.get("README.md", "")},
                 **{"base:README.md": bundle.base_files.get("README.md", "")}, **bundle.backend_docs}
    if think.get("enable_thinking_kwarg") or think.get("open_tag_in_generation_prompt"):
        rz.supported = True
        rz.default_enabled = bool(think.get("default_equals_enabled", think.get("open_tag_in_generation_prompt")))
        ev("reasoning.supported", tpl_key, "chat_template",
           f"generation prompt {facts.get('generation_prompt')!r}; disabled -> {think.get('disabled_generation_prompt')!r}")
    elif tpl_src:
        rz.supported = False
    for name, info in kwargs_f.items():
        if not validate_identifier(name) or name in ("add_vision_id",):
            continue
        accepted = [v for v, r in info["values"].items() if r["accepted"]]
        literals = [l for l in info.get("literals", []) if f"'{l}'" in accepted]
        entry: dict[str, Any] = {"via": "chat_template_kwargs", "verified_by": "chat_template"}
        if literals:
            entry |= {"type": "enum", "values": literals, "rejects_unknown": bool(info.get("rejects_unknown_literal"))}
        else:
            entry |= {"type": "bool", "values": [True, False]}
        entry["changes_prompt"] = any(r["changes_output"] for r in info["values"].values())
        documented = [k for k, t in docs_text.items() if name in (t or "")]
        entry["documented_in"] = documented
        if not entry["changes_prompt"]:
            continue
        rz.toggle_and_kwargs[name] = entry
        ev(f"reasoning.toggle_and_kwargs.{name}", tpl_key, "chat_template", f"accepted values {accepted}")
        for k in documented[:2]:
            ev(f"reasoning.toggle_and_kwargs.{name}", k,
               "official_docs" if k.startswith("base:") else ("backend_docs" if k.startswith("backend:") else "model_card"),
               _find_line(docs_text[k], name), "medium")
    rparser = validate_identifier(chosen_flags.get("--reasoning-parser"))
    if rparser:
        rz.parser_name = rparser
        ev("reasoning.parser_name", chosen_key or "inference", chosen_kind, f"--reasoning-parser {rparser}")
    for key, text in bundle.backend_docs.items():
        if "reasoning_outputs" in key and "used to be called `reasoning_content`" in text:
            rz.response_field = "reasoning"
            ev("reasoning.response_field", key, "backend_docs", _find_line(text, "used to be called"), "medium")
    if think.get("history_reasoning_field"):
        rz.notes.append(f"The template re-reads earlier assistant reasoning from message.{think['history_reasoning_field']}.")
    if "preserve_thinking" in rz.toggle_and_kwargs:
        rz.notes.append("preserve_thinking keeps earlier reasoning blocks in the prompt; this system never stores "
                        "reasoning text, so earlier turns are replayed without it.")

    # --- sampling -----------------------------------------------------------
    defaults = validate_sampling(gen_cfg)
    if defaults:
        prof.sampling.defaults = defaults
        ev("sampling.defaults", "repo:generation_config.json", "generation_config", json.dumps(defaults))
    for key, text in (("base:README.md", bundle.base_files.get("README.md", "")), ("repo:README.md", bundle.files.get("README.md", ""))):
        for label, params in parse_sampling_sets(text).items():
            excerpt = params.pop("_excerpt", "")
            if label not in prof.sampling.modes:
                prof.sampling.modes[label] = params
                ev(f"sampling.modes.{label}", key, "official_docs" if key.startswith("base:") else "model_card", excerpt)
    prof.sampling.ranges = {"presence_penalty": [0, 2]} if "presence_penalty" in json.dumps(prof.sampling.modes) else {}

    # --- context / stop tokens ---------------------------------------------
    native = [v for v in (tok_cfg.get("model_max_length"), (model_cfg.get("text_config") or {}).get("max_position_embeddings"),
                          model_cfg.get("max_position_embeddings"), gguf_meta.get("context_length")) if isinstance(v, int) and v < 10**9]
    configured = chosen_flags.get("--max-model-len")
    prof.context_limit = {
        "native": min(native) if native else None,
        "configured": int(configured) if str(configured or "").isdigit() else None,
        "validated": None, "validated_by": None,
    }
    if native:
        ev("context_limit.native", "repo:tokenizer_config.json" if tok_cfg else "hub:model_info",
           "tokenizer_config", f"model_max_length/max_position_embeddings={native}")
    if configured:
        ev("context_limit.configured", chosen_key or "inference", chosen_kind, f"--max-model-len {configured}")
    if eos:
        prof.stop_sequences = [eos]
        ev("stop_sequences", "repo:tokenizer_config.json" if tok_cfg else "hub:model_info", "tokenizer_config", f"eos_token={eos}")
    ids = gen_cfg.get("eos_token_id")
    prof.eos_token_ids = [int(i) for i in (ids if isinstance(ids, list) else [ids]) if isinstance(i, int)]

    # --- multimodal / structured output ------------------------------------
    mm_f = facts.get("multimodal", {})
    modalities = ["text"] + [m for m, k in (("image", "image_item"), ("video", "video_item")) if mm_f.get(k, {}).get("accepted")]
    text_only_flag = bool(chosen_flags.get("--language-model-only"))
    prof.multimodal = {
        "template_modalities": modalities, "hub_pipeline_tag": hub.get("pipeline_tag"),
        "vision_config_present": "vision_config" in model_cfg,
        "format": "openai content parts: {type: image_url, image_url: {url}} + {type: text}" if "image" in modalities else None,
        "served_text_only": text_only_flag, "validated": None,
    }
    ev("multimodal", tpl_key if facts else "hub:model_info", "chat_template" if facts else "hub_metadata",
       mm_f.get("image_item", {}).get("excerpt", f"pipeline_tag={hub.get('pipeline_tag')}"))
    so_doc = next((k for k in bundle.backend_docs if "structured_outputs" in k), None)
    prof.structured_output = {
        "modes": ["response_format.json_schema", "structured_outputs.json", "structured_outputs.regex",
                  "structured_outputs.choice"] if so_doc else [],
        "preferred": "response_format.json_schema" if so_doc else None, "validated": None,
    }
    if so_doc:
        ev("structured_output", so_doc, "backend_docs", _find_line(bundle.backend_docs[so_doc], "structured_outputs"), "medium")

    # --- security review of the fetched documents --------------------------
    findings: list[dict[str, Any]] = []
    for key, text in ({"repo:README.md": bundle.files.get("README.md", ""), "base:README.md": bundle.base_files.get("README.md", "")}
                      | bundle.linked_docs).items():
        findings += scan_untrusted(text, key)
    seen_pairs: set[tuple[str, str]] = set()
    for f in findings:
        pair = (f["pattern"], f["source"])
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        prof.security_notes.append(f"[{f['severity']}] {f['pattern']} in {f['source']}: {f['excerpt'][:140]}")
    siblings = [s["rfilename"] for s in hub.get("siblings", [])]
    if "custom_code" in (hub.get("tags") or []) or any(s.endswith(".py") for s in siblings):
        prof.security_notes.append("Repository ships Python code (custom_code). Serving it may need trust_remote_code; "
                                   "that requires explicit operator approval and code review.")
    if hub.get("gated"):
        prof.security_notes.append("Gated repository: a scoped read-only Hugging Face token is required.")
    if lic and str(lic).lower() not in ("apache-2.0", "mit", "bsd-3-clause"):
        prof.security_notes.append(f"License '{lic}' is not a standard permissive license; review terms before production use.")
    if (bundle.recipe or {}).get("security"):
        prof.security_notes.append("NVIDIA recipe note: " + str(bundle.recipe["security"])[:300])

    # --- template vs developer base template -------------------------------
    base_tpl = bundle.base_files.get("chat_template.jinja")
    if tpl_src and base_tpl and base_tpl != tpl_src:
        diff = [l for l in difflib.unified_diff(base_tpl.splitlines(), tpl_src.splitlines(), lineterm="", n=0)
                if l[:1] in "+-" and not l.startswith(("+++", "---"))]
        only_gen = all("generation" in l or "im_start" in l or "im_end" in l or "think" in l or l[1:].strip() in ("", "{{- '\\n' }}")
                       or "content" in l for l in diff)
        prof.conflicts.append(Conflict(
            field="native_chat_template",
            values=[{"source": tpl_key, "value": facts.get("sha256")},
                    {"source": "base:chat_template.jinja", "value": analyze_template(base_tpl).get("sha256")}],
            resolution=("The served checkpoint's own template is canonical because that is what the runtime loads. "
                        f"{len(diff)} changed lines versus the developer's base template"
                        + (" (assistant-turn generation markers only)." if only_gen else "; review the diff.")),
            chosen=facts.get("sha256"), needs_live_test=False))
        prof.native_chat_template["differs_from_base"] = True

    # --- generated guidance (our words, derived from verified facts) -------
    g = prof.system_prompt_guidance
    ms = prof.message_schema
    if prof.supports_system_role is True:
        if ms.get("system_must_be_first") or ms.get("single_system_message"):
            g.append("Send exactly one system message, first in the conversation; the template rejects a later or second one.")
        else:
            g.append("A system message is supported; keep organisation policy there.")
    elif prof.supports_system_role is False:
        g.append("The template has no system role; policy text is placed at the top of the first user message.")
    if prof.supports_developer_role is False:
        g.append("Do not send a developer role; the template does not accept it.")
    if ms.get("system_content_text_only"):
        g.append("System content must be plain text (media in the system message is rejected).")
    if ms.get("requires_user_message"):
        g.append("Every conversation needs at least one real user message.")
    if tc.supported is True:
        where = "ahead of the system text" if tools_f.get("rendered_before_first_user") else "in the prompt"
        g.append(f"Pass tools as OpenAI-style JSON schemas; the template serialises them {where} in its own "
                 f"'{tc.wire_format}' wire format, and the server parser '{tc.parser_name}' converts replies back. "
                 "Never describe a tool-call syntax in the instructions.")
    if rz.supported is True:
        toggles = ", ".join(sorted(rz.toggle_and_kwargs)) or "none"
        g.append(f"Thinking is {'on' if rz.default_enabled is True else 'off'} by default; controls available through "
                 f"chat_template_kwargs: {toggles}. Use the matching sampling set for each mode.")
    prof.recommended_system_instruction = (
        "Follow the organisation policy and your role above. Reply with the final answer only, in the format the task asks for."
        + (" When functions are provided, call them through the function-calling interface and wait for their results;"
           " never fabricate a result." if tc.supported is True else " No tools are available: answer from the given material only."))
    for role, d in ROLE_DEFAULTS.items():
        thinking = bool(d["thinking"]) and rz.supported is True
        effort_vals = (rz.toggle_and_kwargs.get("reasoning_effort") or {}).get("values") or []
        effort = d["effort"] if (thinking and d["effort"] in effort_vals) else None
        mode = "thinking" if thinking else "non_thinking"
        prof.role_settings[role] = {"thinking": thinking, "reasoning_effort": effort, "sampling_mode": mode,
                                    "max_tokens": d["max_tokens"]}
        prof.recommended_task_instructions[role] = (
            f"{role}: thinking {'on' if thinking else 'off'}"
            + (f" (reasoning_effort={effort})" if effort else "")
            + f", sampling set '{mode if mode in prof.sampling.modes else 'defaults'}', max_tokens {d['max_tokens']}."
        )
    ev("role_settings", "inference", "inference", "explainable per-role defaults limited to verified controls", "low")

    if worst_severity(findings) == "high":
        prof.profile_status = "quarantined"
        prof.security_notes.insert(0, "QUARANTINED: high-severity instruction/command patterns found in fetched documentation; human review required.")
    prof.extraction_hash = prof.content_hash()
    return prof
