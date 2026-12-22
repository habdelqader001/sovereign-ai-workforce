"""Full-text search over a job's documents.

The text of every document is cut into passages of about 1,800 bytes at line ends and indexed with
SQLite's FTS5, in a database of the job's own (`_extracted/index.sqlite`). The index stores positions,
not text: a hit is shown by reading its passage back from the document, so nothing is kept twice.

Text is read in blocks and written in batches, so a document of several gigabytes is indexed in one
pass with a flat memory use (measured: 2.7 GB of text in 47 s with 53 MB of memory). Documents larger
than `ingest.index.max_text_mb_per_document` are indexed up to that size; the rest stays readable by position.
"""
from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Callable, Iterator

from ..sandbox import safefiles
from .store import EXTRACTED, DocumentSet

INDEX = ".index.sqlite"               # begins with a dot, as no document id can
CHUNK = 1800
CHUNK_MAX = 4000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (id INTEGER PRIMARY KEY, doc TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 0,
                                   src INTEGER NOT NULL DEFAULT 0, start INTEGER NOT NULL, stop INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc, page);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(body, content='', tokenize="unicode61 remove_diacritics 2");
CREATE TABLE IF NOT EXISTS indexed (doc TEXT PRIMARY KEY, bytes INTEGER NOT NULL, whole INTEGER NOT NULL);
"""
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class Stopped(Exception):
    pass


def _path(docset: DocumentSet) -> str:
    return str(docset.extracted / INDEX)


def _connect(docset: DocumentSet, write: bool) -> sqlite3.Connection:
    folder = docset.extracted
    if folder.is_symlink() or (folder / INDEX).is_symlink():
        raise safefiles.UnsafePath("the index is not where it should be")
    if write:
        conn = sqlite3.connect(_path(docset), timeout=30, isolation_level=None)
        conn.executescript("PRAGMA journal_mode=MEMORY; PRAGMA synchronous=OFF;" + _SCHEMA)
    else:
        conn = sqlite3.connect(f"file:{_path(docset)}?mode=ro", uri=True, timeout=30, isolation_level=None)
    return conn


def available(docset: DocumentSet) -> bool:
    return (docset.extracted / INDEX).is_file() and not (docset.extracted / INDEX).is_symlink()


def passages(fd: int, start: int, stop: int) -> Iterator[tuple[int, int, str]]:
    """(start, stop, text) of each passage in bytes [start, stop) of an open UTF-8 file."""
    data, at, base, pos = b"", 0, start, start
    while True:
        if len(data) - at < CHUNK_MAX and pos < stop:
            block = os.pread(fd, min(1 << 20, stop - pos), pos)
            if not block:
                pos = stop
            else:
                pos += len(block)
                data = data[at:] + block
                at = 0
                continue
        left = len(data) - at
        if left <= 0:
            return
        if left <= CHUNK and pos >= stop:
            cut = left
        else:
            newline = data.rfind(b"\n", at + CHUNK // 2, at + min(left, CHUNK_MAX))
            if newline >= 0:
                cut = newline + 1 - at
            else:
                cut = min(left, CHUNK_MAX)
                while cut > 1 and at + cut < len(data) and (data[at + cut] & 0xC0) == 0x80:     # never inside a character
                    cut -= 1
        piece = data[at: at + cut]
        yield base, base + cut, piece.decode("utf-8", "ignore")
        base += cut
        at += cut


def build(docset: DocumentSet, on_progress: Callable[[dict[str, Any]], None] | None = None,
          cancel: Callable[[], bool] | None = None, max_bytes_per_doc: int | None = None) -> dict[str, Any]:
    """Index every document that has text and is not indexed yet. Returns what was done."""
    stats = {"documents": 0, "passages": 0, "bytes": 0, "cut_short": []}
    if not docset.ingested:
        return stats
    conn = _connect(docset, write=True)
    try:
        done = {row[0] for row in conn.execute("SELECT doc FROM indexed")}
        todo = [doc_id for doc_id in docset.ids() if doc_id not in done]
        for position, doc_id in enumerate(todo, 1):
            if cancel is not None and cancel():
                raise Stopped()
            entry = docset.entry(doc_id)
            total = int(entry.get("text_bytes") or 0)
            limit = min(total, max_bytes_per_doc) if max_bytes_per_doc else total
            rows: list[tuple] = []
            count = 0
            conn.execute("BEGIN")
            try:
                fd = docset._text_fd(entry) if total else None
                if fd is not None:
                    try:
                        for part, start, stop in docset.iter_text(doc_id, limit):
                            origin = part["start"] if part else 0
                            for a, b, text in passages(fd, start, stop):
                                if text.strip():
                                    rows.append((doc_id, part["n"] if part else 0, 0, a - origin, b - origin, text))
                                if len(rows) >= 800:
                                    count += _flush(conn, rows)
                                    if cancel is not None and cancel():
                                        raise Stopped()
                    finally:
                        os.close(fd)
                for page in docset.read_pages(doc_id):                  # pages that were read off a picture
                    text = docset.overlay(doc_id, page) or ""
                    rows.extend(_page_rows(doc_id, page, text))
                count += _flush(conn, rows)
                conn.execute("INSERT OR REPLACE INTO indexed (doc, bytes, whole) VALUES (?, ?, ?)", [doc_id, limit, int(limit >= total)])
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            stats["documents"] += 1
            stats["passages"] += count
            stats["bytes"] += limit
            if limit < total:
                stats["cut_short"].append(doc_id)
            if on_progress is not None and (position % 200 == 0 or limit > (64 << 20)):
                on_progress({"documents": position, "of": len(todo), "passages": stats["passages"]})
    finally:
        conn.close()
    return stats


def _page_rows(doc_id: str, page: int, text: str) -> list[tuple]:
    rows, data, at = [], text.encode("utf-8"), 0
    while at < len(data):
        cut = min(len(data) - at, CHUNK_MAX)
        if at + cut < len(data):
            newline = data.rfind(b"\n", at + CHUNK // 2, at + cut)
            if newline >= 0:
                cut = newline + 1 - at
            while cut > 1 and at + cut < len(data) and (data[at + cut] & 0xC0) == 0x80:
                cut -= 1
        piece = data[at: at + cut].decode("utf-8", "ignore")
        if piece.strip():
            rows.append((doc_id, page, 1, at, at + cut, piece))
        at += cut
    return rows


def _flush(conn: sqlite3.Connection, rows: list[tuple]) -> int:
    if not rows:
        return 0
    first = (conn.execute("SELECT COALESCE(MAX(id), 0) FROM chunks").fetchone()[0]) + 1
    conn.executemany("INSERT INTO chunks (id, doc, page, src, start, stop) VALUES (?, ?, ?, ?, ?, ?)",
                     [(first + i, r[0], r[1], r[2], r[3], r[4]) for i, r in enumerate(rows)])
    conn.executemany("INSERT INTO fts (rowid, body) VALUES (?, ?)", [(first + i, r[5]) for i, r in enumerate(rows)])
    count = len(rows)
    rows.clear()
    return count


def add_page(docset: DocumentSet, doc_id: str, page: int, text: str) -> None:
    """Make a page that was just read off a picture searchable."""
    if not available(docset):
        return
    conn = _connect(docset, write=True)
    try:
        if conn.execute("SELECT 1 FROM chunks WHERE doc=? AND page=? AND src=1 LIMIT 1", [doc_id, page]).fetchone():
            return
        conn.execute("BEGIN")
        _flush(conn, _page_rows(doc_id, page, text))
        conn.execute("COMMIT")
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def _terms(query: str) -> list[list[str]]:
    """The query as phrases: each word, or each quoted run of words, as the tokens the index holds."""
    phrases = []
    for raw in re.findall(r'"[^"]*"|\S+', query)[:16]:
        tokens = _WORD.findall(raw)
        if tokens:
            phrases.append([t for t in tokens[:12]])
    return phrases


def _patterns(phrases: list[list[str]]) -> tuple[list[re.Pattern], list[re.Pattern]]:
    """What to look for in a passage to show it: each phrase with anything but letters and digits between its
    words ("INV-2207", "1,380.00"), and as a fallback each word."""
    whole = [re.compile(r"[\W_]+".join(re.escape(t) for t in p), re.I) for p in phrases]
    words = [re.compile(re.escape(t), re.I) for p in phrases for t in p]
    return whole, words


def _snippet(text: str, needles: tuple[list[re.Pattern], list[re.Pattern]], width: int = 320) -> tuple[str, int]:
    """(the part of `text` around the first thing searched for, how many bytes into `text` it begins)."""
    hits: list[int] = []
    for group in needles:                                             # whole phrases first, single words as a fallback
        hits = [m.start() for m in (n.search(text) for n in group) if m]
        if hits:
            break
    at = min(hits) if hits else 0
    start = max(0, at - width // 3)
    piece = " ".join(text[start: start + width].split())
    return ("…" if start > 0 else "") + piece + ("…" if start + width < len(text) else ""), len(text[:start].encode("utf-8"))


def _passage_text(docset: DocumentSet, entry: dict[str, Any], page: int, src: int, start: int, stop: int) -> str:
    if src == 1:
        seen = docset.overlay(entry["id"], page) or ""
        return seen.encode("utf-8")[start:stop].decode("utf-8", "ignore")
    base = 0
    if page:
        part = next((p for p in docset.parts(entry["id"])["parts"] if p["n"] == page), None)
        if part is None:
            return ""
        base = part["start"]
    fd = docset._text_fd(entry)
    if fd is None:
        return ""
    try:
        return os.pread(fd, max(0, min(stop - start, CHUNK_MAX * 2)), base + start).decode("utf-8", "ignore")
    finally:
        os.close(fd)


def search(docset: DocumentSet, query: str, doc_id: str | None = None, limit: int = 8) -> dict[str, Any]:
    """Passages that match `query`, best first: {"hits": [{doc, page, offset, text}], "total", "mode"}."""
    phrases = _terms(query)
    if not phrases:
        return {"hits": [], "total": 0, "mode": "empty"}
    if not available(docset):
        return _scan(docset, phrases, doc_id, limit)
    needles = _patterns(phrases)
    quoted = ['"' + " ".join(p) + '"' for p in phrases]
    conn = _connect(docset, write=False)
    try:
        for mode, match in (("all words", " ".join(quoted)), ("any word", " OR ".join(quoted))):
            sql = ("SELECT c.doc, c.page, c.src, c.start, c.stop FROM fts JOIN chunks c ON c.id = fts.rowid WHERE fts MATCH ?"
                   + (" AND c.doc = ?" if doc_id else "") + " ORDER BY bm25(fts) LIMIT ?")
            args: list[Any] = [match] + ([doc_id] if doc_id else []) + [max(limit * 6, 40)]
            try:
                rows = conn.execute(sql, args).fetchall()
            except sqlite3.Error:
                rows = []
            if rows:
                break
        else:
            return {"hits": [], "total": 0, "mode": "none"}
        total = len(rows)
        hits, per_doc = [], {}
        for doc, page, src, start, stop in rows:
            if not doc_id and per_doc.get(doc, 0) >= 3:               # do not let one document fill the list
                continue
            try:
                entry = docset.entry(doc)
            except Exception:
                continue
            shown, lead = _snippet(_passage_text(docset, entry, page, src, start, stop), needles)
            per_doc[doc] = per_doc.get(doc, 0) + 1
            hits.append({"doc": doc, "page": page, "offset": start + lead, "text": shown})
            if len(hits) >= limit:
                break
        return {"hits": hits, "total": total, "mode": mode}
    finally:
        conn.close()


def _scan(docset: DocumentSet, phrases: list[list[str]], doc_id: str | None, limit: int) -> dict[str, Any]:
    """Search without an index (a folder that was never read by the parsers): a plain look through each file."""
    needles = _patterns(phrases)
    hits = []
    for name in ([doc_id] if doc_id else docset.ids()):
        try:
            entry = docset.entry(name)
        except Exception:
            continue
        text, _, _ = docset.read_flat(entry, 0, 2_000_000)
        found = [m.start() for m in (n.search(text) for n in needles[0]) if m]
        if found:
            at = min(found)
            hits.append({"doc": name, "page": 0, "offset": len(text[:max(0, at - 100)].encode("utf-8")),
                         "text": _snippet(text[max(0, at - 200): at + 400], needles)[0]})
        if len(hits) >= limit:
            break
    return {"hits": hits, "total": len(hits), "mode": "plain scan"}


__all__ = ["EXTRACTED", "INDEX", "Stopped", "add_page", "available", "build", "passages", "search"]
