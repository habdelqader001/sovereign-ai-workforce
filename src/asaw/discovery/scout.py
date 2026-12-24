"""Model scout: reads what is new, checks fit, ranks, and reports. It never installs anything.

A scan looks at NVIDIA's local-ai-inference-recipes catalog (models with a recipe for this exact hardware), the
configured shortlist (config/candidates.yaml) and what is new on the Hugging Face Hub from any publisher that is
verified, established or listed. It produces a ranked shortlist with the approvals each candidate would need.
With dry_run=False it also records candidates as 'discovered'. No weights, images or code are ever downloaded here.

A model that is looked for by name or by need goes through engine.py, which describes repositories with `Scout.describe`.
"""
from __future__ import annotations

import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from .. import db
from ..config import settings
from ..cookbooks.fetch import FetchDenied, Fetcher
from ..inference import resources
from ..logging_utils import get_logger, log
from ..model_registry import registry
from . import provenance
from .hub import HF, TEXT, Limited, Sources

logger = get_logger("discovery")
PERMISSIVE = {"apache-2.0", "mit", "bsd-3-clause"}
GB = 1e9


def _days_since(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() / 86400
    except ValueError:
        return None


class Scout:
    def __init__(self, fetcher: Fetcher | None = None):
        self.cfg = settings()
        self.fetcher = fetcher or Fetcher()
        self.notes: list[str] = []

    def _json(self, url: str, max_bytes: int | None = None) -> Any:
        saved = self.fetcher.max_bytes
        if max_bytes:
            self.fetcher.max_bytes = max_bytes
        try:
            data, res = self.fetcher.get_json(url)
            if data is None:
                self.notes.append(f"unavailable: {url} ({res.error})")
            return data
        except FetchDenied as exc:
            self.notes.append(str(exc))
            return None
        finally:
            self.fetcher.max_bytes = saved

    def recipe_models(self) -> tuple[list[dict[str, Any]], str | None]:
        """NVIDIA's recipe catalog as it is now: its models, and the commit it was read at (None when it did not answer)."""
        rc = self.cfg.sources.get("nvidia_recipes", {})
        head = self._json(f"https://api.github.com/repos/{rc.get('repo')}/commits/{rc.get('branch', 'main')}")
        commit = head.get("sha") if isinstance(head, dict) else None
        if not commit:
            return [], None
        catalog = self._json(f"https://raw.githubusercontent.com/{rc['repo']}/{commit}/{rc.get('catalog', 'catalog.json')}", 6_000_000)
        models = catalog.get("models") if isinstance(catalog, dict) else None
        return [m for m in models or [] if isinstance(m, dict)], commit

    def recipe_index(self) -> tuple[dict[str, list[dict[str, Any]]], str | None]:
        """HF checkpoint id (lower-case) -> NVIDIA recipes for the configured hardware."""
        models, commit = self.recipe_models()
        index: dict[str, list[dict[str, Any]]] = {}
        hardware = self.cfg.get("hardware.target", "dgx-spark")
        for model in models:
            for rec in model.get("recipes", []):
                label = ((rec.get("checkpoint") or {}).get("target_label") or "").lower()
                if rec.get("hardware") == hardware and label:
                    index.setdefault(label, []).append(rec)
        return index, commit

    def describe(self, model_id: str, recipes: list[dict[str, Any]], origin: str, info: Any = None, assessed: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The facts of one repository. `assessed`: what provenance.assess found out about it; worked out here when it is not given."""
        if info is None:
            info = self._json(f"{HF}/api/models/{model_id}?blobs=true")
        if not isinstance(info, dict) or "sha" not in info:
            return None
        cfg = self.cfg
        card = info.get("cardData") or {}
        assessed = assessed or provenance.assess(None, model_id, info, bool(recipes))
        trust = assessed["publisher"]["level"]
        siblings = info.get("siblings", [])
        size_gb = resources.needed_files(siblings)[0] / GB
        gguf = [s for s in siblings if s["rfilename"].endswith(".gguf")]
        if gguf:
            # a GGUF repository holds alternative packings; only one is loaded at a time
            size_gb = max((s.get("size") or 0) for s in gguf) / GB
        mem = int(cfg.get("hardware.memory_config_gb", 128))
        recipe = sorted(recipes, key=lambda r: (r.get("min_vidmem_gb") == mem, r.get("min_vidmem_gb") or 0), reverse=True)[0] if recipes else None
        image = ((recipe or {}).get("runtime") or {}).get("image")
        ct = cfg.sources.get("container_trust", {})
        image_trust = None
        if image:
            image_trust = "official" if any(image.startswith(p) for p in ct.get("official", [])) else (
                "community" if any(image.startswith(p) for p in ct.get("community", [])) else "unreviewed")
        gpu_util = None
        if recipe:
            m = re.search(r"--gpu-memory-utilization[ =]([0-9.]+)", (recipe.get("serve") or {}).get("command", ""))
            gpu_util = float(m.group(1)) if m else None
        fit = resources.estimate_fit(size_gb * GB / resources.GIB, gpu_util, engine_currently_resident_gb=1e6)
        fit["reasons"] = [r for r in fit["reasons"] if "free now" not in r]
        fit["fits"] = not fit["reasons"]
        license_ = card.get("license_name") or card.get("license")
        custom_code = any("custom Python code" in x for x in assessed["review"])
        days = _days_since(info.get("lastModified"))
        tags = info.get("tags") or []
        roles = []
        if any(t in tags for t in ("tool-calling", "agentic")) or "agent" in (info.get("pipeline_tag") or ""):
            roles.append("executor")
        if info.get("pipeline_tag") == "image-text-to-text":
            roles.append("multimodal")
        if size_gb < 12:
            roles.append("extractor")
        roles = roles or ["planner"]

        score = 0.0
        why: list[str] = []
        if recipe and image_trust == "official":
            score += 0.30
            why.append("NVIDIA DGX Spark recipe with an official container")
        elif recipe:
            score += 0.18
            why.append(f"NVIDIA DGX Spark recipe, {image_trust} container")
        else:
            why.append("no NVIDIA DGX Spark recipe")
        if str(license_ or "").lower() in PERMISSIVE:
            score += 0.20
        elif license_:
            score += 0.10
            why.append(f"license '{license_}' needs review")
        else:
            why.append("no license stated")
        if fit["fits"]:
            score += 0.20 if fit["headroom_gb"] >= 20 else 0.12
        else:
            why.append("does not fit: " + "; ".join(fit["reasons"])[:160])
        score += {"official": 0.15, "verified": 0.12, "established": 0.08, "third_party": 0.08, "unverified": 0.0}[trust]
        score += 0.10 * min(1.0, math.log10(1 + (info.get("downloads") or 0)) / 6)
        if days is not None:
            score += 0.05 * max(0.0, 1 - days / 365)
        if custom_code:
            score -= 0.15
            why.append("ships custom code")
        if info.get("gated"):
            score -= 0.10
            why.append("gated")
        if assessed["blocking"]:
            score -= 0.40
            why += assessed["blocking"]
        approvals = []
        if size_gb > float(cfg.get("approvals.max_auto_download_gb", 5)):
            approvals.append(f"download of {size_gb:.1f} GB")
        if image_trust in ("community", "unreviewed"):
            approvals.append(f"container {image} (review digest)")
        if custom_code:
            approvals.append("trust_remote_code / code review")
        if info.get("gated"):
            approvals.append("Hugging Face token")
        if trust != "official":
            approvals.append("publisher review (" + trust.replace("_", " ") + ")")
        return {
            "model_id": model_id, "revision": info["sha"], "origin": origin, "publisher_trust": trust,
            "license": license_, "size_gb": round(size_gb, 2), "pipeline_tag": info.get("pipeline_tag"),
            "library": info.get("library_name"), "last_modified": info.get("lastModified"),
            "downloads": info.get("downloads"), "likes": info.get("likes"), "gated": bool(info.get("gated")),
            "custom_code": custom_code, "suggested_roles": roles,
            "recipe": {"id": recipe.get("id"), "backend": recipe.get("backend"), "backend_version": recipe.get("backend_version"),
                       "image": image, "image_trust": image_trust, "status": recipe.get("status"),
                       "min_vidmem_gb": recipe.get("min_vidmem_gb")} if recipe else None,
            "fits_128gb": fit["fits"], "memory": {k: fit[k] for k in ("weights_gb", "engine_budget_gb", "required_total_gb", "headroom_gb", "basis")},
            "blocking": [] if fit["fits"] else fit["reasons"], "approvals_needed": approvals,
            "score": round(score, 3), "why": why, "assessment": assessed,
        }


def scan(dry_run: bool = True, query: str | None = None) -> dict[str, Any]:
    from . import engine
    cfg, scout = settings(), Scout()
    src = Sources()
    index, commit = scout.recipe_index()
    seen: dict[str, dict[str, Any]] = {c["model_id"]: {"origin": "configured shortlist"} for c in cfg.candidates}
    for label, recs in index.items():
        proper = next(((r.get("checkpoint") or {}).get("target_label") for r in recs), label)
        seen.setdefault(proper, {"origin": "NVIDIA DGX Spark recipe catalog"})
    limit = int(cfg.get("discovery.max_candidates", 25))
    rows = []
    try:
        # what is new, whoever published it: the list of publishers does not decide what is seen, only what is known about them
        fresh = [m for kind in TEXT[:2] for m in src.models(f"pipeline_tag={kind}", 60, "trendingScore")]
        fresh = [m for m in fresh if (_days_since(m.get("createdAt")) or 0) <= 120 and m["id"] not in seen]
        for m in fresh:
            if len(seen) >= max(limit, len(cfg.candidates) + len(index) + 8):
                break
            who = provenance.publisher(src, m["id"].split("/")[0])
            if provenance.RANK[who["level"]] >= 2 and provenance.origin(m["id"], m.get("tags") or [])["kind"] == "original":
                seen.setdefault(m["id"], {"origin": f"new on the Hugging Face Hub, from {who['fullname']}"})
        wanted = [(m, d) for m, d in seen.items() if not query or query.lower() in m.lower()]
        with ThreadPoolExecutor(max_workers=6) as workers:
            for (model_id, _), row in zip(wanted, workers.map(lambda w: engine.describe(src, {"id": w[0], "recipes": index.get(w[0].lower(), [])} | w[1]), wanted)):
                if row:
                    known = registry.get(model_id)
                    rows.append(row | {"registry_state": known["state"] if known else None})
                else:
                    scout.notes.append(f"could not describe {model_id}")
    except Limited:
        scout.notes.append("the Hugging Face Hub limits how much can be asked at once: this scan is not complete")
    rows.sort(key=lambda r: r["score"], reverse=True)
    recorded = 0
    if not dry_run:
        for r in rows:
            registry.upsert_discovered(
                r["model_id"], r["revision"], r["model_id"].split("/")[0], r["license"],
                r["suggested_roles"][0], (r["recipe"] or {}).get("backend") or ("llamacpp" if r["library"] == "llama.cpp" else "other"),
                r["size_gb"], [], {"publisher_trust": r["publisher_trust"], "custom_code": r["custom_code"], "gated": r["gated"],
                                   "downloads": r["downloads"], "last_modified": r["last_modified"], "scout_score": r["score"],
                                   "recipe_id": (r["recipe"] or {}).get("id"), "origin": r["origin"]})
            recorded += 1
    result = {
        "dry_run": dry_run, "scanned_at": db.now(), "recipes_commit": commit, "candidates": len(rows),
        "recorded_as_discovered": recorded, "installed": 0,
        "shortlist": [{k: r[k] for k in ("model_id", "score", "size_gb", "license", "publisher_trust", "fits_128gb",
                                         "suggested_roles", "registry_state", "approvals_needed", "why")}
                      | {"recipe_image": (r["recipe"] or {}).get("image"), "revision": r["revision"][:12]} for r in rows],
        "notes": scout.notes[:12] + ["No weights, containers or code were downloaded. Staging any candidate needs operator approval."],
    }
    db.insert("discovery_scans", {"ts": result["scanned_at"], "dry_run": int(dry_run), "params": {"query": query},
                                  "results": {"shortlist": result["shortlist"], "notes": result["notes"]}})
    log(logger, "discovery_scan", dry_run=dry_run, candidates=len(rows), recorded=recorded)
    return result


# ---------------------------------------------------------------------------- what kind of version a repository is
_FORMAT_WORDS = {"gguf": "GGUF files (llama.cpp)", "awq": "AWQ quantization", "gptq": "GPTQ quantization", "exl2": "EXL2 quantization",
                 "exl3": "EXL3 quantization", "mlx": "MLX format", "onnx": "ONNX format", "nvfp4": "NVFP4 quantization", "fp4": "FP4 quantization",
                 "fp8": "FP8 quantization", "bnb": "bitsandbytes quantization", "int4": "4-bit quantization", "int8": "8-bit quantization",
                 "4bit": "4-bit quantization", "8bit": "8-bit quantization", "dflash": "draft model for speculative decoding",
                 "dflash2": "draft model for speculative decoding"}
_TUNING_WORDS = {"instruct": "instruct", "chat": "chat", "it": "instruct", "base": "base (not tuned for chat)"}


def version_labels(model_id: str, info: dict[str, Any]) -> list[str]:
    """What kind of version of a model a repository is, read off its name and its files: size, tuning, format."""
    name = model_id.split("/")[-1]
    words = [w for w in re.split(r"[\s._\-]+", name.lower()) if w]
    out: list[str] = []
    size = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s?([bBmM])(?![A-Za-z0-9])", name)
    if size:
        out.append(f"{size.group(1)}{size.group(2).upper()} parameters")
    for word in words:
        if word in _TUNING_WORDS and _TUNING_WORDS[word] not in out:
            out.append(_TUNING_WORDS[word])
    files = [str(f.get("rfilename") or "") for f in info.get("siblings") or [] if isinstance(f, dict)]
    formats = list(dict.fromkeys(text for word, text in _FORMAT_WORDS.items() if word in words))
    if any(f.lower().endswith(".gguf") for f in files) and _FORMAT_WORDS["gguf"] not in formats:
        formats.append(_FORMAT_WORDS["gguf"])
    for text in formats:
        if text not in out:
            out.append(text)
    if not formats:
        out.append("original weights" if any(f.endswith((".safetensors", ".bin")) for f in files) else "format not stated")
    return out


_HELPER_FILES = ("mmproj", "imatrix", "mtp", "dspark", "dflash", "draft", "vae", "clip", "encoder", "tokenizer", "vocab")


def gguf_packings(info: dict[str, Any], model_id: str = "") -> list[dict[str, Any]]:
    """The packings a GGUF repository offers of its model (one is loaded at a time), each with its own answer
    to "does it fit?". Files that are not the model itself are left out: vision projectors (mmproj), importance
    matrices (imatrix), draft and prediction heads (dspark, mtp). A packing split into parts counts once."""
    base = re.sub(r"[-_.]?gguf$", "", model_id.split("/")[-1], flags=re.I).lower()
    groups: dict[str, dict[str, Any]] = {}
    for item in info.get("siblings") or []:
        name = str((item or {}).get("rfilename") or "")
        if not name.lower().endswith(".gguf"):
            continue
        whole = re.sub(r"-\d{5}-of-\d{5}(?=\.gguf$)", "", name, flags=re.I)
        group = groups.setdefault(whole, {"file": whole, "bytes": 0, "parts": 0})
        group["bytes"] += int(item.get("size") or 0)
        group["parts"] += 1

    def stem(group: dict[str, Any]) -> str:
        return group["file"].rsplit("/", 1)[-1][:-5]

    def helper(group: dict[str, Any]) -> bool:
        words = re.split(r"[\s._\-/]+", group["file"].lower())
        return any(word in _HELPER_FILES for word in words)

    own = [g for g in groups.values() if base and stem(g).lower().startswith(base) and "imatrix" not in stem(g).lower()]
    kept = own or [g for g in groups.values() if not helper(g)]
    out = []
    for group in kept:
        rest = stem(group)[len(base):].strip("-_. ") if group in own else ""
        if not rest:
            mark = re.search(r"(?<![A-Za-z0-9])(I?Q\d+(?:_[A-Za-z0-9]+)*|B?F(?:P)?(?:16|32)|\d+(?:\.\d+)?-?bits?)(?![A-Za-z0-9])", stem(group), re.I)
            rest = mark.group(1) if mark else stem(group)[-24:]
        fit = resources.estimate_fit(group["bytes"] / resources.GIB, None, engine_currently_resident_gb=1e6)
        reasons = [r for r in fit["reasons"] if "free now" not in r]
        out.append({"file": group["file"], "label": rest.upper() if len(rest) <= 12 else rest, "size_gb": round(group["bytes"] / GB, 2),
                    "parts": group["parts"], "fits": not reasons, "required_total_gb": fit["required_total_gb"], "reasons": reasons})
    out.sort(key=lambda g: (g["size_gb"], g["file"]))
    return out
