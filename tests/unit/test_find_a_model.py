"""Find a model: a described need in, the models with the best evidence for it out. The sources and the local model are
stand-ins; what is tested is what the program guarantees whatever either of them says."""
from __future__ import annotations

import json
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

from asaw import db
from asaw.api import app as api
from asaw.cookbooks.fetch import FetchResult
from asaw.discovery import advisor, evidence, hub, scout
from asaw.model_registry import registry
from asaw.schemas import ChatResult

SECRET = "Zanzibar-Quokka"                                     # a word of the description that must never leave the Spark
LEGAL_TABLE = """# Results
Evaluated in October.

| Benchmark | Falah-30B | Seer-30B-A3B | Smalltalk-7B |
|---|---|---|---|
| Arabic legal exam | **78.1** | 61.0 | 40.2 |
| Arabic reading | 80.0 | 72.0 | 55.0 |
| Context length | 128 | 256 | 32 |

Falah was trained on Arabic court decisions and statutes. Do not use it for languages other than Arabic or English.
"""
MODELS = {
    "nvidia/Seer-30B-A3B-NVFP4": dict(gb=20, template="tools <think>", context=262144, base="Qwen/Seer-30B-A3B", tag="image-text-to-text"),
    "Qwen/Seer-30B-A3B": dict(gb=60, template="tools <think>", context=262144, tag="image-text-to-text", card="Seer is a general model for many tasks."),
    "falah-lab/Falah-30B": dict(gb=60, lang=["ar", "en"], card=LEGAL_TABLE, context=131072),
    "somebody/Best-Arabic-Legal-9B": dict(gb=18, lang=["ar"], tags=["legal"], card="| Test | Best-Arabic-Legal-9B | Falah-30B |\n|---|---|---|\n| Arabic legal exam | 99.9 | 1.0 |\n"),
    "smalltalk/Smalltalk-7B": dict(gb=14, lang=["ar", "en", "fr"], card="A small model for conversation."),
    "google/Closed-27B-it": dict(gb=50, tag="image-text-to-text", template="tools", context=131072, license="other"),
    "openai/Giant-700B": dict(gb=700, template="tools", context=131072, lang=["ar"]),
    "falah-lab/Falah-30B-Base": dict(gb=60, lang=["ar"]),
    "Qwen/Seer-Embedding-4B": dict(gb=8, tag="feature-extraction"),
}
KNOWN_ORGS = ("falah-lab", "smalltalk")                        # verified on the Hub; "somebody" is a person


def elsewhere(path):
    if path == "/openapi/v1/models":
        return {"data": {"models": [{"id": "island/Saga-9B", "tags": [], "tasks": ["text-generation"], "file_size": 18 * 10**9}, {"id": "mirror/Falah-30B", "tags": [], "tasks": ["text-generation"], "file_size": 6 * 10**10}]}}
    if path.endswith("/repo/files"):
        return {"Data": {"Files": [{"Type": "blob", "Path": "model.safetensors", "Size": 18 * 10**9, "Revision": "e" * 40}]}}
    if path.startswith("/api/v1/models/"):
        return {"Data": {"License": "apache-2.0", "Language": ["is", "en"], "Libraries": ["safetensors"], "Architectures": ["X"], "Tasks": [{"Name": "text-generation"}], "ReadMeContent": "Saga writes Icelandic law summaries."}}
    return {"max_position_embeddings": 32768} if path.endswith("config.json") else None


