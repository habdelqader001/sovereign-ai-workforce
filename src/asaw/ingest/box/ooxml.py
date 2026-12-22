"""Word, Excel and PowerPoint files (docx, xlsx, pptx), read with the standard library.

These formats are ZIP containers of XML. The XML is read as a stream, so a sheet with a million rows
or a document with thousands of pages never has to fit in memory at once. Element and attribute
names are compared without their namespace, which also covers the "strict" variant of the formats.

Defences: a member is never extracted to disk and never read past a size limit; an XML part that
declares a document type (the only way to define entities) is refused before it is parsed.
"""
from __future__ import annotations

import datetime
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

from textio import DocWriter, clip, markdown_table

MAX_PART = 1 << 30            # one XML part, uncompressed
MAX_SMALL = 64 << 20          # parts that are read whole (styles, relationships, properties)
PREVIEW_COLS = 60


class Unreadable(Exception):
    pass


def local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def attr(el: ET.Element, name: str) -> str | None:
    value = el.attrib.get(name)
    if value is not None:
        return value
    tail = "}" + name
    for key, value in el.attrib.items():
        if key.endswith(tail):
            return value
    return None


def rel_id(el: ET.Element, name: str = "id") -> str:
    """The relationship id an element points with (r:id, r:embed): the attribute in a namespace, never a
    plain one of the same name (a slide entry has id="256" as well as r:id="rId2")."""
    tail = "}" + name
    for key, value in el.attrib.items():
        if key.endswith(tail):
            return value
    return ""


def child(el: ET.Element | None, *path: str) -> ET.Element | None:
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if local(c.tag) == name), None)
    return el


def children(el: ET.Element | None, name: str) -> list[ET.Element]:
    return [c for c in el if local(c.tag) == name] if el is not None else []


def _no_doctype(head: bytes) -> None:
    """Refuse XML that declares a document type. Only the part before the first element can hold one."""
    text = head
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = head.decode("utf-16", "replace").encode("utf-8")
    elif head[:3] == b"\xef\xbb\xbf":
        text = head[3:]
    i, n = 0, len(text)
    while i < n:
        if text[i:i + 1].isspace():
            i += 1
        elif text.startswith(b"<?", i):
            j = text.find(b"?>", i)
            if j < 0:
                break
            i = j + 2
        elif text.startswith(b"<!--", i):
            j = text.find(b"-->", i)
            if j < 0:
                break
            i = j + 3
        elif text.startswith(b"<!", i):
            raise Unreadable("an XML part declares a document type; such files are not read")
        elif text[i:i + 1] == b"<":
            return
        else:
            break
    raise Unreadable("an XML part does not begin like XML")


class _Chain:
    """The bytes already looked at, then the rest of the stream."""

    def __init__(self, head: bytes, rest) -> None:
        self.head, self.rest = head, rest

    def read(self, n: int = -1) -> bytes:
        if self.head:
            if n is None or n < 0:
                data, self.head = self.head + self.rest.read(), b""
                return data
            data, self.head = self.head[:n], self.head[n:]
            return data
        return self.rest.read(n)


