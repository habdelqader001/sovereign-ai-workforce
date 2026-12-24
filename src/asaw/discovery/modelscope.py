"""ModelScope, asked only when the other sources do not have what somebody looks for.

Its answers are put into the form the Hub gives, so that names, provenance and evidence are judged by the same code. What
differs: ModelScope does not say who stands behind an account or whether files were checked, so nothing from there counts
as known, whatever its name is. Take its host out of `fetch_allowlist` and it is never asked.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

HOST = "https://modelscope.cn"
SITE = "ModelScope"
HOUR = 3600.0
_LICENSES = {"apache license 2.0": "apache-2.0", "mit license": "mit"}
_PLAIN = ("custom_tag:", "library:")


def allowed(src: Any) -> bool:
    return bool(src.fetcher.host_allowed(HOST + "/"))


def page(mid: str) -> str:
    return f"{HOST}/models/{mid}"


def search(src: Any, words: str, limit: int = 50) -> list[dict[str, Any]]:
    """Repositories for a few words, as entries of a Hub list. Those the Hub has as well are the Hub's."""
    got = src.json(f"{HOST}/openapi/v1/models?page_size={min(50, limit)}&search={quote(words, safe='')}")
    listed = ((got or {}).get("data") or {}).get("models") if isinstance(got, dict) else None
    out = []
    for m in listed or []:
        mid = str(m.get("id") or "")
        if mid.count("/") != 1 or m.get("private"):
            continue
        tags = [str(t) for t in m.get("tags") or []]
        tags += [t.split(":", 1)[1].lower() for t in tags if t.startswith(_PLAIN)]
        out.append({"id": mid, "site": SITE, "origin": SITE, "tags": tags, "pipeline_tag": (m.get("tasks") or [None])[0], "downloads": m.get("downloads"), "likes": m.get("likes"), "createdAt": m.get("created_at"),
                    "lastModified": m.get("last_modified"), "gated": bool(m.get("gated")), "safetensors": {"parameters": {"BF16": int(m.get("file_size") or 0) // 2}}})
    return out


def _time(seconds: Any) -> str | None:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") if isinstance(seconds, (int, float)) and seconds > 0 else None


def _data(src: Any, path: str) -> dict[str, Any]:
    got = src.json(HOST + path)
    data = got.get("Data") if isinstance(got, dict) else None
    return data if isinstance(data, dict) else {}


def about(src: Any, mid: str) -> dict[str, Any] | None:
    """One repository in the Hub's form, or None when it cannot be read."""
    m, listed = _data(src, f"/api/v1/models/{mid}"), _data(src, f"/api/v1/models/{mid}/repo/files?Revision=master&Recursive=true").get("Files")
    if not m or not isinstance(listed, list):
        return None
    files = [f for f in listed if isinstance(f, dict) and f.get("Type") == "blob"]
    newest = max(files, key=lambda f: f.get("CommittedDate") or 0, default={})
    task = next((str(t["Name"]) for t in m.get("Tasks") or [] if isinstance(t, dict) and t.get("Name")), None)
    libraries, tags = [str(x).lower() for x in m.get("Libraries") or []], [str(t) for t in m.get("Tags") or []]
    base, how = [str(b) for b in m.get("BaseModel") or []], str(m.get("BaseModelRelation") or "")
    license_ = str(m.get("LicenseName") or m.get("License") or "")
    inside = next((x for x in (m.get("ModelInfos") or {}).values() if isinstance(x, dict) and x.get("chat_template")), {})
    who = m.get("Organization") or {}
    return {"id": mid, "site": SITE, "sha": str(newest.get("Revision") or ""), "downloads": m.get("Downloads"), "likes": m.get("Stars"), "gated": False, "pipeline_tag": task,
            "createdAt": _time(m.get("CreatedTime")), "lastModified": _time(m.get("LastUpdatedTime")), "library_name": next((x for x in ("mlx", "onnx", "openvino", "gguf") if x in libraries), "transformers"),
            "tags": [*tags, *libraries, *(str(x) for x in m.get("Language") or []), *([f"base_model:{how}:{b}" for b in base[:1]] if how in ("quantized", "finetune", "merge", "adapter") else [])],
            "cardData": {"license": _LICENSES.get(license_.lower(), license_), "language": m.get("Language") or [], "base_model": base},
            "config": {"architectures": m.get("Architectures") or [], "chat_template_jinja": inside.get("chat_template")}, "card": str(m.get("ReadMeContent") or ""),
            "publisher": str(who.get("Name") or mid.split("/")[0]), "siblings": [{"rfilename": str(f.get("Path")), "size": int(f.get("Size") or 0)} for f in files]}