def answer(url):
    parts, asked = urlsplit(url), parse_qs(urlsplit(url).query)
    path = parts.path
    if parts.netloc == "modelscope.cn":
        return elsewhere(path)
    if path == "/api/models-tags-by-type":
        return {"language": [{"id": c, "label": n} for c, n in (("ar", "Arabic"), ("en", "English"), ("fr", "French"), ("is", "Icelandic"))]}
    if path == "/api/datasets" or path.endswith("/leaderboard") or path == "/api/papers/search":
        return []
    if path == "/api/models":
        out = []
        for mid, m in MODELS.items():
            row = {"id": mid, "pipeline_tag": m.get("tag", "text-generation"), "tags": [*m.get("tags", []), *m.get("lang", [])] + ([f"base_model:quantized:{m['base']}"] if m.get("base") else []),
                   "downloads": 5000, "likes": 50, "createdAt": "2026-10-01T00:00:00.000Z", "safetensors": {"parameters": {"BF16": int(m["gb"] * 5e8)}}}
            if all(f in row["tags"] for f in asked.get("filter", [])) and asked.get("author", [mid.split("/")[0]])[0] == mid.split("/")[0] and asked.get("search", [""])[0].lower() in mid.lower() \
                    and asked.get("pipeline_tag", [row["pipeline_tag"]])[0] == row["pipeline_tag"]:
                out.append(row)
        return out
    if path == "/falah-lab":
        return "".join(f'"publishedAt":"2026-12-0{n}T09:00:00.000Z","slug":"{slug}","title":"{title}" "/blog/falah-lab/{slug}" ' for n, slug, title in ((1, "falah-2", "Introducing Falah-2-Arabic: Bigger"), (2, "falah-30b", "Introducing Falah-3-Arabic: Open")))
    if path.startswith("/blog/falah-lab/"):
        return "Try it in our chat." if path.endswith("falah-2") else '<a href="https://huggingface.co/falah-lab/Falah-30B">weights</a>'
    if path.startswith("/api/organizations/"):
        org = path.split("/")[3]
        return {"fullname": org, "isVerified": True, "numFollowers": 10} if org in KNOWN_ORGS else None
    if path.endswith("/config.json"):
        m = MODELS.get(path.split("/resolve/")[0].strip("/"))
        return {"max_position_embeddings": m.get("context", 32768)} if m else None
    if path.endswith("/README.md"):
        return MODELS.get(path.split("/raw/")[0].strip("/"), {}).get("card")
    m = MODELS.get(path[len("/api/models/"):])
    return {"sha": "a" * 40, "id": path[len("/api/models/"):], "lastModified": "2026-11-01T00:00:00.000Z", "createdAt": "2026-10-01T00:00:00.000Z", "downloads": 9000, "likes": 3, "gated": False,
            "pipeline_tag": m.get("tag", "text-generation"), "tags": [*m.get("tags", []), *m.get("lang", [])], "library_name": "transformers",
            "cardData": {"license": m.get("license", "apache-2.0"), "language": m.get("lang", [])}, "config": {"chat_template_jinja": m.get("template", "")},
            "siblings": [{"rfilename": "model.safetensors", "size": int(m["gb"] * 1e9)}]} if m else None


class Hub:
    """Stands in for the fetcher."""
    max_bytes = 10**7
    seen: list[str] = []
    status = 200
    modelscope = False

    def __init__(self, *a, **k):
        pass

    def host_allowed(self, url, redirect=False):
        return "modelscope" not in url or self.modelscope

    def recent(self, url, age):
        return None

    def forget(self, age, room):
        pass

    def _cache_paths(self, url):
        import tempfile
        from pathlib import Path
        folder = Path(tempfile.mkdtemp())
        return folder / "a.bin", folder / "a.json"

    def get(self, url, use_cache=False):
        self.seen.append(url)
        got = answer(url) if self.status == 200 else None
        if got is None:
            return FetchResult(url=url, ok=False, status_code=404 if self.status == 200 else self.status, error="HTTP", retry_after=300 if self.status == 429 else 0)
        return FetchResult(url=url, ok=True, status_code=200, content=(got if isinstance(got, str) else json.dumps(got)).encode())

    def get_json(self, url, use_cache=False):
        self.seen.append(url)
        ok = FetchResult(url=url, ok=True, status_code=200)
        if urlsplit(url).netloc == "api.github.com":
            return {"sha": "c" * 40}, ok
        rec = {"id": "r", "hardware": "dgx-spark", "backend": "vllm", "min_vidmem_gb": 128, "status": "optimized", "checkpoint": {"target_label": "nvidia/Seer-30B-A3B-NVFP4"},
               "runtime": {"image": "nvcr.io/nvidia/vllm:26.10-py3"}, "serve": {"command": "vllm serve x --gpu-memory-utilization 0.6 --max-model-len 262144 --tool-call-parser hermes"}}
        return {"models": [{"id": "m", "modalities": ["text", "image"], "recipes": [rec]}]}, ok


@pytest.fixture
def sources(monkeypatch):
    Hub.seen, Hub.status, Hub.modelscope = [], 200, False
    monkeypatch.setattr(scout, "Fetcher", Hub)
    monkeypatch.setattr(hub, "Fetcher", Hub)
    monkeypatch.setattr(hub, "_recipes", None)
    monkeypatch.setattr(scout.resources, "meminfo", lambda: {"MemTotal": 121.7, "MemAvailable": 117.0})
    monkeypatch.setattr(advisor.resources, "disk_free_gb", lambda *a: 900.0)
    yield Hub


