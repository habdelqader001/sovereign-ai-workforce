"""Model scout: search trusted sources, check fit, rank, and report. It never installs anything.

Sources, in order of standing:
  1. NVIDIA's local-ai-inference-recipes catalog - models with a recipe for this exact hardware
  2. the configured shortlist (config/candidates.yaml)
  3. recent releases from trusted publishers on the Hugging Face Hub (public metadata only)

A scan produces a ranked shortlist with the approvals each candidate would need.
With dry_run=False it also records candidates as 'discovered'. No weights, images
or code are ever downloaded here.

A model can also be added by name (lookup): the name is looked for in the same three sources,
every version of it that is found there is described and ranked the way the scan does it, and
a version that does not fit this device is listed as such, never left out.
"""
from __future__ import annotations

import difflib
import math
import re
from datetime import datetime, timezone
from urllib.parse import quote
from typing import Any

from .. import db
from ..config import settings
from ..cookbooks.fetch import FetchDenied, Fetcher
from ..inference import resources
from ..logging_utils import get_logger, log
from ..model_registry import registry

logger = get_logger("discovery")
HF = "https://huggingface.co"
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

    def recipe_index(self) -> tuple[dict[str, list[dict[str, Any]]], str | None]:
        """HF checkpoint id (lower-case) -> NVIDIA recipes for the configured hardware."""
        rc = self.cfg.sources.get("nvidia_recipes", {})
        head = self._json(f"https://api.github.com/repos/{rc.get('repo')}/commits/{rc.get('branch', 'main')}")
        commit = head.get("sha") if isinstance(head, dict) else None
        if not commit:
            return {}, None
        catalog = self._json(f"https://raw.githubusercontent.com/{rc['repo']}/{commit}/{rc.get('catalog', 'catalog.json')}", 6_000_000)
        index: dict[str, list[dict[str, Any]]] = {}
        hardware = self.cfg.get("hardware.target", "dgx-spark")
        for model in (catalog or {}).get("models", []) if isinstance(catalog, dict) else []:
            for rec in model.get("recipes", []):
                label = ((rec.get("checkpoint") or {}).get("target_label") or "").lower()
                if rec.get("hardware") == hardware and label:
                    index.setdefault(label, []).append(rec)
        return index, commit

    def hub_recent(self, org: str, limit: int = 8) -> list[str]:
        data = self._json(f"{HF}/api/models?author={org}&sort=lastModified&direction=-1&limit={limit}")
        ids = []
        for m in data if isinstance(data, list) else []:
            tag = m.get("pipeline_tag")
            if tag in ("text-generation", "image-text-to-text", "any-to-any"):
                ids.append(m.get("id") or m.get("modelId"))
        return [i for i in ids if i]

    def catalog(self) -> tuple[dict[str, list[dict[str, Any]]], dict[str, tuple[str, bool]], str | None]:
        """The recipe catalog for a lookup by name: the recipes for the configured hardware (as recipe_index
        gives them, by the checkpoint they name), and every repository the catalog names at all:
        lower-case id -> (id, has a recipe for this hardware). A checkpoint may be one file of a repository
        ("org/repo/file.gguf"); the repository is then what is looked up."""
        rc = self.cfg.sources.get("nvidia_recipes", {})
        head = self._json(f"https://api.github.com/repos/{rc.get('repo')}/commits/{rc.get('branch', 'main')}")
        commit = head.get("sha") if isinstance(head, dict) else None
        if not commit:
            return {}, {}, None
        catalog = self._json(f"https://raw.githubusercontent.com/{rc['repo']}/{commit}/{rc.get('catalog', 'catalog.json')}", 6_000_000)
        index: dict[str, list[dict[str, Any]]] = {}
        named: dict[str, tuple[str, bool]] = {}
        hardware = self.cfg.get("hardware.target", "dgx-spark")
        for model in (catalog or {}).get("models", []) if isinstance(catalog, dict) else []:
            for rec in model.get("recipes", []):
                proper = str((rec.get("checkpoint") or {}).get("target_label") or "")
                if not proper:
                    continue
                here = rec.get("hardware") == hardware
                if here:
                    index.setdefault(proper.lower(), []).append(rec)
                repo = "/".join(proper.split("/")[:2])
                if repo.count("/") == 1:
                    named[repo.lower()] = (repo, here or named.get(repo.lower(), ("", False))[1])
        return index, named, commit

    def hub_search(self, org: str | None, term: str, limit: int = 100) -> list[str] | None:
        """Models whose name the Hub matches with `term` (public metadata), of one publisher or, with org=None,
        of anyone. The Hub's own search takes no notice of capital letters. None when the Hub did not answer."""
        author = f"author={quote(org, safe='')}&" if org else ""
        data = self._json(f"{HF}/api/models?{author}search={quote(term.lower(), safe='')}&sort=downloads&direction=-1&limit={limit}")
        if not isinstance(data, list):
            return None
        ids = [m.get("id") or m.get("modelId") for m in data if isinstance(m, dict)]
        return [i for i in ids if isinstance(i, str) and "/" in i and (not org or i.lower().startswith(org.lower() + "/"))]

    def describe(self, model_id: str, recipes: list[dict[str, Any]], origin: str, info: Any = None) -> dict[str, Any] | None:
        if info is None:
            info = self._json(f"{HF}/api/models/{model_id}?blobs=true")
        if not isinstance(info, dict) or "sha" not in info:
            return None
        cfg = self.cfg
        card = info.get("cardData") or {}
        org = model_id.split("/")[0]
        pubs = cfg.sources.get("publishers", {})
        trust = "official" if org in pubs.get("official", []) else ("third_party" if org in pubs.get("known_third_party", []) else "community")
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
            import re
            m = re.search(r"--gpu-memory-utilization[ =]([0-9.]+)", (recipe.get("serve") or {}).get("command", ""))
            gpu_util = float(m.group(1)) if m else None
        fit = resources.estimate_fit(size_gb * GB / resources.GIB, gpu_util, engine_currently_resident_gb=1e6)
        fit["reasons"] = [r for r in fit["reasons"] if "free now" not in r]
        fit["fits"] = not fit["reasons"]
        license_ = card.get("license_name") or card.get("license")
        custom_code = "custom_code" in (info.get("tags") or [])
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
            why.append("no license metadata")
        if fit["fits"]:
            score += 0.20 if fit["headroom_gb"] >= 20 else 0.12
        else:
            why.append("does not fit: " + "; ".join(fit["reasons"])[:160])
        score += {"official": 0.15, "third_party": 0.08, "community": 0.03}[trust]
        score += 0.10 * min(1.0, math.log10(1 + (info.get("downloads") or 0)) / 6)
        if days is not None:
            score += 0.05 * max(0.0, 1 - days / 365)
        if custom_code:
            score -= 0.15
            why.append("ships custom code")
        if info.get("gated"):
            score -= 0.10
            why.append("gated")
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
            approvals.append(f"{trust} publisher review")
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
            "score": round(score, 3), "why": why,
        }


