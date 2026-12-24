"""What the agents of one run share, so that nothing is read, computed or written out twice.

  - the evidence: an overview of every document, made once by a program: the columns, ranges and first rows of each
    table, the whole text of small documents, the outline of long ones. It takes no model call.
  - the answers of read-only tools: when the verifier opens the page the analyst read, it is taken from here.
  - the results: what query_table and run_python computed, as short records the next agent can rely on and cite,
    instead of prose that repeats the rows.

It lives as long as the run. Document content in it is untrusted data: it is scanned and wrapped like any tool result.
"""
from __future__ import annotations

import json
from typing import Any

from ..config import settings
from ..cookbooks.sanitizer import scan_untrusted, wrap_untrusted
from ..ingest import tables as doc_tables
from ..ingest.store import EXTRACTED, NoSuchDocument

READ_ONLY = ("list_documents", "describe_document", "read_document", "search_documents", "view_document", "query_table")
COMPUTES = ("query_table", "run_python")


class Shared:
    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.answers: dict[str, dict[str, Any]] = {}
        self.results: list[dict[str, Any]] = []
        self.said: list[str] = []                   # everything tools answered, for the check of figures
        self.reused = 0
        self.evidence = ""
        self.whole: set[str] = set()                # documents whose full content is in the evidence
        self.searched = False
        self.saved: list[str] = []                  # pictures taken from the documents: "a.jpg (clip.mov at 2:50)"

    # -- calls that need not run twice --------------------------------------------------------------
    @staticmethod
    def key(name: str, args: dict[str, Any]) -> str | None:
        if name not in READ_ONLY or args.get("save_as"):
            return None
        return name + " " + json.dumps(args, sort_keys=True, ensure_ascii=False)

    def known(self, key: str | None) -> dict[str, Any] | None:
        hit = self.answers.get(key or "")
        if hit is None:
            return None
        self.reused += 1
        return hit | {"meta": hit["meta"] | {"reused": True, "duration_s": 0.0}}

    def keep(self, key: str | None, name: str, args: dict[str, Any], out: dict[str, Any], role: str) -> None:
        self.searched = self.searched or name == "search_documents"
        if not out["ok"]:
            return
        self.said.append(out["output"])
        self.searched = self.searched or bool(name == "view_document" and out["meta"].get("at"))       # in a video, looking is searching
        if out["meta"].get("picture_file"):
            where = out["meta"].get("at") or f"page {out['meta'].get('page') or 1}"
            self.saved.append(f"{out['meta']['picture_file']} ({out['meta'].get('doc_id')} at {where})")
        if key:
            self.answers[key] = out
        if name in COMPUTES and not (name == "run_python" and out["meta"].get("exit_code")):
            self.results.append({"id": f"R{len(self.results) + 1}", "tool": name, "by": role, "asked": args, "output": out["output"], "meta": out["meta"]})

    # -- the evidence ---------------------------------------------------------------------------------
    def prepare(self) -> str:
        """The overview every working agent starts from."""
        room = int(settings().get("execution.evidence_chars", 24000))
        docs, tools = self.ctx.tools.docs, self.ctx.tools
        ids = docs.ids()
        if not ids:
            return ""
        out: list[str] = []
        texts = []
        each = max(1500, room // max(1, min(len(ids), 12)))
        for n, doc_id in enumerate(ids):
            if room < 400 or n >= 60:
                out.append(f"… and {len(ids) - n} more documents, not shown here (list_documents, search_documents)")
                break
            piece = self._one(docs, tools, doc_id, min(room, each), texts)
            flags = scan_untrusted(piece, doc_id)
            if flags:
                self.ctx.event("security_flag", "scanner", {"tool": "evidence", "source": doc_id, "patterns": [f["pattern"] for f in flags]})
            out.append(piece)
            room -= len(piece) + 2
        body = "\n\n".join(out)
        self.said.append(body)
        self.evidence = ("What is in the documents (made by a program; a table's figures here describe the table, use query_table for results; a document "
                         "marked complete is shown in full and need not be read again):\n" + wrap_untrusted(body, "evidence", len(body) + 200))
        return self.evidence

    def _one(self, docs: Any, tools: Any, doc_id: str, room: int, texts: list[str]) -> str:
        try:
            entry = docs.entry(doc_id)
        except NoSuchDocument:
            return f"## {doc_id}\n(it could not be opened)"
        head = f"## {doc_id}" + (f" ({entry.get('label')})" if entry.get("label") else "")
        try:
            tables = tools.tables(doc_id)
        except Exception as exc:                            # a table nobody can parse is still a text
            tables, head = [], head + f"\n(its tables could not be loaded: {type(exc).__name__})"
        chars = int(entry.get("chars") or entry.get("bytes") or 0)
        is_table = bool(tables) and (entry.get("kind") == "spreadsheet" or entry.get("legacy") or isinstance(docs.full_meta(doc_id).get("table"), dict))
        if is_table:
            lines, complete = [head], True
            for t in tables:
                small = not t.cut and len(t.rows) <= 40 and sum(len(c) for r in t.rows for c in r) < 2500
                text = doc_tables.profile(t, len(t.rows) if small else 3) + ("\n  (complete: every row is shown)" if small else "")
                if sum(map(len, lines)) + len(text) > room:
                    lines.append(f"… {len(tables)} tables in all; describe_document lists them")
                    complete = False
                    break
                complete = complete and small
                lines.append(text)
            if complete and not entry.get("look_count"):
                self.whole.add(doc_id)
            files = docs.full_meta(doc_id).get("tables") or [] if not entry.get("legacy") else []
            if files:                                       # so that no script has to take a workbook apart
                lines.append("  For run_python, as CSV: " + ", ".join(f"/data/{EXTRACTED}/{doc_id}/{t['file']}" for t in files[:6]))
            return "\n".join(lines)
        if chars and chars <= min(room, 9000) and not entry.get("look_count"):
            got = tools._tool_read_document(doc_id, max_chars=20000)
            if not got[1].get("truncated"):
                self.whole.add(doc_id)
                return f"{head}, complete:\n{got[0]}"
        text, _ = docs.describe(doc_id)
        text = text.split("For code in the sandbox:")[0].rstrip()
        if entry.get("kind") == "video" and entry.get("paged"):
            seen = [(p["label"], docs.overlay(doc_id, p["n"])) for p in docs.parts(doc_id)["parts"]]
            told = [(at, " ".join(t.split())) for at, t in seen if t]
            each = max(120, (max(room, 12000) - len(text)) // max(1, len(told)))
            return (head + "\n" + text + "\nWhat the pictures show, by a model that looked at each one (it can be wrong: look again before you rely on it):\n"
                    + "\n".join(f"  {at}  {t[:each]}" for at, t in told) + "\n(view_document with `at` looks at any other moment)")
        cut = text[: max(400, room - 200)]
        return head + "\n" + (cut if len(cut) == len(text) else cut.rsplit("\n", 1)[0] + "\n…") + "\n(not shown in full: search_documents finds a passage, read_document reads it)"

    # -- results for the next agent ---------------------------------------------------------------------
    def brief(self, room: int = 5000) -> str:
        """What was computed so far, newest last: what was asked and what came out."""
        out: list[str] = []
        for r in reversed(self.results):
            asked = json.dumps(r["asked"], ensure_ascii=False) if r["tool"] == "query_table" else "a script: " + " ".join(str(r["asked"].get("code", "")).split())[:240]
            text = f"{r['id']} ({r['tool']}) {asked[:500]}\n{r['output'][:1200]}"
            if room - len(text) < 0:
                break
            out.append(text)
            room -= len(text)
        if not out:
            return ""
        body = "\n\n".join(reversed(out))
        return "Results computed so far (by tools, over all rows; use them instead of computing them again):\n" + wrap_untrusted(body, "results", len(body) + 200)