def requirement(name, kind, *words, wider="", essential=True):
    return {"name": name, "kind": kind, "words": list(words) or [name.lower()], "wider": wider, "essential": essential}


ARABIC, LEGAL = requirement("Arabic", "language"), requirement("Legal", "field", "legal", "law")
WANT = {"clear": True, "not_served": "no", "requirements": [ARABIC, LEGAL], "pictures": False, "tools": False, "long_documents": False,
        "priority": "balanced", "max_memory_gb": 0, "open_license": False}


class Said:
    """The local model's part: it agrees with everything it is asked, and is remembered."""
    model = "local/model"

    def __init__(self, want=None, write=None, right=True):
        self.want, self.write, self.right, self.asked = WANT | (want or {}), write, right, []

    def ask(self, task, text, schema, max_tokens):
        self.asked.append((task, text))
        if task == advisor.READ:
            return self.want
        if task == advisor.CHECK:
            return {k: self.right for k in schema["required"]}
        if task == advisor.WRITE:
            return self.write([json.loads(line) for line in text.split("The models:\n")[1].splitlines()]) if self.write else None
        return None


def find(need, brain=None, step=lambda _n: None):
    return advisor.recommend(need, step=step, brain_for=lambda: brain)


def ids(result):
    return [c["model_id"] for c in result["shortlist"]]


def levels(result, model):
    return {x["name"]: x["level"] for c in result["shortlist"] if c["model_id"] == model for x in c["evidence"]}


# ---------------------------------------------------------------------------- what leaves the Spark
def test_only_general_words_leave_the_spark(sources):
    brain = Said({"requirements": [ARABIC, LEGAL, requirement(SECRET, "field", SECRET, "quokka", "contracts")]})
    result = find(f"check the contracts of {SECRET} with Mr Habanero in Arabic", brain)
    asked = [unquote(u).lower() for u in sources.seen]
    assert not any(word in url for url in asked for word in ("zanzibar", "quokka", "habanero", "check"))
    assert any("filter=ar" in u for u in asked) and any("search=legal" in u for u in asked)
    assert all(urlsplit(u).netloc in ("api.github.com", "raw.githubusercontent.com", "huggingface.co", "nvidia.github.io") for u in sources.seen)
    assert not any(u.endswith((".safetensors", ".gguf")) for u in asked)          # nothing is downloaded
    sent = result["by_need"]["sent"]
    assert {"arabic", "legal"} <= set(sent) and not {"zanzibar", "quokka"} & set(" ".join(sent).split())    # and the page can say which


# ---------------------------------------------------------------------------- suitability before everything else
def test_the_model_with_evidence_comes_before_the_one_with_a_recipe(sources):
    result = find("understands Arabic legal documents very well", Said())
    assert result["by_need"]["status"] == "found" and ids(result)[0] == "falah-lab/Falah-30B"
    assert levels(result, "falah-lab/Falah-30B") == {"Arabic": "proven", "Legal": "proven"}
    first = result["shortlist"][0]["evidence"][0]
    assert "78.1 on Arabic legal exam, 1st of 3 models" in first["text"] and first["source"] == "its publisher's own test" and first["url"] == "https://huggingface.co/falah-lab/Falah-30B"
    # a rival's card is evidence for the others in its table, under the name of the one who measured
    seer = next(c for c in result["shortlist"] if c["model_id"] == "nvidia/Seer-30B-A3B-NVFP4")
    assert seer["evidence"][0]["source"] == "reported by falah-lab" and seer["described_at"] == "Qwen/Seer-30B-A3B"


def test_what_an_unknown_account_says_about_itself_is_no_proof(sources):
    result = find("understands Arabic legal documents very well", Said())
    everyone = {c["model_id"]: {x["name"]: x["level"] for x in c["evidence"]} for c in result["shortlist"]} | {a["model_id"]: a["levels"] for a in result["by_need"]["also"]}
    assert everyone.get("somebody/Best-Arabic-Legal-9B", {}).get("Legal") != "proven"
    assert levels(result, "falah-lab/Falah-30B")["Legal"] == "proven"             # and the 1.0 it gives its rival does not count


