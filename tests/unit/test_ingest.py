"""Reading documents of any kind: what each file is taken for, what is extracted, how it is read back.

Every test builds its files by hand in a throwaway job folder and runs the real parser code (as a
child process). Tests that need a program which may not be installed (poppler, LibreOffice, Docker)
skip themselves where it is missing.
"""
from __future__ import annotations

import json
import os
import shutil

import pytest

from asaw.ingest import index, pipeline, toolbox
from asaw.ingest.box import detect, names
from asaw.ingest.store import EXTRACTED, MANIFEST, DocumentSet, clean_meta
from asaw.sandbox.tools import ToolRunner

from . import samples

HAVE_PDF = bool(shutil.which("pdftotext") and shutil.which("pdfinfo"))
HAVE_OFFICE = bool(shutil.which("soffice"))


class Job:
    def __init__(self, root):
        self.data = root / "job" / "data"
        self.data.mkdir(parents=True)
        (root / "job" / "workspace").mkdir()
        self.root = root / "job"
        self.events: list[dict] = []
        self.summary: dict = {}

    def put(self, name: str, content: bytes | str) -> None:
        (self.data / name).write_bytes(content.encode() if isinstance(content, str) else content)

    def read(self) -> DocumentSet:
        self.summary = pipeline.prepare(self.data, self.events.append, lambda: False)
        docs = DocumentSet(self.data)
        index.build(docs)
        return docs

    def tools(self) -> ToolRunner:
        return ToolRunner(self.root / "workspace", self.data)

    def text(self, doc_id: str) -> str:
        """The whole text of a document, read the way an agent would: piece by piece until nothing follows."""
        tools, out, args = self.tools(), [], {"doc_id": doc_id, "max_chars": 2000}
        for _ in range(500):
            res = tools.execute("read_document", args)
            assert res["ok"], res["output"]
            out.append(res["output"])
            nxt = res["meta"].get("next")
            if not nxt:
                break
            args = {"doc_id": doc_id, "max_chars": 2000, **nxt}
        return "\n".join(out)


@pytest.fixture
def job(tmp_path):
    return Job(tmp_path)