class Package:
    def __init__(self, path: str) -> None:
        try:
            self.zf = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as exc:
            raise Unreadable(f"the file is not a readable Office container ({exc})") from exc
        self.info = {i.filename: i for i in self.zf.infolist()}

    def has(self, name: str) -> bool:
        return name in self.info

    def open(self, name: str, limit: int = MAX_PART):
        info = self.info.get(name)
        if info is None:
            raise Unreadable(f"the part {name} is missing")
        if info.flag_bits & 1:
            raise Unreadable("the file is encrypted (it needs a password)")
        if info.file_size > limit:
            raise Unreadable(f"the part {name} is too large to read ({info.file_size >> 20} MB)")
        try:
            return self.zf.open(info)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
            raise Unreadable(f"the part {name} cannot be opened ({exc})") from exc

    def events(self, name: str, events=("start", "end")):
        handle = self.open(name)
        head = handle.read(65536)
        _no_doctype(head)
        return ET.iterparse(_Chain(head, handle), events=events)

    def tree(self, name: str) -> ET.Element | None:
        """A small part parsed whole, or None if it is absent or broken."""
        if not self.has(name):
            return None
        try:
            with self.open(name, MAX_SMALL) as handle:
                data = handle.read(MAX_SMALL + 1)
            _no_doctype(data[:65536])
            return ET.fromstring(data)
        except (Unreadable, ET.ParseError, zipfile.BadZipFile, RuntimeError, OSError, EOFError):
            return None

    def rels(self, part: str) -> dict[str, dict]:
        """Relationships of `part` ("" for the package): id -> {"target", "type", "external"}."""
        folder, base = posixpath.split(part)
        root = self.tree(posixpath.join(folder, "_rels", base + ".rels") if part else "_rels/.rels")
        out: dict[str, dict] = {}
        for rel in root if root is not None else []:
            rid, target = rel.attrib.get("Id"), rel.attrib.get("Target", "")
            if not rid:
                continue
            external = rel.attrib.get("TargetMode") == "External"
            if not external:
                target = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
            out[rid] = {"target": target, "type": rel.attrib.get("Type", "").rsplit("/", 1)[-1], "external": external}
        return out

    def main_part(self, fallback: str) -> str:
        for rel in self.rels("").values():
            if rel["type"] == "officeDocument" and self.has(rel["target"]):
                return rel["target"]
        return fallback

    def properties(self) -> dict[str, str]:
        """Title, author, dates and the like, as the application recorded them."""
        out: dict[str, str] = {}
        names = {"title": "title", "subject": "subject", "creator": "author", "keywords": "keywords", "description": "description",
                 "lastModifiedBy": "last_modified_by", "revision": "revision", "created": "created", "modified": "modified",
                 "category": "category", "language": "language"}
        root = self.tree("docProps/core.xml")
        for el in root if root is not None else []:
            key = names.get(local(el.tag))
            if key and el.text and el.text.strip():
                out[key] = clip(el.text, 300)
        root = self.tree("docProps/app.xml")
        for el in root if root is not None else []:
            key = {"Application": "application", "Company": "company", "Pages": "pages_recorded", "Words": "words_recorded",
                   "Slides": "slides_recorded", "Template": "template"}.get(local(el.tag))
            if key and el.text and el.text.strip():
                out[key] = clip(el.text, 200)
        return out


# =========================================================================== Word
_HEADING = re.compile(r"^(heading|titre|überschrift|uberschrift|rubrik|titolo|título|titulo|kop|otsikko|nagłówek|заголовок|标题|見出し|عنوان)\s*(\d)$", re.I)
_ROMAN = ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"))


def _roman(n: int) -> str:
    out = ""
    for value, sym in _ROMAN:
        while n >= value:
            out, n = out + sym, n - value
    return out or "i"


def _letter(n: int) -> str:
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(97 + rem) + out
    return out or "a"