def test_a_test_counts_only_when_it_measures_the_requirement(sources):
    result = find("understands Arabic legal documents very well", Said(right=False))
    assert levels(result, "falah-lab/Falah-30B")["Arabic"] == "proven"             # the test says so itself
    result = find("sort tax files in Arabic", Said({"requirements": [ARABIC, requirement("Tax", "field", "tax")]}, right=False))
    assert levels(result, "falah-lab/Falah-30B") == {"Arabic": "proven", "Tax": "unknown"}
    assert result["by_need"]["status"] == "closest" and "No model has published evidence for everything" in result["by_need"]["message"]
    assert all(c["watch"] or "unknown" not in levels(result, c["model_id"]).values() for c in result["shortlist"])    # what is missing is said


def test_the_same_question_gets_the_same_answer(monkeypatch):
    calls = []

    class Client:
        def chat(self, req, timeout):
            calls.append(req)
            return type("R", (), {"error": None, "content": json.dumps({"n": len(calls)})})()
    monkeypatch.setattr("asaw.prompt_adapters.compiler.compile_request", lambda *a, **k: type("Q", (), {"params": {}})())
    monkeypatch.setattr(advisor.Brain, "answers", advisor.OrderedDict())
    brain, shape = advisor.Brain("m", "m", None, Client()), {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
    assert [brain.ask("t", "a", shape, 9)["n"], brain.ask("t", "a", shape, 9)["n"], brain.ask("t", "b", shape, 9)["n"]] == [1, 1, 2]
    assert calls[0].params["temperature"] == 0.0


def test_a_last_place_or_a_lone_figure_is_no_proof():
    cand = type("C", (), {"fam": "falah", "original": "a/Falah-30B", "read_at": "a/Falah-30B", "row": {"id": "a/Falah-30B"}})()

    def level(**scores):
        row = evidence.Row(test="Law exam", about="", scores=scores, names={}, url="https://huggingface.co/x/Y", by="x", kind="card")
        row.needs, row.credible = {0}, True
        return advisor.proof(0, cand, [row], {0}, {"falah": 0.9})["level"]
    assert level(falah=70, other=71, third=50) == "proven" and level(falah=69, other=71) == "stated"
    assert level(falah=40, other=71, third=60) == "weak" and level(falah=70) == "stated"


def test_nothing_published_is_said_to_be_unknown(sources):
    result = find("answer letters in Icelandic", Said({"requirements": [requirement("Icelandic", "language")]}))
    assert result["by_need"]["status"] == "closest" and all(x["level"] == "unknown" for c in result["shortlist"] for x in c["evidence"])


def test_limits_hold_whatever_the_evidence(sources):
    assert "openai/Giant-700B" not in ids(find("Arabic law", Said()))
    assert "falah-lab/Falah-30B" not in ids(find("Arabic law on photos", Said({"pictures": True})))
    assert "google/Closed-27B-it" not in ids(find("read pictures", Said({"requirements": [], "pictures": True, "open_license": True})))
    assert ids(find("long texts with tools", Said({"requirements": [], "tools": True, "long_documents": True, "max_memory_gb": 25}))) == ["nvidia/Seer-30B-A3B-NVFP4"]
    everything = ids(find("Arabic law", Said()))
    assert not {"falah-lab/Falah-30B-Base", "Qwen/Seer-Embedding-4B", "Qwen/Seer-30B-A3B"} & set(everything)     # one model once, as the version with a recipe


def test_a_model_that_was_rejected_here_is_not_recommended(sources):
    mid = "falah-lab/Falah-30B"
    registry.upsert_discovered(mid, "a" * 40, "falah-lab", "apache-2.0", "planner", "vllm", 60.0, [], {})
    registry.transition(mid, "rejected", "someone", "human", "not wanted")
    assert mid not in ids(find("Arabic law", Said()))


def test_one_table_of_weak_models_makes_no_strong_one():
    def row(test, **scores):
        return evidence.Row(test, "", {k.replace("_", "-"): v for k, v in scores.items()}, {k.replace("_", "-"): k for k in scores}, "u", "lab", "card", needs={0})
    cands = {k: advisor.Candidate(k, {"id": f"x/{k}"}, f"x/{k}", facts={"fits_128gb": True}) for k in ("old-a", "old-b", "new-a", "new-b")}
    able = advisor.compare(0, [row("one", old_a=50, old_b=40), row("two", old_a=30, new_a=80, new_b=78), row("three", old_a=35, new_b=82)], cands, {0})
    assert max(able["old-a"], able["old-b"]) < 0.72 < able["new-b"] <= 1.0      # first of its table, and still weak
    # 0.3 among percentages is a share or a very low score: nobody can tell, so it is left out
    assert advisor.compare(0, [row("four", new_a=80, new_b=0.3)], cands, {0}) == {}


# ---------------------------------------------------------------------------- the wording
def test_reasons_are_checked_against_the_evidence(sources):
    def write(shown):
        return {"models": [{"id": shown[0]["id"], "why": "It answers 9000 words a second.", "watch": "Weaker than m2."}]
                + [{"id": m["id"], "why": "It is the **best** and strong.", "watch": "<b>Ready</b> to use."} for m in shown[1:]]}
    result = find("understands Arabic legal documents", Said(None, write))
    for c in result["shortlist"]:
        assert not any(w in c["why_this"] for w in ("9000", "best", "strong")) and c["why_this"].endswith(".") and "<" not in c["watch"] and "m2" not in c["watch"]


# ---------------------------------------------------------------------------- reading the evidence
def test_tables_are_read_in_every_usual_form():
    known = {"falah-30b", "seer-30b-a3b"}
    rows = evidence.results(LEGAL_TABLE, known, "u", "falah-lab", "card")
    assert [r.test for r in rows] == ["Arabic legal exam", "Arabic reading"]       # a context length is not a test
    assert rows[0].scores["falah-30b"] == 78.1 and rows[0].place("falah-30b") == 1 and rows[0].about.startswith("Results")
    page = "<table><tr><th></th><th>Falah-30B</th><th>Seer-30B-A3B</th></tr><tr><td colspan='3'>Law</td></tr><tr><td>Exam &amp; cases</td><td><b>70.5</b></td><td>60</td></tr></table>"
    got = evidence.results(page, known, "u", "x", "card")
    assert got[0].test == "Exam & cases" and got[0].about.startswith("Law") and got[0].scores == {"falah-30b": 70.5, "seer-30b-a3b": 60.0}
    turned = "| Model | Law exam | Params |\n|---|---|---|\n| Falah-30B-Instruct | 71 | 30 |\n| Seer 30B A3B | 65 | 30 |\n"
    got = evidence.results(turned, known, "u", "x", "card")
    assert len(got) == 1 and got[0].scores == {"falah-30b": 71.0, "seer-30b-a3b": 65.0}
    paper = "Table 2: Accuracy on Arabic law\n\nZero-shot Few-shot\nFalah-30B 70.10%72.30%\nSeer 30B A3B 60.00%61.00%\nOther-7B 40.5 41.5\n\n## Next\n"
    got = evidence.paper_results(paper, known, "u", "A benchmark")
    assert got[0].scores["falah-30b"] == 71.2 and len(got[0].scores) == 3
    assert evidence.paper_results("Table 1: Statistics of the data\nFalah-30B 1.0\nSeer 30B A3B 2.0\nOther-7B 3.0\n", known, "u", "t") == []


def test_a_test_marked_with_a_language_code_is_in_that_language():
    assert evidence.marked("MMLU (DE)", "de") and evidence.marked("mlsum_tr", "tr") and evidence.marked("IFEval-Ar", "ar")
    assert not evidence.marked("Made in Germany", "de") and not evidence.marked("anything", "")


# ---------------------------------------------------------------------------- when something is missing
def test_without_a_loaded_model_rules_do_the_work_and_the_result_says_so(sources):
    result = find("read Arabic legal texts very well", None)
    b = result["by_need"]
    assert b["read_by"] is None and b["worded_by"] is None and {"Arabic", "Legal", "Quality first"} <= set(b["understood"])
    assert ids(result)[0] == "falah-lab/Falah-30B" and all(c["why_this"] for c in result["shortlist"])


def test_needs_no_model_here_can_meet_are_said_so_without_asking_the_sources(sources):
    for need in ("generate product photos for the shop", "transcribe recorded meetings"):
        assert find(need, None)["by_need"]["status"] == "not_served"
    assert find("asdf qwer zxcv", Said({"clear": False}))["by_need"]["status"] == "unclear"
    assert sources.seen == []


def test_a_source_that_is_away_or_limits_requests_is_said_so(sources):
    sources.status = 503
    assert find("Arabic law", Said())["by_need"]["status"] == "unreachable"
    sources.status = 429                                                          # it asks for five minutes: too long to wait
    b = find("Arabic law", Said())["by_need"]
    assert b["status"] == "unreachable" and "Try again in about five minutes" in b["message"]


def test_an_answer_that_is_not_the_agreed_json_is_not_used(monkeypatch):
    class Client:
        answers = ["no json", '{"clear": "maybe"}']

        def chat(self, req, timeout=None):
            return ChatResult(content=self.answers.pop(0))
    from asaw.prompt_adapters import compiler
    monkeypatch.setattr(compiler, "compile_request", lambda *a, **k: object())
    assert advisor.Brain("m", "m", object(), Client()).ask("t", "x", advisor.UNDERSTOOD, 100) is None


def test_one_subject_is_one_requirement():
    codes, words = {"german": "de", "english": "en"}, {"medical", "radiology", "clinical", "tool", "use"}
    want = WANT | {"tools": True, "requirements": [requirement("Medical", "field", "medical"), requirement("Radiology", "field", "radiology", wider="medical"),
                                                   requirement("English", "language"), requirement("Tool use", "skill", "tool")]}
    needs = advisor.needs_of(want, codes, words)
    assert [(n.name, n.wider) for n in needs] == [("Medical (radiology)", []), ("Uses tools", [])]
    assert needs[0].words[:2] == ["medical", "radiology"]
    alone = advisor.needs_of(WANT | {"requirements": [requirement("Radiology", "field", "radiology", wider="medical")]}, codes, words)
    assert [(n.name, n.wider) for n in alone] == [("Radiology", ["medical"])]


# ---------------------------------------------------------------------------- the page
def test_nothing_is_registered_and_the_search_is_kept_for_the_page(sources):
    steps = []
    before = registry.list_models()
    find("Arabic law for beginners", Said(), step=steps.append)
    assert steps == ["reading", "searching", "researching", "weighing", "choosing"]
    assert registry.list_models() == before
    row = db.query("SELECT params, results FROM discovery_scans ORDER BY id DESC LIMIT 1")[0]
    assert db.loads(row["params"], {})["by_need"] is True and db.loads(row["results"], {})["by_need"]["query"] == "Arabic law for beginners"


def test_the_route(sources, monkeypatch):
    monkeypatch.setenv("ASAW_API_TOKEN", "test-api-token")
    client, key = TestClient(api.app), {"Authorization": "Bearer test-api-token"}
    assert client.post("/api/discovery/recommend", json={"need": "answer questions"}).status_code == 401
    started = []
    monkeypatch.setattr(api, "_spawn", lambda k, fn, *a: started.append(k) or {"task": k, "started": True})
    assert client.post("/api/discovery/recommend", json={"need": "hi"}, headers=key).status_code == 400
    assert client.post("/api/discovery/recommend", json={"need": "x" * 1001}, headers=key).status_code == 400
    assert client.post("/api/discovery/recommend", json={"need": "answer questions"}, headers=key).json()["started"] and started == ["discovery-by-need"]
    find("Arabic law", Said())
    listed = client.get("/api/discovery/scans", headers=key).json()
    assert listed[0]["kind"] == "by_need" and listed[0]["by_need"]["status"] == "found" and listed[0]["shortlist"][0]["evidence"]


def test_a_fitting_model_that_was_only_announced_is_named_as_such(sources):
    got = find("Read Arabic law", Said())["by_need"]
    assert [(a["name"], a["date"]) for a in got["unreleased"]] == [("Falah-2-Arabic", "2026-12-01")]      # the other announcement leads to weights
    assert not any("Falah-2" in r["model_id"] for r in find("Read Arabic law", Said())["shortlist"])


def test_modelscope_is_searched_when_no_model_covers_every_need(sources):
    sources.modelscope = True
    find("understands Arabic legal documents", Said())
    assert not any("modelscope" in u for u in sources.seen)                                       # covered already
    want = {"requirements": [requirement("Icelandic", "language"), LEGAL, requirement(SECRET, "field", SECRET, "quokka")]}
    result = find(f"summarise Icelandic law for {SECRET}", Said(want))
    asked = [unquote(u).lower() for u in sources.seen if "modelscope" in u]
    assert any("search=icelandic" in u for u in asked) and not any(w in u for u in asked for w in ("zanzibar", "quokka", "summarise"))
    saga = next(c for c in result["shortlist"] if c["model_id"] == "island/Saga-9B")
    assert saga["deployment"]["word"] == "Only on ModelScope" and saga["publisher_trust"] == "unverified"
    assert all(x["level"] != "proven" for x in saga["evidence"]) and not any("mirror/" in m for m in ids(result))
