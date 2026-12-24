"""Entry point of the parser sandbox.

    python3 -I -B main.py probe
    python3 -I -B main.py classify      (the request is JSON on standard input)
    python3 -I -B main.py ingest
    python3 -I -B main.py render
    python3 -I -B main.py ocr

`classify` only looks at the first bytes of each document and says what it is, so that the host can
give every document that needs a real parser a sandbox of its own. `ingest` reads the documents it is
given, each in a process of its own with one deadline for everything done for it, and reports one
line of JSON per finished document on standard output. A reader that crashes, hangs or runs out of
memory costs that one document: it is kept as a stored file with a note saying why it could not be
read. Files found inside an archive or an e-mail are unpacked under numbers and reported; the host
makes documents of them.

The request never comes from a file in the output folder: an earlier run could have left anything there.
"""
from __future__ import annotations

import collections
import json
import multiprocessing
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import archives      # noqa: E402
import detect        # noqa: E402
import images        # noqa: E402
import misc          # noqa: E402
import names         # noqa: E402
import office        # noqa: E402
import ooxml         # noqa: E402
import pdf           # noqa: E402
import proc          # noqa: E402
import textio        # noqa: E402
import video         # noqa: E402
from textio import DocWriter, OutputFull, clip   # noqa: E402

VERSION = 2
DEFAULTS = {
    "workers": 4, "timeout_base": 120, "timeout_per_mb": 4, "timeout_max": 1800,
    "pdf_layout": True, "render_eager": 20, "page_pixels": 1800,
    "archive_depth": 2, "archive_max_members": 5000, "archive_max_bytes": 20 << 30, "sheet_blank_rows": 20,
    "max_output_bytes": 8 << 30, "only_light": False,
}
CONVERT = {"doc": "docx", "rtf": "docx", "odt": "docx", "xls": "xlsx", "xlsb": "xlsx", "ods": "xlsx", "ppt": "pptx", "odp": "pptx"}
READERS = {"docx": ooxml.docx, "xlsx": ooxml.xlsx, "pptx": ooxml.pptx}
ENCODING_NAMES = {"cp1252": "Windows-1252", "latin-1": "Latin-1", "utf-16": "UTF-16", "utf-16-le": "UTF-16", "utf-16-be": "UTF-16",
                  "utf-32": "UTF-32"}
# Kinds that are read without a parser for a file format: decoding text, or nothing at all. Many of them
# may share one sandbox. Everything else (PDF, Office, pictures, archives, mail) gets a sandbox of its own.
LIGHT = {"text", "code", "notebook", "binary", "audio", "video"}


def light(what: dict) -> bool:
    return what["kind"] in LIGHT or (what["kind"] == "image" and what["format"] == "svg")


def say(**fields) -> None:
    sys.stdout.write(json.dumps(fields, ensure_ascii=True) + "\n")
    sys.stdout.flush()


# -- what is installed ---------------------------------------------------------------
def probe() -> dict:
    Image = images.pillow()
    languages: list[str] = []
    if proc.which("tesseract"):
        try:
            _, out, _ = proc.run(["tesseract", "--list-langs"], 20)
            languages = [line.strip() for line in out.decode("utf-8", "replace").splitlines()[1:] if line.strip()][:200]
        except (proc.ToolFailed, OSError):
            pass
    program = office.available()
    return {
        "version": VERSION, "python": sys.version.split()[0],
        "pdf": proc.version(["pdftotext", "-v"]) if pdf.available() else None,
        "pdf_pictures": bool(proc.which("pdftoppm")),
        "office": proc.version([program, "--version"]) if program else None,
        "imaging": f"Pillow {getattr(sys.modules.get('PIL'), '__version__', '')}".strip() if Image is not None else None,
        "ocr": proc.version(["tesseract", "--version"]), "ocr_languages": languages,
    }


def _sniff(path: str, name: str, deep: bool) -> tuple[dict, int]:
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(65536)
    return detect.sniff(path, name, size, head, deep=deep), size


def classify(request: dict) -> int:
    """What each document is, from its first bytes and its name. Nothing is opened as a container, nothing is parsed."""
    count = 0
    for d in request.get("docs") or []:
        try:
            what, _ = _sniff(os.path.join(request["in"], d["id"]), d.get("original") or d["id"], deep=False)
        except (OSError, KeyError, TypeError):
            what = {"kind": "binary", "format": ""}
        count += 1
        say(event="kind", id=d.get("id"), kind=what["kind"], format=what["format"], light=light(what))
    say(event="done", docs=count)
    return 0


