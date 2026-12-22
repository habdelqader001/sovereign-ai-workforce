"""Files uploaded from the dashboard: any type and size, stored privately, limited by the disk, and given to a run.

Every test works in a throwaway data folder: nothing is written under the deployment's data/.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import stat

import pytest

from . import samples

OK = {"Authorization": "Bearer test-api-token"}
RAW = {**OK, "Content-Type": "application/octet-stream"}
GB = 1 << 30


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    from asaw import config
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setattr(config.Settings, "data_dir", property(lambda self: folder))
    return folder


@pytest.fixture
def cfg():
    """The settings, to change for one test."""
    from asaw.config import settings
    saved = copy.deepcopy(settings().data)
    yield settings().data
    settings().data.clear()
    settings().data.update(saved)


@pytest.fixture
def client(data_dir):
    from fastapi.testclient import TestClient

    from asaw.api import app as api
    return TestClient(api.app)


def new_upload(client) -> str:
    made = client.post("/api/uploads", headers=OK)
    assert made.status_code == 200, made.text
    return made.json()["upload_id"]


def put(client, upload_id, name, data: bytes, **params):
    return client.post(f"/api/uploads/{upload_id}/files", params={"name": name, **params}, content=data, headers=RAW)


def disk(monkeypatch, total_gb: float, free_gb: float) -> None:
    from asaw.api import uploads
    monkeypatch.setattr(uploads.shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(int(total_gb * GB), int((total_gb - free_gb) * GB), int(free_gb * GB)))
    uploads._store.update(at=float("-inf"), bytes=0.0)


def test_a_stored_name_is_one_the_document_tools_accept():
    from asaw.api import uploads
    from asaw.sandbox.tools import DOC_ID
    import re
    cases = {"Q3 report (final).txt": "Q3_report_final.txt", ".env": "env", "résumé.PDF": "resume.PDF", "a..b": "a.b", "  ": "document",
             "archive.tar.gz": "archive.tar.gz", "weird?.verylongextension": "weird_verylongextension", "/etc/passwd": "passwd",
             "..\\..\\boot.ini": "boot.ini", "تقرير.pdf": "document.pdf", "x" * 200 + ".txt": "x" * 76 + ".txt"}
    for given, stored in cases.items():
        assert uploads.clean_name(given) == stored, given
        assert re.match(DOC_ID, uploads.clean_name(given))
    assert uploads.stored_name("src/api/app.py") == "src__api__app.py"                          # a file from a folder keeps its path in its id
    assert uploads.stored_name("notes.txt") == "notes.txt" and uploads.stored_name("../../etc/passwd") == "etc__passwd"


def test_every_upload_address_needs_the_api_token(client):
    upload_id = new_upload(client)
    for method, path in (("get", "/api/uploads"), ("post", "/api/uploads"), ("get", f"/api/uploads/{upload_id}"),
                         ("post", f"/api/uploads/{upload_id}/files?name=a.txt"), ("post", f"/api/uploads/{upload_id}/files/a.txt/parts?offset=0&size=1"),
                         ("get", f"/api/uploads/{upload_id}/files/a.txt"), ("post", f"/api/uploads/{upload_id}/discard")):
        assert getattr(client, method)(path).status_code == 401, path
        assert getattr(client, method)(path, headers={"Authorization": "Bearer wrong"}).status_code == 401, path


def test_a_file_of_any_type_is_stored_privately_with_the_name_it_came_with(client, data_dir):
    upload_id = new_upload(client)
    folder = data_dir / "uploads" / upload_id
    sent = {"Q3 report (final).pdf": samples.pdf(["Hello"]), "photo.png": samples.png(), "book.xlsx": samples.xlsx([("a", "")], []),
            "notes.txt": b"plain\n", "empty.txt": b"", "blob.bin": os.urandom(2000), "bundle.zip": samples.zipped({"a.txt": "x"})}
    kinds = {}
    for name, data in sent.items():
        res = put(client, upload_id, name, data)
        assert res.status_code == 200, (name, res.text)
        body = res.json()
        kinds[name] = (body["kind"], body["type"])
        assert body["complete"] and body["bytes"] == len(data) and body["sha256"] == hashlib.sha256(data).hexdigest()
        assert (folder / body["name"]).read_bytes() == data
        assert stat.S_IMODE((folder / body["name"]).stat().st_mode) == 0o600
    assert kinds == {"Q3 report (final).pdf": ("pdf", "PDF"), "photo.png": ("image", "PNG image"), "book.xlsx": ("spreadsheet", "Excel workbook"),
                     "notes.txt": ("text", "text"), "empty.txt": ("text", "text"), "blob.bin": ("binary", "bin file"), "bundle.zip": ("archive", "ZIP archive")}
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and stat.S_IMODE((data_dir / "uploads").stat().st_mode) == 0o700
    from asaw.ingest.box import names
    assert names.load_names(str(folder))["Q3_report_final.pdf"] == "Q3 report (final).pdf"       # the name it came with is kept beside it
    again = put(client, upload_id, "notes.txt", b"other text\n").json()
    assert again["name"] == "notes-2.txt" and again["renamed"] is True                           # never over an existing file
    listed = client.get(f"/api/uploads/{upload_id}", headers=OK).json()
    assert len(listed["files"]) == 8 and listed["arriving"] == [] and listed["total_bytes"] == sum(map(len, sent.values())) + 11
    assert client.post(f"/api/uploads/{upload_id}/discard", headers=OK).json()["discarded"] is True
    assert not folder.exists() and client.get(f"/api/uploads/{upload_id}", headers=OK).status_code == 404


def test_a_large_file_arrives_in_parts_and_only_in_order(client, data_dir):
    upload_id = new_upload(client)
    folder = data_dir / "uploads" / upload_id
    data = os.urandom(300_000)
    first = put(client, upload_id, "scan of contract.pdf", data[:100_000], size=len(data)).json()
    assert first == {"name": "scan_of_contract.pdf", "original": "scan of contract.pdf", "received": 100_000, "size": 300_000, "complete": False}
    parts = f"/api/uploads/{upload_id}/files/scan_of_contract.pdf/parts"
    assert not (folder / "scan_of_contract.pdf").exists()                                        # it is not a file of the upload until it is whole
    assert client.get(f"/api/uploads/{upload_id}", headers=OK).json()["arriving"] == [{"name": "scan_of_contract.pdf", "received": 100_000}]
    skipped = client.post(parts, params={"offset": 200_000, "size": 300_000}, content=data[200_000:], headers=RAW)
    assert skipped.status_code == 409 and "100000 bytes have arrived" in skipped.json()["detail"]   # a part out of order is refused
    assert client.get(f"/api/uploads/{upload_id}/files/scan_of_contract.pdf", headers=OK).json() == {"name": "scan_of_contract.pdf", "received": 100_000, "complete": False}
    too_much = client.post(parts, params={"offset": 100_000, "size": 300_000}, content=data[100_000:] + b"extra", headers=RAW)
    assert too_much.status_code == 400
    second = client.post(parts, params={"offset": 100_000, "size": 300_000}, content=data[100_000:200_000], headers=RAW).json()
    assert second == {"name": "scan_of_contract.pdf", "received": 200_000, "size": 300_000, "complete": False}
    repeat = client.post(parts, params={"offset": 100_000, "size": 300_000}, content=data[100_000:200_000], headers=RAW)
    assert repeat.status_code == 409                                                             # the same part twice does not double the bytes
    last = client.post(parts, params={"offset": 200_000, "size": 300_000, "name": "scan of contract.pdf"}, content=data[200_000:], headers=RAW).json()
    assert last["complete"] and last["bytes"] == 300_000 and last["sha256"] == hashlib.sha256(data).hexdigest() and last["original"] == "scan of contract.pdf"
    assert (folder / "scan_of_contract.pdf").read_bytes() == data and not list(folder.glob(".part-*"))
    assert client.get(f"/api/uploads/{upload_id}/files/scan_of_contract.pdf", headers=OK).json()["complete"] is True
    assert client.post(parts, params={"offset": 300_000, "size": 300_001}, content=b"x", headers=RAW).status_code == 404   # nothing is arriving under that name any more
    assert client.post(f"/api/uploads/{upload_id}/files/..%2Fx/parts", params={"offset": 0, "size": 1}, content=b"x", headers=RAW).status_code in (404, 405)


def test_how_much_may_be_uploaded_follows_from_the_disk(client, data_dir, cfg, monkeypatch):
    cfg["uploads"] = {"keep_free_gb": 50, "keep_free_percent": 5, "max_store_gb": 0}
    disk(monkeypatch, total_gb=3700, free_gb=3400)                                               # this Spark: 5 % of the disk is more than 50 GB
    room = client.get("/api/uploads", headers=OK).json()["storage"]
    assert room["keep_free_bytes"] == int(3700 * GB * 0.05) and room["available_bytes"] == 3400 * GB - room["keep_free_bytes"]
    assert room["max_store_bytes"] == 0
    upload_id = new_upload(client)
    assert put(client, upload_id, "a.txt", b"fits").status_code == 200
    disk(monkeypatch, total_gb=100, free_gb=50.0000001)                                          # about 100 bytes above what must stay free
    refused = put(client, upload_id, "big.bin", b"x" * 5000)
    assert refused.status_code == 507 and "stay free" in refused.json()["detail"] and "uploads.keep_free_gb" in refused.json()["detail"]
    assert put(client, upload_id, "tiny.txt", b"x" * 50).status_code == 200                      # what still fits is still taken
    declared = put(client, upload_id, "huge.iso", b"first bytes", size=8 * GB)
    assert declared.status_code == 507 and not list((data_dir / "uploads" / upload_id).glob(".part-*"))   # refused before a byte is kept
    disk(monkeypatch, total_gb=100, free_gb=40)
    assert client.post("/api/uploads", headers=OK).status_code == 507                            # no room at all: not even a new upload
    cfg["uploads"] = {"keep_free_gb": 1, "keep_free_percent": 0, "max_store_gb": 0.000001}       # an optional ceiling of about 1 kB for all uploads
    disk(monkeypatch, total_gb=100, free_gb=90)
    capped = put(client, upload_id, "more.txt", b"y" * 2000)
    assert capped.status_code == 507 and "uploads.max_store_gb" in capped.json()["detail"]


def test_optional_ceilings_per_file_per_upload_and_per_request(client, cfg, monkeypatch):
    cfg["uploads"] = {"keep_free_gb": 0, "keep_free_percent": 0, "max_file_gb": 0.000002, "max_files": 3, "max_request_mb": 1, "part_mb": 1}
    limits = client.get("/api/uploads", headers=OK).json()["limits"]
    assert limits["max_files"] == 3 and limits["max_file_bytes"] == 2147 and limits["max_request_bytes"] == 1 << 20 and limits["part_bytes"] == 1 << 20
    upload_id = new_upload(client)
    assert put(client, upload_id, "big.txt", b"x" * 3000).status_code == 413
    assert put(client, upload_id, "declared.txt", b"x", size=5000).status_code == 413
    assert put(client, upload_id, "whole.bin", b"x" * ((1 << 20) + 1)).status_code == 413          # more than one request may carry
    for name in ("a.txt", "b.txt", "c.txt"):
        assert put(client, upload_id, name, b"ok").status_code == 200
    fourth = put(client, upload_id, "d.txt", b"ok")
    assert fourth.status_code == 413 and "at most 3 files" in fourth.json()["detail"]


def test_files_from_a_folder_keep_their_path_and_litter_is_left_out(client, data_dir):
    upload_id = new_upload(client)
    folder = data_dir / "uploads" / upload_id
    assert put(client, upload_id, "yard/src/app.py", b"print(1)\n").json()["name"] == "yard__src__app.py"
    assert put(client, upload_id, "yard\\docs\\Guide (v2).md", b"# Guide\n").json()["name"] == "yard__docs__Guide_v2.md"
    for litter in ("yard/.git/config", "yard/node_modules/x/index.js", "yard/__pycache__/app.cpython-312.pyc", "yard/.DS_Store"):
        res = put(client, upload_id, litter, b"junk").json()
        assert res["skipped"] is True and res["name"] is None and "left out" in res["note"], litter
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")) == ["yard__docs__Guide_v2.md", "yard__src__app.py"]
    from asaw.ingest.box import names
    assert names.load_names(str(folder)) == {"yard__src__app.py": "yard/src/app.py", "yard__docs__Guide_v2.md": "yard/docs/Guide (v2).md"}


def test_no_name_or_link_leads_out_of_the_upload_folder(client, data_dir, tmp_path):
    upload_id = new_upload(client)
    folder = data_dir / "uploads" / upload_id
    outside = tmp_path / "outside.txt"
    for name in ("../../outside.txt", "/etc/cron.d/x", "..", "a/../../b.txt", "C:\\Windows\\win.ini"):
        res = put(client, upload_id, name, b"data")
        assert res.status_code == 200 and (folder / res.json()["name"]).is_file(), name
    assert not outside.exists() and sorted(p.parent for p in data_dir.rglob("*") if p.is_file()) == [folder] * 6   # five files and the list of names
    assert client.post("/api/uploads/up-20260101-000000-zzzzzz/files", params={"name": "a.txt"}, content=b"x", headers=RAW).status_code == 404
    assert client.post("/api/uploads/..%2F..%2Fetc/files", params={"name": "a.txt"}, content=b"x", headers=RAW).status_code in (404, 405)
    # a link put where a pending file or the names list would be is never written through
    (folder / ".part-trap.txt").symlink_to(outside)
    assert put(client, upload_id, "trap.txt", b"through the link?").json()["name"] == "trap-2.txt" and not outside.exists()
    shutil.rmtree(data_dir / "uploads")
    (data_dir / "uploads").symlink_to(tmp_path)                                                  # the uploads folder itself replaced by a link
    assert client.post("/api/uploads", headers=OK).status_code == 500


def test_a_run_shares_the_uploaded_files_and_keeps_them_when_the_upload_is_removed(client, data_dir):
    from asaw.orchestrator import workflow
    upload_id = new_upload(client)
    folder = data_dir / "uploads" / upload_id
    big = os.urandom(200_000)
    put(client, upload_id, "Scan (1).pdf", big)
    put(client, upload_id, "yard/src/app.py", b"print(1)\n")
    put(client, upload_id, "half.bin", b"first part", size=10_000)                               # still arriving: not part of the run
    job_id = workflow.submit_job("Summarise the scan.", None, f"uploads/{upload_id}")
    data = workflow.job_dir(job_id) / "data"
    assert sorted(p.name for p in data.iterdir()) == [".sources.json", "Scan_1.pdf", "yard__src__app.py"]
    assert (data / "Scan_1.pdf").stat().st_ino == (folder / "Scan_1.pdf").stat().st_ino            # the same bytes on disk, not a second copy
    assert json.loads((data / ".sources.json").read_text()) == {"Scan_1.pdf": "Scan (1).pdf", "yard__src__app.py": "yard/src/app.py"}
    assert workflow.get_job(job_id)["budgets"]["documents"] == f"uploads/{upload_id}"
    assert client.post(f"/api/uploads/{upload_id}/discard", headers=OK).status_code == 200
    assert (data / "Scan_1.pdf").read_bytes() == big                                             # the run keeps its documents
    # a folder the operator placed by hand is copied, so later edits there do not change the run
    mine = data_dir / "my_docs"
    mine.mkdir()
    (mine / "ledger.csv").write_text("a,b\n1,2\n")
    other = workflow.job_dir(workflow.submit_job("Read the ledger.", None, "my_docs")) / "data"
    assert (other / "ledger.csv").stat().st_ino != (mine / "ledger.csv").stat().st_ino and not (other / ".sources.json").exists()
    with pytest.raises(ValueError):
        workflow.submit_job("x", None, "../outside")


def test_a_request_sent_twice_because_its_answer_was_lost_does_not_store_the_file_twice(client, data_dir):
    upload_id = new_upload(client)
    folder = data_dir / "uploads" / upload_id
    first = put(client, upload_id, "notes.txt", b"the same bytes\n").json()
    again = put(client, upload_id, "notes.txt", b"the same bytes\n").json()
    assert again["name"] == first["name"] == "notes.txt" and again["again"] is True and again["sha256"] == first["sha256"]
    assert put(client, upload_id, "notes.txt", b"other bytes\n").json()["name"] == "notes-2.txt"       # a different file of the same name is still kept apart
    data = os.urandom(50_000)
    one = put(client, upload_id, "big.bin", data[:20_000], size=50_000).json()
    two = put(client, upload_id, "big.bin", data[:20_000], size=50_000).json()                       # the first part, sent again
    assert one["name"] == two["name"] == "big.bin" and two["again"] is True and two["received"] == 20_000
    assert sorted(p.name for p in folder.iterdir()) == [".names.jsonl", ".part-big.bin", "notes-2.txt", "notes.txt"]
    done = client.post(f"/api/uploads/{upload_id}/files/big.bin/parts", params={"offset": 20_000, "size": 50_000}, content=data[20_000:], headers=RAW).json()
    assert done["complete"] and done["sha256"] == hashlib.sha256(data).hexdigest()


def test_an_upload_that_never_became_a_runs_documents_is_removed_after_a_week(client, data_dir, cfg):
    from asaw.api import uploads
    from asaw.orchestrator import workflow
    used, abandoned, fresh, recent = new_upload(client), new_upload(client), new_upload(client), new_upload(client)
    for upload_id in (used, abandoned, fresh, recent):
        put(client, upload_id, "a.txt", b"text")
    workflow.submit_job("Read it.", None, f"uploads/{used}")
    by_hand = data_dir / "uploads" / "kept-by-hand"
    by_hand.mkdir()
    now = __import__("time").time()
    nine_days_ago, two_days_ago = now - 9 * 86400, now - 2 * 86400
    for folder in (data_dir / "uploads" / used, data_dir / "uploads" / abandoned, by_hand):
        for path in [folder] + list(folder.iterdir()):
            os.utime(path, (nine_days_ago, nine_days_ago))
    for path in (data_dir / "uploads" / recent, data_dir / "uploads" / recent / "a.txt"):
        os.utime(path, (two_days_ago, two_days_ago))
    assert uploads.sweep(force=True) == [abandoned]                                              # over a week old and never used; nothing else
    assert sorted(p.name for p in (data_dir / "uploads").iterdir()) == sorted([used, fresh, recent, "kept-by-hand"])
    cfg["uploads"] = {"abandoned_after_hours": 0}
    os.utime(data_dir / "uploads" / fresh, (nine_days_ago, nine_days_ago))
    os.utime(data_dir / "uploads" / fresh / "a.txt", (nine_days_ago, nine_days_ago))
    assert uploads.sweep(force=True) == []                                                       # 0 = never


def test_a_file_placed_by_hand_under_an_awkward_name_is_given_an_id_not_left_out(data_dir):
    from asaw.orchestrator import workflow
    mine = data_dir / "my_docs"
    mine.mkdir()
    (mine / "Q3 report (final).txt").write_text("the awkward one\n")
    (mine / "Q3_report_final.txt").write_text("the one that already has that id\n")
    (mine / "ledger.csv").write_text("a,b\n1,2\n")
    (mine / ".hidden").write_text("no")
    data = workflow.job_dir(workflow.submit_job("Read them.", None, "my_docs")) / "data"
    assert sorted(p.name for p in data.iterdir()) == [".sources.json", "Q3_report_final-2.txt", "Q3_report_final.txt", "ledger.csv"]
    assert (data / "Q3_report_final-2.txt").read_text() == "the awkward one\n"
    assert json.loads((data / ".sources.json").read_text()) == {"Q3_report_final-2.txt": "Q3 report (final).txt"}


def test_a_file_made_to_stall_the_type_check_does_not_hold_up_the_api(client):
    import time
    upload_id = new_upload(client)
    began = time.monotonic()
    res = put(client, upload_id, "notes.txt", b"<!--x-->" * 8000 + b"plain text after many comments")
    assert res.status_code == 200 and res.json()["kind"] == "text" and time.monotonic() - began < 2


def test_just_after_the_machine_starts_the_uploads_are_counted_and_not_taken_as_none(data_dir, monkeypatch):
    """time.monotonic() counts from the machine's start: a kept figure dated 0 looked recent for the first
    seconds after a restart, so the uploads already on disk counted as 0 bytes against the quota."""
    import subprocess
    import sys
    import types
    from asaw.api import uploads
    # what a freshly started API begins with (this process's modules have been used by other tests)
    started = subprocess.run([sys.executable, "-c", "import json; from asaw.api import uploads as u; from asaw.ingest import pipeline as p; "
                              "print(json.dumps([u._store['at'], u._swept['at'], p._pruned_at]))"],
                             capture_output=True, text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, timeout=60)
    assert started.returncode == 0, started.stderr
    assert json.loads(started.stdout) == [float("-inf")] * 3                               # "never", not "at 0"
    monkeypatch.setattr(uploads, "time", types.SimpleNamespace(monotonic=lambda: 5.0))     # the machine started 5 s ago
    monkeypatch.setitem(uploads._store, "at", json.loads(started.stdout)[0])
    monkeypatch.setitem(uploads._store, "bytes", 0.0)
    held = uploads.root() / "up-20261210-234400-abcdef"
    held.mkdir(parents=True)
    (held / "big.log").write_bytes(b"x" * 4096)
    assert uploads._store_bytes() == 4096
