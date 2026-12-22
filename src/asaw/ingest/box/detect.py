"""What a file is, judged by its content first and its name second.

`sniff` looks at the first bytes (and, for ZIP containers, at the names inside) and returns the kind
of document, its specific format, and for text the encoding it is read with. A name that disagrees
with the content loses: "scan.txt" that starts with %PDF is a PDF.
"""
from __future__ import annotations

import codecs
import re
import zipfile

# kind: the coarse family the dashboard shows and the pipeline dispatches on.
KINDS = ("text", "code", "pdf", "document", "spreadsheet", "presentation", "image", "email", "notebook",
         "ebook", "archive", "audio", "video", "binary")

# extension -> (kind, format, language). Only for content that is text: the bytes decide that first.
TEXT_EXT: dict[str, tuple[str, str, str]] = {}


def _text(kind: str, fmt: str, lang: str, *exts: str) -> None:
    for ext in exts:
        TEXT_EXT[ext] = (kind, fmt, lang)


_text("text", "text", "", "txt", "text", "log", "out", "err", "lst", "nfo", "readme", "license", "authors", "changelog")
_text("text", "markdown", "markdown", "md", "markdown", "mdown", "mkd", "mdx")
_text("text", "rst", "rst", "rst")
_text("text", "tex", "tex", "tex", "bib", "sty")
_text("text", "csv", "", "csv")
_text("text", "tsv", "", "tsv", "tab")
_text("text", "json", "json", "json", "geojson", "jsonld", "har", "webmanifest")
_text("text", "jsonl", "json", "jsonl", "ndjson")
_text("text", "yaml", "yaml", "yaml", "yml")
_text("text", "toml", "toml", "toml")
_text("text", "ini", "ini", "ini", "cfg", "conf", "properties", "env", "editorconfig", "gitconfig", "desktop")
_text("text", "xml", "xml", "xml", "xsd", "xsl", "xslt", "rss", "atom", "plist", "kml", "gpx", "wsdl", "xhtml")
_text("text", "html", "html", "html", "htm")
_text("text", "subtitles", "", "srt", "vtt")
_text("text", "diff", "diff", "diff", "patch")
_text("text", "sql", "sql", "sql", "ddl", "dml", "psql")
for _lang, _exts in {
    "python": ("py", "pyi", "pyw", "pyx"), "javascript": ("js", "mjs", "cjs", "jsx"), "typescript": ("ts", "tsx", "mts", "cts"),
    "java": ("java",), "kotlin": ("kt", "kts"), "scala": ("scala", "sc"), "groovy": ("groovy", "gradle"),
    "c": ("c", "h"), "cpp": ("cc", "cpp", "cxx", "hpp", "hh", "hxx", "ino"), "csharp": ("cs", "csx"),
    "go": ("go",), "rust": ("rs",), "swift": ("swift",), "objective-c": ("m", "mm"), "ruby": ("rb", "rake", "gemspec"),
    "php": ("php", "phtml"), "perl": ("pl", "pm"), "lua": ("lua",), "r": ("r", "rmd"), "julia": ("jl",),
    "dart": ("dart",), "elixir": ("ex", "exs"), "erlang": ("erl", "hrl"), "haskell": ("hs",), "clojure": ("clj", "cljs", "edn"),
    "shell": ("sh", "bash", "zsh", "fish", "ksh", "command"), "powershell": ("ps1", "psm1"), "batch": ("bat", "cmd"),
    "css": ("css", "scss", "sass", "less"), "vue": ("vue",), "svelte": ("svelte",), "graphql": ("graphql", "gql"),
    "protobuf": ("proto",), "terraform": ("tf", "tfvars", "hcl"), "nix": ("nix",), "zig": ("zig",), "vb": ("vb", "vbs", "bas"),
    "matlab": ("mat_m",), "fortran": ("f", "f90", "f95"), "pascal": ("pas",), "assembly": ("asm", "s"), "cmake": ("cmake",),
    "solidity": ("sol",), "verilog": ("v", "sv", "vhd", "vhdl"), "lisp": ("lisp", "el", "scm", "rkt"), "ocaml": ("ml", "mli"),
    "make": ("mk", "mak"), "docker": ("dockerfile",), "awk": ("awk",), "tcl": ("tcl",),
}.items():
    _text("code", "source", _lang, *_exts)
# File names that are code or configuration without an extension.
TEXT_NAMES = {"makefile": ("code", "source", "make"), "dockerfile": ("code", "source", "docker"), "gemfile": ("code", "source", "ruby"),
              "rakefile": ("code", "source", "ruby"), "jenkinsfile": ("code", "source", "groovy"), "vagrantfile": ("code", "source", "ruby"),
              "cmakelists.txt": ("code", "source", "cmake"), "procfile": ("text", "text", ""), "requirements.txt": ("text", "text", "")}

