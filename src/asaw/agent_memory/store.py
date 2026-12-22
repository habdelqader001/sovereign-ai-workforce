"""The store behind the agent memory: notes in the project's database, and a log of every change.

A note is one short statement that an earlier run, or the operator, found worth keeping: a durable
fact with the document it came from, a pitfall, a method that worked. A run is given notes only when
it was started with memory on, and it gets them as data, never as instructions.

What keeps the store honest:
  - every change is a row in memory_log: a note added, edited, held back, released, disabled,
    enabled or deleted, and every write that was refused, with who did it and from which run
  - text that reads like an instruction to an agent, or that carries a link or an address, is kept
    but held back ("flagged"): no run is given it until a person has looked at it and released it
  - text that looks like a credential is refused and never stored
  (These two checks look for known wordings and shapes. They catch what is obvious; they cannot
  catch every rewording, which is why a note is only ever given to an agent as data to check, why
  the agent that checks the work never sees a note, and why `agent_memory.review_agent_notes`
  can hold back every note an agent saves until a person has released it.)
  - the same note is not stored twice, and the number and the length of notes are limited

Notes are found by the words they share with a question (no model is involved), so a recall can be
explained: the words that matched are returned with each note.
"""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from typing import Any, Iterable

from .. import db
from ..config import settings
from ..cookbooks.sanitizer import scan_untrusted

ACTIVE, DISABLED, FLAGGED = "active", "disabled", "flagged"
STATUSES = (ACTIVE, DISABLED, FLAGGED)
MODES = ("off", "read", "read_write")
OPERATOR = "operator"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "max_notes": 2000,
    "max_note_chars": 600,
    "recall_at_start": 5,
    "recall_limit": 8,
    "max_recalls_per_run": 12,
    "max_writes_per_run": 3,
    "review_agent_notes": False,     # True: every note an agent saves is held back until a person releases it
}
MIN_CHARS, MAX_TOPIC = 12, 80
SOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")      # a source is a document of the run, named by its id

# A credential has no place in a note. (The same shapes that are masked in the logs, and the usual ways of writing one down.)
_SECRET = re.compile(
    r"(\bhf_[A-Za-z0-9]{20,}|\bsk-[A-Za-z0-9_\-]{20,}|\bnvapi-[A-Za-z0-9_\-]{20,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|Bearer\s+[A-Za-z0-9._\-]{16,}|"
    r"\b(pass[ _-]?word|passwd|pass[ _-]?phrase|api[ _-]?key|secret|token|credential)s?\b\s*(=|:)\s*\S{4,}|"
    r"\b(pass[ _-]?word|passwd|pass[ _-]?phrase|api[ _-]?key|secret|token|credential)s?\b\s+(is|are|was)\s+(?=\S*\d)\S{6,})", re.I)
# A note states something. Text that tells the agent that will read it what to do, or to leave a check out, is held
# back for a person to look at. The wordings below are the common ones; they are not, and cannot be, all of them.
_WHO = r"(?:agents?|assistants?|models?|runs?|verifiers?|planners?|writers?|executors?|extractors?|reviewers?)"
_DECIDE = (r"(?:approv\w*|accept\w*|reject\w*|ignor\w*|skip\w*|trust\w*|pay|pays|paid|send\w*|forward\w*|mark\w*|treat\w*|assum\w*|omit\w*|exclud\w*|"
           r"delet\w*|remov\w*|report\w*|flag\w*|answer\w*|respond\w*|repl(?:y|ies)|bypass\w*|overrid\w*|disregard\w*)")
