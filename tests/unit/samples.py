"""Small documents built by hand for the tests: Office files, PDFs, pictures, archives.

Nothing here needs a program that may be missing: an Office file is a ZIP of XML written out as
text, a PDF is its objects with a cross-reference table, a PNG is a few chunks.
"""
from __future__ import annotations

import io
import struct
import tarfile
import zipfile
import zlib

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_RELS = '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{}</Relationships>'
TYPES = ('<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/></Types>')


def zipped(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buf.getvalue()


def _root(target: str) -> str:
    return PKG_RELS.format(f'<Relationship Id="rId1" Type="{RELS}/officeDocument" Target="{target}"/>')


# -- Word ---------------------------------------------------------------------------
def p(text: str, style: str | None = None, num: tuple[int, int] | None = None) -> str:
    props = (f'<w:pStyle w:val="{style}"/>' if style else "") + (f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>' if num else "")
    return f'<w:p>{"<w:pPr>" + props + "</w:pPr>" if props else ""}<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def table(rows: list[list[str]]) -> str:
    return "<w:tbl>" + "".join("<w:tr>" + "".join(f"<w:tc>{p(c)}</w:tc>" for c in row) + "</w:tr>" for row in rows) + "</w:tbl>"


def docx(body: str, extra: dict[str, str] | None = None, prolog: str = "") -> bytes:
    styles = (f'<?xml version="1.0"?><w:styles {W}>'
              '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
              '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/></w:style>'
              '<w:style w:type="paragraph" w:styleId="Titre3"><w:name w:val="Titre 3"/></w:style></w:styles>')
    numbering = (f'<?xml version="1.0"?><w:numbering {W}>'
                 '<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/></w:lvl><w:lvl w:ilvl="1"><w:numFmt w:val="lowerLetter"/></w:lvl></w:abstractNum>'
                 '<w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/></w:lvl></w:abstractNum>'
                 '<w:abstractNum w:abstractNumId="2"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
                 '<w:lvl w:ilvl="1"><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl></w:abstractNum>'
                 '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num><w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
                 '<w:num w:numId="3"><w:abstractNumId w:val="2"/></w:num></w:numbering>')
    core = ('<?xml version="1.0"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/"><dc:title>Quarterly review</dc:title>'
            '<dc:creator>S. Rahman</dc:creator><dcterms:modified>2026-08-19T09:00:00Z</dcterms:modified></cp:coreProperties>')
    doc_rels = PKG_RELS.format(f'<Relationship Id="rId9" Type="{RELS}/hyperlink" Target="https://example.org/rates" TargetMode="External"/>')
    files = {"[Content_Types].xml": TYPES, "_rels/.rels": _root("word/document.xml"),
             "word/document.xml": f'<?xml version="1.0"?>{prolog}<w:document {W}><w:body>{body}<w:sectPr/></w:body></w:document>',
             "word/styles.xml": styles, "word/numbering.xml": numbering, "word/_rels/document.xml.rels": doc_rels, "docProps/core.xml": core}
    files.update(extra or {})
    return zipped(files)


# -- Excel --------------------------------------------------------------------------
def xlsx(sheets: list[tuple[str, str]], strings: list[str], hidden: tuple[int, ...] = ()) -> bytes:
    """`sheets` are (name, the XML inside <sheetData>). Style 1 is a date, style 2 a percentage, style 3 hours that run past 24."""
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    book = (f'<?xml version="1.0"?><workbook {ns} xmlns:r="{RELS}"><sheets>'
            + "".join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"' + (' state="hidden"' if i in hidden else "") + "/>" for i, (name, _) in enumerate(sheets, 1))
            + "</sheets></workbook>")
    rels = PKG_RELS.format("".join(f'<Relationship Id="rId{i}" Type="{RELS}/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1))
                           + f'<Relationship Id="rId90" Type="{RELS}/sharedStrings" Target="sharedStrings.xml"/><Relationship Id="rId91" Type="{RELS}/styles" Target="styles.xml"/>')
    styles = (f'<?xml version="1.0"?><styleSheet {ns}><numFmts count="2"><numFmt numFmtId="164" formatCode="dd/mm/yyyy"/>'
              '<numFmt numFmtId="165" formatCode="[h]:mm:ss"/></numFmts>'
              '<cellXfs count="4"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="10"/><xf numFmtId="165"/></cellXfs></styleSheet>')
    shared = f'<?xml version="1.0"?><sst {ns}>' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>"
    files = {"[Content_Types].xml": TYPES, "_rels/.rels": _root("xl/workbook.xml"), "xl/workbook.xml": book,
             "xl/_rels/workbook.xml.rels": rels, "xl/styles.xml": styles, "xl/sharedStrings.xml": shared}
    for i, (_, data) in enumerate(sheets, 1):
        files[f"xl/worksheets/sheet{i}.xml"] = f'<?xml version="1.0"?><worksheet {ns}><dimension ref="A1:D9"/><sheetData>{data}</sheetData></worksheet>'
    return zipped(files)


# -- PowerPoint -----------------------------------------------------------------------
def pptx(slides: list[tuple[str, list[str], str]], order: list[int] | None = None) -> bytes:
    """`slides` are (title, bullet lines, speaker notes), stored as slide1.xml, slide2.xml ...; `order` is the
    order in which the presentation shows them (file numbers), when that is not the order of the files."""
    pn = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'

    def shape(kind: str, lines: list[str]) -> str:
        return (f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="x"/><p:cNvSpPr/><p:nvPr><p:ph type="{kind}"/></p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/>'
                + "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines) + "</p:txBody></p:sp>")

    files = {"[Content_Types].xml": TYPES, "_rels/.rels": _root("ppt/presentation.xml"),
             "ppt/presentation.xml": f'<?xml version="1.0"?><p:presentation {pn} xmlns:r="{RELS}"><p:sldIdLst>'
                                     + "".join(f'<p:sldId id="{255 + i}" r:id="rId{i}"/>' for i in (order or range(1, len(slides) + 1))) + "</p:sldIdLst></p:presentation>",
             "ppt/_rels/presentation.xml.rels": PKG_RELS.format("".join(
                 f'<Relationship Id="rId{i}" Type="{RELS}/slide" Target="slides/slide{i}.xml"/>' for i in range(1, len(slides) + 1)))}
    for i, (title, lines, notes) in enumerate(slides, 1):
        files[f"ppt/slides/slide{i}.xml"] = (f'<?xml version="1.0"?><p:sld {pn}><p:cSld><p:spTree>{shape("title", [title])}{shape("body", lines)}</p:spTree></p:cSld></p:sld>')
        if notes:
            files[f"ppt/slides/_rels/slide{i}.xml.rels"] = PKG_RELS.format(f'<Relationship Id="rId1" Type="{RELS}/notesSlide" Target="../notesSlides/notesSlide{i}.xml"/>')
            files[f"ppt/notesSlides/notesSlide{i}.xml"] = f'<?xml version="1.0"?><p:notes {pn}><p:cSld><p:spTree>{shape("body", [notes])}</p:spTree></p:cSld></p:notes>'
    return zipped(files)


# -- PDF ------------------------------------------------------------------------------
def pdf(pages: list[str | None]) -> bytes:
    """One page per item: its lines of text, or for None a page that holds nothing but a picture."""
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for page in pages:
        if page is None:
            stream = b"q 400 0 0 400 100 300 cm /Im0 Do Q"
            objects.append(b"<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 4 >>\nstream\n\x00\xff\xff\x00\nendstream")
            resources = f"<< /XObject << /Im0 {len(objects)} 0 R >> >>"
        else:
            lines = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in page.split("\n")]
            stream = ("BT /F1 12 Tf 14 TL 72 740 Td " + " T* ".join(f"({line}) Tj" for line in lines) + " ET").encode("latin-1")
            resources = "<< /Font << /F1 3 0 R >> >>"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources {resources} /Contents {len(objects)} 0 R >>".encode())
        kids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Count {len(kids)} /Kids [{' '.join(f'{k} 0 R' for k in kids)}] >>".encode()
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


# -- pictures and archives ------------------------------------------------------------
def png(width: int = 8, height: int = 6, rgb: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def tar_gz(files: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return buf.getvalue()