class _Word:
    def __init__(self, pkg: Package, part: str, w: DocWriter) -> None:
        self.pkg, self.w = pkg, w
        self.rels = pkg.rels(part)
        self.styles: dict[str, dict] = {}
        self.formats: dict[tuple[str, int], tuple[str, str]] = {}   # (numId, level) -> (number format, text such as "%1.%2.")
        self.counters: dict[str, list[int]] = {}
        self.boxes: list[str] = []                            # text boxes met inside the paragraph being read
        self.images = 0
        self.in_list = False
        self._styles()
        self._numbering()

    def _styles(self) -> None:
        root = self.pkg.tree("word/styles.xml")
        for style in children(root, "style"):
            sid = attr(style, "styleId")
            if not sid:
                continue
            ppr = child(style, "pPr")
            level = attr(child(ppr, "outlineLvl"), "val") if child(ppr, "outlineLvl") is not None else None
            num = child(ppr, "numPr")
            self.styles[sid] = {
                "name": (attr(child(style, "name"), "val") or "") if child(style, "name") is not None else "",
                "based": attr(child(style, "basedOn"), "val") if child(style, "basedOn") is not None else None,
                "outline": int(level) if level and level.isdigit() else None,
                "num": (attr(child(num, "numId"), "val") if child(num, "numId") is not None else None,
                        attr(child(num, "ilvl"), "val") if child(num, "ilvl") is not None else None) if num is not None else None,
            }

    def _numbering(self) -> None:
        root = self.pkg.tree("word/numbering.xml")
        abstract: dict[str, dict[int, str]] = {}
        for an in children(root, "abstractNum"):
            levels = {}
            for lvl in children(an, "lvl"):
                fmt, text = child(lvl, "numFmt"), child(lvl, "lvlText")
                idx = attr(lvl, "ilvl") or "0"
                levels[int(idx) if idx.isdigit() else 0] = ((attr(fmt, "val") or "decimal") if fmt is not None else "decimal",
                                                            (attr(text, "val") or "") if text is not None else "")
            abstract[attr(an, "abstractNumId") or ""] = levels
        for num in children(root, "num"):
            ref = child(num, "abstractNumId")
            for level, fmt in abstract.get(attr(ref, "val") or "" if ref is not None else "", {}).items():
                self.formats[(attr(num, "numId") or "", level)] = fmt

    def heading(self, style_id: str | None, ppr: ET.Element | None) -> int | None:
        direct = child(ppr, "outlineLvl")
        if direct is not None and (attr(direct, "val") or "").isdigit() and int(attr(direct, "val")) < 9:
            return int(attr(direct, "val")) + 1
        seen = 0
        while style_id and style_id in self.styles and seen < 12:
            style = self.styles[style_id]
            name = style["name"].strip().lower()
            m = _HEADING.match(name)
            if m:
                return int(m.group(2))
            if name == "title":
                return 1
            if style["outline"] is not None and style["outline"] < 9:
                return style["outline"] + 1
            style_id, seen = style["based"], seen + 1
        return None

    def list_prefix(self, style_id: str | None, ppr: ET.Element | None) -> str | None:
        num = child(ppr, "numPr")
        num_id = level = None
        if num is not None:
            num_id = attr(child(num, "numId"), "val") if child(num, "numId") is not None else None
            level = attr(child(num, "ilvl"), "val") if child(num, "ilvl") is not None else None
        seen = 0
        while num_id is None and style_id in self.styles and seen < 12:
            style = self.styles[style_id]
            if style["num"]:
                num_id, level = style["num"][0], level if level is not None else style["num"][1]
            style_id, seen = style["based"], seen + 1
        if not num_id or num_id == "0":
            return None
        depth = min(int(level), 8) if level and level.isdigit() else 0
        fmt, pattern = self.formats.get((num_id, depth), ("bullet", ""))
        indent = "  " * depth
        if fmt in ("bullet", "none"):
            return indent + "- "
        counts = self.counters.setdefault(num_id, [0] * 9)
        counts[depth] += 1
        counts[depth + 1:] = [0] * (8 - depth)

        def shown(at: int) -> str:
            n = max(counts[at], 1)
            how = self.formats.get((num_id, at), ("decimal", ""))[0]
            return {"lowerLetter": _letter(n), "upperLetter": _letter(n).upper(), "lowerRoman": _roman(n),
                    "upperRoman": _roman(n).upper()}.get(how, str(n))

        if "%" in pattern:                                   # "%1.%2." names the levels whose numbers make up this one
            label = re.sub(r"%([1-9])", lambda m: shown(int(m.group(1)) - 1), pattern).strip()
            if label:
                return f"{indent}{label} "
        return f"{indent}{shown(depth)}. "

    # -- inline content -----------------------------------------------------------
    def inline(self, el: ET.Element, out: list[str]) -> None:
        for node in el:
            name = local(node.tag)
            if name == "r":
                self.run(node, out)
            elif name == "hyperlink":
                inner: list[str] = []
                self.inline(node, inner)
                text = "".join(inner)
                rel = self.rels.get(rel_id(node))
                url = rel["target"] if rel and rel["external"] else ""
                out.append(f"{text} ({clip(url, 300)})" if url and url.strip() != text.strip() and text.strip() else text or url)
            elif name in ("ins", "smartTag", "fldSimple", "customXml", "dir", "bdo", "sdtContent", "moveTo", "oMathPara", "oMath"):
                self.inline(node, out)
            elif name == "sdt":
                self.inline(node, out)
            elif name == "AlternateContent":
                for option in ("Choice", "Fallback"):
                    picked: list[str] = []
                    before = (len(self.boxes), self.images)
                    for alt in children(node, option):
                        self.inline(alt, picked)
                    if "".join(picked).strip() or (len(self.boxes), self.images) != before:
                        out.extend(picked)
                        break
            elif name in ("drawing", "pict", "object"):
                self.picture(node, out)

    def run(self, r: ET.Element, out: list[str]) -> None:
        for node in r:
            name = local(node.tag)
            if name == "t":
                out.append(node.text or "")
            elif name == "tab":
                out.append("\t")
            elif name in ("br", "cr"):
                out.append("\n" if attr(node, "type") not in ("page", "column") else "")
            elif name == "noBreakHyphen":
                out.append("-")
            elif name == "footnoteReference":
                out.append(f"[^{attr(node, 'id')}]")
            elif name == "endnoteReference":
                out.append(f"[^e{attr(node, 'id')}]")
            elif name in ("drawing", "pict", "object"):
                self.picture(node, out)
            elif name == "AlternateContent":
                self.inline(_wrap(node), out)

    def picture(self, node: ET.Element, out: list[str]) -> None:
        """A drawing: its picture as a placeholder, and the text of any text box inside it."""
        boxes = [b for b in node.iter() if local(b.tag) == "txbxContent"]
        for box in boxes:
            lines = []
            for p in box.iter():
                if local(p.tag) == "p":
                    inner: list[str] = []
                    self.inline(p, inner)
                    if "".join(inner).strip():
                        lines.append("".join(inner).strip())
            if lines:
                self.boxes.append(" / ".join(lines))
        if boxes:
            return
        for blip in node.iter():
            tag = local(blip.tag)
            if tag in ("blip", "imagedata"):
                rel = self.rels.get(rel_id(blip, "embed") or rel_id(blip))
                if not rel:
                    continue
                alt = ""
                for prop in node.iter():
                    if local(prop.tag) == "docPr":
                        alt = (attr(prop, "descr") or attr(prop, "title") or "").strip()
                        break
                self.images += 1
                shown = posixpath.basename(rel["target"])
                out.append(f"[picture: {shown}" + (f", described as: {clip(alt, 200)}" if alt else "") + "]")
                return

    def paragraph_text(self, p: ET.Element) -> str:
        out: list[str] = []
        self.inline(p, out)
        return "".join(out)

    # -- blocks -------------------------------------------------------------------
    def block(self, el: ET.Element) -> None:
        name = local(el.tag)
        if name == "p":
            self.paragraph(el)
        elif name == "tbl":
            self.table(el)
        elif name == "sdt":
            content = child(el, "sdtContent")
            for inner in content if content is not None else []:
                self.block(inner)
        elif name == "AlternateContent":
            for alt in children(el, "Choice") or children(el, "Fallback"):
                for inner in alt:
                    self.block(inner)

    def paragraph(self, p: ET.Element) -> None:
        w = self.w
        ppr = child(p, "pPr")
        style_node = child(ppr, "pStyle")
        style_id = attr(style_node, "val") if style_node is not None else None
        text = self.paragraph_text(p).strip("\n")
        boxes, self.boxes = self.boxes, []
        if text.strip():
            level = self.heading(style_id, ppr)
            prefix = self.list_prefix(style_id, ppr)
            if level:
                if self.in_list:
                    w.line()
                number = prefix.strip() if prefix and not prefix.strip().startswith("-") else ""
                title = (number + " " if number else "") + " ".join(text.split())      # "2.1 Scope": a numbered heading keeps its number
                w.mark(title, min(level, 6))
                w.write("#" * min(level, 6) + " " + title + "\n\n")
                self.in_list = False
            elif prefix:
                w.write(prefix + text.strip().replace("\n", "\n" + " " * len(prefix)) + "\n")
                self.in_list = True
            else:
                if self.in_list:
                    w.line()
                w.write(text.strip() + "\n\n")
                self.in_list = False
        for box in boxes:
            if self.in_list:
                w.line()
                self.in_list = False
            w.write(f"[text box] {box}\n\n")

    def cell_text(self, tc: ET.Element) -> str:
        pieces = []
        for node in tc:
            name = local(node.tag)
            if name == "p":
                text = " ".join(self.paragraph_text(node).split())
                if text:
                    pieces.append(text)
            elif name == "tbl":
                rows = [" | ".join(self.cell_text(c) for c in children(tr, "tc")) for tr in children(node, "tr")]
                pieces.append("[" + " ; ".join(r for r in rows if r.strip(" |")) + "]")
            elif name == "sdt":
                for inner in children(child(node, "sdtContent"), "p"):
                    text = " ".join(self.paragraph_text(inner).split())
                    if text:
                        pieces.append(text)
        boxes, self.boxes = self.boxes, []
        return " / ".join(pieces + boxes)

    def table(self, tbl: ET.Element) -> None:
        w = self.w
        rows: list[list[str]] = []
        direct: list[ET.Element] = []
        for node in tbl:                                   # rows of this table; a nested table is read with its cell
            if local(node.tag) == "tr":
                direct.append(node)
            elif local(node.tag) == "sdt":
                direct.extend(children(child(node, "sdtContent"), "tr"))
        for tr in direct:
            row: list[str] = []
            for tc in children(tr, "tc") + [c for s in children(tr, "sdt") for c in children(child(s, "sdtContent"), "tc")]:
                row.append(self.cell_text(tc))
                span = child(tc, "tcPr", "gridSpan")
                extra = int(attr(span, "val")) - 1 if span is not None and (attr(span, "val") or "").isdigit() else 0
                row.extend([""] * min(max(extra, 0), 62))
            if any(c.strip() for c in row):
                rows.append(row)
        if not rows:
            return
        if self.in_list:
            w.line()
            self.in_list = False
        number = len(w.tables) + 1
        writer, handle, record = w.table(f"table-{number}", f"Table {number}")
        with handle:
            writer.writerows(rows)
        record.update(rows=len(rows), columns=max(len(r) for r in rows))
        w.write(markdown_table(rows) + "\n")


