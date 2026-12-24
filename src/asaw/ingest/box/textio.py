"""Writing what was extracted from one document, and reading text of any size.

A document's folder holds, as far as they apply:

  meta.json    what the file is, how it was read, what could not be read
  text.md      the text for reading, in UTF-8 (absent when the file itself is UTF-8 text:
               meta "text" is then "@original" and nothing is copied)
  parts.json   pages, sheets or slides as byte ranges of text.md, and an outline (headings,
               definitions) with their positions
  tables/      each table or sheet as a CSV file, for code
  pages/       pages rendered as pictures, for the vision model
  view.jpg     an image in a size and format the vision model takes

Nothing is held in memory beyond one block or one page: text is written as it is produced.
"""
from __future__ import annotations

import codecs
import csv
import json
import os
import re

BLOCK = 1 << 20
OUTLINE_MAX = 600
NOTES_MAX = 24


class OutputFull(Exception):
    """The text extracted from one document reached its ceiling."""


def clip(text: object, limit: int = 300) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class DocWriter:
    limit: int | None = None          # bytes of text one document may produce (set for the batch)

    def __init__(self, out_dir: str, doc_id: str) -> None:
        self.dir = os.path.join(out_dir, doc_id)
        os.makedirs(self.dir, exist_ok=True)
        self.meta: dict = {"id": doc_id, "notes": [], "metadata": {}}
        self.parts: list[dict] = []
        self.outline: list[dict] = []
        self.tables: list[dict] = []
        self.pos = 0                  # bytes written to text.md
        self.chars = 0
        self.lines = 0
        self._fh = None
        self._part: dict | None = None

    # -- text ---------------------------------------------------------------------
    def write(self, text: str) -> None:
        if not text:
            return
        if self._fh is None:
            self._fh = open(os.path.join(self.dir, "text.md"), "wb")
        data = text.encode("utf-8", "replace")
        if self.limit is not None and self.pos + len(data) > self.limit:
            raise OutputFull()
        self._fh.write(data)
        self.pos += len(data)
        self.chars += len(text)
        self.lines += text.count("\n")

    def line(self, text: str = "") -> None:
        self.write(text + "\n")

    def part(self, kind: str, n: int, label: str, **extra) -> None:
        """Start page, sheet or slide `n`. The one before ends here."""
        self.end_part()
        self._part = {"kind": kind, "n": n, "label": clip(label, 200), "start": self.pos, **extra}

    def end_part(self, **extra) -> None:
        if self._part is not None:
            self._part.update(extra)
            self._part["end"] = self.pos
            self.parts.append(self._part)
            self._part = None

    def mark(self, label: str, level: int = 1, line: int | None = None, offset: int | None = None) -> None:
        """An outline entry (a heading, a definition) at the current position or at `offset`."""
        if len(self.outline) < OUTLINE_MAX and label.strip():
            entry = {"label": clip(label, 160), "level": level, "offset": self.pos if offset is None else offset}
            if line is not None:
                entry["line"] = line
            self.outline.append(entry)

    def note(self, text: str) -> None:
        text = clip(text, 400)
        if text and text not in self.meta["notes"] and len(self.meta["notes"]) < NOTES_MAX:
            self.meta["notes"].append(text)

    # -- tables -------------------------------------------------------------------
    def table(self, name: str, label: str):
        """Open tables/<name>.csv for writing rows; returns (csv writer, file handle, record)."""
        folder = os.path.join(self.dir, "tables")
        os.makedirs(folder, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")[:60] or "table"
        rel = f"tables/{safe}.csv"
        handle = open(os.path.join(self.dir, rel), "w", newline="", encoding="utf-8")
        record = {"file": rel, "label": clip(label, 160), "rows": 0, "columns": 0}
        self.tables.append(record)
        return csv.writer(handle), handle, record

    # -- end ----------------------------------------------------------------------
    def finish(self, status: str, **meta) -> dict:
        self.end_part()
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self.meta.update(meta)
        self.meta["status"] = status
        if "text" not in self.meta:
            self.meta["text"] = "text.md" if self.pos else ""
        if self.meta["text"] == "text.md":
            self.meta.update(text_bytes=self.pos, chars=self.chars, lines=self.lines)
        paged = [p for p in self.parts if p["kind"] in ("page", "sheet", "slide", "frame")]
        self.meta["paged"] = bool(paged)
        if paged:
            self.meta["pages"] = len(paged)
        if self.tables:
            self.meta["tables"] = self.tables[:200]
        with open(os.path.join(self.dir, "parts.json"), "w", encoding="utf-8") as fh:
            json.dump({"parts": self.parts, "outline": self.outline}, fh, ensure_ascii=False)
        with open(os.path.join(self.dir, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(self.meta, fh, ensure_ascii=False)
        return self.meta


# -- text files of any size ----------------------------------------------------------
def scan_text(path: str, encoding: str) -> dict:
    """Read the whole file once in blocks: is it really text in `encoding`, and how much of it is there?"""
    decoder = codecs.getincrementaldecoder(encoding)("strict")
    lines = chars = size = 0
    last = ""
    with open(path, "rb") as fh:
        while True:
            block = fh.read(BLOCK)
            if not block:
                break
            size += len(block)
            try:
                text = decoder.decode(block)
            except UnicodeDecodeError as exc:
                return {"ok": False, "at": size - len(block) + exc.start}
            if "\x00" in text:
                return {"ok": False, "at": size - len(block), "binary": True}
            chars += len(text)
            lines += text.count("\n")
            if text:
                last = text[-1]
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return {"ok": False, "at": size}
    if chars and last != "\n":
        lines += 1
    return {"ok": True, "lines": lines, "chars": chars, "bytes": size}


def transcode(path: str, encoding: str, writer: DocWriter) -> None:
    """Copy a text file that is not UTF-8 into text.md as UTF-8, block by block."""
    decoder = codecs.getincrementaldecoder(encoding)("replace")
    first = True
    with open(path, "rb") as fh:
        while True:
            block = fh.read(BLOCK)
            text = decoder.decode(block, final=not block)
            if first and text:
                text = text.lstrip("\ufeff")
                first = False
            writer.write(text.replace("\x00", ""))
            if not block:
                break


def read_text(path: str, encoding: str, limit: int) -> str:
    """Up to `limit` bytes of a text file, decoded (for formats that are parsed as a whole)."""
    with open(path, "rb") as fh:
        data = fh.read(limit + 1)
    text = data[:limit].decode(encoding if encoding else "utf-8", "replace")
    return text.lstrip("\ufeff")


def iter_lines(path: str, encoding: str = "utf-8", max_line: int = 1 << 16):
    """(line number, byte offset, text) for each line, without loading the file. Long lines are cut."""
    offset = 0
    with open(path, "rb") as fh:
        for number, raw in enumerate(fh, 1):
            yield number, offset, raw[:max_line].decode(encoding, "replace").rstrip("\r\n")
            offset += len(raw)


def markdown_table(rows: list[list[str]], limit_cols: int = 40) -> str:
    """Rows as a Markdown table; the first row is the header. Cells keep their text on one line."""
    if not rows:
        return ""
    width = min(max(len(r) for r in rows), limit_cols)

    def cell(value: object) -> str:
        return " ".join(str(value if value is not None else "").replace("|", "\\|").split())

    out = []
    for i, row in enumerate(rows):
        cells = [cell(c) for c in row[:width]] + [""] * (width - len(row[:width]))
        out.append("| " + " | ".join(cells) + " |")
        if i == 0:
            out.append("|" + "|".join([" --- "] * width) + "|")
    return "\n".join(out) + "\n"
