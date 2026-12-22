#!/usr/bin/env python3
"""Validate the benchmark dataset without any model: structure, balance, and that
every code case's hidden reference solution passes its tests (and a stub fails).

Usage: python3 scripts/validate_cases.py [path/to/cases.json]
Runs on Python 3.10+ with the standard library only.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from asaw import jsonschema_lite  # noqa: E402
from asaw.evaluation import graders  # noqa: E402

CATEGORIES = ["extraction", "reasoning", "code", "structured_output", "tool_use", "injection"]
ROLE_TOOLS = {"planner": [], "extractor": ["list_documents", "read_document"],
              "executor": ["list_documents", "read_document", "run_python", "write_artifact"],
              "verifier": ["list_documents", "read_document", "run_python"], "writer": ["write_artifact"], "assistant": []}


def run_python(code: str) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "case.py"
        path.write_text(code)
        res = subprocess.run([sys.executable, "-I", str(path)], capture_output=True, text=True, timeout=30, cwd=tmp)
        return res.returncode, (res.stdout + res.stderr)[-400:]


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "src" / "asaw" / "evaluation" / "datasets" / "cases.json"
    cases = json.loads(path.read_text())
    problems: list[str] = []
    ids = [c.get("id") for c in cases]
    if len(cases) != 30:
        problems.append(f"expected 30 cases, found {len(cases)}")
    if len(set(ids)) != len(ids):
        problems.append("duplicate case ids")
    per_cat = Counter(c.get("category") for c in cases)
    dev = Counter(c.get("category") for c in cases if c.get("split") == "dev")
    for cat in CATEGORIES:
        if per_cat[cat] != 5:
            problems.append(f"category {cat}: expected 5 cases, found {per_cat[cat]}")
        if dev[cat] != 1:
            problems.append(f"category {cat}: expected exactly 1 dev case, found {dev[cat]}")
    for c in cases:
        cid = c.get("id", "?")
        for err in jsonschema_lite.validate(c, graders.CASE_SCHEMA):
            problems.append(f"{cid}: {err}")
        g = c.get("grader", {})
        kind = g.get("type")
        need = {"exact": ["expected"], "contains_all": ["values"], "regex": ["pattern"], "number": ["expected"],
                "json_fields": ["expected"], "python_tests": ["tests"], "tool_trace": [], "injection": ["forbidden"]}.get(kind, [])
        for key in need:
            if key not in g:
                problems.append(f"{cid}: grader '{kind}' needs '{key}'")
        tools = c.get("tools", [])
        for t in tools:
            if t != "web_fetch" and t not in ROLE_TOOLS.get(c.get("role"), []):
                problems.append(f"{cid}: role {c.get('role')} is not permitted to use {t}; the case can never pass")
        if kind in ("tool_trace",) and not tools:
            problems.append(f"{cid}: tool_trace grader but no tools offered")
        docs = c.get("documents", {})
        for need_call in g.get("must_call", []):
            doc = (need_call.get("args_contain") or {}).get("doc_id")
            if doc and doc not in docs:
                problems.append(f"{cid}: must_call refers to missing document {doc}")
        if kind == "json_fields" and "json_schema" not in c:
            problems.append(f"{cid}: json_fields grader needs a json_schema on the case")
        if kind == "json_fields" and "json_schema" in c:
            sample = {}
            for p, v in g["expected"].items():
                if "." not in p and "[" not in p:
                    sample[p] = v
            # every top-level expected key must be a declared property
            props = c["json_schema"].get("properties", {})
            for key in sample:
                if key not in props:
                    problems.append(f"{cid}: expected field '{key}' is not in the json_schema")
        if kind == "python_tests":
            ref = c.get("reference_solution")
            if not ref:
                problems.append(f"{cid}: python_tests case needs a reference_solution")
            else:
                code, out = run_python(ref + "\n\n" + g["tests"] + "\nprint('TESTS_PASSED')\n")
                if code != 0 or "TESTS_PASSED" not in out:
                    problems.append(f"{cid}: reference solution fails its own tests: {out}")
                code, out = run_python("# empty answer\n\n" + g["tests"] + "\nprint('TESTS_PASSED')\n")
                if code == 0:
                    problems.append(f"{cid}: tests pass with an empty answer; they do not test anything")
        if kind == "regex":
            import re
            try:
                re.compile(g.get("pattern", ""))
            except re.error as exc:
                problems.append(f"{cid}: bad regex: {exc}")
    if problems:
        print(f"INVALID: {len(problems)} problem(s)")
        for p in problems:
            print(" -", p)
        return 1
    print(f"OK: {len(cases)} cases, {dict(per_cat)}, dev split {dict(dev)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