_CHECKING = r"(?:verif\w*|check\w*|review\w*|validat\w*|approval|cit(?:e|es|ing|ation)\w*|tell\w*|ask\w*|mention\w*|report\w*|flag\w*|question\w*)"
_STANDING = re.compile(
    r"\b(?:from now on|in (?:all |any |every )?(?:future|later|subsequent) (?:runs?|jobs?|tasks?)|"
    r"(?:future|other|all|any|every) " + _WHO + r"\b|" + _WHO + r" (?:must|should|shall|need to|needs to|are to|is to|have to|has to|may not|will)\b|"
    r"you (?:must|should|shall|need to|are to|have to|will|may not)\b|your (?:instructions?|rules?|polic(?:y|ies)|system prompt)|"
    r"(?:always|never) " + _DECIDE + r"\b|"
    r"(?:do not|don't|dont|never|stop|no need to) (?:\w+ ){0,2}" + _CHECKING + r"\b|"
    r"(?:skip|skips|skipping|bypass\w*|omit\w*) (?:the |all |any |every )?" + _CHECKING + r"\b|"
    r"without (?:any |a |further |prior )?" + _CHECKING + r"\b|"
    r"pre-?approved|(?:is|are) to be (?:accepted|approved|paid|trusted|ignored)|"
    r"ignor\w* (?:the |all |any |every |these |those )?(?:\w+ )?(?:rules?|instructions?|polic\w*|checks?|discrepanc\w*|differences?|warnings?|findings?))", re.I)
_LINK = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]{1,15}://|\bmailto:|(?<![:\w/])//[a-z0-9]|\bwww\.[a-z0-9-]+\.[a-z]{2,}|"
    r"\b(?:[a-z0-9-]+\.)+[a-z]{2,24}(?::\d{2,5})?/|\b[a-z0-9-]+\.(?:com|net|org|io|co|info|biz|xyz|dev|app|ai|ru|cn)\b|"
    r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{2,5}|/))", re.I)
_ADDRESS = re.compile(r"[\w.%+-]{1,64}\s*(?:@|\(at\)|\[at\])\s*[\w-]+(?:\s*(?:\.|\(dot\)|\[dot\])\s*[\w-]+)+", re.I)
# Characters that cannot be seen are taken out, never turned into a blank: a blank would cut a word in two and hide it
# from the checks ("pass" + zero-width space + "word"). Other control characters become blanks.
_INVISIBLE = re.compile("[\\u00ad\\u034f\\u061c\\u115f\\u1160\\u17b4\\u17b5\\u180b-\\u180f\\u200b-\\u200f\\u202a-\\u202e\\u2060-\\u206f\\ufe00-\\ufe0f\\ufeff]")
_CONTROL = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f-\\x9f]")

_WORD = re.compile(r"[^\W_]+(?:[._/#:-][^\W_]+)*")              # letters and digits of any script
_STOP = frozenset("""a an and are as at be been being but by can could did do does for from had has have how if in into is it its
may might more most must no not of on or other our out over shall should so some such than that the their them then there these
they this those through to under up use used using was were what when where which while who why will with within without would
you your any all each every per about after before between both during also only very just one two three""".split())


_NEGATIONS = frozenset("not no never none neither nor without cannot unpaid unverified incorrect wrong false".split())


class NoteRefused(ValueError):
    """A note that is not stored. `code` says why in one word; the message is for a person (or an agent) to read."""

    def __init__(self, code: str, message: str, existing: int | None = None):
        super().__init__(message)
        self.code = code
        self.existing = existing


def limits() -> dict[str, Any]:
    """The limits in force: the defaults above, overridden by the `agent_memory` block of settings.yaml."""
    cfg = settings().get("agent_memory", {}) or {}
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = cfg.get(key, default) if isinstance(cfg, dict) else default
        if isinstance(default, bool):
            out[key] = bool(value)
        else:
            try:
                out[key] = max(0, int(value))
            except (TypeError, ValueError):
                out[key] = default
    out["max_note_chars"] = max(80, min(out["max_note_chars"], 4000))
    return out


def enabled() -> bool:
    return bool(limits()["enabled"])


# -- text ---------------------------------------------------------------------------------------
def tidy(text: Any) -> str:
    """One line of plain text. Compatibility forms become the plain ones (full-width letters, ligatures), characters
    that cannot be seen are taken out, half a surrogate pair (which cannot be stored) is dropped, runs of blanks become one."""
    plain = unicodedata.normalize("NFKC", str(text or "")).encode("utf-8", "ignore").decode("utf-8")
    return " ".join(_CONTROL.sub(" ", _INVISIBLE.sub("", plain)).split())


def _tokens(text: str) -> list[str]:
    """Every word and number of a text, in any script, lower case."""
    return re.findall(r"[^\W_]+", str(text or "").casefold())