# -- one document ---------------------------------------------------------------------
def _plain(path: str, w: DocWriter, what: dict) -> tuple[str, dict, str]:
    encoding = what["encoding"] or "utf-8"
    fmt = what["format"]
    if fmt == "html":
        extra = misc.html(path, w, encoding)
        return "web page reader", extra | {"encoding": encoding}, "read"
    extra: dict = {"encoding": "utf-8" if encoding == "utf-8-sig" else encoding}
    original = False
    if encoding in ("utf-8", "utf-8-sig"):
        scan = textio.scan_text(path, "utf-8")
        if scan["ok"]:
            extra.update(text="@original", text_bytes=scan["bytes"], chars=scan["chars"], lines=scan["lines"])
            original = True
        elif scan.get("binary"):
            w.note("the file begins like text but holds binary data further on; it is kept as it is")
            return "", extra, "stored"
        else:
            encoding = extra["encoding"] = "cp1252"
    if not original:
        textio.transcode(path, encoding, w)
        w.note(f"the text is in {ENCODING_NAMES.get(encoding, encoding)}; it is read from a copy converted to UTF-8")
    lines = extra.get("lines", w.lines)
    if fmt in ("csv", "tsv"):
        extra["table"] = misc.table_facts(path, fmt, encoding, lines)
    elif fmt == "json":
        extra["structure"] = misc.json_facts(path, encoding)
    if original:
        misc.outline(path, w, fmt, what["language"], encoding)
    return "text reader", extra, "read"


def _pdf(path: str, w: DocWriter, opts: dict, timeout: float) -> tuple[str, dict, str]:
    if not pdf.available():
        w.note("no PDF reader (poppler) is installed on this Spark; the file is kept as it is")
        return "", {}, "stored"
    facts = pdf.info(path)
    if facts["javascript"]:
        w.note("the PDF carries scripts; they are never run")
    stats = pdf.text(path, w, bool(opts["pdf_layout"]), timeout)
    extra: dict = {"metadata": facts["metadata"]}
    look = stats["empty"]
    status = "read"
    if facts["pages"] and stats["pages"] < facts["pages"]:
        status = "partial"
        w.note(f"the PDF reader stopped after page {stats['pages']} of {facts['pages']}; the pages after that were not read")
    if look:
        rendered = pdf.render(path, look[: int(opts["render_eager"])], w.dir, int(opts["page_pixels"])) if proc.which("pdftoppm") else {}
        extra["look"] = {"pages": look[:20000], "count": len(look), "rendered": sorted(rendered)}
        if len(look) == stats["pages"] and status == "read":
            status = "visual"
            w.note("the PDF has no text layer: every page is a picture, such as a scan")
        else:
            w.note(f"{len(look)} of {stats['pages']} pages have no text layer (pictures or scans)")
    return "poppler", extra, status


def _office(path: str, fmt: str, w: DocWriter, opts: dict, timeout: float) -> tuple[str, dict, str]:
    engine = "built-in reader"
    source, converted = path, None
    target = CONVERT.get(fmt, fmt)
    try:
        if fmt in CONVERT:
            if office.available():
                source = converted = office.convert(path, target, w.dir, timeout, ext=fmt)
                engine = "LibreOffice, then the built-in reader"
            elif fmt == "rtf":
                return "plain RTF reader", misc.rtf_text(path, w), "read"
            elif fmt in ("odt", "ods", "odp"):
                return "plain OpenDocument reader", misc.odf_text(path, w), "read"
            else:
                raise office.ConvertError(f"LibreOffice is not installed, and a {detect.label(fmt)} needs it")
        if target not in READERS:
            w.note(f"nothing on this Spark reads {detect.label(fmt)}s; the file is kept as it is")
            return "", {}, "stored"
        extra = READERS[target](source, w, opts)
        return engine, extra, "read"
    finally:
        if converted:
            try:
                os.unlink(converted)
            except OSError:
                pass


