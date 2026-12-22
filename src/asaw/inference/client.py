"""OpenAI-compatible client for the local inference endpoint.

The server applies the model's canonical chat template; this client only sends
structured messages. Reasoning text is counted, never returned for storage.
"""
from __future__ import annotations

import os
import stat
import time
from typing import Any

import httpx

from ..config import settings
from ..schemas import ChatResult, CompiledRequest


class InferenceClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, timeout: float | None = None,
                 socket_path: str | os.PathLike[str] | None = None):
        cfg = settings()
        # An explicit base_url means "use TCP to this address"; otherwise follow the configuration,
        # which is a Unix socket when the model container runs with no network.
        sock = socket_path if socket_path is not None else (None if base_url else cfg.inference_socket)
        self.socket_path = str(sock) if sock else None
        self.base_url = (base_url or cfg.inference_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("ASAW_VLLM_API_KEY", "")
        self.timeout = timeout or float(cfg.get("inference.request_timeout_s", 900))

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _http(self, timeout: float, authenticated: bool = True) -> httpx.Client:
        """A short-lived client. Proxy settings from the environment are ignored: prompts go to the
        local model directly, over the Unix socket when one is configured."""
        if self.socket_path:
            try:                                   # a real socket only: never follow a link to some other socket here
                is_socket = stat.S_ISSOCK(os.lstat(self.socket_path).st_mode)
            except OSError:
                is_socket = False
            if not is_socket:
                raise httpx.ConnectError(f"{self.socket_path} is not a listening socket")
        transport = httpx.HTTPTransport(uds=self.socket_path) if self.socket_path else None
        return httpx.Client(transport=transport, headers=self._headers() if authenticated else {}, timeout=timeout,
                            trust_env=False)

    def _get(self, path: str, timeout: float = 10.0) -> httpx.Response:
        with self._http(timeout) as http:
            return http.get(self.base_url + path)

    def status_without_key(self, path: str = "/v1/models", timeout: float = 10.0) -> int:
        """HTTP status of a request sent with no API key (0 if the endpoint cannot be reached)."""
        try:
            with self._http(timeout, authenticated=False) as http:
                return http.get(self.base_url + path).status_code
        except httpx.HTTPError:
            return 0

    def health(self) -> bool:
        try:
            return self._get("/health", timeout=5).status_code == 200
        except httpx.HTTPError:
            return False

    def models(self) -> list[dict[str, Any]]:
        try:
            resp = self._get("/v1/models")
            return resp.json().get("data", []) if resp.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            return []

    def version(self) -> str | None:
        try:
            resp = self._get("/version")
            return resp.json().get("version") if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None

    def post(self, path: str, body: dict[str, Any], timeout: float | None = None) -> tuple[int, Any]:
        try:
            with self._http(timeout or self.timeout) as http:
                resp = http.post(self.base_url + path, json=body)
        except httpx.HTTPError as exc:
            return 0, {"error": f"{type(exc).__name__}: {exc}"}
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, {"error": resp.text[:500]}

    def tokenize(self, model: str, messages: list[dict[str, Any]] | None = None, prompt: str | None = None,
                 **extra: Any) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, **extra}
        if messages is not None:
            body["messages"] = messages
        else:
            body["prompt"] = prompt or ""
        status, data = self.post("/tokenize", body, timeout=120)
        return data if status == 200 and isinstance(data, dict) else {"error": data, "status": status}

    def chat(self, req: CompiledRequest, timeout: float | None = None) -> ChatResult:
        started = time.monotonic()
        status, data = self.post("/v1/chat/completions", req.body(), timeout=timeout)
        latency = time.monotonic() - started
        if status != 200 or not isinstance(data, dict) or not data.get("choices"):
            err = data.get("error") if isinstance(data, dict) else data
            if isinstance(err, dict):
                err = err.get("message") or str(err)
            return ChatResult(status_code=status, error=str(err)[:800], latency_s=latency)
        choice = data["choices"][0]
        msg = choice.get("message") or {}
        reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
        usage = data.get("usage") or {}
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            calls.append({"id": tc.get("id"), "type": "function",
                          "function": {"name": fn.get("name"), "arguments": fn.get("arguments") or "{}"}})
        return ChatResult(
            content=msg.get("content") or "", tool_calls=calls, finish_reason=choice.get("finish_reason"),
            prompt_tokens=int(usage.get("prompt_tokens") or 0), completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_chars=len(reasoning), latency_s=latency, status_code=status, raw_reasoning=reasoning or None,
        )
