"""Tables of a job's documents, computed on instead of read out: filter, group, add up, sort.

An agent that wants the largest purchase of a spreadsheet does not need its rows in a prompt, and a language model
should not add numbers. It names the columns and conditions it wants (the query_table tool); this module works on every
row, with decimal arithmetic, and gives the few lines that answer the question together with what it left out and why.

Real sheets are untidy, so a table is found in the sheet first: lines above the header are kept apart, a second table
below an empty line is a table of its own, a row of totals is not one of the rows, "$ 1,250.00 USD" and "(12.50)" are
numbers, and dates are compared as dates. Whatever is ambiguous (12/09/2026, two currencies in one column) is said.

The files read here were written by the parser sandbox (see ingest.box) or are the uploaded text itself: they are
data from an untrusted source, opened through DocumentSet, never executed and never followed out of the job's folder.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .store import DocumentSet

MAX_BYTES = 64 << 20
MAX_ROWS = 400_000
OPS = ("=", "!=", ">", ">=", "<", "<=", "contains", "not_contains", "one_of", "empty", "not_empty")
ARITHMETIC = ("+", "-", "*", "/", "percent_change")
FUNCTIONS = ("count", "sum", "average", "min", "max", "median", "count_distinct")
_CODES = ("USD EUR GBP AED SAR QAR KWD BHD OMR EGP JOD INR PKR JPY CNY CHF CAD AUD NZD SGD HKD SEK NOK DKK PLN CZK TRY ZAR BRL MXN KRW THB "
          "MYR IDR PHP ILS MAD NGN KES").split()
_SIGNS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR"}
_CUR = r"(?:US\$|[$€£¥₹]|\b(?:" + "|".join(_CODES) + r")\b)"
_NUMBER = re.compile(rf"^(?P<open>\()?\s*(?P<s1>[-+−])?\s*(?P<c1>{_CUR})?\s*(?P<s2>[-+−])?\s*(?P<n>\d[\d.,'’\s]*|\.\d+)\s*(?P<pc>%)?\s*(?P<c2>{_CUR})?\s*(?P<s3>[-−])?\s*(?P<close>\))?$", re.I)
_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ].*)?$")
_SLASH = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?:[T ].*)?$")
_NAMED = re.compile(r"^(?:[A-Za-z]{3,9},?\s+)?(\d{1,2})[\s-]+([A-Za-z]{3,9})\.?,?[\s-]+(\d{4})$|^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})$")
_TOTAL = re.compile(r"^\s*(?:(?:grand|sub|sheet|overall|report)[\s-]*)?totals?\b\s*(?:\([^)]*\))?\s*:?\s*$|^\s*sum\s*:?\s*$", re.I)


class TableError(ValueError):
    """What was asked for cannot be computed. In words the agent can act on."""


# -- values ------------------------------------------------------------------------------------
def _decimal(digits: str, comma_decimal: bool) -> Decimal | None:
    digits = re.sub(r"[\s'’]", "", digits)
    if comma_decimal:
        digits = digits.replace(".", "").replace(",", ".")
    elif "," in digits:
        if not re.fullmatch(r"\d{1,3}(,\d{2,3})*(\.\d*)?", digits):       # 1,234.5 and 12,34,567 but not 1,5
            return None
        digits = digits.replace(",", "")
    try:
        return Decimal(digits.rstrip(".") or "0")
    except InvalidOperation:
        return None


def number(text: str, comma_decimal: bool = False) -> tuple[Decimal, str] | None:
    """(value, unit) of a cell that holds one number and nothing else: "$ 1,250.00 USD" is (1250.00, "USD")."""
    m = _NUMBER.match(text.strip())
    if not m or bool(m["open"]) != bool(m["close"]):
        return None
    value = _decimal(m["n"], comma_decimal)
    if value is None:
        return None
    if m["open"] or [s for s in (m["s1"], m["s2"], m["s3"]) if s in ("-", "−")]:
        value = -value
    code = (m["c2"] or m["c1"] or "").upper()
    return value, "%" if m["pc"] else _SIGNS.get(code, code)


def day(text: str, day_first: bool = True) -> str | None:
    """A cell that holds one date, as YYYY-MM-DD."""
    text = text.strip()
    if m := _ISO.match(text):
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
    elif m := _SLASH.match(text):
        a, b, y = int(m[1]), int(m[2]), int(m[3])
        d, mo = (a, b) if day_first else (b, a)
    elif m := _NAMED.match(text):
        d, name, y = (int(m[1]), m[2], int(m[3])) if m[1] else (int(m[5]), m[4], int(m[6]))
        mo = _MONTHS.get(name[:3].lower(), 0)
    else:
        return None
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def show(value: Any) -> str:
    if isinstance(value, Decimal):
        text = format(value, "f")
        if "." in text and len(text.split(".")[1]) > 6:
            text = format(value.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".")
        return text
    return "" if value is None else str(value)


@dataclass
class Column:
    name: str
    kind: str = "text"                    # number, date or text
    filled: int = 0
    values: list[Any] = field(default_factory=list)           # parsed, one per row; None where the cell has no such value
    units: Counter = field(default_factory=Counter)
    unread: int = 0                       # filled cells of a number or date column that are neither
    note: str = ""


@dataclass
class Table:
    doc: str
    n: int
    label: str
    columns: list[Column]
    rows: list[list[str]]
    at: list[int]                         # the line of the sheet each row stands on
    totals: list[int]                     # lines that hold totals and are not rows
    above: list[str]                      # what stands above the header
    header_line: int
    cut: bool = False

    def column(self, wanted: str) -> int:
        def flat(s: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", s.lower())
        names = [c.name for c in self.columns]
        for test in (lambda c: c == wanted, lambda c: c.strip().lower() == wanted.strip().lower(), lambda c: flat(c) == flat(wanted) != "",
                     lambda c: flat(wanted) != "" and flat(wanted) in flat(c)):
            found = [i for i, c in enumerate(names) if test(c)]
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                raise TableError(f"{wanted!r} could be any of the columns {', '.join(repr(names[i]) for i in found[:6])}; give one name exactly")
        raise TableError(f"there is no column {wanted!r}; the columns are: {', '.join(names[:60])}")


# -- finding the tables in a sheet ---------------------------------------------------------------
def _filled(row: list[str]) -> int:
    return sum(1 for c in row if c.strip())


def _wordy(row: list[str]) -> bool:
    """Could this row name columns? Every filled cell is text (no number, no date), and no name comes twice."""
    cells = [c.strip() for c in row if c.strip()]
    return bool(cells) and len(set(cells)) == len(cells) and all(len(c) <= 120 and number(c) is None and day(c) is None for c in cells)


def _blocks(rows: list[list[str]]) -> list[tuple[int, int, int]]:
    """(header index or -1, first row, end) of each table in a sheet."""
    filled = [_filled(r) for r in rows]
    some = sorted(f for f in filled if f)
    if not some:
        return []
    usual = some[len(some) // 2]
    need = max(1 if usual == 1 else 2, int(usual * 0.6 + 0.5))

    def header(i: int) -> bool:
        if filled[i] < need or not _wordy(rows[i]):
            return False
        after = next((r for r in rows[i + 1: i + 4] if _filled(r)), None)
        if after is None:
            return False
        # a header is unlike what follows: somewhere below it (soon) stand numbers or dates, or it is the first full row
        return any(not _wordy(r) for r in rows[i + 1: i + 12] if _filled(r)) or i == next(k for k, f in enumerate(filled) if f)

    heads = []
    for i in range(len(rows)):
        if i >= 60 and not heads:
            break
        if (not heads or (i > 0 and not filled[i - 1])) and header(i):
            heads.append(i)
    if not heads:
        return [(-1, 0, len(rows))]
    return [(h, h + 1, heads[k + 1] if k + 1 < len(heads) else len(rows)) for k, h in enumerate(heads[:20])]


def _letters(n: int) -> str:
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def _type(col: Column, cells: list[str]) -> None:
    given = [c.strip() for c in cells]
    seen = [c for c in given if c]
    col.filled = len(seen)
    if not seen:
        col.values = [None] * len(cells)
        return
    sample = seen[:3000]
    comma = sum(bool(re.search(r"\d,\d{1,2}(\D|$)", c)) and "." not in c.split(",")[-1] for c in sample if any(ch.isdigit() for ch in c))
    comma_decimal = comma > 0.5 * len(sample)
    # a value with leading zeros is a code ("000000", "0042"), not a quantity
    codes = sum(bool(re.fullmatch(r"0\d+", c)) for c in sample)
    if not codes and sum(number(c, comma_decimal) is not None for c in sample) >= 0.8 * len(sample):
        col.kind = "number"
        for c in given:
            got = number(c, comma_decimal) if c else None
            col.values.append(got[0] if got else None)
            if got and got[1]:
                col.units[got[1]] += 1
            col.unread += bool(c) and got is None
        return
    if sum(day(c) is not None or day(c, False) is not None for c in sample) >= 0.8 * len(sample):
        pairs = [m for m in (_SLASH.match(c) for c in seen) if m]
        first, second = any(int(m[1]) > 12 for m in pairs), any(int(m[2]) > 12 for m in pairs)
        day_first = not second
        if pairs and not first and not second:
            col.note = "it cannot be told whether the day or the month comes first; read here as day/month/year"
        elif first and second:
            col.note = "some dates have the day first and some the month; those that do not fit are left out"
        elif pairs:
            col.note = "month/day/year" if second else "day/month/year"
        col.kind = "date"
        for c in given:
            got = day(c, day_first) if c else None
            col.values.append(got)
            col.unread += bool(c) and got is None
        return
    col.values = [c or None for c in given]


def _sheet(text: str, separator: str, sheet_rows: int | None) -> tuple[list[list[str]], bool]:
    rows: list[list[str]] = []
    previous = csv.field_size_limit(4 << 20)
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=separator):
            rows.append(row[:400])
            if len(rows) > MAX_ROWS:
                return rows[:MAX_ROWS], True
    except csv.Error as exc:
        if not rows:
            raise TableError(f"the table cannot be read ({exc})") from exc
        return rows, True
    finally:
        csv.field_size_limit(previous)
    return rows, False


def _raw(docs: DocumentSet, doc_id: str) -> list[tuple[str, str, str]]:
    """(label, separator, text) of each sheet or table file of a document."""
    entry = docs.entry(doc_id)
    if entry.get("legacy"):
        if not doc_id.lower().endswith((".csv", ".tsv")):
            return []
        return [(doc_id, "", docs.read_flat(entry, 0, MAX_BYTES)[0])]
    meta = docs.full_meta(doc_id)
    out = []
    for t in meta.get("tables") or []:
        data = docs.derived_bytes(doc_id, t["file"], MAX_BYTES)
        if data is not None:
            out.append((t["label"] or t["file"], ",", data.decode("utf-8", "replace")))
    if not out and isinstance(meta.get("table"), dict) and int(entry.get("text_bytes") or 0) <= MAX_BYTES:
        named = {"tab": "\t", "comma": ",", "semicolon": ";", "bar": "|"}
        out.append((doc_id, named.get(str(meta["table"].get("separator")), ","), docs.read_flat(entry, 0, MAX_BYTES)[0]))
    return out


def load(docs: DocumentSet, doc_id: str) -> list[Table]:
    """The tables of a document, in order. Empty when it has none."""
    out: list[Table] = []
    for label, separator, text in _raw(docs, doc_id):
        text = text.removeprefix("\ufeff")
        if not separator:
            first = text.split("\n", 1)[0]
            separator = max(",;\t|", key=first.count)
        rows, cut = _sheet(text, separator, None)
        blocks = _blocks(rows)
        for k, (head, start, end) in enumerate(blocks):
            body = [(i, r) for i, r in enumerate(rows[start:end], start + 1) if _filled(r)]
            width = max((len(r) for _, r in body), default=0)
            names = [c.strip() for c in rows[head]] if head >= 0 else []
            width = max(width, len(names))
            names = [" ".join(n.split())[:120] or _letters(i + 1) for i, n in enumerate(names + [""] * (width - len(names)))]
            for i, n in enumerate(names):                   # two columns of the same name are told apart by their letter
                if names.index(n) != i:
                    names[i] = f"{n} ({_letters(i + 1)})"
            cells = [r + [""] * (width - len(r)) for _, r in body]
            totals = [i for i, (_, r) in enumerate(body) if len(body) > 2 and any(_TOTAL.match(c) for c in r) and _filled(r) <= max(2, _usual(cells) - 1)]
            keep = [i for i in range(len(body)) if i not in set(totals)]
            rows_kept = [cells[i] for i in keep]
            columns = [Column(n) for n in names]
            for i, col in enumerate(columns):
                _type(col, [r[i] for r in rows_kept])
            above = [" | ".join(c.strip() for c in r if c.strip())[:200] for r in (rows[:head] if k == 0 and head > 0 else []) if _filled(r)]
            out.append(Table(doc_id, len(out) + 1, label + (f", part {k + 1}" if len(blocks) > 1 else ""), columns, rows_kept,
                             [body[i][0] for i in keep], [body[i][0] for i in totals], above[:12], head + 1, cut))
    return out


def _usual(rows: list[list[str]]) -> int:
    counts = sorted(_filled(r) for r in rows)
    return counts[len(counts) // 2] if counts else 0


# -- what an agent is told about a table before it asks ---------------------------------------------
def profile(t: Table, samples: int = 3) -> str:
    """Columns, their kinds and ranges, the values a column repeats, and a few rows: enough to ask the right question."""
    lines = [f"Table {t.n} ({t.label}): {len(t.rows):,} rows" + (f", header on line {t.header_line}" if t.header_line else ", no header row (columns are named by letter)")]
    if t.above:
        lines.append("  Above the table: " + "; ".join(t.above))
    for i, c in enumerate(t.columns):
        have = [v for v in c.values if v is not None]
        bits = [c.kind]
        if not have:
            bits = ["empty"]
        elif c.kind == "number":
            bits.append(f"{show(min(have))} to {show(max(have))}")
            if c.units:
                bits.append(", ".join(u if len(c.units) == 1 else f"{u} in {k} rows" for u, k in c.units.most_common(4)))
            if (neg := sum(v < 0 for v in have)):
                bits.append(f"{neg} negative")
        elif c.kind == "date":
            bits.append(f"{min(have)} to {max(have)}")
        else:
            counts = Counter(have)
            if len(counts) <= 12 and (len(counts) < len(have) or len(have) <= 6):
                bits.append("values: " + ", ".join(f"{v[:40]} ({k})" for v, k in counts.most_common()))
            else:
                bits.append(f"{len(counts)} different values")
        if have and c.filled < len(t.rows):
            bits.append(f"empty in {len(t.rows) - c.filled} rows")
        if c.unread:
            bits.append(f"{c.unread} cells are not a {c.kind}")
        if c.note:
            bits.append(c.note)
        lines.append(f"  - {c.name}: " + "; ".join(bits))
    if t.totals:
        lines.append("  Not counted as rows: totals on line " + ", ".join(map(str, t.totals[:6])))
    if t.cut:
        lines.append(f"  Only the first {len(t.rows):,} rows could be loaded")
    for r, at in list(zip(t.rows, t.at))[:samples]:
        lines.append(f"  line {at}: " + " | ".join(c.strip()[:40] if samples < len(t.rows) else c.strip() for c in r))        # all rows asked for: nothing is cut
    return "\n".join(lines)


# -- a query ----------------------------------------------------------------------------------------
_COL = {"type": "string", "minLength": 1, "maxLength": 140}
QUERY_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["doc_id"],
    "properties": {
        "doc_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"},
        "table": {"type": "integer", "minimum": 1, "maximum": 400},
        "join": {"type": "object", "additionalProperties": False, "required": ["doc_id", "on"],
                 "properties": {"doc_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"}, "table": {"type": "integer", "minimum": 1, "maximum": 400},
                                "on": _COL, "other_on": _COL}},
        "compute": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "left", "op", "right"],
            "properties": {"name": _COL, "left": {"type": ["string", "number"]}, "op": {"type": "string", "enum": list(ARITHMETIC)}, "right": {"type": ["string", "number"]}}}},
        "where": {"type": "array", "maxItems": 12, "items": {
            "type": "object", "additionalProperties": False, "required": ["column", "op"],
            "properties": {"column": _COL, "op": {"type": "string", "enum": list(OPS)},
                           "value": {"type": ["string", "number", "boolean", "array"]}}}},
        "columns": {"type": "array", "maxItems": 40, "items": _COL},
        "group_by": {"type": "array", "maxItems": 4, "items": _COL},
        "calculate": {"type": "array", "maxItems": 12, "items": {
            "type": "object", "additionalProperties": False, "required": ["function"],
            "properties": {"function": {"type": "string", "enum": list(FUNCTIONS)}, "column": _COL}}},
        "sort_by": _COL,
        "descending": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "save_as": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,59}\.csv$"}}}


def _comparable(col: Column, value: Any) -> Any:
    text = str(value).strip()
    if col.kind == "number":
        got = number(text)
        if got is None:
            raise TableError(f"column {col.name!r} holds numbers; {text!r} is not one")
        return got[0]
    if col.kind == "date":
        got = day(text) or (text if re.fullmatch(r"\d{4}(-\d{2})?", text) else None)
        if got is None:
            raise TableError(f"column {col.name!r} holds dates; write {text!r} as YYYY-MM-DD")
        return got
    return text.lower()


def _condition(t: Table, cond: dict[str, Any]):
    i = t.column(cond["column"])
    col, op, value = t.columns[i], cond["op"], cond.get("value")
    if op == "empty":
        return lambda r: not t.rows[r][i].strip()
    if op == "not_empty":
        return lambda r: bool(t.rows[r][i].strip())
    if value is None:
        raise TableError(f"the condition on {col.name!r} needs a value")
    if op in ("contains", "not_contains"):
        needle = str(value).strip().lower()
        return lambda r: (needle in t.rows[r][i].lower()) == (op == "contains")
    if op == "one_of" or isinstance(value, list):
        if not isinstance(value, list) or op not in ("one_of", "=", "!="):
            raise TableError("one_of takes a list of values, and no other comparison does")
        wanted = {_comparable(col, v) for v in value[:200]}
        inside = op != "!="
        return lambda r: (_key(col, r) in wanted) == inside
    want = _comparable(col, value)
    if col.kind == "text" and op not in ("=", "!="):
        raise TableError(f"column {col.name!r} holds text; compare it with =, !=, contains or one_of")

    def test(r: int) -> bool:
        have = _key(col, r)
        if have is None:
            return op == "!="
        if col.kind == "date" and len(want) < 10:             # "2026-11" compares months, "2026" years
            have = have[: len(want)]
        return {"=": have == want, "!=": have != want, ">": have > want, ">=": have >= want, "<": have < want, "<=": have <= want}[op]
    return test


def _key(col: Column, r: int) -> Any:
    v = col.values[r]
    return v.lower().strip() if isinstance(v, str) and col.kind == "text" else v


def _group(t: Table, wanted: str) -> tuple[str, Any]:
    """A column to group by. A date column can be grouped by "Date:month", "Date:quarter" or "Date:year"."""
    base, _, part = wanted.rpartition(":")
    if base and part.strip().lower() in ("month", "quarter", "year", "day"):
        part, i = part.strip().lower(), t.column(base)
        if t.columns[i].kind != "date":
            raise TableError(f"{t.columns[i].name!r} does not hold dates, so it cannot be grouped by {part}")

        def cut(r: int) -> str | None:
            v = t.columns[i].values[r]
            return v and {"day": v, "month": v[:7], "year": v[:4], "quarter": f"{v[:4]}-Q{(int(v[5:7]) + 2) // 3}"}[part]
        return part if part != "day" else t.columns[i].name, cut
    i = t.column(wanted)
    return t.columns[i].name, lambda r: t.columns[i].values[r] if t.columns[i].kind != "text" else (t.rows[r][i].strip() or None)


def _calculate(t: Table, what: dict[str, Any], rows: list[int], notes: list[str]) -> Any:
    fn, name = what["function"], what.get("column")
    if fn == "count" and not name:
        return Decimal(len(rows))
    if not name:
        raise TableError(f"{fn} needs a column")
    col = t.columns[t.column(name)]
    if fn == "count":
        return Decimal(sum(1 for r in rows if col.values[r] is not None))
    if fn == "count_distinct":
        return Decimal(len({_key(col, r) for r in rows} - {None}))
    if col.kind == "text" or (col.kind == "date" and fn not in ("min", "max")):
        raise TableError(f"{fn} needs a column of numbers; {col.name!r} holds {'dates' if col.kind == 'date' else 'text'}")
    have = [col.values[r] for r in rows if col.values[r] is not None]
    skipped = sum(1 for r in rows if col.values[r] is None and t.rows[r][t.columns.index(col)].strip())
    if skipped:
        notes.append(f"{skipped} matching rows have something in {col.name!r} that is not a {col.kind}; they are not in {fn}")
    if not have:
        return None
    if fn in ("min", "max"):
        return (min if fn == "min" else max)(have)
    if fn == "median":
        s, m = sorted(have), len(have) // 2
        return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2
    total = sum(have, Decimal(0))
    return total if fn == "sum" else total / len(have)


def _made(t: Table, columns: list[tuple[str, list[str]]], source: list[int], width: int = 0) -> Table:
    """A table worked out from another: its rows by index, and further columns as text, typed like any other."""
    rows = [t.rows[r][: width or len(t.columns)] + [cells[k] for _, cells in columns] for k, r in enumerate(source)]
    made = [Column(c.name) for c in t.columns] + [Column(name) for name, _ in columns]
    for i, col in enumerate(made):
        _type(col, [r[i] for r in rows])
        if i < len(t.columns):
            col.note = col.note or t.columns[i].note
    return Table(t.doc, t.n, t.label, made, rows, [t.at[r] for r in source], t.totals, t.above, t.header_line, t.cut)


def join(t: Table, other: list[Table], spec: dict[str, Any], notes: list[str]) -> Table:
    """The rows of two tables that share a value, side by side. What has no partner is said, never dropped in silence."""
    if not other:
        raise TableError(f"{spec['doc_id']} has no table to join")
    name = spec.get("other_on") or spec["on"]
    fits = [o for o in other if o.n == spec["table"]] if spec.get("table") else [o for o in other if _has_all(o, [name])]
    if len(fits) != 1:
        if len(other) == 1:
            other[0].column(name)                           # says which columns there are
        raise TableError(f"say which table of {spec['doc_id']} to join with `table`: " + "; ".join(f"{o.n} = {o.label} ({len(o.rows)} rows)" for o in other[:20]))
    o = fits[0]
    left, right = t.columns[t.column(spec["on"])], o.columns[o.column(name)]

    def value(col: Column, r: int, text: str) -> Any:
        # a code may be a number in one sheet and text in the other: then both are compared as they are written
        v = _key(col, r) if left.kind == right.kind else (" ".join(text.lower().split()) or None)
        return v
    li, ri = t.columns.index(left), o.columns.index(right)
    partners: dict[Any, list[int]] = {}
    for r in range(len(o.rows)):
        if (v := value(right, r, o.rows[r][ri])) is not None:
            partners.setdefault(v, []).append(r)
    pairs: list[tuple[int, int]] = []
    alone: list[str] = []
    met: set[Any] = set()
    for r in range(len(t.rows)):
        v = value(left, r, t.rows[r][li])
        if v is None or v not in partners:
            alone.append(t.rows[r][li].strip() or "(empty)")
            continue
        met.add(v)
        pairs += [(r, p) for p in partners[v]]
        if len(pairs) > MAX_ROWS:
            raise TableError(f"joining on {left.name!r} gives too many rows; choose a column whose values are unique")
    rest = [o.rows[ps[0]][ri].strip() for v, ps in partners.items() if v not in met]

    def some(names: list[str]) -> str:
        return ", ".join(n[:40] for n in names[:12]) + (f" and {len(names) - 12} more" if len(names) > 12 else "")
    notes.append(f"{len({r for r, _ in pairs})} of {len(t.rows)} rows have a partner in {spec['doc_id']}" + (f"; without one: {some(alone)}" if alone else ""))
    if rest:
        notes.append(f"only in {spec['doc_id']}: {some(rest)}")
    if (twice := sum(len(p) > 1 for v, p in partners.items() if v in met)):
        notes.append(f"{twice} values of {left.name!r} stand on several rows of {spec['doc_id']}, so their rows are listed once for each")
    return _made(t, [(f"other.{c.name}", [o.rows[p][i] for _, p in pairs]) for i, c in enumerate(o.columns)], [r for r, _ in pairs])


def compute(t: Table, wanted: list[dict[str, Any]], notes: list[str]) -> Table:
    """Further columns, each worked out from two columns or numbers of the same row."""
    for w in wanted:
        def side(x: Any) -> Any:
            if isinstance(x, (int, float)) and not isinstance(x, bool):
                return lambda r: Decimal(str(x))
            try:
                col = t.columns[t.column(str(x))]
            except TableError:
                if (got := number(str(x))) is None:
                    raise
                return lambda r: got[0]
            if col.kind != "number":
                raise TableError(f"{w['name']!r} needs numbers; {col.name!r} holds {'dates' if col.kind == 'date' else 'text'}")
            return lambda r: col.values[r]
        a, b, op = side(w["left"]), side(w["right"]), w["op"]
        cells, blank = [], 0
        for r in range(len(t.rows)):
            x, y = a(r), b(r)
            if x is None or y is None or (op == "/" and y == 0) or (op == "percent_change" and x == 0):
                blank += 1
                cells.append("")
                continue
            v = x + y if op == "+" else x - y if op == "-" else x * y if op == "*" else x / y if op == "/" else (y - x) / x * 100
            cells.append(show(v))
        if blank:
            notes.append(f"{w['name']!r} could not be worked out for {blank} rows (a value is missing or zero)")
        t = _made(t, [(w["name"], cells)], list(range(len(t.rows))))
        t.columns[-1].kind = "number"
        t.columns[-1].values = [Decimal(c) if c else None for c in cells]
    return t


def query(tables: list[Table], spec: dict[str, Any], most: int = 200, other: list[Table] | None = None) -> dict[str, Any]:
    """Run one query over every row. {header, rows, matched, of, notes, table, facts}; TableError says what to change.
    `other` holds the tables of the document that spec["join"] names."""
    if not tables:
        raise TableError("this document has no table; read_document gives its text")
    n = int(spec.get("table") or 1)
    if spec.get("table") is None and len(tables) > 1:
        # the table that has every column asked for, when just one does
        own = {w["name"].lower() for w in spec.get("compute") or []}
        asked = [c for c in _names_in(spec) if c.lower() not in own and not c.lower().startswith("other.")] + ([spec["join"]["on"]] if spec.get("join") else [])
        fits = [t.n for t in tables if asked and _has_all(t, asked)]
        if len(fits) != 1:
            raise TableError("this document has several tables; say which with `table`: " + "; ".join(f"{t.n} = {t.label} ({len(t.rows)} rows)" for t in tables[:20]))
        n = fits[0]
    t = next((t for t in tables if t.n == n), None)
    if t is None:
        raise TableError(f"there is no table {n}; this document has {len(tables)}")
    notes: list[str] = []
    if spec.get("join"):
        t = join(t, other or [], spec["join"], notes)
    if spec.get("compute"):
        t = compute(t, spec["compute"], notes)
    tests = [_condition(t, c) for c in spec.get("where") or []]
    rows = [r for r in range(len(t.rows)) if all(test(r) for test in tests)]
    if not rows and tests:
        for c in spec["where"]:                             # which condition matched nothing, and what the column does hold
            i = t.column(c["column"])
            if t.columns[i].kind == "text" and not any(_condition(t, c)(r) for r in range(len(t.rows))):
                held = Counter(v for v in t.columns[i].values if v is not None)
                notes.append(f"no row has {t.columns[i].name!r} {c['op']} {c.get('value')!r}; it holds " + ", ".join(f"{v[:40]!r}" for v, _ in held.most_common(12)))
    groups, calc = spec.get("group_by") or [], spec.get("calculate") or []
    if groups and not calc:
        calc = [{"function": "count"}]
    limit = min(int(spec.get("limit") or 20), most)
    if spec.get("save_as"):
        limit = MAX_ROWS if not spec.get("limit") else limit
    down = bool(spec.get("descending", False))
    out_rows: list[list[Any]]
    lines: list[int] = []
    used = {t.columns[t.column(c["column"])].name for c in calc if c.get("column")}
    if calc:
        named = [c["function"] + (f" of {t.columns[t.column(c['column'])].name}" if c.get("column") else "") for c in calc]
        split = [name for name in used if c_mixed(t, name, rows) and any(c["function"] in ("sum", "average", "median", "min", "max") for c in calc)]
        by = [_group(t, g) for g in groups]
        if split:                                           # amounts in different currencies are never added together
            i = t.column(split[0])
            by.append(("unit", lambda r: (number(t.rows[r][i]) or (None, ""))[1] or None))
            notes.append(f"{split[0]!r} holds more than one currency; each is calculated on its own")
        header = [g[0] for g in by] + named
        if by:
            made: dict[tuple, list[int]] = {}
            for r in rows:
                made.setdefault(tuple(g[1](r) for g in by), []).append(r)
            out_rows = [list(k) + [_calculate(t, c, members, notes) for c in calc] for k, members in made.items()]
        else:
            out_rows = [[_calculate(t, c, rows, notes) for c in calc]]
        order = None
        if spec.get("sort_by"):
            order = _position(header, spec["sort_by"], calc, t)
        elif by:
            order = 0
        if order is not None:
            out_rows = _sorted(out_rows, order, down)
    else:
        picked = [t.column(c) for c in spec.get("columns") or [c.name for c in t.columns]]
        header = [t.columns[i].name for i in picked]
        if spec.get("sort_by"):
            col = t.columns[t.column(spec["sort_by"])]
            used.add(col.name)
            blank = sum(col.values[r] is None for r in rows)
            if blank:
                notes.append(f"{blank} matching rows have no {col.kind} in {col.name!r}; they come last")
            rows = [r for r in rows if col.values[r] is not None], [r for r in rows if col.values[r] is None]
            rows = sorted(rows[0], key=lambda r: _key(col, r), reverse=down) + rows[1]
            if c_mixed(t, col.name, rows):
                notes.append(f"{col.name!r} holds more than one currency; the order compares the bare numbers")
            if limit < len(rows) and _key(col, rows[limit - 1]) == _key(col, rows[limit]) is not None:
                same = sum(1 for r in rows if _key(col, r) == _key(col, rows[limit - 1]))
                notes.append(f"{same} rows share the value {show(col.values[rows[limit - 1]])}; not all are shown")
        out_rows = [[t.rows[r][i].strip() for i in picked] for r in rows]
        lines = [t.at[r] for r in rows]
    mixed = _mixtures(t, rows, spec, groups) if calc or spec.get("sort_by") else []
    for m in mixed:
        notes.append(("these rows are of different kinds: " if m["why"] == "kinds" else "these rows are not all in the same state: ") + f"{m['column']} = "
                     + ", ".join(f"{v[:40]} ({k})" for v, k in m["values"]) + ". Add a condition if only some of them answer the question, and say which were counted")
    if t.totals:
        notes.append("totals on line " + ", ".join(map(str, t.totals[:6])) + " are not counted as rows")
    for name in used:
        note = t.columns[t.column(name)].note
        if t.columns[t.column(name)].kind == "date" and note:
            notes.append(f"{name}: {note}")
    if t.cut:
        notes.append(f"only the first {len(t.rows):,} rows could be loaded; use run_python for the whole file")
    units = {name: next(iter(t.columns[t.column(name)].units)) for name in used if len(t.columns[t.column(name)].units) == 1}
    return {"table": t.n, "label": t.label, "header": header, "rows": out_rows[:limit], "lines": lines[:limit], "found": len(out_rows), "matched": len(rows),
            "of": len(t.rows), "notes": list(dict.fromkeys(notes)), "mixed": mixed, "units": units, "aggregated": bool(calc)}


_NOT_DONE = re.compile(r"\b(declin\w*|reject\w*|cancel\w*|void\w*|refund\w*|fail\w*|revers\w*|draft|pending|duplicate\w*|superseded|expired|inactive|withdrawn|deleted|error|denied|unapproved)\b", re.I)


def _mixtures(t: Table, rows: list[int], spec: dict[str, Any], groups: list[str]) -> list[dict[str, Any]]:
    """What a question about "the largest" or "the total" easily overlooks: the rows counted are records of different
    kinds (a statement that lists payments and then balances: some columns are filled for one kind only), or some of
    them did not take effect (declined, cancelled). A column the query already looks at is not mentioned."""
    looked = {t.columns[t.column(c["column"])].name for c in spec.get("where") or []}
    looked |= {t.columns[t.column(g.rpartition(":")[0] or g if ":" in g else g)].name for g in groups}
    out: list[dict[str, Any]] = []
    for c in t.columns:
        if c.kind != "text" or c.name in looked or len(rows) < 4:
            continue
        have = Counter(c.values[r] for r in rows if c.values[r] is not None)
        if not 2 <= len(have) <= 8 or sum(have.values()) < 0.5 * len(rows):
            continue
        why = ""
        if any(_NOT_DONE.search(v) for v in have) and not all(_NOT_DONE.search(v) for v in have):
            why = "state"
        elif sum(have.values()) >= 0.95 * len(rows):
            members = {v: [r for r in rows if c.values[r] == v] for v, k in have.most_common(5) if k >= 2}
            for i, o in enumerate(t.columns):
                if o is c or len(members) < 2:
                    continue
                filled = [sum(bool(t.rows[r][i].strip()) for r in m) / len(m) for m in members.values()]
                if min(filled) == 0 and max(filled) >= 0.9:
                    why = "kinds"
                    break
        if why:
            out.append({"column": c.name, "why": why, "values": have.most_common(6)})
    return out[:4]


def _names_in(spec: dict[str, Any]) -> list[str]:
    out = list(spec.get("columns") or []) + [c["column"] for c in spec.get("where") or []] + [c["column"] for c in spec.get("calculate") or [] if c.get("column")]
    out += [g.rpartition(":")[0] or g for g in spec.get("group_by") or []]
    return out + ([spec["sort_by"]] if spec.get("sort_by") and not spec.get("calculate") else [])


def _has_all(t: Table, names: list[str]) -> bool:
    try:
        return all(t.column(n) is not None for n in names)
    except TableError:
        return False


def c_mixed(t: Table, name: str, rows: list[int]) -> bool:
    col = t.columns[t.column(name)]
    if len(col.units) < 2:
        return False
    i = t.columns.index(col)
    return len({(number(t.rows[r][i]) or (None, ""))[1] for r in rows} - {""}) > 1


def _position(header: list[str], wanted: str, calc: list[dict[str, Any]], t: Table) -> int:
    low = [h.lower() for h in header]
    w = wanted.strip().lower()
    if w in low:
        return low.index(w)
    first = len(header) - len(calc)
    for i, c in enumerate(calc):                            # "sum", "Amount" or "sum(Amount)" for the one that is meant
        name = (c.get("column") or "").lower()
        if w in (c["function"], name) or re.sub(r"[^a-z0-9]+", "", w) == re.sub(r"[^a-z0-9]+", "", c["function"] + name):
            return first + i
    for i, h in enumerate(low):
        if w.rpartition(":")[0] and w.rpartition(":")[2] == h:
            return i
    try:
        return low.index(t.columns[t.column(wanted)].name.lower())
    except (TableError, ValueError):
        raise TableError(f"the result can be sorted by {', '.join(header)}, not by {wanted!r}") from None


def _sorted(rows: list[list[Any]], at: int, down: bool) -> list[list[Any]]:
    have, blank = [r for r in rows if r[at] is not None], [r for r in rows if r[at] is None]
    return sorted(have, key=lambda r: r[at] if isinstance(r[at], Decimal) else str(r[at]).lower(), reverse=down) + blank


def as_text(result: dict[str, Any], doc_id: str, room: int = 6000) -> str:
    """A result as the agent reads it: what was counted, the rows, and what to know about them."""
    head = f"{doc_id}, table {result['table']}: {result['matched']:,} of {result['of']:,} rows match"
    if len(result["rows"]) < result["found"]:
        head += f"; the first {len(result['rows'])} of {result['found']:,} are shown"
    lines, unit = [head], result["units"]
    if result["aggregated"] and len(result["rows"]) == 1 and len(result["header"]) <= 6:
        for h, v in zip(result["header"], result["rows"][0]):
            u = next((u for name, u in unit.items() if h.endswith(name)), "") if not h.startswith("count") else ""
            lines.append(f"{h} = {show(v) if v is not None else '(nothing to calculate)'}{' ' + u if u and v is not None else ''}")
    elif result["rows"]:
        lines.append(("line | " if result["lines"] else "") + " | ".join(result["header"]))
        for i, r in enumerate(result["rows"]):
            line = (f"{result['lines'][i]} | " if result["lines"] else "") + " | ".join(show(v)[:120] for v in r)
            if sum(map(len, lines)) + len(line) > room:
                lines.append(f"… {len(result['rows']) - i} more rows did not fit")
                break
            lines.append(line)
    lines += [f"Note: {n}." for n in result["notes"][:8]]
    return "\n".join(lines)


def as_csv(result: dict[str, Any]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(result["header"])
    for r in result["rows"]:
        w.writerow([show(v) for v in r])
    return out.getvalue()