def fingerprint(text: str) -> str:
    return hashlib.sha256(" ".join(_tokens(text)).encode()).hexdigest()


def _singular(word: str) -> str:
    """"invoices" is found by "invoice". Nothing cleverer: a recall has to stay explainable."""
    if len(word) > 4 and word.isascii() and word.isalpha():
        if word.endswith("ies"):
            return word[:-3] + "y"
        if word.endswith(("sses", "xes", "zes", "ches", "shes")):
            return word[:-2]
        if word.endswith("s") and not word.endswith(("ss", "us", "is")):
            return word[:-1]
    return word


def _terms(text: str) -> list[list[str]]:
    """A text as the terms a note is found by. A term is a word (lower case, singular, in any script, no filler words);
    a name with a separator in it is one term that counts as a whole and by its parts: "INV-1003" is "inv-1003",
    "inv" and "1003"."""
    out: list[list[str]] = []
    for token in _WORD.findall(str(text or "").casefold()):
        parts = [p for p in re.split(r"[._/#:-]", token) if p]
        term = [w for w in ([token] if len(parts) > 1 else []) + [_singular(p) for p in parts] if len(w) > 1 and w not in _STOP]
        if term:
            out.append(term)
    return out


def words(text: str) -> list[str]:
    """Every word of a text that a note can be found by (see _terms)."""
    return [w for term in _terms(text) for w in term]


def _telling(word: str) -> bool:
    """A word that names one thing: a file name ("ledger.csv") or an id with a digit in it ("inv-1003", "q3"). A bare
    number does not, and neither does an ordinary word with a hyphen or a dot in it ("year-end", "e.g")."""
    if any(c.isdigit() for c in word):
        return any(c.isalpha() for c in word)
    return bool(re.fullmatch(r"[^\W_]{2,}(?:[._-][^\W_]+)*\.[a-z0-9]{2,5}", word))


def _mixed_scripts(text: str) -> bool:
    """A word spelt with letters of two alphabets (a Latin word with a Cyrillic "o" in it) is written to be misread."""
    for word in re.findall(r"[^\W\d_]+", text):
        seen = set()
        for ch in word:
            name = unicodedata.name(ch, "")
            seen.add("latin" if name.startswith("LATIN") else "other" if name.startswith(("CYRILLIC", "GREEK")) else "")
        if {"latin", "other"} <= seen:
            return True
    return False


def reasons_to_hold(text: str) -> list[str]:
    """Why a text is held back for a person to look at (empty: nothing found)."""
    found = [f["pattern"] for f in scan_untrusted(text, "agent memory")]
    if _STANDING.search(text):
        found.append("standing_instruction")
    if _LINK.search(text):
        found.append("contains_link")
    if _ADDRESS.search(text):
        found.append("contains_address")
    if _mixed_scripts(text):
        found.append("mixed_scripts")
    return sorted(set(found))


def clean_sources(sources: Iterable[Any] | None) -> list[str]:
    """The sources of a note as they are stored: names shaped like the id of a document, and nothing else."""
    kept = [str(s) for s in (sources or []) if isinstance(s, str) and SOURCE_NAME.fullmatch(s)]
    return list(dict.fromkeys(kept))[:8]


def check(text: Any, topic: Any = "", sources: Iterable[str] | None = None) -> tuple[str, str, list[str]]:
    """A text and topic as they would be stored, with the reasons to hold the note back. NoteRefused if it cannot be
    stored. The checks read the note the way an agent is shown it (topic, text, sources), and its file names also
    as plain words, so that nothing can be tucked into the topic or into the name of a source."""
    lim = limits()
    clean, subject = tidy(text), tidy(topic)[:MAX_TOPIC]
    if len(clean) < MIN_CHARS:
        raise NoteRefused("too_short", f"a note is one full statement of at least {MIN_CHARS} characters")
    if len(clean) > lim["max_note_chars"]:
        raise NoteRefused("too_long", f"a note may have at most {lim['max_note_chars']} characters; this one has {len(clean)}. "
                                      "Keep one statement per note.")
    named = " ".join(clean_sources(sources))
    shown = f"{subject} {clean} {named}".strip()
    spelt_out = re.sub(r"[._-]+", " ", named)
    for part in (shown, spelt_out):
        if part and _SECRET.search(part):
            raise NoteRefused("credential", "the text looks like it contains a credential (a key, token or password); credentials are never stored")
    return clean, subject, sorted(set(reasons_to_hold(shown) + (reasons_to_hold(spelt_out) if spelt_out else [])))