def scan(dry_run: bool = True, query: str | None = None) -> dict[str, Any]:
    cfg = settings()
    scout = Scout()
    index, commit = scout.recipe_index()
    seen: dict[str, str] = {}
    for c in cfg.candidates:
        seen[c["model_id"]] = "configured shortlist"
    for label, recs in index.items():
        proper = next(((r.get("checkpoint") or {}).get("target_label") for r in recs), label)
        seen.setdefault(proper, "NVIDIA DGX Spark recipe catalog")
    limit = int(cfg.get("discovery.max_candidates", 25))
    for org in cfg.sources.get("publishers", {}).get("official", [])[:6]:
        if len(seen) >= limit:
            break
        for mid in scout.hub_recent(org, 4):
            if len(seen) < limit:
                seen.setdefault(mid, f"recent release from trusted publisher {org}")
    rows = []
    for model_id, origin in list(seen.items())[:limit]:
        if query and query.lower() not in model_id.lower():
            continue
        row = scout.describe(model_id, index.get(model_id.lower(), []), origin)
        if row:
            known = registry.get(model_id)
            row["registry_state"] = known["state"] if known else None
            rows.append(row)
        else:
            scout.notes.append(f"could not describe {model_id}")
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
                                  "results": {"shortlist": result["shortlist"], "full": rows, "notes": result["notes"]}})
    log(logger, "discovery_scan", dry_run=dry_run, candidates=len(rows), recorded=recorded)
    return result


