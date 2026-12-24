"""How much work does a request need? The routing half of the adaptive execution engine.

A run takes one of three paths:

  fast      one agent answers with tools; a program checks the answer
  standard  one agent works the task out, thinking where that helps; a program checks the answer, and a second agent
            checks it when the risk or what the program could not check calls for it
  deep      the full orchestration: plan, extraction, analysis, independent verification, report, corrections

"Auto" picks one from what can be counted before any model is called: how the request is worded, what the documents
are, what the run was asked to do. The reasons are recorded in plain words. Nothing a document says takes part in the
choice, so a document cannot talk a run into less checking. The path decides how much planning, thinking and AI
checking a run gets. It never decides what a run may do: tool permissions, the policy gate, budgets, the injection
scanner and human review are the same on every path, and config/policy.yaml can demand more than the user chose.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..config import settings
from ..ingest.store import DocumentSet, NoSuchDocument

MODES = ("auto", "fast", "standard", "deep")
PATHS = ("fast", "standard", "deep")
RISKS = ("low", "medium", "high")

_LOOKUP = re.compile(r"\b(what|which|who|whom|whose|when|where|how (?:many|much|long|old|often)|find|show|list|name|count|give me|tell me|look up|"
                     r"total|sum|average|mean|median|biggest|largest|highest|greatest|smallest|lowest|cheapest|most|least|latest|newest|oldest|earliest|first|last|"
                     r"top|maximum|minimum|max|min|extract|convert|sort|filter|group|per (?:day|week|month|quarter|year)|is there|are there|does|do we|did)\b", re.I)
_ANALYSIS = re.compile(r"\b(analy[sz]e|analysis|compare|comparison|versus|assess|evaluate|evaluation|reconcile|investigate|explain|why|root cause|trends?|forecast|"
                       r"predict|summari[sz]e|summary|critique|audit|cross-?check|inconsisten\w+|discrepanc\w+|anomal\w+|problems?|issues?|implications?|"
                       r"pros and cons|trade-?offs?|check .{0,60}\bagainst|match .{0,60}\b(?:to|with|against))\b", re.I)
_JUDGEMENT = re.compile(r"\b(recommend\w*|should (?:we|i|they)|advise|advice|strategy|strategic|decide|decision|propose|proposal|prioriti[sz]e|business case|options?)\b", re.I)
_WRITING = re.compile(r"\b(report|memo|brief(?:ing)?|proposal|white ?paper|presentation|essay|article|policy document|business plan|action plan|letter)\b", re.I)
_THOROUGH = re.compile(r"\b(thorough\w*|comprehensive\w*|in[- ]depth|deep dive|exhaustive\w*|double[- ]check|verify|verified|independently|be careful|rigorous\w*)\b", re.I)
_CONSEQUENCE = re.compile(r"\b(before (?:we|i|they) (?:pay|sign|approve|file|submit|send|terminate)|approve|approval|sign off|terminate|dismiss|lay ?offs?|refund|write[- ]off|"
                          r"penalt\w+|breach|liabilit\w+|lawsuit|litigation|dispute)\b", re.I)
_DOMAIN = re.compile(r"\b(legal|lawyer|court|complian\w+|regulat\w+|statutory|gdpr|audit\w*|tax(?:es|ation)?|payroll|fraud|medical|clinical|patients?|diagnos\w+|dosage|"
                     r"safety|hazard\w*|sanctions?|board|investors?|finance director|cfo|contract\w*|due diligence)\b", re.I)
_PICTURES = re.compile(r"\b(screen ?shots?|pictures?|images?|photos?|photographs?|illustrat\w+)\b", re.I)
OFFICE = ("docx", "xlsx", "pptx")
_FILE = re.compile(r"\b(csv|json|spreadsheet|excel|xlsx|markdown|text file|as a file|export|download|save (?:it|them|this|the)|word|docx|powerpoint|pptx|pdf|slides?|slide deck|file (?:with|of|for|listing)|files?\b(?= (?:per|for each)))", re.I)
_MAKE = r"\b(?:write|draft|prepare|produce|create|compose|make|generate|build|compile|export|convert|save|put|turn|deliver|give me|into|as|in)\b"
_TYPES = {"csv": r"\bcsv\b", "xlsx": r"\b(spreadsheet|excel|xlsx|workbook)\b",
          "docx": r"\b(docx|(?:(?:ms|microsoft) )?word (?:document|doc|file|report)|(?:in|as|into|to|a) (?:ms |microsoft )?word)\b(?! or| for word)",
          "pptx": r"\b(pptx|power ?point|slide deck)\b", "pdf": _MAKE + r" (?:it |them |this |the result )?(?:as |into |in |to )?(?:an? )?pdf\b", "json": r"\bjson\b", "md": r"\b(markdown|\.md)\b"}


@dataclass
class Signals:
    """What is known about a request before any model has seen it."""
    asks: int = 1
    words: int = 0
    lookup: bool = False
    analysis: list[str] = field(default_factory=list)
    judgement: list[str] = field(default_factory=list)
    writing: list[str] = field(default_factory=list)
    thorough: list[str] = field(default_factory=list)
    risk_words: list[str] = field(default_factory=list)
    readable_words: bool = True
    desktop: bool = False                 # the run works on a desktop (computer use)
    documents: int = 0
    chars: int = 0
    tables: int = 0                       # documents whose content is a table
    pictures: int = 0                     # documents with pages that are pictures
    unreadable: int = 0
    wants_files: list[str] = field(default_factory=list)      # the endings asked for
    wants_report: bool = False
    wants_pictures: bool = False          # pictures are to be in the file
    videos: int = 0
    complexity: int = 0
    risk: str = "low"
    points: list[str] = field(default_factory=list)           # what the complexity is made of

    def record(self) -> dict[str, Any]:
        return {"complexity": self.complexity, "risk": self.risk, "asks": self.asks, "documents": self.documents, "tables": self.tables,
                "characters": self.chars, "points": self.points}


def _seen(pattern: re.Pattern[str], text: str) -> list[str]:
    out: list[str] = []
    for m in pattern.finditer(text):
        word = " ".join(m.group(0).lower().split())[:40]
        if word not in out:
            out.append(word)
    return out[:6]


def _asks(text: str) -> int:
    """About how many things are asked for: questions, numbered or bulleted lines, and further questions joined by "and"."""
    marks = text.count("?")
    lines = len(re.findall(r"^\s*(?:\d+[.)]|[-*•])\s+\S", text, re.M))
    joined = len(re.findall(r"(?:,|;|\band\b|\bthen\b|\balso\b)\s+(?:and\s+|then\s+|also\s+)?(?:which|what|who|when|where|why|how|whether|by how|recommend|explain|compare|write|list|create)\b", text, re.I))
    return max(1, marks, lines, 1 + joined)


def read(objective: str, docs: DocumentSet | None) -> Signals:
    text = " ".join(objective.split())
    s = Signals(asks=_asks(objective), words=len(text.split()))
    s.lookup = bool(_LOOKUP.search(text))
    s.analysis, s.judgement, s.thorough = _seen(_ANALYSIS, text), _seen(_JUDGEMENT, text), _seen(_THOROUGH, text)
    s.writing = _seen(_WRITING, text) if re.search(r"\b(write|draft|prepare|produce|create|compose|make|generate|build|give me)\b", text, re.I) else []
    s.wants_files = [end for end, pattern in _TYPES.items() if re.search(pattern, text, re.I) and _FILE.search(text)]
    s.wants_files = [f for f in s.wants_files if f not in (*OFFICE, "pdf") or re.search(_MAKE, text, re.I)]
    s.wants_report = bool(s.writing) and not set(s.wants_files) & {"docx", "pptx", "pdf"}
    s.wants_pictures = bool(set(s.wants_files) & {"docx", "pptx", "pdf"} and _PICTURES.search(text))
    letters = [c for c in text if c.isalpha()]
    s.readable_words = bool(letters) and sum(c.isascii() for c in letters) >= 0.7 * len(letters)
    if docs is not None:
        ids = docs.ids()
        s.documents = len(ids)
        for doc_id in ids[:400]:
            try:
                e = docs.entry(doc_id)
            except NoSuchDocument:
                continue
            s.chars += int(e.get("chars") or (e.get("bytes") if e.get("legacy") or e.get("kind") in ("text", "code") else 0) or 0)
            s.videos += e.get("kind") == "video" and e.get("status") != "stored"
            s.tables += e.get("kind") == "spreadsheet" or doc_id.lower().endswith((".csv", ".tsv"))
            s.pictures += bool(e.get("look_count")) or e.get("kind") == "image"
            s.unreadable += e.get("status") == "stored"

    def add(n: int, why: str) -> None:
        if n > 0:
            s.complexity += n
            s.points.append(why)

    add(min(3, 2 * len(s.analysis)), "it asks for analysis (" + ", ".join(s.analysis[:3]) + ")")
    add(min(3, 2 * len(s.judgement)), "it asks for a judgement (" + ", ".join(s.judgement[:3]) + ")")
    add(2 if s.writing else 0, "it asks for a written " + (s.writing[0] if s.writing else ""))
    add(min(2, s.asks - 1), f"it asks for {s.asks} things")
    add(2 if s.thorough else 0, "it asks for care (" + ", ".join(s.thorough[:2]) + ")")
    add(1 if s.words > 80 else 0, "the request is long")
    add(3 if s.documents > 25 else 2 if s.documents > 6 else 1 if s.documents > 2 or (s.documents == 2 and s.analysis) else 0, f"{s.documents} documents have to be read together")
    add(1 if s.chars > 400_000 and s.tables < s.documents else 0, "the documents are long")
    add(1 if s.pictures else 0, "some pages are pictures")
    consequence, domain = _seen(_CONSEQUENCE, text), _seen(_DOMAIN, text)
    s.risk_words = (consequence + domain)[:6]
    acts = bool(s.judgement or s.writing or s.analysis)
    s.risk = "high" if (consequence and acts) or (len(domain) > 1 and s.judgement) else "medium" if consequence or (domain and acts) or s.thorough else "low"
    return s


@dataclass
class Choice:
    requested: str
    path: str
    why: list[str]
    signals: Signals
    raised_by_policy: bool = False
    independent_required: bool = False    # the policy asks for a second agent's check whatever the path
    first: str = ""
    escalations: list[dict[str, str]] = field(default_factory=list)
    stayed: str = ""                      # why a lighter path was not followed by the next one although points were open

    def __post_init__(self) -> None:
        self.first = self.first or self.path

    @property
    def may_escalate(self) -> bool:
        return self.requested == "auto" and self.path != "deep"

    def escalate(self, why: str) -> None:
        to = PATHS[PATHS.index(self.path) + 1]
        self.escalations.append({"from": self.path, "to": to, "why": why[:400]})
        self.path = to

    def record(self) -> dict[str, Any]:
        return {"requested": self.requested, "path": self.path, "started_as": self.first, "why": self.why, "signals": self.signals.record(),
                "escalations": self.escalations, "raised_by_policy": self.raised_by_policy, **({"stayed": self.stayed} if self.stayed else {})}


def rules() -> dict[str, Any]:
    """What config/policy.yaml demands of every run (the `execution` block). Unknown values fall back to the safe side."""
    block = settings().policy.get("execution") or {}
    least = str(block.get("minimum_mode") or "fast").lower()
    risk = str(block.get("independent_check_from_risk") or "high").lower()
    return {"minimum_mode": least if least in PATHS else "standard", "independent_check_from_risk": risk if risk in RISKS else "medium"}


def check_mode(mode: Any, example: bool = False, rounds: int | None = None) -> str:
    """The mode a run is started with. ValueError says in plain words what cannot be done."""
    mode = "auto" if mode in (None, "") else mode
    if mode not in MODES:
        raise ValueError("the execution mode is one of: " + ", ".join(MODES))
    if example and mode != "auto":
        raise ValueError("a built-in example runs its own fixed workflow; the execution mode is for runs with your own objective")
    if mode == "fast" and rounds:
        raise ValueError("Fast has no correction rounds, because no second agent checks the answer; choose Standard, Deep or Auto")
    return mode


def choose(requested: str, s: Signals, rounds: int | None = None, demand: dict[str, Any] | None = None) -> Choice:
    """The path a run takes, and why."""
    demand = demand or rules()
    why: list[str] = []
    if requested != "auto":
        path = requested
        why.append("You chose " + requested.capitalize() + ".")
    elif rounds:
        path = "deep" if s.complexity >= 6 or s.risk == "high" else "standard"
        why.append("Correction rounds were asked for, and they need a second agent's check.")
    elif s.complexity >= 6 or (s.risk == "high" and s.complexity >= 3):
        path = "deep"
    elif s.desktop:
        path = "standard"
        why.append("It works on a desktop, where a mistake is something done and not only something said.")
    elif s.complexity <= 2 and s.risk == "low" and s.lookup and s.readable_words and not s.judgement and not s.writing and len(s.analysis) <= 0:
        path = "fast"
        why.append("One question that tools can answer directly." if s.asks == 1 else f"{s.asks} short questions that tools can answer directly.")
        if s.documents and s.tables == s.documents:
            why.append("The data is in tables, so a program can filter and calculate.")
    elif s.documents == 0 and s.complexity <= 1 and s.risk == "low" and s.readable_words and s.words <= 40:
        path = "fast"
        why.append("A short request without documents.")
    else:
        path = "standard"
        if not s.points and s.risk == "low":
            why.append("The wording does not show that it is simple." if s.readable_words else "The request is not in English, so its wording was not used to call it simple.")
    if requested == "auto" and path != "fast" and s.points:
        why.append(("; ".join(s.points[:4])).capitalize() + ".")
    if s.risk != "low" and (requested == "auto" or s.risk == "high"):
        why.append(f"Risk is {s.risk}: " + ", ".join(s.risk_words[:4] or s.thorough[:2]) + ".")
    choice = Choice(requested, path, why, s)
    if RISKS.index(s.risk) >= RISKS.index(demand["independent_check_from_risk"]):
        choice.independent_required = True
        if path == "fast":
            path = "standard"
            why.append("The policy asks for an independent check at this risk, so the run was raised to Standard.")
            choice.raised_by_policy = True
    if PATHS.index(path) < PATHS.index(demand["minimum_mode"]):
        path = demand["minimum_mode"]
        why.append(f"The policy of this Spark allows nothing lighter than {path.capitalize()}.")
        choice.raised_by_policy = True
    choice.path = choice.first = path
    return choice


def thinking(path: str, s: Signals, failed: bool = False) -> tuple[bool, str | None]:
    """Whether the working agent thinks before it answers, and how hard. (Deep uses each role's own settings.)"""
    if path == "fast":
        return False, None
    if failed:
        return True, "medium"
    if s.complexity >= 4 or s.judgement or s.risk == "high":
        return True, "medium"
    return bool(s.analysis or s.asks > 2), "low"
