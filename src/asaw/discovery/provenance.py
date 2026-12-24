"""What stands behind a model: who published it, whether it is what it says it is, its license, its files and the program
that would run it. Each answer is worked out from public facts at the time of asking and comes with its reason.

Nothing here decides whether a model is found, and nothing here approves one. An unknown publisher is a point to review;
only facts that make running it wrong (files reported as harmful, a format no engine here reads) block it.
"""
from __future__ import annotations

import re
from typing import Any

from ..config import settings
from .hub import TEXT, Sources
from .names import same_model

ESTABLISHED_ORG, ESTABLISHED_PERSON = 150, 2000               # followers on the Hub
RANK = {"official": 4, "verified": 3, "established": 2, "third_party": 2, "unverified": 0}
OPEN = {"apache-2.0", "mit", "bsd-3-clause", "bsd-2-clause", "bsd", "cc0-1.0", "cc-by-4.0", "unlicense", "isc"}
_RESTRICTED = re.compile(r"(?:^|[-_ ])(nc|non-?commercial|research|academic)(?:$|[-_ ])", re.I)
WRITES = (*TEXT, "translation", "question-answering", "text2text-generation", "summarization")
_HELPER = re.compile(r"(?:^|[-_.])(eagle\d*|dflash\d*|speculator|draft|mtp)(?:$|[-_.])", re.I)
_CODE = re.compile(r"\.(pkl|pickle|bin|pt|pth|ckpt|joblib)$", re.I)
_NOT_HERE = {"mlx": "MLX files run on Apple computers only", "exl2": "EXL2 files need an engine that is not on this Spark", "exl3": "EXL3 files need an engine that is not on this Spark",
             "onnx": "ONNX files need an engine that is not on this Spark", "openvino": "OpenVINO files run on Intel hardware only", "coreml": "Core ML files run on Apple computers only"}


def publisher(src: Sources | None, name: str) -> dict[str, Any]:
    """The account behind a model: on this Spark's own list, verified by the Hub, widely followed, or unknown."""
    listed = settings().sources.get("publishers", {})
    known = src.publisher(name) if src else {}
    out = {"name": name, "fullname": known.get("fullname") or name, "listed": name in listed.get("official", []) or name in listed.get("known_third_party", [])}
    followers, who = known.get("followers") or 0, known.get("kind")
    if name in listed.get("official", []):
        return out | {"level": "official", "why": "on this Spark's list of publishers"}
    if known.get("verified"):
        return out | {"level": "verified", "why": "an organisation verified by the Hugging Face Hub"}
    if name in listed.get("known_third_party", []):
        return out | {"level": "third_party", "why": "on this Spark's list as a third party"}
    if (who == "organisation" and followers >= ESTABLISHED_ORG) or (who == "person" and followers >= ESTABLISHED_PERSON):
        return out | {"level": "established", "why": f"{'an organisation' if who == 'organisation' else 'a person'} with {followers:,} followers on the Hugging Face Hub, not verified"}
    return out | {"level": "unverified", "why": f"{'an organisation' if who == 'organisation' else 'an account'} few know: {followers:,} followers on the Hugging Face Hub, not verified" if known
                  else "nothing is known about this account"}


def _elsewhere(info: dict[str, Any], mid: str) -> dict[str, Any]:
    """An account on another site. A familiar name there proves nothing."""
    return {"name": mid.split("/")[0], "fullname": info.get("publisher") or mid.split("/")[0], "listed": False, "level": "unverified", "why": f"an account on {info['site']}, which does not say who is behind it"}


def origin(mid: str, tags: list[str], base: Any = None) -> dict[str, Any]:
    """Is it the model itself, a copy in another format, or something made from another model? As its page declares it."""
    for tag in tags:
        m = re.fullmatch(r"base_model:(quantized|finetune|merge|adapter):([^/]+/.+)", str(tag))
        if m and m.group(2) != mid:
            kind = {"quantized": "copy", "adapter": "adapter"}.get(m.group(1), "derived")
            # a publisher's own tuned version of its own model ("-Instruct" from "-Base") is that model, not somebody's remake
            return {"kind": "original" if kind == "derived" and m.group(2).split("/")[0] == mid.split("/")[0] else kind, "of": m.group(2)}
    base = base[0] if isinstance(base, list) and base else base
    if isinstance(base, str) and "/" in base and base != mid:
        return {"kind": "copy" if same_model(base.split("/")[-1], mid.split("/")[-1]) else "derived", "of": base}
    return {"kind": "original", "of": None}


