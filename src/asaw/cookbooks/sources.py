"""Locate and snapshot the authoritative sources for one exact model revision.

Priority order (highest standing first):
  1. the developer's official documentation linked from the official model card
  2. the official Hugging Face model card and repository files at the pinned commit
  3. NVIDIA's DGX Spark recipe for this exact checkpoint/backend/memory size
  4. tokenizer / chat template / generation / model config files
  5. backend documentation for the pinned backend version
  6. community material - never fetched automatically, only listed as supplementary

Every source is stored with URL, fetch time, upstream revision, SHA-256 and status.
A source that cannot be fetched is recorded as unavailable, not silently skipped.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from .. import db
from ..config import settings
from ..schemas import SourceRecord
from .fetch import FetchDenied, Fetcher, FetchResult

HF = "https://huggingface.co"
REPO_FILES = [
    "README.md", "chat_template.jinja", "tokenizer_config.json", "generation_config.json",
    "config.json", "processor_config.json", "preprocessor_config.json",
]


def slug(model_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "__", model_id)


@dataclass
class SourceBundle:
    model_id: str
    revision: str = ""
    hub: dict[str, Any] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    base_model_id: str | None = None
    base_revision: str | None = None
    base_files: dict[str, str] = field(default_factory=dict)
    recipe: dict[str, Any] | None = None          # catalog entry for this hardware
    found: dict[str, Any] | None = None           # the source an approver chose when no trusted list had a recipe
    recipe_note: str = ""                         # why a recipe that was found could not be used
    recipe_alternatives: list[dict[str, Any]] = field(default_factory=list)
    recipe_perf: dict[str, Any] | None = None
    recipes_commit: str | None = None
    backend_docs: dict[str, str] = field(default_factory=dict)
    playbooks: dict[str, str] = field(default_factory=dict)
    linked_docs: dict[str, str] = field(default_factory=dict)
    records: list[SourceRecord] = field(default_factory=list)
    snap_dir: Path | None = None
    errors: list[str] = field(default_factory=list)

    def record(self, key: str) -> SourceRecord | None:
        return next((r for r in self.records if r.key == key), None)


def recipe_key(recipe: dict[str, Any]) -> str:
    """The name a recipe's source goes by in the evidence."""
    return f"recipe:{recipe['id']}" if recipe.get("origin") else f"nvidia:recipe:{recipe['id']}"


def recipe_kind(recipe: dict[str, Any]) -> str:
    return "backend_docs" if recipe.get("origin") else "hardware_recipe"


def detect_backend(bundle: SourceBundle) -> tuple[str, str | None]:
    """Backend and pinned version: the hardware recipe first, then library hints."""
    if bundle.recipe:
        return str(bundle.recipe.get("backend", "other")).replace("-", ""), bundle.recipe.get("backend_version")
    lib = str(bundle.hub.get("library_name") or "").lower()
    if "llama" in lib or bundle.hub.get("gguf"):
        return "llamacpp", None
    card = bundle.files.get("README.md", "")
    if "vllm serve" in card:
        return "vllm", None
    if "sglang" in card.lower():
        return "sglang", None
    return "other", None


