"""What a program can check about an answer, whatever path the run took.

These checks involve no model. They say whether the answer rests on something: every document it cites exists, every
figure in it was computed by a tool or stands in a document, a total does not silently mix payments with balances or
declined with approved, the files asked for exist and load. They cannot say whether the question was understood or
the conclusion is wise; `not_covered` says so, and that is what a second agent (or a person) is for.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from . import checks

SMALL = 20                               # whole numbers up to this are counts, list numbers and days: not checked
_NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?|(?<=[A-Za-z$€£¥(\-])\d[\d,]*(?:\.\d+)?")
_ABSENT = re.compile(r"\b(?:does not|do not|doesn't|don't|did not|no document|not (?:state|contain|mention|include|provide|give|list|found|available|specified|recorded)\w*|"
                     r"no (?:mention|information|record|such)|cannot be (?:found|determined)|could not (?:find|be found)|is missing|isn't)\b", re.I)


def numbers(text: str) -> list[tuple[str, Decimal]]:
    out = []
    for m in _NUM.finditer(text):
        raw = m.group(0).rstrip(",")
        try:
            out.append((raw, Decimal(raw.replace(",", ""))))
        except InvalidOperation:
            continue
    return out


class Known:
    """Every number that stands somewhere the answer may take it from."""

    def __init__(self, texts: list[str]):
        self.values: set[Decimal] = set()
        for text in texts:
            self.values |= {v.normalize() for _, v in numbers(text)}
        self.rounded: dict[int, set[Decimal]] = {}

    def has(self, value: Decimal, raw: str) -> bool:
        if value.normalize() in self.values:
            return True
        places = len(raw.partition(".")[2])
        if places > 4:
            return False
        if places not in self.rounded:                      # 1,234.57 for 1234.5678 is the same figure, rounded
            q = Decimal(1).scaleb(-places)
            self.rounded[places] = {v.quantize(q).normalize() for v in self.values if abs(v) < Decimal(10) ** 15}
        return value.normalize() in self.rounded[places]


def figures(answer: str, known: Known) -> tuple[int, list[str]]:
    """(how many figures were looked at, those that stand nowhere)."""
    text = re.sub(r"\[[^\]\n]{1,120}\]", " ", answer)                # a file name is not a figure
    text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", text)
    text = re.sub(r"^\s*\d+[.)]\s", " ", text, flags=re.M)
    seen: dict[str, Decimal] = {}
    for raw, value in numbers(text):
        if "." not in raw and value <= SMALL:
            continue
        seen.setdefault(raw, value)
    lost = [raw for raw, value in seen.items() if not known.has(value, raw)]
    return len(seen), lost


def check(name: str, label: str, problems: list[str], detail: str = "", ran: bool = True) -> dict[str, Any]:
    return {"name": name, "label": label, "passed": (not problems) if ran else None, "detail": detail, "problems": problems[:8]}


def validate(answer: str, *, cites: dict[str, list[str]], documents: list[str], shared: Any, doc_texts: list[str], objective: str,
             file_issues: list[str], files: list[str], wanted: list[str], extra: list[str] = ()) -> dict[str, Any]:
    """Run every check. {passed, checks, problems, not_covered}"""
    out: list[dict[str, Any]] = []
    absent = bool(_ABSENT.search(answer))
    unknown = [f"the answer cites {n}, which is not a document of this run" for n in cites["unknown"]]
    deliverable = [f for f in files if f.lower().endswith((".docx", ".pptx", ".xlsx", ".pdf"))]                # the answer then only says what the file holds
    needs = bool(documents) and not (deliverable and not cites["documents"] and not unknown)
    if needs and not cites["documents"] and not unknown:
        unknown = ["the answer names no document it rests on"]
    out.append(check("citations", "Sources exist", unknown if documents else [], f"{len(cites['documents'])} cited" if needs else "the answer goes with a file" if documents else "the run had no documents", needs))

    known = Known([objective, *doc_texts, *shared.said, *extra])
    count, lost = figures(answer, known)
    # without documents a figure can still be wrong: when the request gives numbers to work with, the result has to come from a tool
    if documents or shared.results or (count and len(numbers(objective)) >= 2):
        out.append(check("figures", "Figures are grounded", [f"the figure {f} is in no document and no tool result" for f in lost],
                         f"{count - len(lost)} of {count} figures found in the documents or computed by a tool" if count else "the answer has no figure to check"))

    used = headline(answer, shared.results)
    if used is not None:
        open_kinds = []
        low = answer.lower()
        for m in used["meta"].get("mixed") or []:
            if not (m["column"].lower() in low or any(_word(v) in low for v in m["values"])):
                open_kinds.append(f"the result counts rows with different values of {m['column']} ({', '.join(map(str, m['values'][:5]))}), and the answer does not say so")
        matched, of = used["meta"].get("matched"), used["meta"].get("of")
        out.append(check("calculation", "Calculated by a program", open_kinds,
                         f"over {matched:,} of {of:,} rows of {used['meta'].get('doc_id')}" if isinstance(matched, int) and isinstance(of, int) else "in the sandbox"))
    if absent and documents:
        blind = not shared.searched and not set(documents) <= shared.whole and used is None
        out.append(check("absence", "Looked before saying it is missing", ["the answer says something is not there, but nothing was searched"] if blind else []))
    missing = [f"no .{end} file was written" for end in wanted if not any(f.lower().endswith((".xlsx", ".csv") if end == "xlsx" else "." + end) for f in files)]
    if files or wanted or file_issues:
        out.append(check("files", "Files load", missing + list(file_issues), f"{len(files)} written" if files else ""))
    if not answer.strip():
        out.append(check("answer", "There is an answer", ["the run produced no answer"]))
    problems = [p for c in out for p in c["problems"]]
    checked = any(c["passed"] is not None for c in out)      # "no problem found" is not the same as "checked"
    return {"passed": not problems, "checked": checked, "checks": out, "problems": problems, "figures_checked": count,
            "calculated": used is not None, "not_covered": f"Checked by a program: sources, figures, calculations and files. Not whether the question was understood" + (f", nor the text in {', '.join(deliverable[:3])}" if deliverable else "") + f". Whole numbers up to {SMALL} are not looked up."
            if checked else "Nothing in this answer could be checked by a program: it rests on what the model knows, not on a document or a computed result."}


def _word(value: Any) -> str:
    """The stem of a value, so that "declined" in the answer covers DECLINED and "decline"."""
    text = str(value).lower().strip()
    return text[:-2] if len(text) > 6 and text.endswith("ed") else text.rstrip("s")


def headline(answer: str, results: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The computed result the answer rests on: the latest one that holds the first figure of the answer that any holds."""
    text = re.sub(r"\[[^\]\n]{1,120}\]", " ", answer)
    for raw, value in numbers(text)[:12]:
        if "." not in raw and value <= 3:
            continue
        for r in reversed(results):
            if any(v.normalize() == value.normalize() for _, v in numbers(r["output"])):
                return r
    return None


def cited(answer: str, documents: list[str], also: list[str], aliases: dict[str, list[str]]) -> dict[str, list[str]]:
    return checks.cited_files(answer, documents, also_known=also, aliases=aliases)