IMAGE_EXT = {"png": "png", "jpg": "jpeg", "jpeg": "jpeg", "jpe": "jpeg", "jfif": "jpeg", "gif": "gif", "bmp": "bmp", "dib": "bmp",
             "tif": "tiff", "tiff": "tiff", "webp": "webp", "heic": "heic", "heif": "heic", "avif": "avif", "ico": "ico",
             "psd": "psd", "svg": "svg", "jp2": "jpeg2000", "j2k": "jpeg2000"}
OLE_EXT = {"doc": ("document", "doc"), "dot": ("document", "doc"), "xls": ("spreadsheet", "xls"), "xlt": ("spreadsheet", "xls"),
           "ppt": ("presentation", "ppt"), "pps": ("presentation", "ppt"), "pot": ("presentation", "ppt"),
           "msg": ("email", "msg"), "vsd": ("binary", "visio"), "pub": ("binary", "publisher"), "msi": ("binary", "installer")}

LABELS = {   # format -> how it is named to a person
    "text": "text", "markdown": "Markdown", "rst": "reStructuredText", "tex": "LaTeX", "csv": "CSV table", "tsv": "TSV table",
    "json": "JSON", "jsonl": "JSON lines", "yaml": "YAML", "toml": "TOML", "ini": "configuration", "xml": "XML", "html": "HTML page",
    "subtitles": "subtitles", "diff": "patch", "sql": "SQL", "source": "source code", "pdf": "PDF", "docx": "Word document",
    "doc": "Word document (old format)", "rtf": "RTF document", "odt": "OpenDocument text", "pages": "Pages document",
    "xlsx": "Excel workbook", "xls": "Excel workbook (old format)", "xlsb": "Excel binary workbook", "ods": "OpenDocument spreadsheet",
    "numbers": "Numbers spreadsheet", "pptx": "PowerPoint presentation", "ppt": "PowerPoint presentation (old format)",
    "odp": "OpenDocument presentation", "key": "Keynote presentation", "epub": "EPUB book", "eml": "e-mail message", "msg": "Outlook message",
    "mbox": "mailbox", "ipynb": "Jupyter notebook", "zip": "ZIP archive", "tar": "tar archive", "gzip": "gzip file", "bzip2": "bzip2 file",
    "xz": "xz file", "zstd": "zstd file", "7z": "7-Zip archive", "rar": "RAR archive", "jar": "Java archive",
    "png": "PNG image", "jpeg": "JPEG image", "gif": "GIF image", "bmp": "BMP image", "tiff": "TIFF image", "webp": "WebP image",
    "heic": "HEIC image", "avif": "AVIF image", "ico": "icon", "psd": "Photoshop image", "svg": "SVG drawing", "jpeg2000": "JPEG 2000 image",
}


def label(fmt: str, lang: str = "") -> str:
    if fmt == "source" and lang:
        return f"{lang} source code"
    return LABELS.get(fmt) or (f"{fmt} file" if fmt else "file")


def extension(name: str) -> str:
    base = str(name).rsplit("/", 1)[-1].lower()
    return base.rsplit(".", 1)[-1] if "." in base.strip(".") else ""