def licensed(name: Any) -> dict[str, str]:
    text = str(name or "").strip()
    if not text or text.lower() == "unknown":
        return {"kind": "missing", "name": "", "note": "no license stated"}
    if text.lower() in OPEN:
        return {"kind": "open", "name": text, "note": ""}
    return {"kind": "restricted", "name": text, "note": f"license '{text}' limits how it may be used"} if _RESTRICTED.search(text) else {"kind": "custom", "name": text, "note": f"license '{text}' needs review"}


def files(info: dict[str, Any], scanned: dict[str, Any] | None) -> dict[str, Any]:
    """Could its files do harm? `scanned` is the answer of the Hub's own check, None when it was not asked."""
    names = [str(f.get("rfilename") or "") for f in info.get("siblings") or [] if isinstance(f, dict)]
    review, blocking = [], []
    issues = [i for i in (scanned or {}).get("filesWithIssues") or [] if isinstance(i, dict)]
    unsafe = [str(i.get("path")) for i in issues if i.get("level") in ("unsafe", "malicious", "infected")]
    if unsafe:
        blocking.append("the Hugging Face Hub reports harmful files: " + ", ".join(unsafe[:3]))
    elif issues:
        review.append("the Hugging Face Hub advises caution with " + ", ".join(str(i.get("path")) for i in issues[:3]))
    if "custom_code" in (info.get("tags") or []) or any(n.endswith(".py") and "/" not in n and n.startswith(("modeling", "configuration", "tokeniz")) for n in names):
        review.append("ships custom Python code (trust_remote_code)")
    if any(_CODE.search(n) for n in names) and not any(n.endswith((".safetensors", ".gguf")) for n in names):
        review.append("its weights are only in a format that can carry code (no safetensors)")
    return {"review": review, "blocking": blocking, "scanned": bool((scanned or {}).get("scansDone"))}


def engine(src: Sources | None, mid: str, info: dict[str, Any], recipe: bool) -> dict[str, Any]:
    """Which of the engines here reads it. NVIDIA's recipe settles it; otherwise the format and vLLM's own list do."""
    names = [str(f.get("rfilename") or "").lower() for f in info.get("siblings") or [] if isinstance(f, dict)]
    tags, words = {str(t).lower() for t in info.get("tags") or []}, set(re.split(r"[-_.\s/]+", mid.lower()))
    if recipe:
        return {"kind": "ok", "name": "", "note": "NVIDIA has a recipe for it on this Spark"}
    if any(n.endswith(".gguf") for n in names):
        return {"kind": "ok", "name": "llama.cpp", "note": "GGUF files, for llama.cpp"}
    library = str(info.get("library_name") or "").lower()
    alien = next((f for f in _NOT_HERE if f in words or library == f or (f in tags and not any(n.endswith(".safetensors") for n in names))), None)
    if alien:
        return {"kind": "none", "name": "", "note": _NOT_HERE[alien]}
    if not any(n.endswith((".safetensors", ".bin", ".pt", ".pth")) for n in names):
        return {"kind": "none", "name": "", "note": "the repository holds no weights"}
    architectures = (info.get("config") or {}).get("architectures") or []
    if architectures and src:
        runs = src.vllm_runs(str(architectures[0]))
        if runs:
            return {"kind": "ok", "name": "vLLM", "note": f"vLLM implements {architectures[0]}"}
        if runs is False:
            return {"kind": "unknown", "name": "", "note": f"vLLM does not list its architecture ({architectures[0]})"}
    return {"kind": "unknown", "name": "", "note": "no engine is confirmed for it"}