class SourceCollector:
    def __init__(self, fetcher: Fetcher | None = None):
        self.cfg = settings()
        self.fetcher = fetcher or Fetcher()

    # -- snapshot bookkeeping ------------------------------------------------
    def _snapshot(self, bundle: SourceBundle, key: str, res: FetchResult, kind: str, trust: str,
                  revision: str | None, confidence: str = "high", note: str = "") -> SourceRecord:
        path = None
        changed = False
        if res.ok and bundle.snap_dir is not None:
            fname = re.sub(r"[^A-Za-z0-9._-]+", "_", key)[:120]
            path = bundle.snap_dir / fname
            path.write_bytes(res.content)
            prev = db.one(
                "SELECT sha256 FROM cookbook_sources WHERE model_id=? AND source_key=? AND status IN ('fetched','cached') "
                "ORDER BY id DESC LIMIT 1", [bundle.model_id, key])
            changed = bool(prev and prev["sha256"] and prev["sha256"] != res.sha256)
        status = ("cached" if res.from_cache else "fetched") if res.ok else "unavailable"
        rec = SourceRecord(
            key=key, url=res.url, kind=kind, trust=trust, fetched_at=res.fetched_at, revision=revision,  # type: ignore[arg-type]
            sha256=res.sha256, bytes=len(res.content), status=status,  # type: ignore[arg-type]
            note=note or res.error, confidence=confidence if res.ok else "low",  # type: ignore[arg-type]
            changed_since_last=changed, snapshot_path=str(path) if path else None,
        )
        bundle.records.append(rec)
        db.insert("cookbook_sources", {
            "model_id": bundle.model_id, "model_revision": bundle.revision, "source_key": key, "url": res.url,
            "kind": kind, "trust": trust, "fetched_at": res.fetched_at, "source_revision": revision,
            "sha256": res.sha256, "bytes": len(res.content), "status": status,
            "snapshot_path": str(path) if path else None, "note": rec.note, "changed": int(changed),
        })
        return rec

    def _get(self, url: str) -> FetchResult:
        try:
            return self.fetcher.get(url)
        except FetchDenied as exc:
            return FetchResult(url=url, ok=False, error=str(exc))

    def publisher_trust(self, org: str) -> str:
        pubs = self.cfg.sources.get("publishers", {})
        if org in pubs.get("official", []):
            return "official"
        return "third_party" if org in pubs.get("known_third_party", []) else "community"

    # -- collection ----------------------------------------------------------
    def collect(self, model_id: str, revision: str | None = None, found: dict[str, Any] | None = None) -> SourceBundle:
        """`found`: a source from outside the trusted lists that the approver chose (found_recipes.search), or the recipe made from it."""
        bundle = SourceBundle(model_id=model_id, found=found)
        org = model_id.split("/")[0]
        trust = self.publisher_trust(org)

        api_url = f"{HF}/api/models/{model_id}" + (f"/revision/{revision}" if revision else "")
        hub, res = self.fetcher.get_json(api_url + "?blobs=true")
        if not isinstance(hub, dict) or "sha" not in hub:
            bundle.errors.append(f"cannot resolve {model_id} on the Hub: {res.error or 'no sha'}")
            bundle.records.append(SourceRecord(key="hub:model_info", url=api_url, kind="hub_metadata", trust=trust,  # type: ignore[arg-type]
                                               fetched_at=res.fetched_at, status="unavailable", note=res.error,
                                               confidence="low"))
            return bundle
        bundle.hub = hub
        bundle.revision = hub["sha"]
        bundle.snap_dir = self.cfg.var_dir / "cookbooks" / slug(model_id) / bundle.revision[:12]
        bundle.snap_dir.mkdir(parents=True, exist_ok=True)
        self._snapshot(bundle, "hub:model_info", res, "hub_metadata", trust, bundle.revision,
                       note="Hugging Face Hub API metadata (license, files, tags, gating)")

        present = {s["rfilename"] for s in hub.get("siblings", [])}
        wanted = [f for f in REPO_FILES if f in present]
        wanted += sorted(f for f in present if f.startswith("presets/") and f.endswith(".json"))[:6]
        for name in wanted:
            r = self._get(f"{HF}/{model_id}/resolve/{bundle.revision}/{name}")
            kind = {"README.md": "model_card", "chat_template.jinja": "chat_template",
                    "tokenizer_config.json": "tokenizer_config", "generation_config.json": "generation_config"}.get(name, "model_config")
            self._snapshot(bundle, f"repo:{name}", r, kind, trust, bundle.revision)
            if r.ok:
                bundle.files[name] = r.text
        gguf = hub.get("gguf") or {}
        if gguf.get("chat_template") and "chat_template.jinja" not in bundle.files:
            bundle.files["chat_template.jinja"] = gguf["chat_template"]
            bundle.files["gguf_metadata.json"] = json.dumps({k: v for k, v in gguf.items() if k != "chat_template"})
            fake = FetchResult(url=api_url, ok=True, status_code=200, content=gguf["chat_template"].encode(),
                               fetched_at=res.fetched_at)
            import hashlib
            fake.sha256 = hashlib.sha256(fake.content).hexdigest()
            self._snapshot(bundle, "hub:gguf.chat_template", fake, "chat_template", trust, bundle.revision,
                           note="chat template embedded in the GGUF header, as reported by the Hub API")
        if "chat_template.jinja" not in bundle.files and "tokenizer_config.json" in bundle.files:
            try:
                tpl = json.loads(bundle.files["tokenizer_config.json"]).get("chat_template")
                if isinstance(tpl, str):
                    bundle.files["chat_template.jinja"] = tpl
            except ValueError:
                pass

        self._collect_base(bundle)
        self._collect_recipe(bundle)
        self._collect_playbooks(bundle)
        self._collect_backend_docs(bundle)
        self._collect_linked_docs(bundle, org)
        (bundle.snap_dir / "sources.json").write_text(
            json.dumps([r.model_dump() for r in bundle.records], indent=2))
        return bundle

    def _collect_base(self, bundle: SourceBundle) -> None:
        base = (bundle.hub.get("cardData") or {}).get("base_model")
        base = base[0] if isinstance(base, list) and base else base
        if not isinstance(base, str) or base == bundle.model_id:
            return
        bundle.base_model_id = base
        info, res = self.fetcher.get_json(f"{HF}/api/models/{base}")
        trust = self.publisher_trust(base.split("/")[0])
        if not isinstance(info, dict) or "sha" not in info:
            bundle.records.append(SourceRecord(key="base:model_info", url=res.url, kind="hub_metadata", trust=trust,  # type: ignore[arg-type]
                                               fetched_at=res.fetched_at, status="unavailable", note=res.error,
                                               confidence="low"))
            return
        bundle.base_revision = info["sha"]
        present = {s["rfilename"] for s in info.get("siblings", [])}
        for name in ("README.md", "chat_template.jinja", "generation_config.json"):
            if name not in present:
                continue
            r = self._get(f"{HF}/{base}/resolve/{bundle.base_revision}/{name}")
            kind = "official_docs" if name == "README.md" else ("chat_template" if name.endswith(".jinja") else "generation_config")
            self._snapshot(bundle, f"base:{name}", r, kind, trust, bundle.base_revision,
                           note=f"developer's base model {base}")
            if r.ok:
                bundle.base_files[name] = r.text

    def _collect_recipe(self, bundle: SourceBundle) -> None:
        cfg = self.cfg.sources.get("nvidia_recipes", {})
        repo, branch = cfg.get("repo"), cfg.get("branch", "main")
        if not repo:
            return
        head, res = self.fetcher.get_json(f"https://api.github.com/repos/{repo}/commits/{branch}")
        commit = head.get("sha") if isinstance(head, dict) else None
        if not commit:
            bundle.records.append(SourceRecord(key="nvidia:recipes_catalog", url=res.url, kind="hardware_recipe",
                                               trust="hardware_vendor", fetched_at=res.fetched_at,
                                               status="unavailable", note=res.error, confidence="low"))
            return
        bundle.recipes_commit = commit
        raw = f"https://raw.githubusercontent.com/{repo}/{commit}"
        self.fetcher.max_bytes, saved = 6_000_000, self.fetcher.max_bytes
        try:
            catalog, cres = self.fetcher.get_json(f"{raw}/{cfg.get('catalog', 'catalog.json')}")
        finally:
            self.fetcher.max_bytes = saved
        hardware = self.cfg.get("hardware.target", "dgx-spark")
        mem = int(self.cfg.get("hardware.memory_config_gb", 128))
        matches: list[dict[str, Any]] = []
        if isinstance(catalog, dict):
            for model in catalog.get("models", []):
                for rec in model.get("recipes", []):
                    ck = rec.get("checkpoint") or {}
                    if rec.get("hardware") == hardware and str(ck.get("target_label", "")).lower() == bundle.model_id.lower():
                        matches.append(rec)
        if not matches:
            note = "no DGX Spark recipe lists this checkpoint" if isinstance(catalog, dict) else cres.error
            bundle.records.append(SourceRecord(key="nvidia:recipe", url=cres.url, kind="hardware_recipe",
                                               trust="hardware_vendor", fetched_at=cres.fetched_at, revision=commit,
                                               status="skipped" if isinstance(catalog, dict) else "unavailable",
                                               note=note, confidence="low"))
            self._collect_other_recipe(bundle)
            return
        matches.sort(key=lambda r: (r.get("min_vidmem_gb") == mem, (r.get("min_vidmem_gb") or 0) <= mem,
                                    r.get("min_vidmem_gb") or 0), reverse=True)
        chosen = matches[0]
        bundle.recipe = chosen
        bundle.recipe_alternatives = matches[1:]
        base_path = f"{raw}/models/{chosen['id']}"
        r = self._get(f"{base_path}/recipe.yaml")
        self._snapshot(bundle, f"nvidia:recipe:{chosen['id']}", r, "hardware_recipe", "hardware_vendor", commit,
                       note=f"NVIDIA local-ai-inference-recipes, status={chosen.get('status')}")
        p = self._get(f"{base_path}/performance.yaml")
        self._snapshot(bundle, f"nvidia:recipe_performance:{chosen['id']}", p, "hardware_recipe", "hardware_vendor", commit)
        if p.ok:
            try:
                bundle.recipe_perf = yaml.safe_load(p.text)
            except yaml.YAMLError:
                bundle.recipe_perf = None

    def _collect_other_recipe(self, bundle: SourceBundle) -> None:
        """NVIDIA has no recipe: the one an approver chose, else vLLM's own. Its settings are used, never its container."""
        from . import found_recipes
        if found_recipes.is_found(bundle.found):              # made earlier from a chosen source: kept when the documentation is read again
            bundle.recipe = bundle.found
            return
        source, res = bundle.found, None
        if source is None:
            source, res = found_recipes.vllm_recipe(self.fetcher, bundle.model_id)
        if source is None:
            return
        try:
            config = json.loads(bundle.files.get("config.json") or "{}")
        except ValueError:
            config = {}
        from ..inference.resources import needed_files
        recipe, perf, why = found_recipes.as_recipe(source, bundle.model_id, needed_files(bundle.hub.get("siblings", []))[0] / 1e9,
                                                    config if isinstance(config, dict) else {})
        if recipe is None:
            bundle.recipe_note = why
            return
        bundle.recipe, bundle.recipe_perf = recipe, perf
        if res is None:
            import hashlib
            raw = str(source.get("raw") or "").encode()
            res = FetchResult(url=source["url"], ok=True, status_code=200, content=raw, sha256=hashlib.sha256(raw).hexdigest(), fetched_at=db.now())
        self._snapshot(bundle, recipe_key(recipe), res, recipe_kind(recipe), "backend" if source["kind"] == "vllm" else "community", None,
                       confidence="medium", note=f"settings from {source['site']}, not from NVIDIA; risk: {source['level']}")

    def _collect_playbooks(self, bundle: SourceBundle) -> None:
        if not bundle.recipe or bundle.recipe.get("origin"):
            return
        for url in self.cfg.sources.get("nvidia_playbooks", []):
            r = self._get(url)
            key = "nvidia:playbook:" + urlparse(url).path.strip("/").replace("/", "_")
            self._snapshot(bundle, key, r, "hardware_recipe", "hardware_vendor", None, confidence="medium",
                           note="DGX Spark playbook page (no upstream revision id; pinned by content hash)")
            if r.ok:
                bundle.playbooks[key] = r.text

    def _collect_backend_docs(self, bundle: SourceBundle) -> None:
        backend, version = detect_backend(bundle)
        spec = self.cfg.sources.get("backend_docs", {}).get(backend)
        if not spec:
            return
        tag = spec.get("tag_template", "main")
        pinned = True
        if "{version}" in tag:
            m = re.match(r"(\d+\.\d+\.\d+)", version or "")
            if m:
                tag = tag.format(version=m.group(1))
            else:
                tag, pinned = "main", False
        elif tag in ("main", "master"):
            pinned = False
        for path in spec.get("files", []):
            r = self._get(f"https://raw.githubusercontent.com/{spec['repo']}/{tag}/{path}")
            key = f"backend:{backend}:{Path(path).name}"
            self._snapshot(bundle, key, r, "backend_docs", "backend", tag,
                           confidence="high" if pinned else "medium",
                           note=f"{spec['repo']}@{tag}" + ("" if pinned else " (unpinned branch: backend version unknown)"))
            if r.ok:
                bundle.backend_docs[key] = r.text

    def _collect_linked_docs(self, bundle: SourceBundle, org: str) -> None:
        """Official documentation linked from the official cards, allowlisted hosts only."""
        text = bundle.files.get("README.md", "") + "\n" + bundle.base_files.get("README.md", "")
        links: list[str] = []
        for url in re.findall(r"https://[^\s)\]>\"']+", text):
            url = url.rstrip(".,;")
            host = (urlparse(url).hostname or "").lower()
            if host in ("docs.sglang.io", "recipes.vllm.ai", "qwen.readthedocs.io", "docs.vllm.ai") and url not in links:
                links.append(url)
        links += [u for u in self.cfg.sources.get("developer_cookbooks", {}).get(org, []) if u not in links]
        for url in links[:6]:
            r = self._get(url)
            key = "linked:" + (urlparse(url).hostname or "") + urlparse(url).path.rstrip("/").replace("/", "_")[:70]
            self._snapshot(bundle, key, r, "official_docs", "official" if "cookbook" in url else "backend", None,
                           confidence="medium",
                           note="linked from the official model card; may be a client-rendered page with little static text")
            if r.ok:
                bundle.linked_docs[key] = r.text