# -- what a file is ----------------------------------------------------------------------
def test_the_content_decides_what_a_file_is_and_the_name_only_refines_it(tmp_path):
    def what(name: str, data: bytes) -> tuple[str, str]:
        path = tmp_path / "probe"
        path.write_bytes(data)
        found = detect.sniff(str(path), name, len(data), data[:65536])
        return found["kind"], found["format"]

    assert what("scan.txt", samples.pdf(["x"])) == ("pdf", "pdf")                      # named .txt, is a PDF
    assert what("report.bin", samples.docx(samples.p("x"))) == ("document", "docx")   # the ZIP is opened to see what it holds
    assert what("book.zip", samples.xlsx([("a", "")], [])) == ("spreadsheet", "xlsx")
    assert what("deck", samples.pptx([("t", ["b"], "")])) == ("presentation", "pptx")
    assert what("stuff.docx", samples.zipped({"a.txt": "x"})) == ("archive", "zip")     # named .docx, is a plain archive
    assert what("photo", samples.png()) == ("image", "png")
    assert what("a.tar.gz", samples.tar_gz({"a": b"x"})) == ("archive", "tar")
    assert what("old.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600) == ("document", "doc")
    assert what("x.rtf", b"{\\rtf1 hello}") == ("document", "rtf")
    assert what("main.py", b"print(1)\n") == ("code", "source")
    assert what("data.csv", b"a,b\n1,2\n") == ("text", "csv")
    assert what("notes", "žluťoučký kůň\n".encode("utf-8")) == ("text", "text")
    assert what("win.txt", "caf\u00e9 \u20ac5\n".encode("cp1252"))[0] == "text"
    assert what("wide.txt", "hello wide world, this is UTF-16 text without a mark\n".encode("utf-16-le") * 3) == ("text", "text")
    assert what("blob", os.urandom(4096))[0] == "binary"
    assert what("nb.ipynb", b'{"cells": []}') == ("notebook", "ipynb")
    assert what("empty.txt", b"") == ("text", "text")
    mismatch = detect.sniff(str(tmp_path / "probe"), "scan.txt", 9, b"%PDF-1.4\n")
    assert "named .txt" in mismatch["note"] and "PDF" in mismatch["note"]


def test_ids_made_from_folder_paths_are_usable_unique_and_never_leave_the_folder():
    assert names.flat_id("src/api/app.py") == "src__api__app.py"
    assert names.flat_id("Projects 2026/Q3 (final)/Budget v2.xlsx") == "Projects_2026__Q3_final__Budget_v2.xlsx"
    assert names.flat_id("../../etc/passwd") == "etc__passwd" and names.flat_id("/abs/x.txt") == "abs__x.txt"
    long_a, long_b = names.flat_id("a/" * 30 + "same_name.md"), names.flat_id("b/" * 30 + "same_name.md")
    assert long_a != long_b and len(long_a) <= 80 and long_a.endswith("same_name.md")          # a tag from the whole path keeps them apart
    for made in (long_a, names.flat_id("x/" + "n" * 200 + ".pdf"), names.clean_name("تقرير.pdf")):
        assert names._DOC_ID.match(made), made
    assert names.free_name({"a.txt", "a-2.txt"}, "a.txt") == "a-3.txt"
    assert names.skipped("repo/.git/config") == ".git" and names.skipped("repo/node_modules/x/i.js") == "node_modules"
    assert names.skipped("repo/.DS_Store") == ".DS_Store" and names.skipped("repo/src/.gitignore") is None
    assert names.tree_path("../x") is None and names.tree_path("a/b\x00c") is None and names.tree_path("a/ب/c.txt") == ["a", "ب", "c.txt"]


# -- what is extracted ---------------------------------------------------------------------
def test_a_word_file_keeps_its_headings_lists_tables_links_and_notes(job):
    body = (samples.p("Vendor review", "Heading1") + samples.p("Prepared by finance.") + samples.p("Findings", "Heading2")
            + samples.p("first point", num=(1, 0)) + samples.p("detail", num=(1, 1)) + samples.p("second point", num=(1, 0)) + samples.p("a bullet", num=(2, 0))
            + samples.p("Troisième", "Titre3")
            + samples.table([["Invoice", "Total"], ["INV-2207", "19,550.00"]])
            + '<w:p><w:hyperlink r:id="rId9"><w:r><w:t>rate card</w:t></w:r></w:hyperlink><w:r><w:t> applies</w:t></w:r>'
              '<w:r><w:footnoteReference w:id="2"/></w:r><w:del><w:r><w:delText>struck out</w:delText></w:r></w:del></w:p>')
    notes = f'<?xml version="1.0"?><w:footnotes {samples.W}><w:footnote w:id="2"><w:p><w:r><w:t>See contract C-88.</w:t></w:r></w:p></w:footnote></w:footnotes>'
    job.put("review.docx", samples.docx(body, {"word/footnotes.xml": notes}))
    docs = job.read()
    entry = docs.entry("review.docx")
    assert (entry["kind"], entry["status"], entry["label"]) == ("document", "read", "Word document")
    text = job.text("review.docx")
    assert "# Vendor review" in text and "## Findings" in text and "### Troisième" in text       # a heading style in another language
    assert "1. first point" in text and "  a. detail" in text and "2. second point" in text and "- a bullet" in text
    assert "| Invoice | Total |" in text and "| INV-2207 | 19,550.00 |" in text
    assert "rate card (https://example.org/rates) applies[^2]" in text and "[^2]: See contract C-88." in text
    assert "struck out" not in text                                                              # deleted text is not part of the document
    described = job.tools().execute("describe_document", {"doc_id": "review.docx"})["output"]
    assert "title: Quarterly review" in described and "author: S. Rahman" in described
    assert "Vendor review  [offset 0]" in described and "tables/table-1.csv" in described
    table = (job.data / EXTRACTED / "review.docx" / "tables" / "table-1.csv").read_text()
    assert table.splitlines() == ["Invoice,Total", 'INV-2207,"19,550.00"']


def test_a_workbook_gives_every_sheet_with_row_numbers_dates_and_a_csv_for_code(job):
    rows = ('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="D1" t="inlineStr"><is><t>Share</t></is></c></row>'
            '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2" s="1"><v>46253</v></c><c r="C2"><v>19550.5</v></c><c r="D2" s="2"><v>0.125</v></c></row>'
            '<row r="40"><c r="A40" t="b"><v>1</v></c><c r="B40"><f>SUM(C2:C2)</f><v>19550.5</v></c></row>')
    job.put("book.xlsx", samples.xlsx([("Invoices", rows), ("Hidden notes", '<row r="1"><c r="A1" t="s"><v>3</v></c></row>')],
                                      ["Invoice", "Date", "INV-2207", "internal"], hidden=(2,)))
    docs = job.read()
    entry = docs.entry("book.xlsx")
    assert (entry["kind"], entry["pages"], entry["paged"]) == ("spreadsheet", 2, True)
    first = job.tools().execute("read_document", {"doc_id": "book.xlsx", "page": 1})["output"]
    assert "[book.xlsx: Sheet 1: Invoices]" in first
    assert "row\tA\tB\tC\tD" in first and "1\tInvoice\tDate\t\tShare" in first               # an empty cell keeps its column
    assert "2\tINV-2207\t2026-08-19\t19550.5\t12.5%" in first                                  # a date and a percentage as the sheet shows them
    assert "rows 3 to 39 are empty" in first and "40\tTRUE\t19550.5" in first
    second = job.tools().execute("read_document", {"doc_id": "book.xlsx", "page": 2})["output"]
    assert "Sheet 2: Hidden notes (hidden)" in second and "internal" in second
    csv_file = (job.data / EXTRACTED / "book.xlsx" / "tables" / "sheet-1_Invoices.csv").read_text().splitlines()
    assert csv_file[0] == "Invoice,Date,,Share" and csv_file[1] == "INV-2207,2026-08-19,19550.5,12.5%"
    described = job.tools().execute("describe_document", {"doc_id": "book.xlsx"})["output"]
    assert "Sheets: 2" in described and "/data/_extracted/book.xlsx/tables/sheet-1_Invoices.csv" in described
    assert "1. Sheet 1: Invoices (3 rows, 4 columns)" in described
    assert any("formulas" in n for n in entry["notes"])


def test_slides_come_one_by_one_with_their_notes(job):
    job.put("deck.pptx", samples.pptx([("Throughput", ["Berth 4 handled 1,204 containers", "Up 9 percent"], "Mention the crane outage."), ("Costs", ["Crane hire"], "")]))
    job.read()
    one = job.tools().execute("read_document", {"doc_id": "deck.pptx", "page": 1, "max_chars": 200})
    assert "[deck.pptx: Slide 1: Throughput]" in one["output"] and "- Berth 4 handled 1,204 containers" in one["output"]
    assert "Speaker notes: Mention the crane outage." in one["output"]
    two = job.tools().execute("read_document", {"doc_id": "deck.pptx", "page": 2})
    assert "Slide 2: Costs" in two["output"] and "Throughput" not in two["output"] and two["meta"]["next"] is None


@pytest.mark.skipif(not HAVE_PDF, reason="poppler is not installed")
def test_a_pdf_is_read_page_by_page_and_pages_that_are_pictures_are_marked(job):
    job.put("contract.pdf", samples.pdf(["Contract C-88\nThe rate is AED 395.00 per hour.", None, "Signed in Dubai on 2026-08-19."]))
    job.put("disguised.txt", samples.pdf(["hidden in a text name"]))
    docs = job.read()
    entry = docs.entry("contract.pdf")
    assert (entry["kind"], entry["pages"], entry["status"], entry["look_count"]) == ("pdf", 3, "read", 1)
    assert docs.entry("disguised.txt")["kind"] == "pdf"
    parts = docs.parts("contract.pdf")["parts"]
    assert [p["n"] for p in parts] == [1, 2, 3] and [bool(p.get("empty")) for p in parts] == [False, True, False]
    assert (job.data / EXTRACTED / "contract.pdf" / "pages" / "p-0002.jpg").is_file()            # the picture of the page, ready for a model
    out = job.tools().execute("read_document", {"doc_id": "contract.pdf"})
    assert "[contract.pdf: Page 1 of 3]" in out["output"] and "AED 395.00 per hour" in out["output"]
    assert "Page 2 of 3]\n(a picture that could not be read: this job has no way to read pictures)" in out["output"]
    assert "Signed in Dubai" in out["output"] and out["meta"]["pages"] == [1, 2, 3]
    third = job.tools().execute("read_document", {"doc_id": "contract.pdf", "page": 3})
    assert "Signed in Dubai" in third["output"] and "C-88" not in third["output"]
    assert "no page 9" in job.tools().execute("read_document", {"doc_id": "contract.pdf", "page": 9})["output"]


@pytest.mark.skipif(not HAVE_OFFICE, reason="LibreOffice is not installed")
def test_old_office_formats_are_converted_and_then_read_like_the_new_ones(job):
    job.put("memo.rtf", r"{\rtf1\ansi {\fonttbl{\f0 Arial;}} Gate pass GP-90417 was issued.\par Second paragraph.\par}")
    docs = job.read()
    entry = docs.entry("memo.rtf")
    assert entry["status"] == "read" and "LibreOffice" in entry["engine"]
    assert "Gate pass GP-90417 was issued." in job.text("memo.rtf")
    assert not list((job.data / EXTRACTED / "memo.rtf").glob("converted.*"))                    # the converted copy is not kept


def test_text_of_any_encoding_code_with_its_outline_and_the_small_formats(job):
    job.put("latin.txt", "Café crème à 12 €\n".encode("cp1252"))
    job.put("wide.txt", ("Berth 4 — تقرير الرصيف\n" * 4).encode("utf-16"))
    job.put("planner.py", "import csv\n\n\nclass Planner:\n    def plan(self, moves):\n        return sorted(moves)\n\n\ndef overcharge(hours):\n    return hours * 30\n")
    job.put("README.md", "# Yard planner\n\n```\n# not a heading\n```\n\n## Usage\n\nRun it.\n")
    job.put("page.html", "<html><head><title>Gates</title><script>steal()</script></head><body><h1>Gate hours</h1><p>Opens at <a href='https://example.org/g'>06:00</a>.</p></body></html>")
    job.put("ledger.csv", "Invoice;Total\nINV-1;10\nINV-2;20\n")
    job.put("settings.json", json.dumps({"crane": {"rate": 395.0}, "berths": [1, 2]}))
    job.put("nb.ipynb", json.dumps({"cells": [{"cell_type": "markdown", "source": ["# Counts"]}, {"cell_type": "code", "source": "print(1204)", "outputs": [{"output_type": "stream", "text": ["1204\n"]}]}]}))
    job.put("blob.bin", bytes(range(256)) * 20)
    docs = job.read()
    assert "Café crème à 12 €" in job.text("latin.txt") and "Windows-1252" in docs.entry("latin.txt")["notes"][0]
    assert "تقرير الرصيف" in job.text("wide.txt")
    assert docs.entry("planner.py")["text"] == "@original"                                       # UTF-8 text is read from the file itself: no copy
    outline = [(o["label"], o["line"]) for o in docs.parts("planner.py")["outline"]]
    assert outline == [("class Planner", 4), ("def plan", 5), ("def overcharge", 9)]
    at = docs.parts("planner.py")["outline"][2]["offset"]
    jump = job.tools().execute("read_document", {"doc_id": "planner.py", "offset": at, "max_chars": 200})["output"]
    assert jump.split("\n")[1].startswith("def overcharge(hours):")                              # the outline's offset lands on the definition
    assert [o["label"] for o in docs.parts("README.md")["outline"]] == ["Yard planner", "Usage"]
    page = job.text("page.html")
    assert "# Gate hours" in page and "Opens at 06:00 (https://example.org/g)." in page and "steal" not in page
    described = job.tools().execute("describe_document", {"doc_id": "ledger.csv"})["output"]
    assert "separator semicolon" in described and "columns: Invoice, Total" in described
    assert '"crane": {"rate": "number"}' in job.tools().execute("describe_document", {"doc_id": "settings.json"})["output"]
    notebook = job.text("nb.ipynb")
    assert "# Counts" in notebook and "print(1204)" in notebook and "Output:\n1204" in notebook
    blob = docs.entry("blob.bin")
    assert blob["status"] == "stored" and "kept as it is" in blob["notes"][0]
    unreadable = job.tools().execute("read_document", {"doc_id": "blob.bin"})
    assert unreadable["ok"] and "no text that could be extracted" in unreadable["output"] and "/data/blob.bin" in unreadable["output"]
    assert job.summary["not_readable"] == 1 and job.summary["documents"] == 9


def test_archives_and_mail_are_unpacked_into_documents_without_trusting_the_paths_inside(job):
    inner = samples.zipped({"deep.txt": "nested content"})
    deeper = samples.zipped({"inner2.zip": samples.zipped({"too_deep.txt": "x"})})
    job.put("project.zip", samples.zipped({
        "project/src/app.py": "def main():\n    return 'harbour'\n", "project/docs/guide.md": "# Guide\n\nThe word is PELICAN.\n",
        "project/.git/config": "[core]", "project/node_modules/x/i.js": "x", "project/.DS_Store": "junk",
        "../../escape.txt": "outside?", "/etc/absolute.txt": "abs", "project/inner.zip": inner, "project/deeper.zip": deeper}))
    job.put("logs.tar.gz", samples.tar_gz({"logs/app.log": b"gate 4 opened\n", "logs/err.log": b"crane overload\n"}, links={"logs/passwd": "/etc/passwd"}))
    mail = ("From: dispatch@example.org\nTo: finance@example.org\nSubject: Gate pass\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=XX\n\n"
            "--XX\nContent-Type: text/plain\n\nLedger attached.\n--XX\nContent-Type: text/csv\nContent-Disposition: attachment; filename=\"ledger 1.csv\"\n\nInvoice,Total\nINV-9,5\n--XX--\n")
    job.put("message.eml", mail)
    docs = job.read()
    ids = set(docs.ids())
    assert {"project__src__app.py", "project__docs__guide.md", "project__inner.zip", "project_inner__deep.txt", "logs__app.log", "logs__err.log",
            "message__ledger_1.csv"} <= ids
    assert not any("escape" in i or "passwd" in i or ".git" in i or "node_modules" in i or "too_deep" in i for i in ids)
    assert not (job.root.parent / "escape.txt").exists() and not (job.data.parent / "escape.txt").exists()
    assert "project__etc__absolute.txt" in ids and (job.data / "project__etc__absolute.txt").read_text() == "abs"   # an absolute path is taken as a relative one
    guide = docs.entry("project__docs__guide.md")
    assert guide["member_of"] == "project.zip" and guide["original"] == "project.zip/project/docs/guide.md" and guide["sha256"]
    assert (job.data / "project__docs__guide.md").read_text().startswith("# Guide")              # a document like any other, in the job's folder
    assert (job.data / "_tree" / "project" / "docs" / "guide.md").samefile(job.data / "project__docs__guide.md")   # and in its folder tree, for code
    notes = " ".join(docs.entry("project.zip")["notes"])
    assert "1 file under .git" in notes and "1 file under node_modules" in notes and "1 .DS_Store file" in notes and "unusable path" in notes
    assert "links and special files" in " ".join(docs.entry("logs.tar.gz")["notes"])
    assert "not unpacked" in " ".join(docs.entry("project_deeper__inner2.zip")["notes"])           # an archive in an archive in an archive stays shut
    assert "Ledger attached." in job.text("message.eml") and "ledger 1.csv" in job.text("message.eml")
    assert job.summary["from_archives"] == len([i for i in ids if docs.entry(i).get("member_of")])
    listing = job.tools().execute("list_documents", {"contains": "guide"})["output"]
    assert "project__docs__guide.md" in listing and "(was: project.zip/project/docs/guide.md)" in listing


def test_an_archive_that_unpacks_to_far_more_than_allowed_is_stopped(job, monkeypatch):
    from asaw.config import settings
    settings().data.setdefault("ingest", {})["archives"] = {"max_unpacked_gb": 0.002, "max_files": 3, "depth": 2}     # 2 MB, 3 files
    try:
        job.put("bomb.zip", samples.zipped({"zeros.bin": b"\x00" * (8 << 20)}))                  # 8 kB packed, 8 MB unpacked
        job.put("many.zip", samples.zipped({f"f{i}.txt": "x" for i in range(10)}))
        docs = job.read()
        assert "unpacking stopped" in " ".join(docs.entry("bomb.zip")["notes"]) and "bomb__zeros.bin" not in docs.ids()
        assert "more than 3 files" in " ".join(docs.entry("many.zip")["notes"])
        assert len([i for i in docs.ids() if i.startswith("many__")]) == 3
        assert sum(f.stat().st_size for f in job.data.rglob("*") if f.is_file()) < (3 << 20)
    finally:
        settings().data["ingest"].pop("archives")


def test_office_xml_that_declares_a_document_type_is_refused_before_it_is_parsed(job):
    bomb = '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
    job.put("entities.docx", samples.docx(samples.p("&lol2;"), prolog=bomb))
    job.put("fine.docx", samples.docx(samples.p("an ordinary paragraph")))
    docs = job.read()
    entry = docs.entry("entities.docx")
    assert entry["status"] == "stored" and "document type" in entry["notes"][0]
    assert docs.entry("fine.docx")["status"] == "read"                                           # one bad file costs only itself


def test_a_reader_that_crashes_or_hangs_costs_one_document(job, monkeypatch):
    from asaw.config import settings
    job.put("broken.xlsx", samples.zipped({"[Content_Types].xml": samples.TYPES, "xl/workbook.xml": "<workbook><unclosed>"}))
    job.put("truncated.docx", samples.docx(samples.p("x" * 5000))[:900])
    job.put("good.txt", "still read\n")
    docs = job.read()
    assert docs.entry("good.txt")["status"] == "read"
    for name in ("broken.xlsx", "truncated.docx"):
        assert docs.entry(name)["status"] == "stored" and docs.entry(name)["notes"], name
    assert job.tools().execute("read_document", {"doc_id": "broken.xlsx"})["ok"]


# -- large files -------------------------------------------------------------------------
def test_a_large_text_file_is_indexed_and_read_in_pieces_without_being_copied(job):
    line = "2026-08-19T09:%02d:%02d INFO gate=%d moved container MSKU%07d\n"
    with open(job.data / "big.log", "w") as fh:
        for i in range(400_000):                                                               # about 24 MB
            fh.write(line % (i // 60 % 60, i % 60, i % 4, i))
        fh.write("2026-08-19T23:59:59 ERROR crane 3 overload near berth NEEDLE-7731\n")
    size = (job.data / "big.log").stat().st_size
    docs = job.read()
    entry = docs.entry("big.log")
    assert entry["text"] == "@original" and entry["text_bytes"] == size and entry["lines"] == 400_001
    assert not (job.data / EXTRACTED / "big.log" / "text.md").exists()                           # the file is its own text
    found = job.tools().execute("search_documents", {"query": "NEEDLE-7731"})
    assert "big.log (offset=" in found["output"] and "crane 3 overload" in found["output"]
    offset = int(found["output"].split("offset=")[1].split(")")[0])
    assert size - 400 < offset < size                                                           # the hit points near the end of the file
    around = job.tools().execute("read_document", {"doc_id": "big.log", "offset": offset, "max_chars": 300})
    assert "NEEDLE-7731" in around["output"] and around["meta"]["truncated"] is False
    middle = job.tools().execute("read_document", {"doc_id": "big.log", "offset": size // 2, "max_chars": 500})
    assert middle["meta"]["truncated"] and middle["meta"]["next"]["offset"] > size // 2 and "moved container" in middle["output"]
    assert job.tools().execute("search_documents", {"query": "MSKU0123456"})["meta"]["hits"] == 1


def test_reading_in_pieces_gives_back_exactly_the_text(job):
    text = "".join(f"Zeile {i}: žluťoučký kůň úpěl ďábelské ódy — 価格 {i * 7}\n" for i in range(900))
    job.put("mixed.txt", text)
    job.read()
    tools, got, offset = job.tools(), [], 0
    for _ in range(200):
        res = tools.execute("read_document", {"doc_id": "mixed.txt", "offset": offset, "max_chars": 777})
        body = res["output"].split("]\n", 1)[1].split("\n[more follows")[0]
        got.append(body)
        if not res["meta"]["next"]:
            break
        offset = res["meta"]["next"]["offset"]
    assert "".join(got) == text                                                                 # no character lost or doubled at a cut


# -- search ---------------------------------------------------------------------------------
def test_search_finds_words_phrases_numbers_and_codes_across_documents(job):
    job.put("a.txt", "The overcharge on INV-2207 is AED 1,380.00 before VAT.\n" + "filler line\n" * 400 + "Final remark about pallets.\n")
    job.put("b.md", "# Notes\n\nCrane hire was billed at 425.00 per hour instead of 395.00.\n")
    job.put("c.csv", "Invoice,Total\nINV-2207,19550.00\nINV-2208,960.00\n")
    job.read()
    tools = job.tools()

    def hits(query, **more):
        out = tools.execute("search_documents", {"query": query, **more})
        return out["output"], out["meta"]

    text, meta = hits("INV-2207")
    assert "a.txt" in text and "c.csv" in text and meta["mode"] == "all words"
    assert "a.txt" in hits("1,380.00")[0] and "b.md" not in hits("1,380.00")[0]
    assert "b.md" in hits('"per hour"')[0] and hits('"hour per"')[1]["hits"] == 0                # a quoted phrase keeps its order
    assert hits("overcharge zebra")[1]["mode"] == "any word"                                     # nothing has both: fall back to either
    assert hits("INV-2207", doc_id="c.csv")[1]["hits"] == 1
    assert "Nothing matches" in hits("nonexistentword")[0]
    assert hits("pallets")[0].count("a.txt") == 1
    denied = tools.execute("search_documents", {"query": "x", "doc_id": "../etc/passwd"})
    assert not denied["ok"] and "invalid document id" in denied["output"]


# -- what the sandbox wrote is not trusted --------------------------------------------------
def test_values_and_files_written_by_the_sandbox_are_checked_before_use(job):
    job.put("a.txt", "plain\n")
    docs = job.read()
    hostile = {"id": "something-else", "kind": "nonsense", "status": "great", "bytes": -5, "chars": "many", "pages": 10 ** 30, "text": "../../etc/passwd",
               "label": "x" * 5000, "notes": ["n" * 5000] * 500, "metadata": {"a": {"b": {"c": {"d": {"e": "too deep"}}}}},
               "tables": [{"file": "../../../etc/passwd"}, {"file": "tables/ok.csv", "rows": "x"}], "look": {"pages": ["1", 2, -3, True], "count": "x"}}
    meta = clean_meta(hostile, "a.txt")
    assert meta["id"] == "a.txt" and meta["kind"] == "binary" and meta["status"] == "stored" and meta["text"] == ""
    assert meta["bytes"] == 0 and meta["chars"] == 0 and meta["pages"] == 0 and len(meta["label"]) <= 80
    assert len(meta["notes"]) == 24 and all(len(n) <= 400 for n in meta["notes"])
    assert meta["tables"] == [{"file": "tables/ok.csv", "label": "", "rows": 0, "columns": 0}] and meta["look"]["pages"] == [2]
    assert "e" not in json.dumps(meta["metadata"])                                               # cut at a fixed depth
    # a link left where a file should be is never followed
    secret = job.root / "secret.txt"
    secret.write_text("must not be read")
    folder = job.data / EXTRACTED / "a.txt"
    (folder / "text.md").symlink_to(secret)
    manifest = json.loads((job.data / EXTRACTED / MANIFEST).read_text())
    manifest["documents"]["a.txt"].update(text="text.md", text_bytes=16, chars=16)
    (job.data / EXTRACTED / MANIFEST).write_text(json.dumps(manifest))
    docs.reload()
    out = job.tools().execute("read_document", {"doc_id": "a.txt"})
    assert "must not be read" not in out["output"]
    (folder / "ocr").symlink_to(job.root)
    assert docs.overlay("a.txt", 1) is None and docs.read_pages("a.txt") == []
    docs.write_overlay("a.txt", 1, "text")                                                       # refuses quietly: nothing lands outside
    assert not (job.root / "p-0001.md").exists()


def test_what_a_sandbox_unpacked_is_taken_only_as_plain_files_under_ids_made_here(job, monkeypatch):
    job.put("bundle.zip", samples.zipped({"docs/a.txt": "first", "docs/b.txt": "second"}))
    real_run = toolbox.run

    def run_and_plant(command, request, in_dir, out_dir, timeout, **more):
        res = real_run(command, request, in_dir, out_dir, timeout, **more)
        folder = out_dir / "bundle.zip" if out_dir is not None else None
        if command == "ingest" and folder is not None and (folder / "members").is_dir():          # as a compromised parser might
            (folder / "members" / "000002").unlink()
            (folder / "members" / "000002").symlink_to("/etc/passwd")
            (folder / "members.json").write_text(json.dumps({"members": [
                {"n": 1, "path": "docs/a.txt", "bytes": 5}, {"n": 2, "path": "docs/b.txt", "bytes": 6},
                {"n": 3, "path": "nothing/there.txt", "bytes": 1}, {"n": "4", "path": "x"}, {"n": -1, "path": "y"},
                {"n": 1, "path": "../../../outside.txt", "bytes": 5}, {"path": "no number"}, "not an entry"]}))
        return res

    monkeypatch.setattr(toolbox, "run", run_and_plant)
    docs = job.read()
    assert sorted(docs.ids()) == ["bundle.zip", "bundle__docs__a.txt"]                           # the link was not taken, nor what was not there
    assert (job.data / "bundle__docs__a.txt").read_text() == "first" and not (job.data / "bundle__docs__a.txt").is_symlink()
    assert sorted(p.name for p in job.data.iterdir()) == [EXTRACTED, "_tree", "bundle.zip", "bundle__docs__a.txt"]
    assert not (job.root / "outside.txt").exists() and not (job.data.parent / "outside.txt").exists()
    assert not (job.data / EXTRACTED / "bundle.zip" / "members").exists()                        # what was not taken is not kept


def test_a_sandbox_gets_a_folder_of_its_own_and_never_a_link_to_write_into(job, monkeypatch):
    job.put("a.docx", samples.docx(samples.p("first document")))
    job.put("b.docx", samples.docx(samples.p("second document")))
    job.put("c.txt", "plain text\n")
    job.put("d.txt", "more plain text\n")
    real_run, seen = toolbox.run, []
    outside = job.root / "outside"
    outside.mkdir()

    def spy(command, request, in_dir, out_dir, timeout, **more):
        res = real_run(command, request, in_dir, out_dir, timeout, **more)
        seen.append((command, sorted(d["id"] for d in (request or {}).get("docs") or []), out_dir))
        if command == "ingest" and request["docs"][0]["id"] == "b.docx":                         # this one's parser swaps its folder for a link
            shutil.rmtree(out_dir / "b.docx")
            (out_dir / "b.docx").symlink_to(outside)
        return res

    monkeypatch.setattr(toolbox, "run", spy)
    docs = job.read()
    looked = [c for c in seen if c[0] == "classify"]
    together = [c for c in seen if c[0] == "ingest" and len(c[1]) > 1]
    alone = [c for c in seen if c[0] == "ingest" and len(c[1]) == 1]
    assert len(looked) == 1 and looked[0][2] is None                                             # looking at first bytes needs nowhere to write
    assert [c[1] for c in together] == [["c.txt", "d.txt"]]                                      # files that need no parser share a sandbox
    assert sorted(c[1][0] for c in alone) == ["a.docx", "b.docx"]                                # every other file has one of its own
    folders = [c[2] for c in together + alone]
    assert len(set(folders)) == 3 and all(f.parent.name == ".box" and f.parent.parent.name == EXTRACTED for f in folders)
    assert not (job.data / EXTRACTED / ".box").exists()                                          # and nothing of them is left afterwards
    assert docs.entry("a.docx")["status"] == "read" and "first document" in job.text("a.docx")
    assert docs.entry("b.docx")["status"] == "stored" and list(outside.iterdir()) == []          # a link is not taken over as a document's folder
    assert not (job.data / EXTRACTED / "b.docx").is_symlink()
    monkeypatch.setattr(toolbox, "run", real_run)
    link = job.root / "link"
    link.symlink_to(outside)
    with pytest.raises(toolbox.ToolboxError):
        toolbox.run("probe", None, job.data, link, timeout=30)
    assert list(outside.iterdir()) == []


def test_the_request_reaches_the_sandbox_on_its_input_and_never_through_a_file_it_could_replace(job, tmp_path):
    job.put("a.docx", samples.docx(samples.p("a paragraph")))
    job.read()
    assert not [p for p in job.data.rglob("*") if p.name == ".request.json"]
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    (job.data / EXTRACTED / "a.docx" / ".request.json").symlink_to(victim)                       # left behind by a parser that was taken over
    res = toolbox.run("render", {"file": toolbox.BoxPath("in", "a.docx"), "kind": "text", "format": "text", "out": toolbox.BoxPath("out"), "pages": [1]},
                      job.data, job.data / EXTRACTED / "a.docx", timeout=60)
    assert "cannot be shown as a picture" in res["lines"][-1]["error"] and victim.read_text() == "untouched"


def test_what_a_sandbox_prints_is_bounded(job, tmp_path, monkeypatch):
    noisy = tmp_path / "noisy"
    noisy.mkdir()
    (noisy / "main.py").write_text("import sys\nsys.stdout.write('x' * (3 << 20) + '\\n')\n"
                                   "print('{\"kept\": 1}')\nsys.stdout.write('[' * 200000 + '\\n')\nprint('{\"kept\": 2}')\n")
    monkeypatch.setattr(toolbox, "BOX_DIR", noisy)
    res = toolbox.run("probe", None, None, None, timeout=60)
    assert res["lines"] == [{"kept": 1}, {"kept": 2}]                                            # a line without end and a line nested without end are dropped
    (noisy / "main.py").write_text("import json\nwhile True:\n    print(json.dumps({'event': 'doc', 'id': 'x'}), flush=True)\n")
    with pytest.raises(toolbox.ToolboxError, match="far more than"):
        toolbox.run("probe", None, None, None, timeout=60, max_lines=50)


def test_a_sandbox_is_stopped_when_the_disk_runs_full(job, tmp_path, monkeypatch):
    slow = tmp_path / "slow"
    slow.mkdir()
    (slow / "main.py").write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(toolbox, "BOX_DIR", slow)
    with pytest.raises(toolbox.ToolboxError, match="disk was running full"):
        toolbox.run("probe", None, None, tmp_path / "out", timeout=60, min_free_bytes=1 << 62)     # more than any disk has


# -- the cache ----------------------------------------------------------------------------
def test_a_file_a_parser_read_before_is_not_parsed_again(job, tmp_path, monkeypatch):
    job.put("review.docx", samples.docx(samples.p("Vendor review", "Heading1") + samples.p("The word is PELICAN.")))
    job.put("notes.txt", "plain notes\n")
    job.put("damaged.docx", samples.docx(samples.p("x" * 5000))[:900])
    docs = job.read()
    pipeline.keep(docs)
    kept = [p.name for p in (tmp_path / "var" / "ingest-cache").glob("*/*")]
    assert len(kept) == 1 and kept[0].endswith("-docx-v%d" % pipeline.PIPELINE_VERSION)           # not the text file, not the file nothing could read
    older = tmp_path / "var" / "ingest-cache" / "ab" / ("ab" * 32 + "-pdf-v%d" % (pipeline.PIPELINE_VERSION - 1))
    older.mkdir(parents=True)
    (older / "meta.json").write_text("{}")
    pipeline._pruned_at = float("-inf")
    pipeline.Cache().prune()                                                                     # what an earlier version of the readers kept is of no use
    assert not older.exists() and [p.name for p in (tmp_path / "var" / "ingest-cache").glob("*/*")] == kept
    again = Job(tmp_path / "second")
    again.put("renamed.docx", (job.data / "review.docx").read_bytes())                           # the same bytes under another name
    again.put("notes.txt", "plain notes\n")
    real_run, parsed = toolbox.run, []

    def spy(command, request, in_dir, out_dir, timeout, **more):
        if command == "ingest":
            parsed.extend(d["id"] for d in request["docs"])
        return real_run(command, request, in_dir, out_dir, timeout, **more)

    monkeypatch.setattr(toolbox, "run", spy)
    docs2 = again.read()
    assert parsed == ["notes.txt"] and again.summary["reused"] == 1                              # the Word file was not given to a parser again
    assert docs2.entry("renamed.docx")["id"] == "renamed.docx" and "The word is PELICAN." in again.text("renamed.docx")
    assert "renamed.docx" in again.tools().execute("search_documents", {"query": "PELICAN"})["output"]
    # the same bytes under another kind of name are looked at afresh: the name is part of what a file is taken for
    third = Job(tmp_path / "third")
    third.put("renamed.bin", (job.data / "review.docx").read_bytes())
    parsed.clear()
    third.read()
    assert parsed == ["renamed.bin"] and third.summary["reused"] == 0


# -- a folder that was never read by the parsers behaves as before ------------------------------
def test_a_plain_folder_without_a_manifest_is_read_as_text_files(tmp_path):
    data, ws = tmp_path / "data", tmp_path / "ws"
    data.mkdir()
    ws.mkdir()
    (data / "ledger.csv").write_text("a,b\n1,2\n")
    (data / ".hidden").write_text("no")
    tools = ToolRunner(ws, data)
    assert tools.execute("list_documents", {})["output"] == "ledger.csv\t8 bytes"
    read = tools.execute("read_document", {"doc_id": "ledger.csv"})
    assert read["output"] == "a,b\n1,2\n" and read["meta"]["chars"] == 8 and read["meta"]["truncated"] is False
    assert "ledger.csv" in tools.execute("search_documents", {"query": "a,b"})["output"]
    assert "no pages to look at" in tools.execute("view_document", {"doc_id": "ledger.csv", "question": "what is it?"})["output"]


def test_what_is_installed_is_asked_even_on_a_machine_that_started_a_moment_ago(monkeypatch):
    """time.monotonic() counts from the machine's start. Just after a restart an empty cache must not look recent."""
    import types
    clock = [30.0]                                                                               # the machine started 30 s ago
    fake_time = types.SimpleNamespace(monotonic=lambda: clock[0])
    asked = []
    monkeypatch.setattr(toolbox, "time", fake_time)
    monkeypatch.setattr(toolbox, "run", lambda *a, **k: asked.append(a[0]) or {"lines": [{"pdf": "pdftotext 24.02"}], "mode": "process"})
    toolbox._probe_cache.clear()
    assert toolbox.probe()["pdf"] == "pdftotext 24.02" and asked == ["probe"]
    clock[0] = 300.0
    assert toolbox.probe()["pdf"] == "pdftotext 24.02" and asked == ["probe"]                    # kept for ten minutes
    clock[0] = 30.0 + 601
    toolbox.probe()
    assert asked == ["probe", "probe"]                                                           # then asked again


# -- the container ----------------------------------------------------------------------------
def test_in_the_container_the_parsers_have_no_network_and_see_nothing_of_this_machine(job, monkeypatch, tmp_path):
    from asaw.sandbox.runner import SandboxRunner
    monkeypatch.undo()                                                                           # this test wants the real choice of isolation
    toolbox._probe_cache.clear()
    if not (shutil.which("docker") and SandboxRunner().available()):
        pytest.skip("Docker or the sandbox image is not available")
    assert toolbox.isolation() == "container"
    probe = toolbox.probe(refresh=True)
    assert probe["isolation"] == "container" and probe.get("python")
    job.put("notes.txt", "read inside the container\n")
    job.put("review.docx", samples.docx(samples.p("Heading", "Heading1") + samples.p("body text")))
    docs = job.read()
    assert job.summary["isolation"] == "container" and docs.entry("review.docx")["status"] == "read"
    assert "body text" in job.text("review.docx")
    # the same container, asked what it can reach
    spy = tmp_path / "spy"
    spy.mkdir()
    (spy / "main.py").write_text(
        "import json, os, socket\nr = {}\n"
        "try:\n    socket.create_connection(('1.1.1.1', 53), timeout=3); r['network'] = 'REACHABLE'\nexcept Exception as e:\n    r['network'] = 'blocked'\n"
        "r['home'] = sorted(os.listdir('/home')) if os.path.isdir('/home') else []\n"
        "r['docker'] = os.path.exists('/var/run/docker.sock')\n"
        "try:\n    open('/usr/_probe', 'w'); r['usr'] = 'WRITABLE'\nexcept Exception:\n    r['usr'] = 'read-only'\n"
        "try:\n    open('/in/_probe', 'w'); r['in'] = 'WRITABLE'\nexcept Exception:\n    r['in'] = 'read-only'\n"
        "r['uid'] = os.getuid()\nprint(json.dumps(r))\n")
    monkeypatch.setattr(toolbox, "BOX_DIR", spy)
    out = tmp_path / "spy-out"
    seen = toolbox.run("probe", None, job.data, out, timeout=60)["lines"][-1]
    assert seen == {"network": "blocked", "home": [], "docker": False, "usr": "read-only", "in": "read-only", "uid": os.getuid()}


def test_a_start_of_the_api_stops_this_copys_parser_containers_and_no_others(monkeypatch, tmp_path):
    import subprocess
    import threading
    import time
    from asaw.sandbox.runner import SandboxRunner
    if not (shutil.which("docker") and SandboxRunner().available()):
        pytest.skip("Docker or the sandbox image is not available")
    monkeypatch.setattr(toolbox, "isolation", lambda: "container")
    hang = tmp_path / "hang"
    hang.mkdir()
    (hang / "main.py").write_text("import time\ntime.sleep(120)\n")                             # a parser that a restart cut off from its job
    monkeypatch.setattr(toolbox, "BOX_DIR", hang)
    ended: list = []

    def parse() -> None:
        try:
            ended.append(toolbox.run("probe", None, None, None, timeout=100)["code"])
        except toolbox.ToolboxError as exc:
            ended.append(str(exc))

    label = toolbox._home_label()                                                              # of this test's own jobs folder
    assert label.startswith("asaw.home=") and label == toolbox._home_label()

    def mine() -> set:
        found = subprocess.run(["docker", "ps", "-q", "--filter", "label=asaw.ingest=true", "--filter", "label=" + label], capture_output=True, text=True)
        return set(found.stdout.split())

    assert mine() == set()
    thread = threading.Thread(target=parse, daemon=True)
    thread.start()
    until = time.monotonic() + 40
    while time.monotonic() < until and not mine():
        time.sleep(0.2)
    started = mine()
    assert len(started) == 1
    try:
        monkeypatch.setattr(toolbox, "_home_label", lambda: "asaw.home=0123456789abcdef")      # as another copy of the system would ask
        assert toolbox.leftover_containers() == [] and mine() == started                       # it leaves this one alone
        monkeypatch.setattr(toolbox, "_home_label", lambda: label)
        assert set(toolbox.leftover_containers()) == started
        thread.join(40)
        assert not thread.is_alive() and ended and ended[0] != 0 and mine() == set()
    finally:
        for left in mine():
            subprocess.run(["docker", "kill", left], capture_output=True)


# -- found by an independent review of this code ---------------------------------------------
def test_a_text_file_made_to_stall_the_type_check_is_judged_at_once():
    import time
    head = b"<!--x-->" * 500                                                                    # a pattern for "any number of comments" would not return
    began = time.monotonic()
    what = detect.sniff("/nonexistent", "notes.txt", len(head), head, deep=False)
    assert what["kind"] == "text" and time.monotonic() - began < 0.5
    drawing = b'<?xml version="1.0"?>\n<!-- made by a tool -->\n<!DOCTYPE svg PUBLIC "a" "b">\n<svg xmlns="x"></svg>'
    assert detect.sniff("/nonexistent", "drawing", len(drawing), drawing, deep=False)["format"] == "svg"
    assert detect.sniff("/nonexistent", "page", 20, b"<html><svg></svg>", deep=False)["format"] == "html"


def test_tool_results_fit_the_limit_and_always_say_how_to_continue(job):
    import re
    text = "".join(f"line {i:06d} about pallets and berths in the yard\n" for i in range(4000))    # about 190 kB
    rows = "".join(f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>item {i}</t></is></c><c r="B{i}"><v>{i * 3}</v></c></row>' for i in range(1, 2501))
    job.put("long.txt", text)
    job.put("big.xlsx", samples.xlsx([("Rows", rows)], []))
    job.read()
    tools, limit = job.tools(), 12000                                                           # budgets.max_tool_output_chars: results are cut there
    got, args = [], {"doc_id": "long.txt"}
    for _ in range(200):
        res = tools.execute("read_document", args)                                              # the size an agent gets when it names none
        out, nxt = res["output"], res["meta"]["next"]
        assert len(out) <= limit
        body = out.split("]\n", 1)[1]
        if nxt:
            assert f"[more follows: read_document with offset={nxt['offset']}" in out             # the way on is inside what the model receives
            body = body.rsplit("\n[more follows", 1)[0]
            assert body.endswith("\n")                                                          # and a piece ends with a whole line
        got.append(body)
        if not nxt:
            break
        args = {"doc_id": "long.txt", **nxt}
    assert "".join(got) == text and len(got) > 10
    seen, args = [], {"doc_id": "big.xlsx"}
    for _ in range(200):
        res = tools.execute("read_document", args)
        out, nxt = res["output"], res["meta"]["next"]
        assert len(out) <= limit
        seen += [line for line in out.splitlines() if re.match(r"^\d+\titem \d+\t\d+$", line)]
        if not nxt:
            break
        assert f"page={nxt['page']}, offset={nxt['offset']}]" in out
        args = {"doc_id": "big.xlsx", **nxt}
    assert len(seen) == 2500 and seen[0] == "1\titem 1\t3" and seen[-1] == "2500\titem 2500\t7500"   # every row once, none cut in two
    for i in range(300):
        job.put(f"file_number_{i:03d}_with_a_rather_long_name_for_a_listing.txt", "x\n")
    job2 = job
    docs = job2.read()
    tools, listed, offset = job2.tools(), 0, 0
    for _ in range(20):
        res = tools.execute("list_documents", {"offset": offset})
        assert len(res["output"]) <= limit
        listed += res["meta"]["shown"]
        if offset + res["meta"]["shown"] >= res["meta"]["matching"]:
            break
        assert f"offset={offset + res['meta']['shown']}" in res["output"]
        offset += res["meta"]["shown"]
    assert listed == len(docs.ids()) == 302
    assert len(tools.execute("describe_document", {"doc_id": "big.xlsx"})["output"]) <= limit


def test_reading_goes_on_past_a_missing_number_and_stays_small_where_nothing_can_be_read(job):
    row = '<row r="1"><c r="A1" t="inlineStr"><is><t>{}</t></is></c></row>'
    job.put("book.xlsx", samples.xlsx([("First", row.format("alpha")), ("Chart", row.format("never shown")), ("Third", row.format("omega"))], []))
    job.put("scan.png", samples.png())
    job.read()
    parts_file = job.data / EXTRACTED / "book.xlsx" / "parts.json"                               # as for a workbook whose second sheet is a chart
    parts = json.loads(parts_file.read_text())
    parts["parts"] = [p for p in parts["parts"] if p["n"] != 2]
    parts_file.write_text(json.dumps(parts))
    pages = {"parts": [{"kind": "page", "n": n, "label": f"Page {n}", "start": 0, "end": 0, "empty": True} for n in range(1, 3001)], "outline": []}
    (job.data / EXTRACTED / "scan.png" / "parts.json").write_text(json.dumps(pages))           # a scan of 3,000 pages, and nothing here can read pictures
    tools = job.tools()
    whole = tools.execute("read_document", {"doc_id": "book.xlsx"})
    assert "alpha" in whole["output"] and "omega" in whole["output"] and whole["meta"]["pages"] == [1, 3] and whole["meta"]["next"] is None
    assert "there is no sheet 2" in tools.execute("read_document", {"doc_id": "book.xlsx", "page": 2})["output"]
    scan = tools.execute("read_document", {"doc_id": "scan.png"})
    assert len(scan["output"]) <= 12000 and scan["meta"]["next"] == {"page": len(scan["meta"]["pages"]) + 1} and 20 < len(scan["meta"]["pages"]) < 200


def test_names_in_another_encoding_inside_an_archive_do_not_fail_the_job(job):
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT, encoding="latin-1") as tar:
        data = b"plat du jour\n"
        info = tarfile.TarInfo("caf\xe9/men\xfc.txt")                                           # stored as Latin-1 bytes: not valid UTF-8
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    job.put("menu.tar", buf.getvalue())
    docs = job.read()
    members = [i for i in docs.ids() if i != "menu.tar"]
    assert len(members) == 1 and docs.entry(members[0])["status"] == "read" and "plat du jour" in job.text(members[0])
    json.dumps(docs.manifest, ensure_ascii=False).encode("utf-8")                               # everything in the manifest can be written and sent
    listing = job.tools().execute("list_documents", {})["output"]
    listing.encode("utf-8")
    assert "menu.tar/caf" in listing


def test_readers_keep_order_numbers_and_structure_as_the_files_have_them(job):
    job.put("deck.pptx", samples.pptx([("Stored first", ["a"], ""), ("Stored second", ["b"], "")], order=[2, 1]))
    cells = ('<row r="1"><c r="A1"><v>1e400</v></c><c r="B1"><v>NaN</v></c><c r="C1" s="3"><v>1.5</v></c><c r="D1" s="1"><v>1e400</v></c><c r="E1"><v>42</v></c></row>'
             '<row r="2"><c r="A2"><v>0.1</v></c></row>')
    job.put("odd.xlsx", samples.xlsx([("Odd", cells)], []))
    body = (samples.p("Scope", "Heading1", num=(3, 0)) + samples.p("Limits", "Heading2", num=(3, 1)) + samples.p("Terms", "Heading1", num=(3, 0))
            + samples.p("Payment", "Heading2", num=(3, 1)) + samples.p("deep item", num=(1, 9)))
    job.put("numbered.docx", samples.docx(body))
    job.put("page.html", "<table><tr><th>Gate</th><th>Detail</th></tr><tr><td>2</td><td>before <table><tr><td>a</td><td>b</td></tr></table> after</td></tr>"
                         "<tr><td>3</td><td>plain</td></tr></table>")
    inner = "From: a@example.org\nSubject: The attached one\n\nInner body with GP-90417.\n"
    job.put("outer.eml", "From: b@example.org\nSubject: Fwd\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=XX\n\n--XX\nContent-Type: text/plain\n\nSee attached.\n"
                         "--XX\nContent-Type: message/rfc822\nContent-Disposition: attachment\n\n" + inner + "--XX--\n")
    packed = bytearray(samples.zipped({"good.txt": "kept\n", "broken.txt": "z" * 5000 + "y" * 5000}))
    at = bytes(packed).index(b"broken.txt") + len("broken.txt") + 4
    packed[at:at + 6] = b"\xff\xff\xff\xff\xff\xff"                                             # damage inside the second member's packed data
    job.put("half.zip", bytes(packed))
    docs = job.read()
    slides = job.tools().execute("read_document", {"doc_id": "deck.pptx"})["output"]
    assert slides.index("Stored second") < slides.index("Stored first")                         # the order of the presentation, not of its files
    assert "Slide 1: Stored second" in slides
    odd = job.tools().execute("read_document", {"doc_id": "odd.xlsx"})["output"]
    assert "1\t1e400\tNaN\t36:00:00\t1e400\t42" in odd and "2\t0.1" in odd                       # odd numbers as written, hours past 24 as hours
    numbered = job.text("numbered.docx")
    assert "# 1. Scope" in numbered and "## 1.1 Limits" in numbered and "# 2. Terms" in numbered and "## 2.1 Payment" in numbered
    assert "deep item" in numbered and docs.entry("numbered.docx")["status"] == "read"           # a level beyond the ninth does not break the reader
    page = job.text("page.html")
    assert "| 2 | before [a \\| b] after |" in page and "| 3 | plain |" in page                  # the outer row keeps its cells
    attached = [i for i in docs.ids() if docs.entry(i).get("member_of") == "outer.eml"]
    assert len(attached) == 1 and attached[0].endswith(".eml") and "Inner body with GP-90417." in job.text(attached[0])
    assert "half__good.txt" in docs.ids() and "half__broken.txt" not in docs.ids()
    assert "damaged files" in " ".join(docs.entry("half.zip")["notes"])


def test_files_named_like_the_hosts_own_are_documents_like_any_other(job):
    job.put("manifest.json", '{"name": "a web app", "word": "PELICAN"}')
    job.put("index.sqlite", "not really a database, only called one: OSPREY\n")
    docs = job.read()
    assert sorted(docs.ids()) == ["index.sqlite", "manifest.json"]
    assert "PELICAN" in job.text("manifest.json") and "OSPREY" in job.text("index.sqlite")
    found = job.tools().execute("search_documents", {"query": "OSPREY"})
    assert "index.sqlite (offset=" in found["output"] and (job.data / EXTRACTED / ".index.sqlite").is_file()
    assert (job.data / EXTRACTED / "manifest.json").is_dir() and (job.data / EXTRACTED / MANIFEST).is_file()


def test_ids_are_checked_as_a_whole(job):
    job.put("a.txt", "plain\n")
    docs = job.read()
    assert names.valid_id("a.txt") and not names.valid_id("a.txt\n") and not names.valid_id(".hidden") and not names.valid_id("a/b")
    for bad in ("a.txt\n", "a.txt\x00", " a.txt"):
        assert not job.tools().execute("read_document", {"doc_id": bad})["ok"], repr(bad)
        with pytest.raises(Exception):
            docs.entry(bad)


def test_a_file_gets_one_deadline_for_everything_done_for_it(job, tmp_path):
    """Seen from inside the sandbox code: tools started for a document share its time, and the text read so far is kept."""
    import subprocess
    import sys
    box = toolbox.BOX_DIR
    script = (
        "import sys, time, json\nsys.path.insert(0, %r)\nimport proc, textio\n"
        "proc.DEADLINE = time.monotonic() + 1.0\n"
        "t = time.monotonic()\n"
        "try:\n    proc.run(['sleep', '30'], 600)\n    print('finished')\nexcept proc.ToolFailed as e:\n    print('stopped after %%.1f s' %% (time.monotonic() - t))\n"
        "try:\n    proc.run(['true'], 600)\n    print('ran')\nexcept proc.ToolFailed as e:\n    print('refused:', e)\n"
        "textio.DocWriter.limit = 10\nw = textio.DocWriter(%r, 'd')\n"
        "try:\n    w.write('x' * 8); w.write('y' * 8)\nexcept textio.OutputFull:\n    print('full at', w.pos)\n" % (str(box), str(tmp_path)))
    out = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=60).stdout.splitlines()
    assert out[0].startswith("stopped after 1.") and out[1].startswith("refused: the time for this file was used up") and out[2] == "full at 8"


def test_a_run_takes_only_so_many_files_out_of_archives_and_says_what_it_left(job):
    from asaw.config import settings
    settings().data.setdefault("ingest", {})["archives"] = {"max_unpacked_gb": 1, "max_files": 2, "depth": 2}    # 2 an archive, 8 a run
    try:
        for n in range(6):
            job.put(f"pack{n}.zip", samples.zipped({f"a{n}.txt": "x", f"b{n}.txt": "y"}))
        docs = job.read()
        assert len([i for i in docs.ids() if docs.entry(i).get("member_of")]) == 8
        notes = [" ".join(docs.entry(f"pack{n}.zip")["notes"]) for n in range(6)]
        assert [("were not taken" in n) for n in notes] == [False] * 4 + [True] * 2 and "at most 8 files" in notes[5]
        assert "2 of its files were not taken" in job.tools().execute("describe_document", {"doc_id": "pack5.zip"})["output"]
        assert not list((job.data / EXTRACTED).rglob("members")) and not list((job.data / EXTRACTED).rglob("members.json"))
    finally:
        settings().data["ingest"].pop("archives")


def test_a_file_nested_without_end_is_read_as_the_text_it_is(job):
    job.put("deep.json", "[" * 200000 + "]" * 200000)
    job.put("fine.json", '{"berths": [1, 2, 3], "open": true}')
    docs = job.read()
    assert docs.entry("deep.json")["status"] == "read" and docs.entry("fine.json")["status"] == "read"
    assert job.tools().execute("describe_document", {"doc_id": "deep.json"})["ok"]
    assert "[[[[" in job.tools().execute("read_document", {"doc_id": "deep.json", "max_chars": 50})["output"]