def _image(path: str, fmt: str, w: DocWriter, opts: dict) -> tuple[str, dict, str]:
    facts = images.inspect(path, fmt)
    pages = min(int(facts.get("frames", 1)), 500) if fmt == "tiff" else 1
    rendered = []
    for n in range(1, min(pages, int(opts["render_eager"])) + 1):
        if proc.remaining(60) < 2:
            break
        if images.view(path, fmt, os.path.join(w.dir, "pages", f"p-{n:04d}.jpg"), int(opts["page_pixels"]), frame=n):
            rendered.append(n)
    for n in range(1, pages + 1):
        w.part("page", n, "Picture" if pages == 1 else f"Picture {n}", empty=True)
    meta = dict(facts.get("metadata") or {})
    for key in ("width", "height", "mode"):
        if facts.get(key):
            meta[key] = facts[key]
    if fmt == "gif" and facts.get("frames", 1) > 1:
        meta["frames"] = facts["frames"]
        w.note(f"an animation of {facts['frames']} frames: the first one is looked at")
    extra = {"metadata": meta, "look": {"pages": list(range(1, pages + 1)), "count": pages, "rendered": rendered}}
    if not rendered:
        w.note(f"a {detect.label(fmt)} cannot be decoded on this Spark; the file is kept as it is")
        return "", extra | {"look": {"pages": [], "count": 0, "rendered": []}}, "stored"
    return ("Pillow" if images.pillow() is not None else "passed to the model as it is"), extra, "visual"


def _unpacked(w: DocWriter, result: dict) -> int:
    """Record the files that were unpacked from an archive or an e-mail. The host makes documents of them."""
    members = [{"n": m["n"], "path": archives.plain(m["path"]), "bytes": m["bytes"]} for m in result["members"]]
    with open(os.path.join(w.dir, "members.json"), "w", encoding="utf-8") as fh:
        json.dump({"members": members}, fh, ensure_ascii=True)
    for note in result["notes"]:
        w.note(note)
    if result["left_out"]:
        said = []
        for name, count in sorted(result["left_out"].items()):
            said.append(f"{count} file{'s' if count != 1 else ''} under {name}" if name in names.SKIP_DIRS
                        else f"{count} {name} file{'s' if count != 1 else ''}" if name in names.SKIP_FILES else f"{count} {name}")
        w.note("left out: " + ", ".join(said))
    return len(members)


def _archive(path: str, name: str, fmt: str, w: DocWriter, doc: dict, opts: dict) -> tuple[str, dict, str]:
    if int(doc.get("depth", 0)) >= int(opts["archive_depth"]):
        w.note("an archive inside an archive: it is kept as it is and not unpacked")
        return "", {}, "stored"
    result = archives.expand(path, fmt, name, os.path.join(w.dir, "members"), int(opts["archive_max_members"]), int(opts["archive_max_bytes"]))
    count = _unpacked(w, result)
    w.line(f"{detect.label(fmt)} with {count} file{'s' if count != 1 else ''} unpacked "
           f"({result['bytes']} bytes). Each file is a document of its own; list_documents shows them.")
    for m in result["members"][:3000]:
        w.line(f"- {archives.plain(m['path'])} ({m['bytes']} bytes)")
    if count > 3000:
        w.line(f"- … and {count - 3000} more")
    return "archive reader", {"members": count}, "read" if count else "stored"


def dispatch(path: str, name: str, what: dict, w: DocWriter, doc: dict, opts: dict) -> tuple[str, dict, str]:
    kind, fmt = what["kind"], what["format"]
    timeout = float(doc.get("timeout") or opts["timeout_base"])
    if kind in ("text", "code") or (kind == "image" and fmt == "svg"):
        engine, extra, status = _plain(path, w, what)
        if fmt == "svg":
            w.note("a drawing in SVG: it is read as its source text")
        return engine, extra, status
    if kind == "notebook":
        return "notebook reader", misc.ipynb(path, w, what["encoding"] or "utf-8"), "read"
    if kind == "pdf":
        return _pdf(path, w, opts, timeout)
    if kind in ("document", "spreadsheet", "presentation"):
        return _office(path, fmt, w, opts, timeout)
    if kind == "image":
        return _image(path, fmt, w, opts)
    if kind == "email" and fmt == "eml":
        deep = int(doc.get("depth", 0)) >= int(opts["archive_depth"])
        limits = {"max_members": 0 if deep else int(opts["archive_max_members"]), "max_bytes": 0 if deep else int(opts["archive_max_bytes"])}
        extra = misc.eml(path, w, os.path.join(w.dir, "members"), limits)
        count = _unpacked(w, extra.pop("_members"))
        return "e-mail reader", extra | {"members": count}, "read"
    if kind == "ebook":
        return "e-book reader", misc.epub(path, w), "read"
    if kind == "archive":
        return _archive(path, name, fmt, w, doc, opts)
    if kind == "video":
        if video.available():
            return video.read(path, w, opts)
        w.note("this Spark cannot open videos yet: its video tool is not installed; the file is kept as it is")
        return "", {}, "stored"
    what_it_is = detect.label(fmt) + "s" if fmt else "files of this kind"
    w.note(f"nothing on this Spark reads {what_it_is}; the file is kept as it is")
    return "", {}, "stored"