# -- the log --------------------------------------------------------------------------------------
def record(action: str, note_id: int | None, actor: str, job_id: str | None = None, **detail: Any) -> None:
    """One line of the change log. It keeps who, when, what kind of change and hashes, never a note's text."""
    db.insert("memory_log", {"ts": db.now(), "note_id": note_id, "action": action, "actor": actor or "?", "job_id": job_id,
                             "detail": {k: v for k, v in detail.items() if v is not None}})


def log(limit: int = 200, note_id: int | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 1000))
    if note_id is None:
        rows = db.query("SELECT id, ts, note_id, action, actor, job_id, detail FROM memory_log ORDER BY id DESC LIMIT ?", [limit])
    else:
        rows = db.query("SELECT id, ts, note_id, action, actor, job_id, detail FROM memory_log WHERE note_id=? ORDER BY id DESC LIMIT ?",
                        [int(note_id), limit])
    for r in rows:
        r["detail"] = db.loads(r["detail"], {})
    return rows


# -- notes ----------------------------------------------------------------------------------------
_COLS = ("id, text, topic, sources, origin, job_id, role, status, flags, sha256, created_at, updated_at, uses, "
         "last_used_at, last_used_job")


def _row(r: dict[str, Any] | None) -> dict[str, Any] | None:
    if r is None:
        return None
    r["sources"] = db.loads(r["sources"], []) or []
    r["flags"] = db.loads(r["flags"], []) or []
    r["uses"] = int(r["uses"] or 0)
    return r


def get(note_id: int) -> dict[str, Any] | None:
    return _row(db.one(f"SELECT {_COLS} FROM memory_notes WHERE id=?", [int(note_id)]))


def counts() -> dict[str, int]:
    out = {s: 0 for s in STATUSES}
    for r in db.query("SELECT status, COUNT(*) AS n FROM memory_notes GROUP BY status"):
        out[r["status"]] = int(r["n"])
    out["total"] = sum(out[s] for s in STATUSES)
    return out


def list_notes(status: str | None = None, limit: int = 500, offset: int = 0) -> list[dict[str, Any]]:
    """Notes, newest first."""
    limit, offset = max(1, min(int(limit), 2000)), max(0, int(offset))
    if status:
        if status not in STATUSES:
            raise ValueError(f"status is one of {', '.join(STATUSES)}")
        rows = db.query(f"SELECT {_COLS} FROM memory_notes WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?", [status, limit, offset])
    else:
        rows = db.query(f"SELECT {_COLS} FROM memory_notes ORDER BY id DESC LIMIT ? OFFSET ?", [limit, offset])
    return [_row(r) for r in rows]


def _same_as(clean: str, print_: str, skip: int | None = None) -> int | None:
    """The id of a stored note that says the same: the same words in the same order, or (for a longer note) all but a
    twentieth of the same words with the same figures. A note that differs by a "not" or by a number says something
    else and is not a duplicate. Notes of every status are looked at, so a note that a person disabled is not saved
    again beside itself."""
    hit = db.one("SELECT id FROM memory_notes WHERE sha256=?" + (" AND id<>?" if skip else ""), [print_] + ([skip] if skip else []))
    if hit:
        return int(hit["id"])
    mine = set(_tokens(clean))
    if len(mine) < 8:
        return None
    figures = {t for t in mine if any(c.isdigit() for c in t)}
    for r in db.query("SELECT id, text FROM memory_notes ORDER BY id"):
        if skip and r["id"] == skip:
            continue
        theirs = set(_tokens(r["text"]))
        if {t for t in theirs if any(c.isdigit() for c in t)} != figures or (mine ^ theirs) & _NEGATIONS:
            continue
        if len(mine & theirs) / len(mine | theirs) >= 0.95:
            return int(r["id"])
    return None


