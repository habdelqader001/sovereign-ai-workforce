"""What is published about models: test results in tables, and what a publisher says in words.

Model cards and papers are read as data. A table becomes results ("this model scored that on this test, next to these
others"), a text becomes sentences that can be quoted. Nothing here judges: which test measures what is decided by the
caller, and every result keeps the address it was read at and who reported it.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

# Words of a repository name that say how the numbers are stored or that it is the chat version: the model is the same.
FORMAT = {"nvfp4", "fp4", "fp8", "bf16", "fp16", "f16", "int4", "int8", "w4a16", "w8a8", "awq", "gptq", "local", "instruct", "it", "chat", "hf", "4bit", "8bit", "qat", "gguf", "mlx",
          "preview", "original", "nvidia"}
_NUMBER = re.compile(r"^[\s*_~≈<>]*(-?\d{1,4}(?:[.,]\d+)?)\s*%?\s*(?:[±(↑↓†‡*^_].*)?$")
_NOT_A_TEST = re.compile(r"\b(param\w*|context|size|layers?|price|cost|latency|throughput|speed|tokens?|memory|vram|gpus?|year|date|epochs?|steps?|batch|rank|license|architecture|temperature|top[_ -]?[pk]|"
                         r"count|samples?|examples?|questions|split|train\w*|dev|avg\.? length|words?|languages?|heads?|dim\w*|vocab\w*|learning rate|download\w*)\b", re.I)
_LOWER = re.compile(r"\b(wer|cer|error|perplexity|loss|hallucination rate)\b|↓", re.I)


def family(name: str) -> str:
    """The same model in another number format, or written with spaces, is the same model."""
    words = [w for w in re.split(r"[\s._\-:()]+", name.split("/")[-1].lower()) if w]
    return "-".join(w for w in words if w not in FORMAT and not re.fullmatch(r"\d{2}gb|\d{4}", w))


def looks_like_a_model(cell: str) -> bool:
    return 4 <= len(cell) <= 48 and len(cell.split()) <= 5 and bool(re.search(r"[A-Za-z]{3}", cell)) and bool(re.search(r"\d+(\.\d+)?\s?[BM]\b", cell))


@dataclass
class Row:
    """One line of a table: a test, and what each model scored on it."""
    test: str
    about: str                                                # headings and captions it stands under
    scores: dict[str, float]                                  # family -> value
    names: dict[str, str]                                     # family -> the name as written
    url: str
    by: str                                                   # who published it: a Hub publisher, or a paper's title
    kind: str                                                 # card | paper | leaderboard | listed
    lower: bool = False
    near: set[int] = field(default_factory=set)               # requirements whose wider field it measures
    who: dict[str, str] = field(default_factory=dict)         # family -> who reported it, where that differs
    credible: bool = True                                     # False: an unknown account reports about its own model
    needs: set[int] = field(default_factory=set)              # the requirements this test measures; filled in by the caller

    def standing(self, fam: str) -> float | None:
        """Next to the best in the same line: 1.0 is the best. None when there is nobody to compare with."""
        values = list(self.scores.values())
        if len(values) < 2:
            return None
        mine, best = self.scores[fam], (min(values) if self.lower else max(values))
        if self.lower:
            return max(0.0, min(1.0, best / mine)) if mine > 0 else 1.0
        return max(0.0, min(1.0, mine / best)) if best > 0 else 0.0

    def place(self, fam: str) -> int:
        mine = self.scores[fam]
        return 1 + sum((v < mine) if self.lower else (v > mine) for v in self.scores.values())


def plain(cell: str) -> str:
    cell = re.sub(r"<br\s*/?>", " ", cell, flags=re.I)
    cell = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", cell)
    cell = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", cell)).replace("**", "").replace("`", "").replace("\\", "").split()).strip("* _^†‡§").replace(")* ", ") ")


def _markdown_tables(text: str) -> list[tuple[int, list[list[str]]]]:
    out: list[tuple[int, list[list[str]]]] = []
    rows: list[list[str]] = []
    start = at = 0
    for line in text.split("\n") + [""]:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.count("|") >= 2:
            if not rows:
                start = at
            cells = [plain(c) for c in re.split(r"(?<!\\)\|", stripped.strip("|"))]
            if not all(re.fullmatch(r":?-{2,}:?|", c) for c in cells):
                rows.append(cells)
        elif rows:
            out.append((start, rows))
            rows = []
        at += len(line) + 1
    return out


def _html_tables(text: str) -> list[tuple[int, list[list[str]]]]:
    out = []
    for table in re.finditer(r"<table\b.*?</table>", text, re.S | re.I):
        rows = []
        for tr in re.findall(r"<tr\b.*?</tr>", table.group(0), re.S | re.I):
            cells: list[str] = []
            for attrs, body in re.findall(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", tr, re.S | re.I):
                span = re.search(r"colspan\s*=\s*[\"']?(\d+)", attrs, re.I)
                first = plain(body)
                cells += [first] + ([""] * (min(40, int(span.group(1))) - 1) if span else [])
            rows.append(cells)
        out.append((table.start(), rows))
    return out


def _number(cell: str) -> float | None:
    m = _NUMBER.match(cell)
    return float(m.group(1).replace(",", ".")) if m else None


def _over(text: str, at: int) -> str:
    """The headings a table stands under, and the caption right above it."""
    before = text[max(0, at - 6000):at]
    heads = [plain(m) for m in re.findall(r"^#{1,6}\s+(.+)$", before, re.M)][-1:]
    lines = [plain(line) for line in before[-700:].split("\n") if line.strip() and not line.strip().startswith(("|", "<", "#", "```"))]
    return "; ".join([*heads, *([lines[-1][:220]] if lines else [])])


def results(text: str, known: set[str], url: str, by: str, kind: str, own: str | None = None) -> list[Row]:
    """Every test result in a card or a paper that names at least one of the known models. `own` is the model a card
    is about: a table with one column of scores and no model in sight is its own."""
    out: list[Row] = []
    for at, rows in _markdown_tables(text) + _html_tables(text):
        rows = [r for r in rows if any(r)][:160]
        if len(rows) < 2:
            continue
        head = next((i for i, r in enumerate(rows) if any(_number(c) is not None for c in r[1:])), None)
        if head is None or head > 14:
            continue
        top, over = rows[:max(1, min(head, 4))], _over(text, at)
        across = {}                                           # column -> model
        for r in top:
            for col, cell in enumerate(r):
                if col and cell and (family(cell) in known or looks_like_a_model(cell)):
                    across[col] = cell
        if any(family(c) in known for c in across.values()):
            section = ""
            for r in rows[1:]:
                label = next((c for c in r[:2] if c and _number(c) is None), "")
                scores, names = {}, {}
                for col, name in across.items():
                    value = _number(r[col]) if col < len(r) else None
                    if value is not None:
                        scores.setdefault(family(name), value)
                        names.setdefault(family(name), name)
                if not scores:
                    section = label if sum(map(bool, r)) == 1 and family(label) not in known else section
                elif label and not _NOT_A_TEST.search(label):
                    out.append(Row(label[:120], "; ".join(x for x in (section, over) if x), scores, names, url, by, kind, bool(_LOWER.search(label))))
            continue
        for name_col in (0, 1):                               # or the models are the lines and the tests the columns
            body = [r for r in rows[max(1, head):] if len(r) > name_col and r[name_col]]
            if not any(family(r[name_col]) in known for r in body):
                continue
            labels = [" ".join(dict.fromkeys(r[c] for r in top if c < len(r) and r[c])) for c in range(max(map(len, rows)))]
            for col in range(name_col + 1, len(labels)):
                scores, names = {}, {}
                for r in body:
                    value = _number(r[col]) if col < len(r) else None
                    if value is not None and (family(r[name_col]) in known or looks_like_a_model(r[name_col])):
                        scores.setdefault(family(r[name_col]), value)
                        names.setdefault(family(r[name_col]), r[name_col])
                if scores and labels[col] and not _NOT_A_TEST.search(labels[col]):
                    out.append(Row(labels[col][:120], over, scores, names, url, by, kind, bool(_LOWER.search(labels[col]))))
            break
        else:
            if own and max(map(len, rows)) == 2 and re.search(r"score|accuracy|result|value|f1|%", " ".join(top[-1]), re.I):
                for r in rows[max(1, head):]:
                    value = _number(r[1]) if len(r) > 1 else None
                    if value is not None and r[0] and not _NOT_A_TEST.search(r[0]):
                        out.append(Row(r[0][:120], over, {family(own): value}, {family(own): own}, url, by, kind, bool(_LOWER.search(r[0]))))
    return out


def paper_results(text: str, known: set[str], url: str, title: str) -> list[Row]:
    """The tables of a paper in its text form: a caption, then lines of a name and its figures. The columns have lost
    their names there, so only the average of a line is used, and only to compare the lines of one table."""
    out: list[Row] = []
    for m in re.finditer(r"^Table \d+: (.{8,300})$", text, re.M):
        block = text[m.end():m.end() + 5000].split("\n\n#")[0]
        if re.search(r"\b(incorrect|error rate|wer|cer|statistics|number of|hyperparameter|latency|cost)\b", m.group(1) + block[:300], re.I):
            continue
        scores, names = {}, {}
        for line in block.split("\n"):
            if re.match(r"(Table|Figure) \d+:", line):
                break
            got = re.match(r"^\W*([A-Za-z][A-Za-z0-9 .+()/_\-]{2,44}?)[\s|]*((?:[\s|*_]*\d{1,3}\.\d+\s*%?[\s|*_\-]*)+)$", line)
            if got and re.search(r"\d", got.group(1)):
                figures = [float(x) for x in re.findall(r"\d{1,3}\.\d+", got.group(2))]
                fam = family(got.group(1))
                if fam not in scores and all(f <= 100 for f in figures):
                    scores[fam], names[fam] = round(sum(figures) / len(figures), 2), got.group(1).strip()
        if len(scores) >= 3 and set(scores) & known:
            out.append(Row(plain(m.group(1))[:120], title, scores, names, url, title, "paper"))
    return out


def sentences(text: str) -> list[str]:
    """The prose of a card, without its tables, code and pictures."""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    text = re.sub(r"```.*?```|<table\b.*?</table>|<!--.*?-->|<style\b.*?</style>", "\n", text, flags=re.S | re.I)
    out = []
    for line in text.split("\n"):
        if line.strip().startswith("|"):
            continue
        line = plain(re.sub(r"^[\s>#\-*+\d.]+", "", line))
        out += [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", line) if 20 <= len(s.strip()) <= 420]
    return list(dict.fromkeys(out))


def mentions(text: str, terms: list[str]) -> bool:
    return any(re.search(r"(?<![A-Za-z])" + re.escape(t) + r"(?:s|es|al|ese)?(?![A-Za-z])", text, re.I) for t in terms if t)


def hints(name: str, terms: list[str]) -> bool:
    """Does a repository name hint at a field: "MedGemma" at medical, "FinGPT" at finance? Good enough for deciding
    what to read, never used as evidence."""
    words = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)]
    return mentions(re.sub(r"[-_.]", " ", name), terms) or any(3 <= len(w) and w not in ("pro", "gen", "con", "com", "tra") and t.startswith(w) for w in words for t in terms)


def marked(test: str, code: str) -> bool:
    """A test marked with a language code: "MMLU (DE)", "mlsum_tr", "IFEval-Ar"."""
    return bool(re.search(r"\((?:%s|%s|%s)\)|(?<=[a-zA-Z0-9])[-_](?:%s|%s|%s)$" % ((code.upper(), code.title(), code) * 2), test)) if code else False