def read_one(doc: dict, out_dir: str, opts: dict) -> dict:
    path = doc["file"]
    name = doc.get("original") or doc["id"]
    what, size = _sniff(path, name, deep=True)
    w = DocWriter(out_dir, doc["id"])
    w.meta.update(kind=what["kind"], format=what["format"], language=what["language"],
                  label=detect.label(what["format"], what["language"]), bytes=size)
    if what["note"]:
        w.note(what["note"])
    started = time.monotonic()
    engine, extra, status = "", {}, "stored"
    if opts.get("only_light") and not light(what):
        return w.finish("deferred", engine="", seconds=0.0)               # it needs a parser: the host gives it a sandbox of its own
    try:
        engine, extra, status = dispatch(path, name, what, w, doc, opts)
    except OutputFull:
        w.note(f"extraction stopped after {w.pos >> 20} MB of text (ingest.max_extracted_gb_per_document, or the room left on the disk)")
        status = "partial"
    except (ooxml.Unreadable, pdf.PdfError, office.ConvertError, video.VideoError, proc.ToolFailed) as exc:
        w.note(str(exc))
        status = "partial" if w.pos else "stored"
    except MemoryError:
        w.note("reading this file needs more memory than the reader is allowed")
        status = "partial" if w.pos else "stored"
    except Exception as exc:                                         # a reader's bug costs one document, not the batch
        w.note(f"the reader failed on this file ({type(exc).__name__}: {clip(exc, 160)})")
        status = "partial" if w.pos else "stored"
    extra.pop("_members", None)
    return w.finish(status, engine=engine, seconds=round(time.monotonic() - started, 2), **extra)


def _work(doc: dict, out_dir: str, opts: dict, tool) -> None:
    code = 0
    try:
        proc.DEADLINE = time.monotonic() + float(doc["timeout"])
        proc.CURRENT = tool
        DocWriter.limit = int(opts["max_output_bytes"]) if opts.get("max_output_bytes") else None
        read_one(doc, out_dir, opts)
    except BaseException as exc:                                     # even a failure to write must not take the batch down
        code = 3
        try:
            _failed(out_dir, doc, f"the reader stopped ({type(exc).__name__})")
        except OSError:
            pass
    finally:
        sys.stdout.flush()
        os._exit(code)


def _failed(out_dir: str, doc: dict, reason: str) -> dict:
    folder = os.path.join(out_dir, doc["id"])
    os.makedirs(folder, exist_ok=True)
    try:
        size = os.path.getsize(doc["file"])
    except OSError:
        size = 0
    meta = {"id": doc["id"], "kind": "binary", "format": "", "language": "", "label": "file", "bytes": size, "status": "stored",
            "engine": "", "text": "", "paged": False, "notes": [reason], "metadata": {}}
    for name, body in (("meta.json", meta), ("parts.json", {"parts": [], "outline": []})):
        with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
            json.dump(body, fh)
    return meta


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, RecursionError):
        return default