def _wrap(node: ET.Element) -> ET.Element:
    holder = ET.Element("holder")
    holder.append(node)
    return holder


def _notes(pkg: Package, part: str, item: str, word: _Word) -> list[tuple[str, str]]:
    """(id, text) of each footnote, endnote or comment in `part`."""
    if not pkg.has(part):
        return []
    saved = word.rels
    word.rels = pkg.rels(part)
    out = []
    try:
        for event, el in pkg.events(part, ("end",)):
            if local(el.tag) == item:
                if attr(el, "type") in ("separator", "continuationSeparator", "continuationNotice"):
                    el.clear()
                    continue
                text = " ".join(" ".join(word.paragraph_text(p).split()) for p in el.iter() if local(p.tag) == "p").strip()
                if text:
                    who = attr(el, "author")
                    out.append((attr(el, "id") or "", (f"{who}: " if who else "") + text))
                el.clear()
                if len(out) >= 5000:
                    break
    except (ET.ParseError, Unreadable, zipfile.BadZipFile, RuntimeError, EOFError, OSError):
        pass
    word.rels = saved
    word.boxes = []
    return out


def docx(path: str, w: DocWriter, opts: dict) -> dict:
    pkg = Package(path)
    part = pkg.main_part("word/document.xml")
    if not pkg.has(part):
        raise Unreadable("the Word file has no document part")
    word = _Word(pkg, part, w)
    depth, body_depth = 0, None
    try:
        for event, el in pkg.events(part):
            if event == "start":
                depth += 1
                if body_depth is None and local(el.tag) == "body":
                    body_depth = depth
            else:
                if body_depth is not None and depth == body_depth + 1:
                    word.block(el)
                    el.clear()
                depth -= 1
    except ET.ParseError as exc:
        w.note(f"the document's XML is damaged; it was read up to the damage ({exc})")
    if word.in_list:
        w.line()
    for part_name, item, title, mark in (("word/footnotes.xml", "footnote", "Footnotes", ""), ("word/endnotes.xml", "endnote", "Endnotes", "e"),
                                          ("word/comments.xml", "comment", "Comments", "c")):
        found = _notes(pkg, part_name, item, word)
        if found:
            w.mark(title, 1)
            w.write(f"# {title}\n\n")
            for ident, text in found:
                w.write(f"[^{mark}{ident}]: {text}\n")
            w.line()
    seen: list[str] = []
    for name in sorted(pkg.info):
        if re.fullmatch(r"word/(header|footer)\d*\.xml", name):
            root = pkg.tree(name)
            word.rels = pkg.rels(name)
            text = " ".join(" ".join(word.paragraph_text(p).split()) for p in (root.iter() if root is not None else []) if local(p.tag) == "p").strip()
            word.boxes = []
            if text and text not in seen:
                seen.append(text)
    if seen:
        w.mark("Headers and footers", 1)
        w.write("# Headers and footers\n\n" + "\n".join(f"- {clip(s, 600)}" for s in seen[:20]) + "\n")
    if word.images:
        w.note(f"{word.images} picture{'s' if word.images != 1 else ''} in the document: the text says where; look at a page to see one")
    return {"metadata": pkg.properties(), "pictures": word.images}