# -- text or not, and in which encoding -------------------------------------------
def _looks_utf16(sample: bytes) -> str | None:
    """UTF-16 without a byte-order mark: ASCII text shows as every other byte being zero."""
    if len(sample) < 64 or len(sample) % 2:
        sample = sample[: len(sample) // 2 * 2]
    if len(sample) < 64:
        return None
    even, odd = sample[0::2], sample[1::2]
    zeros_even, zeros_odd = even.count(0) / len(even), odd.count(0) / len(odd)
    if zeros_odd > 0.6 and zeros_even < 0.05:
        return "utf-16-le"
    if zeros_even > 0.6 and zeros_odd < 0.05:
        return "utf-16-be"
    return None


def text_encoding(sample: bytes, whole: bool) -> str | None:
    """The encoding to read `sample` with if it is text, or None if it is not text.

    `whole` says the sample is the entire file (a cut-off sample may end inside a character).
    """
    if not sample:
        return "utf-8"
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    guessed = _looks_utf16(sample[:4096])
    if guessed:
        return guessed
    control = sum(1 for b in sample if b < 9 or (13 < b < 32 and b != 27))
    if b"\x00" in sample or control > len(sample) * 0.02:
        return None
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        decoder.decode(sample, final=whole)
        return "utf-8"
    except UnicodeDecodeError:
        pass
    # Eight-bit text. Windows-1252 leaves five byte values undefined; Latin-1 defines them all.
    try:
        sample.decode("cp1252")
        return "cp1252"
    except UnicodeDecodeError:
        return "latin-1"


# -- containers ---------------------------------------------------------------------
def _zip_format(path: str) -> tuple[str, str, str]:
    """(kind, format, note) of a ZIP container, from the names inside it."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()[:4000]
            mimetype = b""
            if "mimetype" in names and zf.getinfo("mimetype").file_size < 200:
                mimetype = zf.read("mimetype").strip()
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError, KeyError, NotImplementedError) as exc:
        return "archive", "zip", f"the ZIP directory could not be read ({type(exc).__name__})"
    have = set(names)
    if "[Content_Types].xml" in have:
        if "word/document.xml" in have:
            return "document", "docx", ""
        if "xl/workbook.xml" in have:
            return "spreadsheet", "xlsx", ""
        if "xl/workbook.bin" in have:
            return "spreadsheet", "xlsb", ""
        if "ppt/presentation.xml" in have:
            return "presentation", "pptx", ""
        if any(n.startswith("visio/") for n in names):
            return "binary", "visio", ""
    odf = {b"application/vnd.oasis.opendocument.text": ("document", "odt"),
           b"application/vnd.oasis.opendocument.text-template": ("document", "odt"),
           b"application/vnd.oasis.opendocument.spreadsheet": ("spreadsheet", "ods"),
           b"application/vnd.oasis.opendocument.presentation": ("presentation", "odp"),
           b"application/epub+zip": ("ebook", "epub")}
    if mimetype in odf:
        return odf[mimetype] + ("",)
    if "Index/Document.iwa" in have or "Index.zip" in have:
        return "binary", "iwork", ""
    if "META-INF/MANIFEST.MF" in have:
        return "archive", "jar", ""
    return "archive", "zip", ""


_HTML = re.compile(rb"^\s*(<!doctype\s+html|<html[\s>])", re.I)


def _is_svg(head: bytes) -> bool:
    """Does the text begin with an <svg> element, after an XML declaration, comments and a document type?
    Walked by hand, one construct at a time: a pattern for "any number of comments" can be made to take forever."""
    i, n = 0, len(head)
    for _ in range(64):
        while i < n and head[i:i + 1].isspace():
            i += 1
        if head.startswith(b"<?", i):
            j = head.find(b"?>", i)
        elif head.startswith(b"<!--", i):
            j = head.find(b"-->", i)
            j = j + 1 if j >= 0 else j
        elif head[i:i + 9].upper() == b"<!DOCTYPE":
            j = head.find(b">", i)
            j = j - 1 if j >= 0 else j
        else:
            return head[i:i + 4].lower() == b"<svg" and head[i + 4:i + 5] in (b" ", b">", b"\n", b"\r", b"\t", b"/")
        if j < 0:
            return False
        i = j + 2
    return False
_MAIL = re.compile(rb"^(From|Received|Return-Path|Delivered-To|MIME-Version|Message-ID|Subject|Date|To|X-[A-Za-z-]+): ", re.I | re.M)


ZIP_EXT = {"docx": ("document", "docx"), "docm": ("document", "docx"), "dotx": ("document", "docx"), "xlsx": ("spreadsheet", "xlsx"),
           "xlsm": ("spreadsheet", "xlsx"), "xltx": ("spreadsheet", "xlsx"), "xlsb": ("spreadsheet", "xlsb"), "pptx": ("presentation", "pptx"),
           "ppsx": ("presentation", "pptx"), "pptm": ("presentation", "pptx"), "odt": ("document", "odt"), "ods": ("spreadsheet", "ods"),
           "odp": ("presentation", "odp"), "epub": ("ebook", "epub"), "jar": ("archive", "jar"), "pages": ("binary", "iwork"),
           "numbers": ("binary", "iwork"), "key": ("binary", "iwork")}


def sniff(path: str, name: str, size: int, head: bytes, deep: bool = True) -> dict:
    """{"kind", "format", "language", "encoding", "note"} for the file at `path` called `name`.

    `head` is the beginning of the file (64 kB is plenty). `path` is only opened for ZIP containers, to see
    which Office format is inside; with `deep` off nothing is opened and the name decides that.
    """
    ext = extension(name)
    lower = str(name).rsplit("/", 1)[-1].lower()
    out = {"kind": "binary", "format": "", "language": "", "encoding": "", "note": ""}

    def done(kind: str, fmt: str, **extra: str) -> dict:
        out.update(kind=kind, format=fmt, **extra)
        said = TEXT_EXT.get(ext) or (("image", IMAGE_EXT[ext], "") if ext in IMAGE_EXT else None)
        if said and (said[0] != kind) and kind not in ("text", "code") and not out["note"]:
            out["note"] = f"named .{ext} but the content is {label(fmt)}"
        return out

    if size == 0:
        return done("text", TEXT_EXT.get(ext, ("text", "text", ""))[1], encoding="utf-8", note="the file is empty")
    if b"%PDF-" in head[:1024]:
        return done("pdf", "pdf")
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        kind, fmt, note = _zip_format(path) if deep else ZIP_EXT.get(ext, ("archive", "zip")) + ("",)
        return done(kind, fmt, note=note)
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        kind, fmt = OLE_EXT.get(ext, ("binary", "ole"))
        return done(kind, fmt)
    if head.startswith(b"{\\rtf"):
        return done("document", "rtf")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return done("image", "png")
    if head.startswith(b"\xff\xd8\xff"):
        return done("image", "jpeg")
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return done("image", "gif")
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return done("image", "tiff")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return done("image", "webp")
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return done("audio", "wav")
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return done("video", "avi")
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"heim", b"heis"):
            return done("image", "heic")
        if brand in (b"avif", b"avis"):
            return done("image", "avif")
        if brand in (b"M4A ", b"M4B "):
            return done("audio", "m4a")
        return done("video", "mp4" if brand != b"qt  " else "quicktime")
    if head[:2] == b"BM" and len(head) > 26 and int.from_bytes(head[14:18], "little") in (12, 40, 52, 56, 64, 108, 124):
        return done("image", "bmp")
    if head[:4] == b"8BPS":
        return done("image", "psd")
    if head[:4] == b"\x00\x00\x01\x00" and ext == "ico":
        return done("image", "ico")
    if head[:2] == b"\x1f\x8b":
        return done("archive", "tar" if lower.endswith((".tar.gz", ".tgz")) else "gzip")
    if head[:3] == b"BZh":
        return done("archive", "tar" if lower.endswith((".tar.bz2", ".tbz2", ".tbz")) else "bzip2")
    if head[:6] == b"\xfd7zXZ\x00":
        return done("archive", "tar" if lower.endswith((".tar.xz", ".txz")) else "xz")
    if head[:4] == b"\x28\xb5\x2f\xfd":
        return done("archive", "zstd")
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return done("archive", "7z")
    if head[:7] == b"Rar!\x1a\x07\x00" or head[:8] == b"Rar!\x1a\x07\x01\x00":
        return done("archive", "rar")
    if len(head) > 262 and head[257:262] == b"ustar":
        return done("archive", "tar")
    if head[:3] == b"ID3" or (head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2") and ext == "mp3"):
        return done("audio", "mp3")
    if head[:4] == b"fLaC":
        return done("audio", "flac")
    if head[:4] == b"OggS":
        return done("audio", "ogg")
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return done("video", "matroska")
    for magic, fmt in ((b"SQLite format 3\x00", "sqlite database"), (b"PAR1", "parquet table"), (b"\x7fELF", "program"),
                       (b"MZ", "Windows program"), (b"\xca\xfe\xba\xbe", "compiled code"), (b"\xcf\xfa\xed\xfe", "program"),
                       (b"\x00asm", "WebAssembly module"), (b"wOFF", "font"), (b"wOF2", "font"), (b"\x00\x01\x00\x00\x00", "font"),
                       (b"OTTO", "font"), (b"\x93NUMPY", "NumPy array"), (b"\x89HDF\r\n\x1a\n", "HDF5 data")):
        if head.startswith(magic):
            return done("binary", fmt)

    encoding = text_encoding(head, whole=len(head) >= size)
    if encoding is None:
        return done("binary", ext or "")
    out["encoding"] = encoding
    if _is_svg(head[:4096]):
        return done("image", "svg")
    if ext == "ipynb" and head.lstrip()[:1] == b"{":
        return done("notebook", "ipynb")
    if ext in ("eml", "mht", "mhtml") and _MAIL.search(head[:4096]):
        return done("email", "eml")
    if ext == "mbox" or head.startswith(b"From ") and _MAIL.search(head[:4096]) and ext in ("", "mbox"):
        return done("text", "mbox")
    known = TEXT_EXT.get(ext) or TEXT_NAMES.get(lower)
    if known:
        return done(known[0], known[1], language=known[2])
    if _HTML.match(head[:1024]):
        return done("text", "html", language="html")
    if head.lstrip()[:5] == b"<?xml":
        return done("text", "xml", language="xml")
    if head[:2] == b"#!":
        line = head.split(b"\n", 1)[0].decode("ascii", "replace").lower()
        for word, lang in (("python", "python"), ("bash", "shell"), ("/sh", "shell"), ("zsh", "shell"), ("node", "javascript"),
                           ("ruby", "ruby"), ("perl", "perl"), ("php", "php")):
            if word in line:
                return done("code", "source", language=lang)
    return done("text", "text")
