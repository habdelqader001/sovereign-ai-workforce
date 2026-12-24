"""The tools that can be added to the sandbox. Nothing outside this list is ever installed.

Python packages are installed at the exact versions in locks/, checked against their hashes, as ready-made wheels: no
code of a package runs while it is installed. Debian packages are signed by Debian; the version that came is recorded.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

LOCKS = Path(__file__).parent / "locks"


@dataclass(frozen=True)
class Ability:
    key: str
    title: str                            # the row in a list: "Videos"
    does: str                             # "I can't <does> yet."
    tool: str                             # "I can add <tool>."
    source: str
    mb: int                               # on the disk, about
    check: str                            # Python run in the new sandbox, without network: it must end without an error
    apt: tuple[str, ...] = ()
    lock: str = ""
    modules: tuple[str, ...] = ()         # what a script would import to get it
    usable: str = ""                      # what the agents are told once it is there

    def lock_text(self) -> str:
        return (LOCKS / self.lock).read_text(encoding="utf-8") if self.lock else ""

    def pinned(self) -> list[str]:
        return [line.split(" ")[0] for line in self.lock_text().splitlines() if "==" in line]


_VIDEO_CHECK = """
import os, subprocess
os.chdir('/tmp')
make = ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=10:duration=1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-y', 'a.mp4']
look = ['ffmpeg', '-v', 'error', '-ss', '0.5', '-i', 'a.mp4', '-frames:v', '1', '-y', 'a.jpg']
for command in (make, look):
    subprocess.run(command, check=True, timeout=60)
assert os.path.getsize('a.jpg') > 500
"""
_DOCUMENTS_CHECK = """
import io
from PIL import Image
import docx, openpyxl, pptx
png = io.BytesIO(); Image.new('RGB', (40, 30), 'red').save(png, 'PNG')
d = docx.Document(); d.add_heading('T', 1); png.seek(0); d.add_picture(png); out = io.BytesIO(); d.save(out)
out.seek(0); assert len(docx.Document(out).inline_shapes) == 1
b = openpyxl.Workbook(); b.active['A1'] = 1; b.save(io.BytesIO())
p = pptx.Presentation(); p.slides.add_slide(p.slide_layouts[0]); p.save(io.BytesIO())
"""
_CHARTS_CHECK = """
import io, os
os.environ['MPLCONFIGDIR'] = '/tmp'
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, numpy, pandas
pandas.DataFrame({'a': numpy.arange(3)}).plot(); out = io.BytesIO(); plt.savefig(out); assert out.tell() > 1000
"""
_PDF_CHECK = """
import io
from reportlab.pdfgen import canvas
from pypdf import PdfReader
out = io.BytesIO(); c = canvas.Canvas(out); c.drawString(72, 720, 'hello'); c.save()
out.seek(0); assert 'hello' in PdfReader(out).pages[0].extract_text()
"""

CATALOG: dict[str, Ability] = {a.key: a for a in (
    Ability("video", "Videos", "open videos", "a video tool (ffmpeg)", "Debian", 620, _VIDEO_CHECK, apt=("ffmpeg",),
            modules=("cv2", "av", "moviepy", "imageio", "imageio_ffmpeg", "ffmpeg", "decord"),
            usable="Videos: view_document looks at the picture at a moment (`at`), save_picture keeps it as a file. No script can open a video."),
    Ability("documents", "Word, Excel and PowerPoint files", "make Word, Excel or PowerPoint files",
            "a document tool (python-docx, openpyxl, python-pptx, Pillow)", "PyPI", 60, _DOCUMENTS_CHECK, lock="documents.txt",
            modules=("docx", "openpyxl", "pptx", "PIL", "lxml", "xlsxwriter"),
            usable="python-docx, openpyxl, python-pptx and Pillow are installed: use them for Word, Excel, PowerPoint and picture files."),
    Ability("charts", "Charts and larger calculations", "draw charts or work with large tables in a script",
            "a chart tool (matplotlib, pandas, numpy)", "PyPI", 230, _CHARTS_CHECK, lock="charts.txt",
            modules=("matplotlib", "pandas", "numpy"), usable="matplotlib, pandas and numpy are installed."),
    Ability("pdf", "PDF files", "make PDF files", "a PDF tool (reportlab, pypdf)", "PyPI", 40, _PDF_CHECK, lock="pdf.txt",
            modules=("reportlab", "pypdf", "PyPDF2"), usable="reportlab and pypdf are installed: use them to make and take apart PDF files."),
)}
STANDARD = ("video", "documents")         # a new installation has these from the start


def for_module(name: str) -> str | None:
    """The ability that brings a Python module a script could not import."""
    top = name.split(".")[0]
    return next((a.key for a in CATALOG.values() if top in a.modules), None)


def dockerfile(base: str, keys: list[str]) -> str:
    """The recipe of a sandbox image with these abilities. One layer each, in the order they were added."""
    lines = [f"FROM {base}", "LABEL asaw.abilities=true"]
    for key in keys:
        a = CATALOG[key]
        if a.apt:
            lines.append("RUN apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends " + " ".join(a.apt)
                         + " && rm -rf /var/lib/apt/lists/*")
        if a.lock:
            lines += [f"COPY {a.lock} /opt/asaw/{a.lock}",
                      f"RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore --no-deps --require-hashes --only-binary :all: -r /opt/asaw/{a.lock}"]
    return "\n".join(lines) + "\n"


def recipe_id(base: str, keys: list[str]) -> str:
    text = dockerfile(base, keys) + "".join(CATALOG[k].lock_text() for k in keys)
    return hashlib.sha256(text.encode()).hexdigest()[:12]