# =========================================================================== Excel
_BUILTIN_DATE = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))
_FMT_STRIP = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.')


_ELAPSED = re.compile(r"\[(h+|m+|s+)\]", re.I)


def _elapsed(value: float) -> str:
    seconds = int(round(abs(value) * 86400))
    return ("-" if value < 0 else "") + f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _is_date_format(code: str) -> bool:
    bare = _FMT_STRIP.sub("", code).lower()
    if "general" in bare:
        return False
    return any(ch in bare for ch in "ymdhs") and not re.search(r"[0#?]\s*e[+-]", bare)


def _serial(value: float, base_1904: bool) -> str:
    try:
        whole = int(value)
        fraction = value - whole
        if whole == 0 and 0 <= fraction < 1 and fraction:
            seconds = int(round(fraction * 86400))
            return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
        origin = datetime.datetime(1904, 1, 1) if base_1904 else datetime.datetime(1899, 12, 30)
        stamp = origin + datetime.timedelta(days=whole, seconds=round(fraction * 86400))
        return stamp.strftime("%Y-%m-%d") if not round(fraction * 86400) else stamp.strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, ValueError):
        raise ValueError("not a date the calendar has") from None      # the caller shows the cell as it is written


def _number(text: str) -> str:
    try:
        value = float(text)
        if value != value or value in (float("inf"), float("-inf")):
            return text                                      # "NaN", "1e400": shown as written
        if value == int(value) and abs(value) < 1e15 and "e" not in text.lower() and "." not in text:
            return text
        if value == int(value) and abs(value) < 1e15:
            return str(int(value))
        return format(value, ".15g")
    except (ValueError, OverflowError):
        return text


