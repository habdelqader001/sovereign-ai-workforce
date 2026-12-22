"""The smaller formats: web pages, e-mail, notebooks, e-books, and the outline of text and code."""
from __future__ import annotations

import csv
import email
import email.policy
import io
import json
import os
import posixpath
import re
import time
import urllib.parse
from html.parser import HTMLParser

import ooxml
from textio import DocWriter, clip, iter_lines, markdown_table, read_text

WHOLE_LIMIT = 64 << 20          # formats parsed as a whole are read up to this size


# -- HTML ------------------------------------------------------------------------
class _Page(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head", "iframe", "object"}
    BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "ul", "ol", "table", "blockquote",
             "pre", "figure", "figcaption", "form", "fieldset", "address", "details", "summary", "dl", "dt", "dd", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.title = ""
        self.in_title = False
        self.href: list[str] = []
        self.tables: list[dict] = []          # the tables that are open, outermost first: a table can stand inside a cell
        self.pre = 0

    def cell(self) -> list[str] | None:
        return self.tables[-1]["cell"] if self.tables else None

    def emit(self, text: str) -> None:
        cell = self.cell()
        (cell if cell is not None else self.out).append(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag in self.SKIP and tag != "head":
            self.skip += 1
        if self.skip:
            return
        if tag == "table":
            if len(self.tables) < 40:
                self.tables.append({"rows": [], "row": None, "cell": None})
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.emit("\n\n" + "#" * int(tag[1]) + " " if self.cell() is None else " ")
        elif tag == "br":
            self.emit("\n" if self.cell() is None else " ")
        elif tag == "li":
            self.emit("\n- " if self.cell() is None else " - ")
        elif tag == "tr" and self.tables:
            self.tables[-1]["row"] = []
        elif tag in ("td", "th") and self.tables and self.tables[-1]["row"] is not None:
            self.tables[-1]["cell"] = []
        elif tag == "a":
            self.href.append(a.get("href") or "")
        elif tag == "img":
            alt = (a.get("alt") or "").strip()
            self.emit(f"[picture: {clip(alt, 160)}]" if alt else "[picture]")
        elif tag == "pre":
            self.pre += 1
            self.emit("\n\n```\n" if self.cell() is None else " ")
        elif tag in self.BLOCK:
            self.emit("\n\n" if self.cell() is None else " ")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in self.SKIP and tag != "head":
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        table = self.tables[-1] if self.tables else None
        if tag in ("td", "th") and table and table["cell"] is not None and table["row"] is not None:
            table["row"].append(" ".join("".join(table["cell"]).split()))
            table["cell"] = None
        elif tag == "tr" and table and table["row"] is not None:
            if any(table["row"]):
                table["rows"].append(table["row"])
            table["row"] = None
        elif tag == "table" and table:
            self.tables.pop()
            rows = table["rows"]
            if rows and self.cell() is not None:              # a table inside a cell: its rows on one line of that cell
                self.emit("[" + " ; ".join(" | ".join(r) for r in rows) + "]")
            elif rows:
                self.out.append("\n\n" + markdown_table(rows) + "\n")
        elif tag == "a" and self.href:
            url = self.href.pop()
            if url.startswith(("http://", "https://", "mailto:")):
                self.emit(f" ({clip(url, 300)})")
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self.emit("\n```\n\n" if self.cell() is None else " ")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6") or tag in self.BLOCK:
            self.emit("\n\n" if self.cell() is None else " ")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.skip or self.in_title:
            return
        self.emit(data if self.pre and self.cell() is None else re.sub(r"\s+", " ", data))


def html_text(markup: str) -> tuple[str, str]:
    """(text, title) of a web page: headings, lists, tables and links kept, scripts and styling dropped."""
    page = _Page()
    try:
        page.feed(markup)
        page.close()
    except Exception:                                   # broken markup: keep what was read
        pass
    for table in page.tables:                           # tables the markup never closed
        if table["rows"]:
            page.out.append("\n\n" + markdown_table(table["rows"]))
    text = "".join(page.out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text + ("\n" if text else ""), " ".join(page.title.split())


def html(path: str, w: DocWriter, encoding: str) -> dict:
    text, title = html_text(read_text(path, encoding, WHOLE_LIMIT))
    for line in text.splitlines():
        m = re.match(r"^(#{1,6}) (.+)$", line)
        if m:
            w.mark(m.group(2), len(m.group(1)))
        w.line(line)
    if os.path.getsize(path) > WHOLE_LIMIT:
        w.note(f"only the first {WHOLE_LIMIT >> 20} MB of the page were read")
    w.note("the page's markup was turned into text; the file itself is available to code")
    return {"metadata": {"title": clip(title, 300)} if title else {}}


# -- e-mail ----------------------------------------------------------------------
def eml(path: str, w: DocWriter, staging: str, limits: dict) -> dict:
    with open(path, "rb") as fh:
        message = email.message_from_binary_file(fh, policy=email.policy.default)
    meta = {}
    for header, key in (("From", "from"), ("To", "to"), ("Cc", "cc"), ("Date", "date"), ("Subject", "subject"), ("Message-ID", "message_id")):
        value = message.get(header)
        if value:
            meta[key] = clip(str(value), 500)
            if key != "message_id":
                w.line(f"{header}: {clip(str(value), 500)}")
    w.line()
    body = message.get_body(preferencelist=("plain", "html"))
    if body is not None:
        try:
            content = body.get_content()
        except (LookupError, UnicodeError, ValueError):
            content = (body.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if body.get_content_type() == "text/html":
            content = html_text(content)[0]
        w.write(content.strip() + "\n")
    members, total = [], 0
    os.makedirs(staging, exist_ok=True)
    listing = []
    for part in message.iter_attachments():
        name = part.get_filename() or f"attachment-{len(listing) + 1}"
        try:
            if part.get_content_type() == "message/rfc822":        # a message attached to this one: it has parts, not a body
                inner = part.get_payload(0) if part.is_multipart() else None
                data = inner.as_bytes() if inner is not None else b""
                if not part.get_filename():
                    name = (clip(str(inner.get("Subject") or ""), 60) if inner is not None else "") or f"attached message {len(listing) + 1}"
                if not name.lower().endswith(".eml"):
                    name += ".eml"
            else:
                data = part.get_payload(decode=True) or b""
        except (ValueError, TypeError, IndexError, LookupError, UnicodeError):
            data = b""
        listing.append(f"- {clip(name, 200)} ({part.get_content_type()}, {len(data)} bytes)")
        if not data or len(members) >= limits["max_members"] or total + len(data) > limits["max_bytes"]:
            continue
        number = len(members) + 1
        target = os.path.join(staging, f"{number:06d}")
        with open(target, "wb") as out:
            out.write(data)
        total += len(data)
        members.append({"n": number, "file": target, "path": os.path.basename(name.replace("\\", "/")) or f"attachment-{number}", "bytes": len(data)})
    if listing:
        w.write("\nAttachments:\n" + "\n".join(listing) + "\n")
    return {"metadata": meta, "_members": {"members": members, "left_out": {}, "notes": [], "bytes": total}}


# -- notebooks -------------------------------------------------------------------
def ipynb(path: str, w: DocWriter, encoding: str) -> dict:
    book = json.loads(read_text(path, encoding, WHOLE_LIMIT))
    language = ((book.get("metadata") or {}).get("kernelspec") or {}).get("language") or "python"
    pictures = 0
    for number, cell in enumerate(book.get("cells") or [], 1):
        source = cell.get("source")
        source = "".join(source) if isinstance(source, list) else str(source or "")
        kind = cell.get("cell_type")
        if kind == "markdown":
            for line in source.splitlines():
                m = re.match(r"^(#{1,6}) (.+)$", line)
                if m:
                    w.mark(m.group(2), len(m.group(1)))
            w.write(source.rstrip() + "\n\n")
        elif kind == "code":
            w.mark(f"Cell {number}", 6)
            w.write(f"```{language}\n# cell {number}\n{source.rstrip()}\n```\n")
            for output in cell.get("outputs") or []:
                text = output.get("text")
                if text is None:
                    data = output.get("data") or {}
                    text = data.get("text/plain")
                    pictures += sum(1 for k in data if k.startswith("image/"))
                if output.get("output_type") == "error":
                    text = f"{output.get('ename')}: {output.get('evalue')}"
                text = "".join(text) if isinstance(text, list) else str(text or "")
                if text.strip():
                    w.write("Output:\n" + (text if len(text) <= 4000 else text[:4000] + "\n… (output cut)") .rstrip() + "\n")
            w.line()
        elif source.strip():
            w.write(source.rstrip() + "\n\n")
    if pictures:
        w.note(f"{pictures} picture{'s' if pictures != 1 else ''} in the cell outputs were left out")
    return {"metadata": {"cells": len(book.get("cells") or []), "language": language}, "language": language}


# -- e-books ---------------------------------------------------------------------
def epub(path: str, w: DocWriter) -> dict:
    pkg = ooxml.Package(path)
    container = pkg.tree("META-INF/container.xml")
    opf = next((ooxml.attr(el, "full-path") for el in (container.iter() if container is not None else []) if ooxml.local(el.tag) == "rootfile"), None)
    root = pkg.tree(opf) if opf else None
    if root is None:
        raise ooxml.Unreadable("the e-book has no readable table of contents")
    base = posixpath.dirname(opf)
    items = {ooxml.attr(el, "id"): ooxml.attr(el, "href") for el in root.iter() if ooxml.local(el.tag) == "item"}
    meta = {}
    for el in root.iter():
        name = ooxml.local(el.tag)
        if name in ("title", "creator", "language", "publisher", "date") and el.text and name not in meta:
            meta["author" if name == "creator" else name] = clip(el.text, 300)
    number = 0
    for ref in (el for el in root.iter() if ooxml.local(el.tag) == "itemref"):
        href = items.get(ooxml.attr(ref, "idref"))
        part = posixpath.normpath(posixpath.join(base, urllib.parse.unquote(href.split("#")[0]))) if href else None
        if not part or not pkg.has(part):
            continue
        with pkg.open(part, ooxml.MAX_SMALL) as fh:
            text, title = html_text(fh.read(ooxml.MAX_SMALL).decode("utf-8", "replace"))
        if not text.strip():
            continue
        number += 1
        heading = next((line.lstrip("# ") for line in text.splitlines() if line.startswith("#")), title or f"Section {number}")
        w.mark(heading, 1)
        w.write(text.rstrip() + "\n\n")
    return {"metadata": meta}


# -- fallbacks without LibreOffice ---------------------------------------------------
def odf_text(path: str, w: DocWriter) -> dict:
    """The text of an OpenDocument file, paragraph by paragraph, without its layout."""
    pkg = ooxml.Package(path)
    count = 0
    for event, el in pkg.events("content.xml", ("end",)):
        name = ooxml.local(el.tag)
        if name in ("p", "h"):
            text = " ".join("".join(el.itertext()).split())
            if text:
                level = ooxml.attr(el, "outline-level")
                if name == "h":
                    w.mark(text, int(level) if level and level.isdigit() else 1)
                    w.write("#" * (int(level) if level and level.isdigit() else 1) + " " + text + "\n\n")
                else:
                    w.write(text + "\n\n")
                count += 1
            el.clear()
    w.note("read without LibreOffice: text only, tables and layout are not kept")
    return {"metadata": {}}


_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer", "themedata", "datastore",
             "generator", "listtable", "listoverridetable", "rsidtbl", "xmlnstbl", "latentstyles", "fldinst", "mmathPr"}


def rtf_text(path: str, w: DocWriter) -> dict:
    """The plain text of an RTF file (used when LibreOffice is not there to convert it properly)."""
    with open(path, "rb") as fh:
        data = fh.read(WHOLE_LIMIT).decode("latin-1")
    out: list[str] = []
    stack: list[bool] = []
    ignoring = False
    i, n = 0, len(data)
    while i < n:
        ch = data[i]
        if ch == "{":
            stack.append(ignoring)
            if data.startswith("{\\*", i):
                ignoring = True
            i += 1
        elif ch == "}":
            ignoring = stack.pop() if stack else False
            i += 1
        elif ch == "\\":
            m = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?").match(data, i)
            if m:
                word, arg = m.group(1), m.group(2)
                i = m.end()
                if word in _RTF_SKIP:
                    ignoring = True
                elif not ignoring:
                    if word in ("par", "line", "row", "sect", "page"):
                        out.append("\n")
                    elif word in ("tab", "cell"):
                        out.append("\t")
                    elif word == "u" and arg:
                        code = int(arg)
                        out.append(chr(code + 65536 if code < 0 else code))
                        if i < n and data[i] not in "\\{}":
                            i += 1                               # the stand-in character that follows \uN
            elif data.startswith("\\'", i) and i + 3 < n:
                if not ignoring:
                    try:
                        out.append(bytes([int(data[i + 2:i + 4], 16)]).decode("cp1252", "replace"))
                    except ValueError:
                        pass
                i += 4
            else:
                if not ignoring and i + 1 < n and data[i + 1] in "\\{}":
                    out.append(data[i + 1])
                i += 2
        else:
            if not ignoring and ch not in "\r\n":
                out.append(ch)
            i += 1
    text = re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()
    w.write(text + "\n")
    w.note("read without LibreOffice: text only, tables and layout are not kept")
    return {"metadata": {}}


# -- outlines of text and code -------------------------------------------------------
_DEFS: dict[str, list[re.Pattern]] = {
    "python": [re.compile(r"^\s*(?:async\s+)?(def|class)\s+([A-Za-z_]\w*)")],
    "javascript": [re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(function\*?|class)\s+([A-Za-z_$][\w$]*)"),
                   re.compile(r"^\s*(?:export\s+)?(const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>")],
    "java": [re.compile(r"^\s*(?:(?:public|private|protected|static|final|abstract|sealed|open|data|internal)\s+)*(class|interface|enum|record|object|trait|struct|protocol|extension)\s+([A-Za-z_]\w*)")],
    "go": [re.compile(r"^(func)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"), re.compile(r"^(type)\s+([A-Za-z_]\w*)")],
    "rust": [re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(fn|struct|enum|trait|mod|impl)\s+(?:<[^>]*>\s*)?([A-Za-z_][\w:<>]*)")],
    "ruby": [re.compile(r"^\s*(def|class|module)\s+([A-Za-z_][\w.:?!]*)")],
    "php": [re.compile(r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*(function|class|interface|trait)\s+&?([A-Za-z_]\w*)")],
    "shell": [re.compile(r"^\s*(function)\s+([A-Za-z_][\w-]*)"), re.compile(r"^\s*()([A-Za-z_][\w-]*)\s*\(\)\s*\{?")],
    "sql": [re.compile(r"^\s*create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?(table|view|materialized view|function|procedure|index|trigger|schema|type)\s+(?:if\s+not\s+exists\s+)?([\w.\"`\[\]]+)", re.I)],
    "c": [re.compile(r"^\s*(?:typedef\s+)?(struct|union|enum|class|namespace)\s+([A-Za-z_]\w*)\s*[{:]?"),
          re.compile(r"^[A-Za-z_][\w\s\*&:<>,]*?\s[\*&]*()([A-Za-z_]\w*(?:::[A-Za-z_~]\w*)*)\s*\([^;]*\)?\s*(?:const\s*)?\{?\s*$")],
    "ini": [re.compile(r"^\s*()\[([^\]]+)\]\s*$")],
    "markdown": [re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")],
    "rst": [],
}
_FAMILY = {"typescript": "javascript", "vue": "javascript", "svelte": "javascript", "kotlin": "java", "scala": "java", "csharp": "java",
           "swift": "java", "dart": "java", "groovy": "java", "cpp": "c", "objective-c": "c", "toml": "ini", "powershell": "shell",
           "perl": "shell", "lua": "shell", "terraform": "ini"}
OUTLINE_LIMIT = 16 << 20


def outline(path: str, w: DocWriter, fmt: str, language: str, encoding: str) -> None:
    """Headings of a Markdown file, or the definitions in source code, with the place of each."""
    if os.path.getsize(path) > OUTLINE_LIMIT:
        return
    key = "markdown" if fmt == "markdown" else "ini" if fmt in ("ini", "toml") else language
    patterns = _DEFS.get(key) or _DEFS.get(_FAMILY.get(key, ""), [])
    if not patterns:
        return
    fenced = False
    stop_at = time.monotonic() + 4.0                    # the outline is a help, never a reason to lose the file
    for number, offset, line in iter_lines(path, "utf-8" if encoding.startswith("utf-8") else encoding):
        if key == "markdown" and line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line.strip() or len(line) > 240:
            continue
        if number % 512 == 0 and time.monotonic() > stop_at:
            w.note("the outline covers only the beginning of the file")
            return
        for pattern in patterns:
            m = pattern.match(line)
            if m:
                if key == "markdown":
                    w.mark(m.group(2), len(m.group(1)), number, offset)
                else:
                    indent = (len(line) - len(line.lstrip())) // 4
                    w.mark((m.group(1) + " " if m.group(1) else "") + m.group(2), min(1 + indent, 6), number, offset)
                break
        if len(w.outline) >= 600:
            w.note("the outline lists the first 600 headings or definitions")
            return


def table_facts(path: str, fmt: str, encoding: str, lines: int) -> dict:
    """Separator and column names of a CSV or TSV file, from its first lines."""
    sample = read_text(path, encoding, 65536)
    first = sample.splitlines()[:30]
    if not first:
        return {}
    delimiter = "\t" if fmt == "tsv" else max(",;\t|", key=lambda d: sum(line.count(d) for line in first[:10]))
    try:
        header = next(csv.reader(io.StringIO(first[0]), delimiter=delimiter))
    except (csv.Error, StopIteration):
        header = []
    return {"separator": {"\t": "tab", ",": "comma", ";": "semicolon", "|": "bar"}[delimiter],
            "columns": [clip(h, 80) for h in header[:200]], "column_count": len(header), "rows": max(0, lines - 1)}


def json_facts(path: str, encoding: str) -> dict:
    """The shape of a JSON file: its top-level keys or the length of its list."""
    if os.path.getsize(path) > (32 << 20):
        return {}
    try:
        data = json.loads(read_text(path, encoding, 32 << 20))
    except (ValueError, RecursionError):
        return {"valid_json": False}

    def shape(value, depth: int = 0) -> object:
        if isinstance(value, dict):
            if depth >= 2:
                return f"object with {len(value)} keys"
            return {clip(k, 60): shape(v, depth + 1) for k, v in list(value.items())[:40]}
        if isinstance(value, list):
            return f"list of {len(value)}" + (f" × {shape(value[0], 2)}" if value and depth < 2 else "")
        return type(value).__name__.replace("NoneType", "null").replace("str", "text").replace("int", "number").replace("float", "number").replace("bool", "true/false")

    return {"valid_json": True, "shape": shape(data)}