# ---------------------------------------------------------------------------- a model by name
MAX_NAME = 120
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/:\-]*")
_FORMAT_WORDS = {"gguf": "GGUF files (llama.cpp)", "awq": "AWQ quantization", "gptq": "GPTQ quantization", "exl2": "EXL2 quantization",
                 "exl3": "EXL3 quantization", "mlx": "MLX format", "onnx": "ONNX format", "nvfp4": "NVFP4 quantization", "fp4": "FP4 quantization",
                 "fp8": "FP8 quantization", "bnb": "bitsandbytes quantization", "int4": "4-bit quantization", "int8": "8-bit quantization",
                 "4bit": "4-bit quantization", "8bit": "8-bit quantization", "dflash": "draft model for speculative decoding",
                 "dflash2": "draft model for speculative decoding"}
_TUNING_WORDS = {"instruct": "instruct", "chat": "chat", "it": "instruct", "base": "base (not tuned for chat)"}


def name_key(text: Any) -> str:
    """How model names are compared: capital letters, dashes, underscores and spaces make no difference."""
    return re.sub(r"[\s_\-]+", "", str(text or "").lower())


def parse_name(name: Any) -> tuple[str | None, str]:
    """What a person typed, as (publisher or None, model name). Takes "DeepSeek-V4.1-Flash",
    "deepseek-ai/DeepSeek-V4.1-Flash" and the model's address on the Hub. Raises ValueError in plain words."""
    text = " ".join(str(name or "").split())
    text = re.sub(r"^https?://(?:www\.)?huggingface\.co/", "", text, flags=re.I).strip("/ ")
    if not text:
        raise ValueError("Enter the name of a model, for example DeepSeek-V4.1-Flash.")
    if len(text) > MAX_NAME or not _NAME.fullmatch(text):
        raise ValueError("A model name has letters, digits, '.', '-', '_' and spaces, with its publisher in front of a '/' if you want to name one: "
                         "DeepSeek-V4.1-Flash or deepseek-ai/DeepSeek-V4.1-Flash.")
    org: str | None = None
    model = text
    if "/" in text:
        org, model = text.split("/", 1)
        model = model.split("/", 1)[0]                          # an address may go on with /tree/main
        org = org.strip() or None
    model = model.strip()
    if len(name_key(model).replace(".", "")) < 3:
        raise ValueError("Enter at least three letters or digits of the model's name.")
    return org, model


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