def _column(ref: str) -> int:
    n = 0
    for ch in ref:
        if "A" <= ch <= "Z":
            n = n * 26 + ord(ch) - 64
        elif "a" <= ch <= "z":
            n = n * 26 + ord(ch) - 96
        else:
            break
    return n


def column_name(n: int) -> str:
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out or "A"


def _shared_strings(pkg: Package, part: str) -> list[str]:
    out: list[str] = []
    if not pkg.has(part):
        return out
    for event, el in pkg.events(part, ("end",)):
        if local(el.tag) == "si":
            pieces = []
            for node in el:                                # <t> for plain text, <r><t> for formatted runs; <rPh> is a reading aid
                if local(node.tag) == "t":
                    pieces.append(node.text or "")
                elif local(node.tag) == "r":
                    pieces.extend(t.text or "" for t in node if local(t.tag) == "t")
            out.append("".join(pieces))
            el.clear()
    return out


def xlsx(path: str, w: DocWriter, opts: dict) -> dict:
    pkg = Package(path)
    book_part = pkg.main_part("xl/workbook.xml")
    book = pkg.tree(book_part)
    if book is None:
        raise Unreadable("the workbook part is missing or damaged")
    rels = pkg.rels(book_part)
    base_1904 = any(attr(p, "date1904") in ("1", "true") for p in children(book, "workbookPr"))
    sheets = []
    for sheet in children(child(book, "sheets"), "sheet"):
        rel = rels.get(rel_id(sheet))
        if rel and pkg.has(rel["target"]):
            sheets.append({"name": attr(sheet, "name") or f"Sheet{len(sheets) + 1}", "part": rel["target"],
                           "hidden": attr(sheet, "state") in ("hidden", "veryHidden"), "type": rel["type"]})
    strings_part = next((r["target"] for r in rels.values() if r["type"] == "sharedStrings"), "xl/sharedStrings.xml")
    styles_part = next((r["target"] for r in rels.values() if r["type"] == "styles"), "xl/styles.xml")
    try:
        strings = _shared_strings(pkg, strings_part)
    except (ET.ParseError, Unreadable) as exc:
        strings = []
        w.note(f"the workbook's text table could not be read ({exc}); text cells are missing")
    # which cell formats show a date or a percentage
    date_styles: set[int] = set()
    percent_styles: set[int] = set()
    elapsed_styles: set[int] = set()
    styles = pkg.tree(styles_part)
    custom = {int(attr(f, "numFmtId") or 0): attr(f, "formatCode") or "" for f in children(child(styles, "numFmts"), "numFmt")
              if (attr(f, "numFmtId") or "").isdigit()}
    for index, xf in enumerate(children(child(styles, "cellXfs"), "xf")):
        fmt_id = int(attr(xf, "numFmtId") or 0) if (attr(xf, "numFmtId") or "0").isdigit() else 0
        code = custom.get(fmt_id, "")
        if fmt_id == 46 or (code and _ELAPSED.search(code)):     # [h]:mm:ss: hours that run past 24
            elapsed_styles.add(index)
        elif fmt_id in _BUILTIN_DATE or (code and _is_date_format(code)):
            date_styles.add(index)
        elif fmt_id in (9, 10) or (code and "%" in _FMT_STRIP.sub("", code)):
            percent_styles.add(index)

    max_gap = int(opts.get("sheet_blank_rows", 20))
    summary = []
    formulas = 0
    for number, sheet in enumerate(sheets, 1):
        if sheet["type"] != "worksheet":
            summary.append({"n": number, "name": sheet["name"], "rows": 0, "columns": 0, "note": "a chart sheet, not a table"})
            continue
        label = f"Sheet {number}: {sheet['name']}" + (" (hidden)" if sheet["hidden"] else "")
        w.part("sheet", number, label, name=sheet["name"])
        writer, handle, record = w.table(f"sheet-{number}_{sheet['name']}", label)
        rows = width = expected = 0
        merged: list[str] = []
        try:
            with handle:
                for event, el in pkg.events(sheet["part"], ("end",)):
                    name = local(el.tag)
                    if name == "row":
                        index = attr(el, "r")
                        index_n = int(index) if index and index.isdigit() else expected + 1
                        cells: list[str] = []
                        position = 0
                        for c in el:
                            if local(c.tag) != "c":
                                continue
                            ref = attr(c, "r")
                            col = _column(ref) if ref else position + 1
                            if col <= position or col > 16384:
                                col = position + 1
                            cells.extend([""] * (col - position - 1))
                            position = col
                            kind = attr(c, "t") or "n"
                            v = child(c, "v")
                            raw = v.text if v is not None and v.text is not None else ""
                            if child(c, "f") is not None:
                                formulas += 1
                            if kind == "s":
                                value = strings[int(raw)] if raw.isdigit() and int(raw) < len(strings) else ""
                            elif kind == "inlineStr":
                                value = "".join(t.text or "" for t in c.iter() if local(t.tag) == "t")
                            elif kind == "b":
                                value = "TRUE" if raw == "1" else "FALSE"
                            elif kind in ("str", "e", "d"):
                                value = raw
                            else:
                                style = attr(c, "s")
                                style_n = int(style) if style and style.isdigit() else -1
                                if raw and style_n in elapsed_styles:
                                    try:
                                        value = _elapsed(float(raw))
                                    except (ValueError, OverflowError):
                                        value = raw
                                elif raw and style_n in date_styles:
                                    try:
                                        value = _serial(float(raw), base_1904)
                                    except (ValueError, OverflowError):
                                        value = raw
                                elif raw and style_n in percent_styles:
                                    try:
                                        value = format(float(raw) * 100, ".12g") + "%"
                                    except (ValueError, OverflowError):
                                        value = raw
                                else:
                                    value = _number(raw) if raw else ""
                            cells.append(value)
                        el.clear()
                        while cells and cells[-1] == "":
                            cells.pop()
                        if not cells:
                            continue
                        gap = index_n - expected - 1
                        if 0 < gap <= max_gap:
                            for _ in range(gap):
                                writer.writerow([])
                        elif gap > max_gap and rows:
                            w.write(f"… rows {expected + 1} to {index_n - 1} are empty …\n")
                        expected = index_n
                        writer.writerow(cells)
                        w.write(str(index_n) + "\t" + "\t".join(" ".join(c.split()) if "\n" in c or "\t" in c else c for c in cells) + "\n")
                        rows += 1
                        width = max(width, len(cells))
                    elif name == "dimension" and not rows:
                        last = (attr(el, "ref") or "").split(":")[-1]
                        cols = min(_column(last), PREVIEW_COLS)
                        if cols > 1:                       # the line that names the columns, as the sheet itself declares them
                            w.write("row\t" + "\t".join(column_name(i) for i in range(1, cols + 1)) + "\n")
                    elif name == "mergeCell":
                        if len(merged) < 50 and attr(el, "ref"):
                            merged.append(attr(el, "ref"))
                        el.clear()
        except ET.ParseError as exc:
            w.note(f"sheet '{clip(sheet['name'], 60)}' is damaged; it was read up to the damage ({exc})")
        record.update(rows=rows, columns=width)
        info = {"n": number, "name": sheet["name"], "rows": rows, "last_row": expected, "columns": width,
                "last_column": column_name(width) if width else "", "csv": record["file"]}
        if sheet["hidden"]:
            info["hidden"] = True
        if merged:
            info["merged_cells"] = merged
        summary.append(info)
        w.end_part(rows=rows, columns=width)
    if formulas:
        w.note(f"{formulas} cells hold formulas; the values shown are the ones last calculated and saved in the file")
    return {"metadata": pkg.properties() | {"sheets": summary}}