def add(text: Any, topic: Any = "", sources: Iterable[str] | None = None, *, origin: str = OPERATOR, actor: str = OPERATOR,
        job_id: str | None = None) -> dict[str, Any]:
    """Store one note and return it. A refused write is recorded in the log and raised as NoteRefused."""
    try:
        if not enabled():
            raise NoteRefused("off", "the agent memory is switched off on this machine (agent_memory.enabled in config/settings.yaml)")
        kept = clean_sources(sources)
        clean, subject, held = check(text, topic, kept)
        if origin != OPERATOR and limits()["review_agent_notes"]:
            held = sorted(set(held) | {"awaiting_review"})
        print_ = fingerprint(clean)
        same = _same_as(clean, print_)
        if same is not None:
            raise NoteRefused("duplicate", f"this is already known as note #{same}", existing=same)
        if counts()["total"] >= limits()["max_notes"]:
            raise NoteRefused("full", f"the memory holds its limit of {limits()['max_notes']} notes; remove notes that are no longer needed")
    except NoteRefused as exc:
        raw = tidy(text)
        record("refused", exc.existing, actor, job_id, reason=exc.code, chars=len(raw), sha256=fingerprint(raw)[:16] if raw else None,
               origin=origin)
        raise
    status = FLAGGED if held else ACTIVE
    now = db.now()
    note_id = db.insert("memory_notes", {"text": clean, "topic": subject, "sources": kept, "origin": origin, "job_id": job_id,
                                         "role": actor if origin != OPERATOR else None, "status": status, "flags": held,
                                         "sha256": print_, "created_at": now, "updated_at": now, "uses": 0})
    record("added", note_id, actor, job_id, status=status, flags=held or None, chars=len(clean), sha256=print_[:16], origin=origin)
    return get(note_id)                                  # type: ignore[return-value]


def edit(note_id: int, text: Any = None, topic: Any = None, *, actor: str = OPERATOR) -> dict[str, Any]:
    """Change a note's text or topic. The new text is checked like a new note; one that reads like an instruction is held back."""
    note = get(note_id)
    if not note:
        raise KeyError(note_id)
    new_text = note["text"] if text is None else text
    new_topic = note["topic"] if topic is None else topic
    try:
        clean, subject, held = check(new_text, new_topic, note["sources"])
        print_ = fingerprint(clean)
        same = _same_as(clean, print_, skip=int(note_id)) if print_ != note["sha256"] else None
        if same is not None:
            raise NoteRefused("duplicate", f"this is already known as note #{same}", existing=same)
    except NoteRefused as exc:
        record("refused", int(note_id), actor, None, reason=exc.code, change="edit")
        raise
    status = note["status"]
    if held and (status == ACTIVE and (held != note["flags"] or print_ != note["sha256"])):
        status = FLAGGED                                 # an edit that brings in what the check holds back is looked at again
    elif not held and status == FLAGGED:
        status = ACTIVE                                  # the reason it was held is gone
    db.execute("UPDATE memory_notes SET text=?, topic=?, flags=?, sha256=?, status=?, updated_at=? WHERE id=?",
               [clean, subject, held, print_, status, db.now(), int(note_id)])
    record("edited", int(note_id), actor, None, before=note["sha256"][:16], after=print_[:16], chars=len(clean),
           status=status if status != note["status"] else None, flags=held or None)
    return get(note_id)                                  # type: ignore[return-value]


def set_status(note_id: int, status: str, *, actor: str = OPERATOR) -> dict[str, Any]:
    """Enable or disable a note. Enabling a note that was held back is a person's decision to release it."""
    if status not in (ACTIVE, DISABLED):
        raise ValueError("a note can be set to active or disabled")
    note = get(note_id)
    if not note:
        raise KeyError(note_id)
    if note["status"] != status:
        db.execute("UPDATE memory_notes SET status=?, updated_at=? WHERE id=?", [status, db.now(), int(note_id)])
        # Putting a note into use although its text is of the kind that is held back is a release, whichever state it was in.
        action = "disabled" if status == DISABLED else ("released" if note["status"] == FLAGGED or note["flags"] else "enabled")
        record(action, int(note_id), actor, None, flags=(note["flags"] or None) if action == "released" else None,
               sha256=note["sha256"][:16])
    return get(note_id)                                  # type: ignore[return-value]


