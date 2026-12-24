"""Asking public sources about models: one place through which every question goes.

Only the hosts in `fetch_allowlist` are asked, with public metadata in mind and general words or a model's name in the
question; what a person describes stays on the Spark (see advisor.py). Answers are kept on disk for a while: the Hub
allows 500 questions in five minutes to one address, and says so when it is too much (`Limited`).
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

from ..config import settings
from ..cookbooks.fetch import Fetcher
from . import modelscope

HF = "https://huggingface.co"
VLLM_MODELS = "https://raw.githubusercontent.com/vllm-project/vllm/main/vllm/model_executor/models/registry.py"
HOUR = 3600.0
MAX_WAIT_S = 100                                              # in one search, for a source that limits requests
TEXT = ("text-generation", "image-text-to-text", "any-to-any")
_LISTED = "&".join(f"expand[]={name}" for name in ("safetensors", "tags", "pipeline_tag", "downloads", "likes", "lastModified", "createdAt", "gated"))
_ABOUT = "?blobs=true&" + "&".join(f"expand[]={name}" for name in ("sha", "siblings", "config", "cardData", "safetensors", "tags", "pipeline_tag", "downloads", "likes", "lastModified", "createdAt",
                                                                   "gated", "library_name", "evalResults", "gguf"))
_ARTICLE = re.compile(r'"publishedAt":"(\d{4}-\d\d-\d\d)[^"]*"[^{}\[\]]{0,160}?"slug":"([^"]{2,120})","title":"((?:[^"\\]|\\.){3,240})"')
_recipes: tuple[float, tuple[list[dict[str, Any]], str | None]] | None = None


class Limited(RuntimeError):
    """The Hub asks to wait longer than a person would."""


def listing(query: str, limit: int, sort: str = "downloads") -> str:
    return f"/api/models?{query}&sort={sort}&direction=-1&limit={limit}&{_LISTED}"


class Sources:
    def __init__(self, waiting: Callable[[bool], None] = lambda _on: None) -> None:
        self.fetcher = Fetcher(cache_dir=settings().var_dir / "fetch_cache" / "find_a_model", max_bytes=12_000_000)
        self.fetcher.forget(8 * 24 * HOUR, 300_000_000)
        self.waiting, self.waited, self.asked, self.answered = waiting, 0.0, 0, 0
        self._lock, self._until = threading.Lock(), {}       # host -> when it may be asked again
        self.elsewhere: set[str] = set()                     # repositories that are on ModelScope only

    def _get(self, url: str, keep_s: float, empty_is_fine: bool = False) -> bytes | None:
        kept, host = self.fetcher.recent(url, keep_s), url.split("/")[2]
        if kept:
            self.answered += 1
            return kept.content
        for _ in range(3):
            pause = self._until.get(host, 0.0) - time.monotonic()
            if pause > 0:
                time.sleep(pause)
                self.waiting(False)
            self.asked += 1
            got = self.fetcher.get(url)
            if got.ok:
                self.answered += 1
                return got.content
            if got.status_code != 429:
                self.answered += got.status_code in (401, 404)
                if empty_is_fine and got.status_code in (401, 404):       # remembered too, so that it is asked once
                    body, meta = self.fetcher._cache_paths(url)
                    body.write_bytes(b"{}")
                    meta.write_text(json.dumps({"url": url, "status_code": got.status_code}))
                return None
            with self._lock:
                if self._until.get(host, 0.0) <= time.monotonic():
                    pause = min(got.retry_after or 60, 300) + 1
                    if self.waited + pause > MAX_WAIT_S:
                        raise Limited(f"{pause}")
                    self.waited += pause
                    self._until[host] = time.monotonic() + pause
                    self.waiting(True)
        raise Limited("60")

    def json(self, path: str, keep_s: float = 6 * HOUR, empty_is_fine: bool = False) -> Any:
        body = self._get(path if path.startswith("https://") else HF + path, keep_s, empty_is_fine)
        try:
            return None if body is None else json.loads(body)
        except ValueError:
            return None

    def text(self, path: str, keep_s: float = 24 * HOUR) -> str:
        return (self._get(path if path.startswith("https://") else HF + path, keep_s) or b"")[:3_000_000].decode("utf-8", "replace")

    # ---- models
    def models(self, query: str, limit: int, sort: str = "downloads") -> list[dict[str, Any]]:
        got = self.json(listing(query, limit, sort))
        return [m for m in got if isinstance(m, dict) and str(m.get("id") or "").count("/") == 1] if isinstance(got, list) else []

    def about(self, mid: str) -> dict[str, Any] | None:
        """One repository: files with sizes, card data, configuration. A name it had before leads to the one it has now."""
        if mid in self.elsewhere:
            return modelscope.about(self, mid)
        got = self.json(f"/api/models/{mid}{_ABOUT}")
        return got if isinstance(got, dict) and "sha" in got else None

    def checked(self, mid: str) -> dict[str, Any] | None:
        """One repository with the answer of the Hub's own check of its files, in one question."""
        if mid in self.elsewhere:
            return modelscope.about(self, mid)
        got = self.json(f"/api/models/{mid}?blobs=true&securityStatus=true")
        return got if isinstance(got, dict) and "sha" in got else None

    def scanned(self, mid: str) -> dict[str, Any] | None:
        """What the Hub's own check for harmful files says about a repository, or None when it says nothing."""
        if mid in self.elsewhere:
            return None
        got = self.json(f"/api/models/{mid}?securityStatus=true", 24 * HOUR)
        status = got.get("securityRepoStatus") if isinstance(got, dict) else None
        return status if isinstance(status, dict) else None

    def page(self, mid: str) -> str:
        return modelscope.page(mid) if mid in self.elsewhere else f"{HF}/{mid}"

    def card(self, mid: str) -> str:
        if mid in self.elsewhere:
            return str((modelscope.about(self, mid) or {}).get("card") or "")
        return self.text(f"/{mid}/raw/main/README.md")

    def settings_of(self, mid: str) -> dict[str, Any]:
        """The configuration a model is loaded with."""
        got = self.json(f"{modelscope.page(mid)}/resolve/master/config.json" if mid in self.elsewhere else f"/{mid}/resolve/main/config.json")
        return got if isinstance(got, dict) else {}

    # ---- publishers
    def publisher(self, name: str) -> dict[str, Any]:
        """Who stands behind an account, as the Hub shows it to everybody. Empty when it is not there."""
        got = self.json(f"/api/organizations/{quote(name)}/overview", 7 * 24 * HOUR, empty_is_fine=True)
        if isinstance(got, dict) and got.get("fullname"):
            return {"name": name, "kind": "organisation", "fullname": str(got["fullname"]), "details": str(got.get("details") or ""), "verified": bool(got.get("isVerified")),
                    "followers": int(got.get("numFollowers") or 0), "models": int(got.get("numModels") or 0)}
        got = self.json(f"/api/users/{quote(name)}/overview", 7 * 24 * HOUR, empty_is_fine=True)
        if isinstance(got, dict) and got.get("fullname"):
            return {"name": name, "kind": "person", "fullname": str(got["fullname"]), "details": "", "verified": False, "followers": int(got.get("numFollowers") or 0), "models": int(got.get("numModels") or 0)}
        return {}

    def articles(self, publisher: str) -> list[dict[str, str]]:
        """What an organisation published on its own page of the Hub: a release is announced there, with or without weights."""
        page, out = html.unescape(self.text(f"/{quote(publisher)}")), {}
        for date, slug, title in _ARTICLE.findall(page):
            path = next((p for p in (f"/blog/{publisher}/{slug}", f"/blog/{slug}") if f'"{p}"' in page), None)
            if path:
                out[path] = {"date": date, "title": title.replace('\\"', '"'), "path": path, "url": HF + path}
        return list(out.values())

    # ---- how to run them
    def recipes(self) -> tuple[list[dict[str, Any]], str | None]:
        global _recipes
        if not _recipes or time.monotonic() - _recipes[0] > HOUR:
            from .scout import Scout
            got = Scout().recipe_models()
            if not got[1]:
                return [], None
            _recipes = (time.monotonic(), got)
        return _recipes[1]

    def vllm_runs(self, architecture: str) -> bool | None:
        """Is it in vLLM's own list of the architectures it implements? None when the list could not be read."""
        known = self.text(VLLM_MODELS, 24 * HOUR)
        return None if "_TEXT_GENERATION_MODELS" not in known else bool(re.search(rf'"{re.escape(architecture)}"\s*:', known))