# -- the batch ------------------------------------------------------------------------
def ingest(request: dict) -> int:
    opts = DEFAULTS | (request.get("options") or {})
    in_dir, out_dir = request["in"], request["out"]
    queue: collections.deque = collections.deque()
    for d in request.get("docs") or []:
        queue.append({"id": d["id"], "file": os.path.join(in_dir, d["id"]), "original": d.get("original") or d["id"],
                      "depth": int(d.get("depth") or 0)})
    context = multiprocessing.get_context("fork")
    running: dict[int, tuple] = {}
    order: list[str] = []
    started = time.monotonic()
    total = len(queue)

    def launch(doc: dict) -> None:
        try:
            megabytes = os.path.getsize(doc["file"]) / (1 << 20)
        except OSError:
            megabytes = 0
        doc["timeout"] = min(float(opts["timeout_max"]), float(opts["timeout_base"]) + megabytes * float(opts["timeout_per_mb"]))
        tool = context.Value("i", 0)
        worker = context.Process(target=_work, args=(doc, out_dir, opts, tool), daemon=True)
        worker.start()
        running[worker.pid] = (worker, doc, time.monotonic() + doc["timeout"] + 20, tool)

    while queue or running:
        while queue and len(running) < max(1, int(opts["workers"])):
            launch(queue.popleft())
        now = time.monotonic()
        for pid, (worker, doc, deadline, tool) in list(running.items()):
            worker.join(0)
            if worker.is_alive() and now < deadline:
                continue
            reason = None
            if worker.is_alive():
                if tool.value > 0:                                   # the program it started must not outlive it
                    try:
                        os.killpg(tool.value, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                worker.kill()
                worker.join(5)
                reason = f"reading this file took longer than {int(doc['timeout'])} s and was stopped"
            del running[pid]
            meta = _load(os.path.join(out_dir, doc["id"], "meta.json"), None)
            if not isinstance(meta, dict) or "status" not in meta:
                meta = _failed(out_dir, doc, reason or "the reader stopped unexpectedly on this file (it may be damaged, or need more memory than allowed)")
            order.append(doc["id"])
            say(event="doc", id=doc["id"], status=meta.get("status"), kind=meta.get("kind"), format=meta.get("format"),
                pages=meta.get("pages"), seconds=meta.get("seconds"), notes=len(meta.get("notes") or []),
                members=meta.get("members"), done=len(order), total=total)
        if running:
            time.sleep(0.02)
    say(event="done", docs=len(order), seconds=round(time.monotonic() - started, 2))
    return 0


# -- pictures of pages, on request ----------------------------------------------------
def render(request: dict) -> int:
    path, kind, fmt, out = request["file"], request["kind"], request["format"], request["out"]
    pages = [int(p) for p in request.get("pages") or [1]][:50]
    pixels = int(request.get("pixels") or DEFAULTS["page_pixels"])
    timeout = float(request.get("timeout") or 300)
    proc.DEADLINE = time.monotonic() + timeout
    total = None
    done: dict[int, str] = {}
    try:
        if kind == "pdf":
            done = pdf.render(path, pages, out, pixels)
        elif kind == "image":
            for n in pages:
                rel = f"pages/p-{n:04d}.jpg"
                if pdf._usable(os.path.join(out, rel)) or images.view(path, fmt, os.path.join(out, rel), pixels, frame=n):
                    done[n] = rel
        elif kind == "video":
            if not video.available():
                say(error="the video tool is not installed")
                return 0
            say(moments=video.shots(path, [float(t) for t in (request.get("times") or [0])][:20], out, pixels, str(request.get("part") or "")))
            return 0
        elif kind in ("document", "spreadsheet", "presentation") or fmt in ("html", "svg"):
            shown = os.path.join(out, "view.pdf")
            if not pdf._usable(shown):
                os.replace(office.convert(path, "pdf", out, timeout, ext=fmt), shown)
            total = pdf.info(shown)["pages"]
            done = pdf.render(shown, [p for p in pages if 1 <= p <= max(total, 1)], out, pixels)
        else:
            say(error=f"a {detect.label(fmt)} cannot be shown as a picture")
            return 0
    except (pdf.PdfError, office.ConvertError, proc.ToolFailed, OSError) as exc:
        say(error=clip(exc, 300))
        return 0
    say(rendered={str(n): rel for n, rel in done.items()}, pages=total)
    return 0


def ocr(request: dict) -> int:
    if not proc.which("tesseract"):
        say(error="no OCR engine (tesseract) is installed")
        return 0
    try:
        code, out, err = proc.run(["tesseract", request["image"], "stdout", "-l", str(request.get("language") or "eng"), "--psm", "3"],
                                  float(request.get("timeout") or 120))
    except proc.ToolFailed as exc:
        say(error=str(exc))
        return 0
    if code != 0:
        say(error="the OCR engine failed (" + clip(err.strip().splitlines()[-1] if err.strip() else code, 200) + ")")
        return 0
    say(text=out.decode("utf-8", "replace")[: 4 << 20])
    return 0


def main(argv: list[str]) -> int:
    os.umask(0o077)                                    # what is extracted is as private as the documents themselves
    command = argv[1] if len(argv) > 1 else ""
    if command == "probe":
        say(**probe())
        return 0
    if command in ("classify", "ingest", "render", "ocr"):
        try:
            request = json.load(sys.stdin.buffer)
        except (ValueError, RecursionError, OSError):
            sys.stderr.write("the request on standard input is not JSON\n")
            return 2
        return {"classify": classify, "ingest": ingest, "render": render, "ocr": ocr}[command](request)
    sys.stderr.write("usage: main.py probe | classify | ingest | render | ocr   (the request is JSON on standard input)\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