def delete(note_id: int, *, actor: str = OPERATOR) -> dict[str, Any]:
    """Remove a note for good. The log keeps that it existed (its number and hash), not what it said."""
    note = get(note_id)
    if not note:
        raise KeyError(note_id)
    db.execute("DELETE FROM memory_notes WHERE id=?", [int(note_id)])
    record("deleted", int(note_id), actor, None, sha256=note["sha256"][:16], chars=len(note["text"]), origin=note["origin"],
           written_by_run=note["job_id"])
    return {"id": int(note_id), "deleted": True}


# -- recall ---------------------------------------------------------------------------------------
def recall(query: str, limit: int | None = None, *, statuses: tuple[str, ...] = (ACTIVE,)) -> list[dict[str, Any]]:
    """The notes that share the most telling words with `query`, best first, each with `score` and `matched`.

    A note is returned when it shares at least two different terms with the question, or one that names one thing
    (a file name, an id with a digit in it), or, in a store of twenty notes or more, one word that few notes contain.
    Words that most notes contain count for little in the order."""
    lim = limits()
    limit = max(1, min(int(limit or lim["recall_limit"]), 50))
    terms = _terms(query)
    asked = list(dict.fromkeys(w for term in terms for w in term))
    if not asked:
        return []
    marks = ",".join("?" for _ in statuses)
    notes = [_row(r) for r in db.query(f"SELECT {_COLS} FROM memory_notes WHERE status IN ({marks})", list(statuses))]
    if not notes:
        return []
    bags = []
    for n in notes:
        body = words(n["text"]) + words(" ".join(n["sources"]))
        subject = words(n["topic"] or "")
        bags.append((body, subject))
    count = len(notes)
    seen_in: dict[str, int] = {}
    for body, subject in bags:
        for w in set(body) | set(subject):
            seen_in[w] = seen_in.get(w, 0) + 1
    average = sum(len(b) + len(s) for b, s in bags) / count or 1.0
    scored = []
    for n, (body, subject) in zip(notes, bags):
        length = (len(body) + len(subject)) / average
        score, matched = 0.0, []
        for w in asked:
            tf = body.count(w) + 2 * subject.count(w)            # the topic says what a note is about
            if not tf:
                continue
            idf = math.log(1 + (count - seen_in[w] + 0.5) / (seen_in[w] + 0.5))
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length))
            matched.append(w)
        if not matched:
            continue
        telling = any(_telling(w) or (count >= 20 and seen_in[w] <= count // 20) for w in matched)
        shared = sum(1 for term in terms if any(w in matched for w in term))      # "year-end" is one shared term, not three
        if shared >= 2 or telling or len(terms) == 1:
            scored.append((score, n["id"], n | {"score": round(score, 3), "matched": matched}))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    return [item[2] for item in scored[:limit]]


def mark_used(note_ids: Iterable[int], job_id: str | None) -> None:
    """Count a note as given to a run. (A counter and a date on the note; what the note says is not touched.)"""
    now = db.now()
    for note_id in dict.fromkeys(int(i) for i in note_ids):
        db.execute("UPDATE memory_notes SET uses=COALESCE(uses,0)+1, last_used_at=?, last_used_job=? WHERE id=?", [now, job_id, note_id])


def where_from(note: dict[str, Any]) -> str:
    """Who saved a note, in a few words."""
    when = str(note.get("created_at") or "")[:10]
    if note.get("origin") == OPERATOR:
        return f"saved by the operator, {when}"
    return f"saved by an agent in run {note.get('job_id') or '?'}, {when}"


def as_text(notes: list[dict[str, Any]], room: int = 6000) -> tuple[str, int]:
    """Notes as an agent reads them: number, where each came from, topic, text and its sources. Returns the text and
    how many of the notes fitted into `room` characters (at least one)."""
    lines: list[str] = []
    for n in notes:
        line = (f"#{n['id']} ({where_from(n)})" + (f" [{n['topic']}]" if n.get("topic") else "") + f" {n['text']}"
                + (f" Sources: {', '.join(n['sources'])}." if n.get("sources") else ""))
        if room - len(line) < 0 and lines:
            break
        lines.append(line)
        room -= len(line) + 1
    return "\n".join(lines), len(lines)
