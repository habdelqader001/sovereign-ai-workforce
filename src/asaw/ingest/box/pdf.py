"""PDF files, read with poppler: pdfinfo for the facts, pdftotext for the text, pdftoppm for pictures of pages.

The text comes out page by page as pdftotext produces it, so a PDF of any length is read in one pass
without holding it in memory. A page that yields (almost) no text, or mostly characters that could not
be mapped, is marked as needing a look: it is a scan or a picture, and the vision model or an OCR engine
has to read it.
"""
from __future__ import annotations

import os
import subprocess
import tempfile

import proc
from textio import DocWriter, clip

MIN_PAGE_CHARS = 16


class PdfError(Exception):
    pass


def available() -> bool:
    return bool(proc.which("pdftotext") and proc.which("pdfinfo"))


def info(path: str, timeout: float = 60) -> dict:
    code, out, err = proc.run(["pdfinfo", "-isodates", "-enc", "UTF-8", path], timeout)
    if code != 0:
        low = err.lower()
        if "incorrect password" in low or "encrypted" in low:
            raise PdfError("the PDF is protected with a password")
        raise PdfError("the PDF could not be opened (" + (clip(err.strip().splitlines()[-1], 160) if err.strip() else f"exit code {code}") + ")")
    facts: dict[str, str] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition(":")
        if sep and value.strip():
            facts[key.strip()] = value.strip()
    names = {"Title": "title", "Subject": "subject", "Keywords": "keywords", "Author": "author", "Creator": "application",
             "Producer": "producer", "CreationDate": "created", "ModDate": "modified", "Page size": "page_size",
             "PDF version": "pdf_version", "Tagged": "tagged", "Form": "form"}
    meta = {names[k]: clip(v, 300) for k, v in facts.items() if k in names and v not in ("none", "no")}
    pages = int(facts["Pages"]) if facts.get("Pages", "").isdigit() else 0
    return {"pages": pages, "metadata": meta, "encrypted": facts.get("Encrypted", "no").startswith("yes"),
            "javascript": facts.get("JavaScript", "no") == "yes"}


_SYMBOLS = str.maketrans({"\uf0b7": "•", "\uf0a7": "▪", "\uf0d8": "➢", "\uf0fc": "✓", "\uf0a8": "◆", "\uf06f": "□", "\uf0e0": "→"})


def _tidy(text: str) -> str:
    """A page as pdftotext laid it out, without the left margin and without blank runs."""
    text = text.translate(_SYMBOLS)                     # bullets set in a symbol font arrive as private-use characters
    lines = [line.rstrip() for line in text.replace("\r", "").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    margin = min((len(line) - len(line.lstrip(" ")) for line in lines if line), default=0)
    out, blanks = [], 0
    for line in lines:
        blanks = blanks + 1 if not line else 0
        if blanks <= 2:
            out.append(line[margin:] if line else "")
    return "\n".join(out)


def _needs_look(text: str) -> bool:
    letters = sum(1 for ch in text if ch.isalnum())
    unmapped = sum(1 for ch in text if ch == "�" or "" <= ch <= "")
    return letters < MIN_PAGE_CHARS or unmapped > 0.3 * (letters + unmapped)


def text(path: str, w: DocWriter, layout: bool, timeout: float) -> dict:
    """Write every page's text. Returns {"pages", "empty": [page numbers that need a look]}."""
    argv = ["pdftotext"] + (["-layout"] if layout else []) + ["-enc", "UTF-8", "-eol", "unix", "-q", path, "-"]
    empty: list[int] = []
    number = 0
    with tempfile.TemporaryFile() as err:
        timeout = proc.remaining(timeout)
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err,
                                 env=proc.environment(), start_new_session=True)
        proc.running(child.pid)
        watchdog = _Watchdog(child, max(timeout, 1.0))
        pending = b""
        try:
            while True:
                block = child.stdout.read(1 << 16)
                if not block:
                    break
                pending += block
                while True:
                    cut = pending.find(b"\f")
                    if cut < 0:
                        break
                    page, pending = pending[:cut], pending[cut + 1:]
                    number += 1
                    body = _tidy(page.decode("utf-8", "replace"))
                    look = _needs_look(body)
                    w.part("page", number, f"Page {number}", **({"empty": True} if look else {}))
                    if body:
                        w.write(body + "\n")
                    if look:
                        empty.append(number)
                if len(pending) > (64 << 20):                       # one "page" of 64 MB is not a page
                    raise PdfError("a page of this PDF produced more text than a page can hold")
            child.wait()
        finally:
            watchdog.cancel()
            if child.poll() is None:
                proc.kill_group(child)
                child.wait()
            proc.running(0)
            w.end_part()
        if watchdog.fired:
            raise proc.ToolFailed(f"pdftotext did not finish within {int(timeout)} s; the text of the first {number} pages was kept")
        if pending.strip():
            number += 1
            body = _tidy(pending.decode("utf-8", "replace"))
            w.part("page", number, f"Page {number}")
            w.write(body + "\n")
        w.end_part()
        if child.returncode not in (0, None) and number == 0:
            err.seek(0)
            tail = err.read()[-600:].decode("utf-8", "replace").strip()
            raise PdfError("no text could be taken from the PDF" + (f" ({clip(tail.splitlines()[-1], 160)})" if tail else ""))
    return {"pages": number, "empty": empty, "stopped": child.returncode not in (0, None)}


class _Watchdog:
    """Kills a process group when its time is up."""

    def __init__(self, child: subprocess.Popen, timeout: float) -> None:
        import threading
        self.fired = False
        self.child = child
        self.timer = threading.Timer(timeout, self._fire)
        self.timer.daemon = True
        self.timer.start()

    def _fire(self) -> None:
        self.fired = True
        proc.kill_group(self.child)

    def cancel(self) -> None:
        self.timer.cancel()


def _usable(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _drop(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def render(path: str, pages: list[int], out_dir: str, pixels: int, timeout: float = 120) -> dict[int, str]:
    """Pictures of the given pages as pages/p-NNNN.jpg, the longer side `pixels` long. Returns page -> file.

    A page poppler cannot write as a JPEG (it has been seen to crash on a page of a size close to nothing)
    is tried once more as a PNG and converted; a page that fails both ways is simply not in the result.
    """
    import images
    folder = os.path.join(out_dir, "pages")
    os.makedirs(folder, exist_ok=True)
    done: dict[int, str] = {}
    for page in pages:
        name = f"p-{page:04d}"
        target = os.path.join(folder, name + ".jpg")
        if not _usable(target) and proc.remaining(timeout) < 3:
            break                                           # no time left for this file: the page is turned into a picture when it is asked for
        if not _usable(target):
            _drop(target)
            base = ["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", str(int(pixels)), "-singlefile", "-q"]
            try:
                code, _, _ = proc.run(base + ["-jpeg", "-jpegopt", "quality=88", path, os.path.join(folder, name)], timeout)
            except proc.ToolFailed:
                code = 1
            if code != 0 or not _usable(target):
                _drop(target)
                spare = os.path.join(folder, name + "-tmp")
                try:
                    code, _, _ = proc.run(base + ["-png", path, spare], timeout)
                except proc.ToolFailed:
                    code = 1
                if code == 0 and _usable(spare + ".png"):
                    images.view(spare + ".png", "png", target, int(pixels))
                _drop(spare + ".png")
            if not _usable(target):
                _drop(target)
                continue
        done[page] = f"pages/{name}.jpg"
    return done
