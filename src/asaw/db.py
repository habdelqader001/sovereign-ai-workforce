"""SQLite persistence (WAL). Small helper layer; upgradeable to Postgres later."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
  model_id TEXT PRIMARY KEY,
  revision TEXT,
  provider TEXT,
  license TEXT,
  role TEXT,
  backend TEXT,
  state TEXT NOT NULL,
  size_gb REAL,
  tags TEXT, resources TEXT, runtime TEXT, capabilities TEXT, metadata TEXT,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS model_transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT, from_state TEXT, to_state TEXT,
  actor TEXT, actor_type TEXT, reason TEXT, evidence TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS cookbook_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT, model_revision TEXT, source_key TEXT, url TEXT, kind TEXT, trust TEXT,
  fetched_at TEXT, source_revision TEXT, sha256 TEXT, bytes INTEGER, status TEXT,
  snapshot_path TEXT, note TEXT, changed INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_sources_model ON cookbook_sources(model_id, source_key);
CREATE TABLE IF NOT EXISTS prompt_profiles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT, model_revision TEXT, profile_version INTEGER, status TEXT,
  profile TEXT, profile_sha256 TEXT, created_at TEXT, validated_at TEXT,
  approved_by TEXT, approved_at TEXT,
  UNIQUE(model_id, profile_version)
);
CREATE TABLE IF NOT EXISTS profile_tests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT, profile_version INTEGER, test_name TEXT, passed INTEGER, score REAL,
  details TEXT, request TEXT, response TEXT, runtime_version TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, objective TEXT, example TEXT, status TEXT,
  created_at TEXT, started_at TEXT, finished_at TEXT,
  budgets TEXT, result TEXT, error TEXT, cancel_requested INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT, seq INTEGER, ts TEXT, type TEXT, actor TEXT, payload TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_job ON job_events(job_id, seq);
CREATE TABLE IF NOT EXISTS job_deletions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT, deleted_at TEXT, deleted_by TEXT, status TEXT, created_at TEXT, finished_at TEXT,
  model TEXT, events INTEGER, files INTEGER, bytes INTEGER, record_sha256 TEXT
);
CREATE TABLE IF NOT EXISTS benchmark_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model_id TEXT, model_revision TEXT, profile_version INTEGER, suite TEXT,
  started_at TEXT, finished_at TEXT, env TEXT, summary TEXT
);
CREATE TABLE IF NOT EXISTS benchmark_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER, case_id TEXT, category TEXT, split TEXT, passed INTEGER, score REAL,
  latency_s REAL, prompt_tokens INTEGER, completion_tokens INTEGER, details TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT, subject TEXT, requested_by TEXT, requested_at TEXT, status TEXT,
  decided_by TEXT, decided_at TEXT, details TEXT, decision_note TEXT
);
CREATE TABLE IF NOT EXISTS discovery_scans (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, dry_run INTEGER, params TEXT, results TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS memory_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  text TEXT NOT NULL, topic TEXT, sources TEXT,
  origin TEXT, job_id TEXT, role TEXT,
  status TEXT NOT NULL, flags TEXT, sha256 TEXT,
  created_at TEXT, updated_at TEXT,
  uses INTEGER DEFAULT 0, last_used_at TEXT, last_used_job TEXT
);
CREATE INDEX IF NOT EXISTS ix_memory_sha ON memory_notes(sha256);
CREATE TABLE IF NOT EXISTS memory_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT, note_id INTEGER, action TEXT, actor TEXT, job_id TEXT, detail TEXT
);
"""

_lock = threading.Lock()
_initialised: set[str] = set()


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path | None = None) -> sqlite3.Connection:
    db_path = Path(path or settings().db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    key = str(db_path)
    with _lock:
        if key not in _initialised:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            _initialised.add(key)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _enc(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, ensure_ascii=False, default=str)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:                       # half a surrogate pair in a model's output: stored escaped instead
            text = json.dumps(value, ensure_ascii=True, default=str)
        return text
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, bool):
        return int(value)
    return value


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    conn = connect()
    try:
        cur = conn.execute(sql, [_enc(p) for p in params])
        return cur.lastrowid or 0
    finally:
        conn.close()


def query(sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, [_enc(p) for p in params]).fetchall()]
    finally:
        conn.close()


def one(sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def insert(table: str, row: dict[str, Any]) -> int:
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    return execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values()))


def loads(value: Any, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def kv_get(key: str, default: Any = None) -> Any:
    row = one("SELECT value FROM kv WHERE key=?", [key])
    return loads(row["value"], default) if row else default


def kv_set(key: str, value: Any) -> None:
    execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        [key, json.dumps(value, default=str), now()],
    )


def reset_for_tests() -> None:
    _initialised.clear()