def _close(wanted: str, org: str | None, ids: list[str], limit: int = 6) -> list[str]:
    """Names in the sources that are near the one that was typed."""
    keys: dict[str, list[str]] = {}
    for mid in ids:
        keys.setdefault(name_key(mid.split("/")[-1]), []).append(mid)
    near = difflib.get_close_matches(wanted, list(keys), n=limit * 2, cutoff=0.55)
    near += [k for k in keys if k not in near and (k in wanted or wanted[: max(4, len(wanted) // 2)] in k)]
    out: list[str] = []
    for key in near:
        for mid in sorted(keys[key], key=lambda m: (bool(org) and not m.lower().startswith(str(org).lower() + "/"), m.lower())):
            if mid not in out:
                out.append(mid)
    return out[:limit]


def lookup(name: str, dry_run: bool = True) -> dict[str, Any]:
    """Add a model by name: look it up in the sources the scan uses and describe every version found.

    Names are compared without regard to capital letters, dashes, underscores and spaces. Every repository of a
    trusted publisher (and every entry of the shortlist and of the recipe catalog) whose name contains the name
    that was typed counts as a version of it: other sizes, quantizations, instruct and base variants, other file
    formats. Each is described and ranked exactly as a scan does it; one that does not fit this device is listed
    and marked, not skipped. When nothing matches, the result says so and names what comes close. A full scan is
    never run in its place, and nothing is ever downloaded or installed.
    """
    org, model = parse_name(name)
    cfg = settings()
    scout = Scout()
    wanted = name_key(model)
    pubs = cfg.sources.get("publishers", {})
    trusted = list(dict.fromkeys(list(pubs.get("official", [])) + list(pubs.get("known_third_party", []))))
    index, named, commit = scout.catalog()
    pool: dict[str, str] = {}                                    # model id -> the source it was found in
    for c in cfg.candidates:
        pool.setdefault(c["model_id"], "configured shortlist")
    for proper, here in named.values():
        pool.setdefault(proper, "NVIDIA DGX Spark recipe catalog" if here else "NVIDIA recipe catalog (no recipe for this hardware)")
    orgs = trusted
    if org:
        orgs = [o for o in trusted if o.lower() == org.lower()]
    typed_as = "-".join(part for part in re.split(r"[\s_\-]+", model) if part)   # the name with one kind of separator, as the Hub is asked
    asked = answered = 0

    def ask(term: str) -> None:
        nonlocal asked, answered
        for publisher in orgs:
            asked += 1
            got = scout.hub_search(publisher, term)
            if got is not None:
                answered += 1
                for mid in got:
                    pool.setdefault(mid, f"trusted publisher {publisher} on the Hugging Face Hub")

    ask(typed_as)

    def is_version(mid: str) -> bool:
        owner, _, repo = mid.rpartition("/")
        return wanted in name_key(repo or mid) and (not org or owner.lower() == org.lower())

    found = sorted((mid for mid in pool if is_version(mid)),
                   key=lambda mid: (name_key(mid.split("/")[-1]) != wanted, len(mid), mid.lower()))
    limit = max(1, int(cfg.get("discovery.max_versions_by_name", 30)))
    rows: list[dict[str, Any]] = []
    not_evaluated: list[dict[str, str]] = [{"model_id": mid, "why": f"more than {limit} versions match; type a longer name to see this one"} for mid in found[limit:]]
    device_gb = round(resources.meminfo().get("MemTotal", 0.0), 1)
    for mid in found[:limit]:
        info = scout._json(f"{HF}/api/models/{mid}?blobs=true")
        # the recipes for this hardware that name the repository, or one file of it
        recipes = [rec for key, recs in index.items() if key == mid.lower() or key.startswith(mid.lower() + "/") for rec in recs]
        row = scout.describe(mid, recipes, pool[mid], info=info if isinstance(info, dict) else {})
        if not row:
            not_evaluated.append({"model_id": mid, "why": "its description could not be read from the Hugging Face Hub just now"})
            continue
        known = registry.get(mid)
        row["registry_state"] = known["state"] if known else None
        row["added_by_name"] = True
        row["version"] = version_labels(mid, info)
        if not name_key(mid.split("/")[-1]).startswith(wanted):
            row["version"].append("named after it (a derived or companion model)")
        packings = gguf_packings(info, mid)
        with_recipe = {str((rec.get("checkpoint") or {}).get("target_label") or "").lower() for rec in recipes}
        for packing in packings:
            if (mid + "/" + packing["file"]).lower() in with_recipe:
                packing["recipe"] = True                          # NVIDIA's catalog has a recipe for exactly this packing on this hardware
        if packings:
            # A scan judges a GGUF repository by its largest packing. Here each packing has its own answer, so the
            # repository counts as fitting when one of them does, and the note about the largest is put in those words.
            fits = sum(1 for packing in packings if packing["fits"])
            row["packings"] = packings
            row["fits_some_packing"] = fits > 0
            if not row["fits_128gb"]:
                row["why"] = [w for w in row["why"] if not w.startswith("does not fit")] + (
                    [f"{fits} of {len(packings)} packings fit; the largest does not"] if fits else ["none of its packings fits"])
        tag = row.get("pipeline_tag")
        if tag and tag not in ("text-generation", "image-text-to-text", "any-to-any"):
            row["why"] = list(row["why"]) + [f"not a text-generation model (the Hub lists it as {tag})"]
        rows.append(row)
    rows.sort(key=lambda r: r["score"], reverse=True)

    status = "found" if rows else "none"
    suggestions: list[str] = []
    if not found:
        if asked and not answered and commit is None:
            status = "unreachable"
        # A slip of the keyboard, perhaps: ask the same publishers for the beginnings of the words, to see what comes close.
        parts = typed_as.split("-")
        letters = sorted(set(re.findall(r"[A-Za-z]{3,}", model)), key=len, reverse=True)
        tries = (["-".join(parts[1:]), "-".join(parts[:-1])] if len(parts) > 2 else []) + [word[:5] for word in letters[:1]]
        for n, term in enumerate([t for t in dict.fromkeys(tries) if len(name_key(t)) >= 3][:2]):
            if n and len(_close(wanted, org, list(pool))) >= 3:
                break
            ask(term)                                            # the name without its first or last part, then the start of its longest word
        suggestions = _close(wanted, org, list(pool))
    # The name may also exist under publishers that are not on the trusted list. They are named, never evaluated.
    elsewhere: list[str] = []
    known_owners = {t.lower() for t in trusted}
    for mid in scout.hub_search(None, typed_as, 50) or []:
        owner, _, repo = mid.rpartition("/")
        if wanted in name_key(repo) and owner.lower() not in known_owners and mid not in pool and (not org or owner.lower() == org.lower()):
            elsewhere.append(mid)
    elsewhere = elsewhere[:8]

    recorded = 0
    if not dry_run:
        for r in rows:
            registry.upsert_discovered(
                r["model_id"], r["revision"], r["model_id"].split("/")[0], r["license"],
                r["suggested_roles"][0], (r["recipe"] or {}).get("backend") or ("llamacpp" if r["library"] == "llama.cpp" else "other"),
                r["size_gb"], [], {"publisher_trust": r["publisher_trust"], "custom_code": r["custom_code"], "gated": r["gated"],
                                   "downloads": r["downloads"], "last_modified": r["last_modified"], "scout_score": r["score"],
                                   "recipe_id": (r["recipe"] or {}).get("id"), "origin": "added by name: " + r["origin"]})
            recorded += 1

    fitting = sum(1 for r in rows if r["fits_128gb"] or r.get("fits_some_packing"))
    typed = " ".join(str(name).split())[:MAX_NAME]
    if status == "found":
        message = (f"{len(rows)} version{'s' if len(rows) != 1 else ''} of \"{typed}\" found and evaluated: {fitting} fit{'s' if fitting == 1 else ''} this Spark's memory, "
                   f"{len(rows) - fitting} do{'es' if len(rows) - fitting == 1 else ''} not.") if len(rows) > 1 else (
                       f"One version of \"{typed}\" found and evaluated: {rows[0]['model_id']}. It {'fits' if fitting else 'does not fit'} this Spark's memory.")
    elif status == "unreachable":
        message = (f"\"{typed}\" could not be looked up: neither the recipe catalog nor the Hugging Face Hub answered from the Spark just now. "
                   "It is not in the configured shortlist. Try again when the Spark is online.")
    else:
        where = ("the publisher " + org + (" (which is not on the trusted publishers list, so the Hub was not asked for it)" if not orgs else "")) if org else (
            f"{len(trusted)} trusted publishers on the Hugging Face Hub")
        message = f"Nothing in the sources matches \"{typed}\". Looked in the configured shortlist, NVIDIA's recipe catalog and {where}."
    by_name = {"query": typed, "publisher": org, "status": status, "message": message, "matched": len(found), "evaluated": len(rows),
               "fit": fitting, "do_not_fit": len(rows) - fitting, "suggestions": suggestions, "outside_trusted_list": elsewhere,
               "not_evaluated": not_evaluated[:40],
               "searched": {"shortlist": len(cfg.candidates), "recipe_catalog": len(named), "trusted_publishers": len(orgs), "hub_answers": f"{answered} of {asked}"}}
    notes = scout.notes[:12]
    if not_evaluated:
        notes.append(f"{len(not_evaluated)} matching version{'s were' if len(not_evaluated) != 1 else ' was'} not evaluated: "
                     + "; ".join(f"{item['model_id']} ({item['why']})" for item in not_evaluated[:6]))
    notes.append("No weights, containers or code were downloaded. Staging any candidate needs operator approval.")
    keep = ("model_id", "score", "size_gb", "license", "publisher_trust", "fits_128gb", "suggested_roles", "registry_state", "approvals_needed", "why")
    extra = ("origin", "added_by_name", "version", "packings", "fits_some_packing", "blocking", "pipeline_tag")
    result = {
        "dry_run": dry_run, "scanned_at": db.now(), "recipes_commit": commit, "candidates": len(rows),
        "recorded_as_discovered": recorded, "installed": 0, "by_name": by_name,
        "shortlist": [{k: r[k] for k in keep} | {k: r[k] for k in extra if k in r}
                      | {"recipe_image": (r["recipe"] or {}).get("image"), "revision": r["revision"][:12],
                         "memory": r["memory"] | {"device_gb": device_gb}} for r in rows],
        "notes": notes,
    }
    db.insert("discovery_scans", {"ts": result["scanned_at"], "dry_run": int(dry_run), "params": {"query": typed, "by_name": True},
                                  "results": {"shortlist": result["shortlist"], "full": rows, "notes": notes, "by_name": by_name}})
    log(logger, "discovery_lookup", dry_run=dry_run, status=status, versions=len(rows), fit=fitting, recorded=recorded)
    return result
