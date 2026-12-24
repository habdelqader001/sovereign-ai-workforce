"""Control-plane HTTP fetcher: HTTPS only, host allowlist, size cap, on-disk cache.

Only public documentation and metadata are requested. No credentials, task data
or identifying details are attached to any request.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from ..config import settings

USER_AGENT = "asaw-cookbook-fetcher/0.1 (documentation retrieval)"


@dataclass
class FetchResult:
    url: str
    ok: bool
    status_code: int = 0
    content: bytes = b""
    sha256: str | None = None
    fetched_at: str = ""
    final_url: str = ""
    error: str = ""
    from_cache: bool = False
    retry_after: int = 0                                      # seconds the source asks to wait, when it is limiting requests

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class FetchDenied(Exception):
    pass


class Fetcher:
    def __init__(self, allow: list[str] | None = None, redirect_allow: list[str] | None = None,
                 cache_dir: Path | None = None, offline: bool | None = None,
                 max_bytes: int = 3_000_000, timeout: float = 30.0):
        cfg = settings()
        self.allow = [h.lower() for h in (allow if allow is not None else cfg.sources.get("fetch_allowlist", []))]
        self.redirect_allow = [h.lower() for h in (redirect_allow if redirect_allow is not None
                                                   else cfg.sources.get("redirect_allowlist", []))]
        self.cache_dir = cache_dir or (cfg.var_dir / "fetch_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.offline = bool(int(os.environ.get("ASAW_OFFLINE", "0"))) if offline is None else offline
        self.max_bytes = max_bytes
        self.timeout = timeout

    def host_allowed(self, url: str, redirect: bool = False) -> bool:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return False
        host = parsed.hostname.lower()
        if host in self.allow:
            return True
        if redirect:
            return any(host.endswith(sfx) if sfx.startswith(".") else host == sfx for sfx in self.redirect_allow)
        return False

    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha256(url.encode()).hexdigest()[:32]
        return self.cache_dir / f"{key}.bin", self.cache_dir / f"{key}.json"

    def recent(self, url: str, max_age_s: float) -> FetchResult | None:
        """What was fetched before, if it is no older than this."""
        try:
            return self._from_cache(url) if time.time() - self._cache_paths(url)[1].stat().st_mtime <= max_age_s else None
        except (OSError, ValueError):
            return None

    def forget(self, older_than_s: float, keep_bytes: int) -> None:
        """Remove what is old, and the oldest of the rest when it takes more room than this."""
        try:
            files = sorted(((p.stat().st_mtime, p.stat().st_size, p) for p in self.cache_dir.glob("*.*")), reverse=True)
        except OSError:                                        # another search is tidying up
            return
        room = keep_bytes
        for stamp, size, path in files:
            room -= size
            if room < 0 or time.time() - stamp > older_than_s:
                path.unlink(missing_ok=True)

    def _from_cache(self, url: str) -> FetchResult | None:
        body, meta = self._cache_paths(url)
        if not (body.exists() and meta.exists()):
            return None
        info = json.loads(meta.read_text())
        data = body.read_bytes()
        return FetchResult(url=url, ok=True, status_code=info.get("status_code", 200), content=data,
                           sha256=hashlib.sha256(data).hexdigest(), fetched_at=info.get("fetched_at", ""),
                           final_url=info.get("final_url", url), from_cache=True)

    def get(self, url: str, use_cache: bool = False) -> FetchResult:
        if not self.host_allowed(url):
            raise FetchDenied(f"host not in control-plane allowlist: {url}")
        if self.offline or use_cache:
            cached = self._from_cache(url)
            if cached or self.offline:
                return cached or FetchResult(url=url, ok=False, error="offline and not cached")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        current = url
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=False,
                              headers={"User-Agent": USER_AGENT, "Accept": "*/*"}) as client:
                for _ in range(6):
                    resp = client.get(current)
                    if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                        nxt = urljoin(current, resp.headers["location"])
                        if not self.host_allowed(nxt, redirect=True):
                            return FetchResult(url=url, ok=False, status_code=resp.status_code, fetched_at=stamp,
                                               error=f"redirect to non-allowlisted host refused: {urlparse(nxt).hostname}")
                        current = nxt
                        continue
                    break
                data = resp.content[: self.max_bytes + 1]
                if len(data) > self.max_bytes:
                    return FetchResult(url=url, ok=False, status_code=resp.status_code, fetched_at=stamp,
                                       error=f"response larger than {self.max_bytes} bytes")
                ok = resp.status_code == 200
                result = FetchResult(url=url, ok=ok, status_code=resp.status_code, content=data if ok else b"",
                                     sha256=hashlib.sha256(data).hexdigest() if ok else None, fetched_at=stamp,
                                     final_url=current, error="" if ok else f"HTTP {resp.status_code}",
                                     retry_after=int(wait) if resp.status_code == 429 and (wait := resp.headers.get("retry-after", "60")).isdigit() else 0)
        except httpx.HTTPError as exc:
            cached = self._from_cache(url)
            if cached:
                cached.error = f"network error, served stale cache: {type(exc).__name__}"
                return cached
            return FetchResult(url=url, ok=False, fetched_at=stamp, error=f"{type(exc).__name__}: {exc}")
        if result.ok:
            body, meta = self._cache_paths(url)
            body.write_bytes(result.content)
            meta.write_text(json.dumps({"url": url, "final_url": current, "status_code": result.status_code,
                                        "fetched_at": stamp, "sha256": result.sha256}))
        return result

    def get_json(self, url: str, use_cache: bool = False) -> tuple[dict | list | None, FetchResult]:
        res = self.get(url, use_cache=use_cache)
        if not res.ok:
            return None, res
        try:
            return json.loads(res.content), res
        except ValueError:
            res.ok = False
            res.error = "invalid JSON"
            return None, res
