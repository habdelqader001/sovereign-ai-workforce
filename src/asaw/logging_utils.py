"""Structured JSON logging with redaction. Hidden reasoning is never logged."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any

from .config import settings

_SECRET_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|credential|private[_-]?key)", re.I)
_SECRET_VALUE = re.compile(
    r"(hf_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_\-]{20,}|nvapi-[A-Za-z0-9_\-]{20,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|Bearer\s+[A-Za-z0-9._\-]{16,})"
)
_REASONING_KEYS = {"reasoning", "reasoning_content", "thinking"}


def redact(value: Any, max_str: int = 4000, _depth: int = 0) -> Any:
    """Return a copy safe to persist: secrets masked, reasoning dropped, long text clipped."""
    if _depth > 8:
        return "<max-depth>"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if ks in _REASONING_KEYS:
                out[ks] = f"<withheld:{len(v) if isinstance(v, str) else 0} chars>" if v else None
            elif _SECRET_KEY.search(ks) and isinstance(v, (str, bytes)) and v:
                out[ks] = "<redacted>"
            else:
                out[ks] = redact(v, max_str, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v, max_str, _depth + 1) for v in value]
    if isinstance(value, str):
        text = _SECRET_VALUE.sub("<redacted>", value)
        if len(text) > max_str:
            text = text[:max_str] + f"...<+{len(text) - max_str} chars>"
        return text
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            entry.update(redact(extra, max_str=1500))
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)[-2000:]
        return json.dumps(entry, ensure_ascii=False, default=str)


class DeploymentLogHandler(logging.FileHandler):
    """Writes the deployment's log file. With ASAW_NO_FILE_LOG=1, as the unit tests and throwaway test
    instances set it, events stay out of that file; the check is made for each event, so it can be
    switched after the logger was created."""

    def emit(self, record: logging.LogRecord) -> None:
        if os.environ.get("ASAW_NO_FILE_LOG") == "1":
            return
        super().emit(record)


_configured = False


def get_logger(name: str = "asaw") -> logging.Logger:
    global _configured
    if not _configured:
        root = logging.getLogger("asaw")
        root.setLevel(logging.INFO)
        root.propagate = False
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(JsonFormatter())
        root.addHandler(stream)
        try:
            fileh = DeploymentLogHandler(settings().logs_dir / "asaw.jsonl")
            fileh.setFormatter(JsonFormatter())
            root.addHandler(fileh)
        except OSError:
            pass
        _configured = True
    return logging.getLogger(name if name.startswith("asaw") else f"asaw.{name}")


def log(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    logger.log(level, event, extra={"fields": fields})