def assess(src: Sources | None, mid: str, info: dict[str, Any], recipe: bool = False, scan: bool = True) -> dict[str, Any]:
    """Everything a person should know before a model is put to work, apart from whether it fits and what it can do.
    `review`: what they have to look at. `blocking`: what rules it out here."""
    card, tags = info.get("cardData") or {}, [str(t) for t in info.get("tags") or []]
    site = info.get("site")
    who, made = _elsewhere(info, mid) if site else publisher(src, mid.split("/")[0]), origin(mid, [str(t) for t in tags], card.get("base_model"))
    lic, data, runs = licensed(card.get("license_name") or card.get("license")), files(info, info.get("securityRepoStatus") or (src.scanned(mid) if src and scan else None)), engine(src, mid, info, recipe)
    if made["kind"] == "adapter" and not any(str(f.get("rfilename") or "").startswith("adapter_") for f in info.get("siblings") or []):
        made = {"kind": "derived", "of": made["of"]}                          # the whole model, with the adapter worked in
    review, blocking = list(data["review"]), list(data["blocking"])
    if who["level"] != "official":
        review.insert(0, f"publisher {who['fullname']}: {who['why']}")
    if made["kind"] == "copy" and made["of"].split("/")[0] != mid.split("/")[0] and who["level"] != "official":
        review.append(f"a copy of {made['of']} made by another publisher")
    if lic["note"]:
        review.append(lic["note"])
    if site:
        review.append(f"{site} publishes no check of its files for harmful code")
    if info.get("gated"):
        review.append("its publisher gives access only after a sign-in on the Hugging Face Hub")
    if runs["kind"] == "unknown":
        review.append(runs["note"])
    if runs["kind"] == "none":
        blocking.append(runs["note"])
    if made["kind"] == "adapter":
        blocking.append(f"an adapter for {made['of']}, not a model of its own")
    if _HELPER.search(mid.split("/")[-1]):
        blocking.append("a draft that speeds up another model, not a model of its own")
    tag = info.get("pipeline_tag")
    if tag and tag not in WRITES:
        blocking.append(f"it does not write text (it is listed as {tag})")
    return {"site": site, "publisher": who, "origin": made, "license": lic, "security": {"scanned": data["scanned"]}, "engine": runs, "gated": bool(info.get("gated")), "review": review, "blocking": blocking}


def doubt_origin(assessed: dict[str, Any], known: str) -> None:
    """It carries the name of a better known publisher's model and does not say that it is a copy of it."""
    assessed["origin"] = {"kind": "unclear", "of": known}
    assessed["review"].insert(0, f"it has the name of {known} but does not say where it comes from")


def standing(assessed: dict[str, Any], fits: bool, why_not: str = "") -> dict[str, str]:
    """One word for where a model stands on this Spark, and the reasons behind it."""
    if assessed["blocking"] or not fits:
        reasons = assessed["blocking"] + ([why_not or "it does not fit this Spark's memory"] if not fits else [])
        return {"kind": "bad", "word": "Blocked" if any("harmful" in r for r in reasons) else "Does not run here", "note": _sentence(reasons)}
    if assessed.get("site"):
        return {"kind": "warn", "word": f"Only on {assessed['site']}", "note": "An evaluation downloads from the Hugging Face Hub, so it cannot be started for this one. " + _sentence(assessed["review"])}
    if assessed["publisher"]["level"] == "unverified":
        return {"kind": "warn", "word": "Unverified publisher", "note": _sentence(assessed["review"])}
    if assessed["gated"]:
        return {"kind": "warn", "word": "Access needed", "note": _sentence(assessed["review"])}
    if assessed["review"]:
        return {"kind": "info", "word": "Needs review", "note": _sentence(assessed["review"])}
    return {"kind": "ok", "word": "Ready to evaluate", "note": "Known publisher, open license, an engine that runs it."}


def _sentence(reasons: list[str]) -> str:
    return "; ".join(reasons)[:1].upper() + "; ".join(reasons)[1:] + "."