# =========================================================================== PowerPoint
def _shape_text(shape: ET.Element) -> list[tuple[int, str]]:
    """(indent level, text) of each paragraph in a shape's text body."""
    out = []
    for body in shape:
        if local(body.tag) != "txBody":
            continue
        for p in children(body, "p"):
            ppr = child(p, "pPr")
            level = attr(ppr, "lvl") if ppr is not None else None
            parts = []
            for node in p:
                name = local(node.tag)
                if name in ("r", "fld"):
                    parts.append("".join(t.text or "" for t in node if local(t.tag) == "t"))
                elif name == "br":
                    parts.append("\n")
            text = "".join(parts).strip()
            if text:
                out.append((int(level) if level and level.isdigit() else 0, text))
    return out


def _slide(pkg: Package, part: str, w: DocWriter, number: int) -> dict:
    root = pkg.tree(part)
    if root is None:
        w.part("slide", number, f"Slide {number}")
        w.write("(this slide could not be read)\n")
        return {"n": number, "title": ""}
    rels = pkg.rels(part)
    title, lines, pictures = "", [], 0
    tree = child(root, "cSld", "spTree")
    for shape in tree.iter() if tree is not None else []:
        name = local(shape.tag)
        if name == "sp":
            ph = None
            for node in shape.iter():
                if local(node.tag) == "ph":
                    ph = attr(node, "type") or "body"
                    break
            texts = _shape_text(shape)
            if ph in ("title", "ctrTitle") and texts and not title:
                title = " ".join(t for _, t in texts)
                continue
            if ph in ("sldNum", "dt", "ftr"):
                continue
            for level, text in texts:
                lines.append("  " * min(level, 6) + "- " + text.replace("\n", " "))
        elif name == "graphicFrame":
            for tbl in shape.iter():
                if local(tbl.tag) == "tbl":
                    rows = [[" ".join(" ".join(t for _, t in _shape_text(tc)).split()) for tc in children(tr, "tc")] for tr in children(tbl, "tr")]
                    rows = [r for r in rows if any(r)]
                    if rows:
                        lines.append("")
                        lines.append(markdown_table(rows).rstrip("\n"))
                        writer, handle, record = w.table(f"slide-{number}-table-{len(w.tables) + 1}", f"Table on slide {number}")
                        with handle:
                            writer.writerows(rows)
                        record.update(rows=len(rows), columns=max(len(r) for r in rows))
        elif name == "pic":
            pictures += 1
            alt = ""
            for node in shape.iter():
                if local(node.tag) == "cNvPr":
                    alt = (attr(node, "descr") or "").strip()
                    break
            lines.append("- [picture" + (f", described as: {clip(alt, 200)}" if alt else "") + "]")
    notes = ""
    for rel in rels.values():
        if rel["type"] == "notesSlide" and not rel["external"]:
            notes_root = pkg.tree(rel["target"])
            found = []
            for shape in notes_root.iter() if notes_root is not None else []:
                if local(shape.tag) == "sp":
                    kinds = [attr(n, "type") for n in shape.iter() if local(n.tag) == "ph"]
                    if kinds and kinds[0] in ("sldNum", "sldImg", "dt", "ftr", "hdr"):
                        continue
                    found += [t for _, t in _shape_text(shape)]
            notes = "\n".join(found).strip()
    hidden = attr(root, "show") in ("0", "false")
    label = f"Slide {number}" + (f": {clip(title, 120)}" if title else "") + (" (hidden)" if hidden else "")
    w.part("slide", number, label)
    if title:
        w.write(f"## {title}\n\n")
    if lines:
        w.write("\n".join(lines) + "\n")
    if notes:
        w.write("\nSpeaker notes: " + notes + "\n")
    return {"n": number, "title": title, "pictures": pictures}


def pptx(path: str, w: DocWriter, opts: dict) -> dict:
    pkg = Package(path)
    part = pkg.main_part("ppt/presentation.xml")
    root = pkg.tree(part)
    if root is None:
        raise Unreadable("the presentation part is missing or damaged")
    rels = pkg.rels(part)
    order = []
    for sld in children(child(root, "sldIdLst"), "sldId"):
        rel = rels.get(rel_id(sld))
        if rel and pkg.has(rel["target"]):
            order.append(rel["target"])
    if not order:
        order = sorted((n for n in pkg.info if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                       key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    pictures = 0
    for number, slide_part in enumerate(order, 1):
        info = _slide(pkg, slide_part, w, number)
        pictures += info.get("pictures", 0)
    if pictures:
        w.note(f"{pictures} picture{'s' if pictures != 1 else ''} on the slides: look at a slide to see them")
    return {"metadata": pkg.properties(), "pictures": pictures}
