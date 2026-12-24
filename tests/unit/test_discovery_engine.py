"""The discovery engine: names, sources, provenance and the review before an evaluation. The Hub is a stand-in; the tests
state what holds for any model, so the names are made up."""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

from asaw import db
from asaw.api import app as api
from asaw.cookbooks.fetch import FetchResult
from asaw.discovery import engine, hub, names, provenance, scout
from asaw.model_registry import registry


def repo(*sized, license_="mit", tags=(), base=None, code=False, tag="text-generation", unsafe=(), gated=False, arch="SeenForCausalLM", likes=3, library="transformers"):
    kind = {"copy": "quantized", "made": "finetune", "adapter": "adapter"}
    return {"sha": "b" * 40, "lastModified": "2026-11-01T00:00:00.000Z", "createdAt": "2026-10-01T00:00:00.000Z", "downloads": 9000, "likes": likes, "gated": gated, "pipeline_tag": tag, "library_name": library,
            "tags": [*tags, *(["custom_code"] if code else []), *([f"base_model:{kind[base[0]]}:{base[1]}"] if base else [])], "cardData": {"license": license_} if license_ else {}, "config": {"architectures": [arch]},
            "siblings": [{"rfilename": n, "size": int(gb * 1e9)} for n, gb in sized], "securityRepoStatus": {"scansDone": True, "filesWithIssues": [{"path": p, "level": "unsafe"} for p in unsafe]}}


ST = "model.safetensors"
MODELS = {
    "sand-lab/Sahra-3-32B": repo((ST, 60), code=True, arch="NewForCausalLM"),
    "sand-lab/Sahra-3-32B-Base": repo((ST, 60)),
    "sand-lab/Sahra-3-400B": repo((ST, 500)),
    "nvidia/Sahra-3-32B-NVFP4": repo((ST, 20), base=("copy", "sand-lab/Sahra-3-32B")),
    "packer/Sahra-3-32B-GGUF": repo(("Sahra-3-32B-Q4_K_M.gguf", 18), ("Sahra-3-32B-F16.gguf", 130), ("mmproj-F16.gguf", 1), base=("copy", "sand-lab/Sahra-3-32B"), library=None),
    "packer/Sahra-3-32B-MLX-4bit": repo((ST, 18), base=("copy", "sand-lab/Sahra-3-32B"), tags=("mlx",), library="mlx"),
    "someone/Sahra-3-32B": repo((ST, 60)),                       # the same name, no word on where it comes from
    "someone/Sahra-3-32B-Uncut": repo((ST, 60), base=("made", "sand-lab/Sahra-3-32B")),
    "someone/Sahra-3-32B-lora": repo(("adapter_model.safetensors", 0.2), base=("adapter", "sand-lab/Sahra-3-32B")),
    "someone/Trap-9B": repo(("weights.pkl", 9), unsafe=("weights.pkl",), license_=None),
    "openai/gpt-seen-120b": repo((ST, 65), license_="apache-2.0"),
    "google/Closed-9B": repo((ST, 18), gated="manual", license_="closed"),
    "oasis/Oasis-H1-34B-Instruct": repo((ST, 60), likes=80),
}
ACCOUNTS = {"organizations/sand-lab": {"fullname": "Sand Research", "isVerified": True, "numFollowers": 300}, "organizations/packer": {"fullname": "Packer", "isVerified": False, "numFollowers": 900},
            "organizations/oasis": {"fullname": "Oasis Institute", "isVerified": False, "numFollowers": 2000}, "users/someone": {"fullname": "Some One", "numFollowers": 4}}
OASIS = '"publishedAt":"2026-01-05T09:00:00.000Z","upvotes":3,"slug":"oasis-h1-arabic","title":"Introducing Oasis-H1-Arabic: Arabic at Scale" ... "/blog/oasis/oasis-h1-arabic"'


ONLY_THERE = {"dune/Mirage-2-30B": dict(size=30, library=["safetensors"]), "dune/Mirage-2-30B-MLX": dict(size=30, library=["mlx"]), "mirrors/Sahra-3-32B-Base": dict(size=60, library=["safetensors"]),
              "nvidia/Oasis-H1-Arabic-34B": dict(size=40, library=["safetensors"]), "openai/Sahra-3-32B-X": dict(size=30, library=["safetensors"])}


def elsewhere(path, q):
    """ModelScope as it answers: every word is somewhere in the address."""
    if path == "/openapi/v1/models":
        words = q["search"].lower().split()
        return {"data": {"models": [{"id": m, "tags": ["library:" + x for x in r["library"]], "tasks": ["text-generation"], "file_size": int(r["size"] * 1e9), "downloads": 9, "likes": 1} for m, r in ONLY_THERE.items() if all(w in m.lower() for w in words)]}}
    mid = "/".join(path.split("/")[4:6])
    if path.startswith("/api/v1/models/") and mid in ONLY_THERE:
        if path.endswith("/repo/files"):
            return {"Data": {"Files": [{"Type": "blob", "Path": ST, "Size": int(ONLY_THERE[mid]["size"] * 1e9), "Revision": "d" * 40, "CommittedDate": 5}]}}
        return {"Data": {"Architectures": ["SeenForCausalLM"], "License": "Apache License 2.0", "Libraries": ONLY_THERE[mid]["library"], "Tasks": [{"Name": "text-generation"}], "Organization": {"Name": "x"}, "CreatedTime": 1790000000}}
    return None


class Hub:
    max_bytes = 10**7
    seen: list[str] = []
    status = 200
    limit_after = None
    modelscope = True

    def __init__(self, *a, **k):
        pass

    def host_allowed(self, url, redirect=False):
        return self.modelscope if "modelscope" in url else True

    def recent(self, url, age):
        return None

    def forget(self, age, room):
        pass

    def _cache_paths(self, url):
        folder = Path(tempfile.mkdtemp())
        return folder / "a.bin", folder / "a.json"

    def answer(self, url):
        parts, q = urlsplit(url), {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        path = unquote(parts.path)
        if parts.netloc == "modelscope.cn":
            return elsewhere(path, q)
        if path == "/api/models":
            words = q.get("search", "").lower().split()              # like the Hub: every word is somewhere in the address
            return [{"id": m, **{k: r[k] for k in ("tags", "pipeline_tag", "downloads", "likes")}} for m, r in MODELS.items() if all(w in m.lower() for w in words) and q.get("author", m.split("/")[0]) == m.split("/")[0]]
        if path == "/api/papers/search":
            return []
        if path.endswith("/overview"):
            return ACCOUNTS.get(path[len("/api/"):-len("/overview")])
        if path == "/api/models/old-lab/sahra-3-32b":                 # renamed: the Hub leads to the new address
            return dict(MODELS["sand-lab/Sahra-3-32B"], id="sand-lab/Sahra-3-32B")
        if path.startswith("/api/models/"):
            return dict(MODELS[path[12:]], id=path[12:]) if path[12:] in MODELS else None
        if path.endswith("registry.py"):
            return '_TEXT_GENERATION_MODELS = {\n    "SeenForCausalLM": ("seen", "SeenForCausalLM"),\n}'
        return {"/oasis": OASIS, "/blog/oasis/oasis-h1-arabic": "<p>3B, 7B and 34B. Try the chat.</p>"}.get(path)

    def get(self, url, use_cache=False):
        self.seen.append(url)
        limited = Hub.limit_after is not None and len(self.seen) > Hub.limit_after
        got = self.answer(url) if self.status == 200 and not limited else None
        if got is None:
            code = 429 if limited else 404 if self.status == 200 else self.status
            return FetchResult(url=url, ok=False, status_code=code, error="HTTP", retry_after=300 if code == 429 else 0)
        return FetchResult(url=url, ok=True, status_code=200, content=(got if isinstance(got, str) else json.dumps(got)).encode())

    def get_json(self, url, use_cache=False):
        self.seen.append(url)
        if self.status != 200:
            return None, FetchResult(url=url, ok=False, error="no route")
        ok = FetchResult(url=url, ok=True, status_code=200)
        if urlsplit(url).netloc == "api.github.com":
            return {"sha": "c" * 40}, ok
        rec = {"id": "r", "hardware": "dgx-spark", "backend": "vllm", "min_vidmem_gb": 128, "status": "optimized", "checkpoint": {"target_label": "nvidia/Sahra-3-32B-NVFP4"},
               "runtime": {"image": "nvcr.io/nvidia/vllm:26.10-py3"}, "serve": {"command": "vllm serve x --gpu-memory-utilization 0.6"}}
        return {"models": [{"id": "m", "recipes": [rec]}]}, ok


@pytest.fixture
def web(monkeypatch):
    Hub.seen, Hub.status, Hub.limit_after, Hub.modelscope = [], 200, None, True
    for module in (scout, hub):
        monkeypatch.setattr(module, "Fetcher", Hub)
    monkeypatch.setattr(hub, "_recipes", None)
    monkeypatch.setattr(scout.resources, "meminfo", lambda: {"MemTotal": 121.7, "MemAvailable": 117.0})
    return Hub


def rows(result):
    return {r["model_id"]: r for r in result["shortlist"]}


def test_a_name_finds_its_model_whoever_published_it_and_however_it_is_typed(web):
    for typed in ("Sahra 3 32B", "sahra-3-32b", "SAHRA_3_32B", "sahra3 32b", "sahra332b", "sand research sahra 3 32b", "sand-lab/Sahra-3-32B", "https://huggingface.co/sand-lab/Sahra-3-32B/tree/main", "Sahra 3 32B Instruct"):
        got = engine.lookup(typed)
        assert got["by_name"]["status"] == "found" and "sand-lab/Sahra-3-32B" in rows(got), typed
    got = engine.lookup("Sahra 3 32B")
    order = [r["model_id"] for r in got["shortlist"]]
    assert order[0] == "nvidia/Sahra-3-32B-NVFP4" and order[1] == "sand-lab/Sahra-3-32B"         # the copy with a recipe for this Spark, then the model itself
    assert order.index("sand-lab/Sahra-3-32B") < order.index("packer/Sahra-3-32B-GGUF") < order.index("someone/Sahra-3-32B-Uncut")
    assert got["installed"] == 0 and registry.list_models() == [] and not any("/resolve/" in u or u.endswith((ST, ".gguf")) for u in web.seen)
    assert "sand-lab/Sahra-3-400B" not in order


def test_every_model_says_where_it_stands_and_why(web):
    got = rows(engine.lookup("Sahra 3 32B"))
    word = {m: r["standing"]["word"] for m, r in got.items()}
    assert word["nvidia/Sahra-3-32B-NVFP4"] == "Ready to evaluate" and got["nvidia/Sahra-3-32B-NVFP4"]["assessment"]["origin"]["of"] == "sand-lab/Sahra-3-32B"
    assert word["packer/Sahra-3-32B-GGUF"] == "Needs review" and "a copy of sand-lab/Sahra-3-32B made by another publisher" in got["packer/Sahra-3-32B-GGUF"]["standing"]["note"]
    mine = got["sand-lab/Sahra-3-32B"]
    assert mine["publisher_trust"] == "verified" and word["sand-lab/Sahra-3-32B"] == "Needs review"
    assert all(x in mine["standing"]["note"] for x in ("Sand Research", "custom Python code", "vLLM does not list its architecture (NewForCausalLM)"))
    assert word["packer/Sahra-3-32B-MLX-4bit"] == "Does not run here" and "Apple" in got["packer/Sahra-3-32B-MLX-4bit"]["standing"]["note"]
    assert word["someone/Sahra-3-32B-lora"] == "Does not run here" and "adapter" in got["someone/Sahra-3-32B-lora"]["standing"]["note"]
    assert word["someone/Sahra-3-32B"] == "Unverified publisher"
    assert "has the name of" in got["someone/Sahra-3-32B"]["standing"]["note"] and got["someone/Sahra-3-32B"]["assessment"]["origin"]["kind"] == "unclear"
    packs = {p["label"]: p["fits"] for p in got["packer/Sahra-3-32B-GGUF"]["packings"]}
    assert packs == {"Q4_K_M": True, "F16": False} and got["packer/Sahra-3-32B-GGUF"]["standing"]["kind"] == "info"
    big = engine.lookup("Sahra 3 400B")["shortlist"][0]
    assert big["standing"]["word"] == "Does not run here" and "121.7 GiB" in big["standing"]["note"]
    assert engine.lookup("gpt seen 120")["shortlist"][0]["standing"]["word"] == "Ready to evaluate"
    assert engine.lookup("closed 9b")["shortlist"][0]["standing"]["word"] == "Access needed"
    assert provenance.assess(None, "sand-lab/Sahra-3-32B-DFlash2", MODELS["sand-lab/Sahra-3-32B-Base"])["blocking"] == ["a draft that speeds up another model, not a model of its own"]
    trap = engine.lookup("Trap 9B")["shortlist"][0]
    assert trap["standing"]["word"] == "Blocked" and "weights.pkl" in trap["standing"]["note"]


def test_a_model_that_was_only_announced_is_told_apart_from_one_that_does_not_exist(web):
    web.modelscope = False
    got = engine.lookup("Oasis-H1-Arabic 34B")["by_name"]
    assert got["status"] == "announced" and "Oasis Institute announced it (2026-01-05)" in got["message"] and "no weights" in got["message"]
    assert got["announced"][0]["url"] == "https://huggingface.co/blog/oasis/oasis-h1-arabic" and got["suggestions"][0] == "oasis/Oasis-H1-34B-Instruct"
    none = engine.lookup("Zebra Quartz 77")["by_name"]
    assert (none["status"], none["suggestions"], none["announced"]) == ("none", [], [])


def test_typos_and_former_names_lead_to_the_model(web):
    got = engine.lookup("Sahrra 3 32B")["by_name"]
    assert got["status"] == "none" and got["meant"] == "sahra 3 32b" and "Did you mean" in got["message"] and "sand-lab/Sahra-3-32B" in got["suggestions"]
    old = engine.lookup("old-lab/sahra-3-32b")
    assert old["by_name"]["renamed_to"] == "sand-lab/Sahra-3-32B" and [r["model_id"] for r in old["shortlist"]][0] == "sand-lab/Sahra-3-32B"


def test_sources_that_do_not_answer_and_limits_are_said(web):
    web.status = 500
    got = engine.lookup("Sahra 3 32B")
    assert got["by_name"]["status"] == "unreachable" and "internet connection" in got["by_name"]["message"]
    web.status, Hub.limit_after, Hub.seen = 200, 0, []
    assert "limits how much" in engine.lookup("Sahra 3 32B")["by_name"]["message"]
    Hub.limit_after = None
    from asaw.config import settings
    settings().data.setdefault("discovery", {})["max_versions_by_name"] = 2
    try:
        few = engine.lookup("Sahra 3 32B")
    finally:
        settings().data["discovery"].pop("max_versions_by_name")
    assert few["by_name"]["evaluated"] == 2 and len(few["by_name"]["not_evaluated"]) == few["by_name"]["matched"] - 2 > 0


@pytest.mark.parametrize("wanted, there, publisher, same", [
    ("qwen3", "Qwen3.5-9B", "", False), ("phi4", "Phi-4-mini-instruct", "", True), ("phi 4", "Phi-3-mini-4k-instruct", "", False), ("gpt oss 120", "gpt-oss-120b", "", True), ("gemma 4", "gemma-4-31B-it-GGUF", "", True),
    ("google gemma 4", "gemma-4-31B-it", "google Google", True), ("google", "gemma-4", "google", False), ("command a", "command-and-conquer", "", False), ("command a", "c4ai-command-a-03-2025", "", True),
    ("v4.1 flash", "DeepSeek-V4.1-Flash", "", True), ("deepseekv4.1flash", "DeepSeek-V4.1-Flash-Base", "", True), ("Flash NVFP4", "Flash", "", False), ("llama 3", "Llama-3.1-8B", "", False)])
def test_when_two_names_mean_the_same(wanted, there, publisher, same):
    assert (names.compare(names.take_apart(wanted), there, publisher) is not None) is same


def test_names_that_cannot_be_looked_up_are_refused_in_plain_words(web):
    for bad, part in (("", "Enter the name"), ("ab", "at least three"), ("--", "A model name has"), ("x" * 121, "A model name has"), ("name|rm -rf", "A model name has"), ("../../etc/passwd", "A model name has"),
                      ("nvidia/ab", "at least three"), ("a?b=c&d", "A model name has")):
        with pytest.raises(ValueError, match=part):
            engine.parse_name(bad)
    client, auth = TestClient(api.app), {"Authorization": "Bearer test-api-token"}
    assert client.post("/api/discovery/add", json={"name": "Sahra"}).status_code == 401
    assert client.post("/api/discovery/add", json={"name": "ab"}, headers=auth).status_code == 400
    assert web.seen == []


def test_the_list_of_searches_and_what_is_recorded(web):
    client, auth = TestClient(api.app), {"Authorization": "Bearer test-api-token"}
    for _ in range(12):
        engine.lookup("gpt seen 120")
    for _ in range(6):
        scout.scan(dry_run=True, query="sahra")
    listed = client.get("/api/discovery/scans", headers=auth).json()
    assert [r["kind"] for r in listed].count("scan") == 5 and [r["kind"] for r in listed].count("by_name") == 10
    assert next(r for r in listed if r["kind"] == "by_name")["shortlist"][0]["standing"]["word"] == "Ready to evaluate"
    assert engine.lookup("gpt seen 120", dry_run=False)["recorded_as_discovered"] == 1 and registry.get("openai/gpt-seen-120b")["state"] == "discovered"
    assert db.loads(db.one("SELECT params FROM discovery_scans ORDER BY id DESC LIMIT 1")["params"], {}) == {"query": "gpt seen 120", "by_name": True}


def test_being_on_the_list_adds_trust_and_nothing_else(web):
    src = hub.Sources()
    assert provenance.publisher(src, "nvidia")["level"] == "official" and provenance.publisher(src, "sand-lab")["level"] == "verified"
    assert provenance.publisher(src, "packer")["level"] == "established" and provenance.publisher(src, "someone")["level"] == provenance.publisher(src, "nowhere")["level"] == "unverified"
    code = "".join(Path(m.__file__).read_text() for m in (engine, names, provenance, hub))
    assert not re.search(r"\b(jais|falcon|inception|tiiuae)\b", code, re.I)                       # no model gets a rule of its own


def test_modelscope_is_asked_only_when_the_others_have_nothing(web):
    engine.lookup("Sahra 3 32B")
    assert not any("modelscope" in u for u in web.seen)
    got = engine.lookup("Mirage 2 30B")
    assert got["by_name"]["status"] == "found" and got["by_name"]["message"] == "Not on the Hugging Face Hub. ModelScope has 2 repositories by this name."
    one = rows(got)["dune/Mirage-2-30B"]
    assert one["standing"]["word"] == "Only on ModelScope" and one["license"] == "apache-2.0" and one["revision"] == "d" * 12 and one["fits_128gb"]
    assert rows(got)["dune/Mirage-2-30B-MLX"]["standing"]["word"] == "Does not run here"
    told = engine.lookup("Oasis-H1-Arabic 34B")                                                    # announced, and its weights are only there
    assert "Oasis Institute announced it" in told["by_name"]["message"] and "ModelScope has 1 repository" in told["by_name"]["message"]
    assert rows(told)["nvidia/Oasis-H1-Arabic-34B"]["publisher_trust"] == "unverified"             # a known name proves nothing on another site
    engine.lookup("Mirage 2 30B", dry_run=False)
    assert registry.list_models() == []                                                            # what cannot be evaluated is not recorded


def test_a_mirror_of_a_model_the_hub_has_is_not_offered_in_its_place(web):
    got = engine.lookup("mirrors/Sahra-3-32B-Base")["by_name"]                                      # that account is on ModelScope only, the model is not
    assert got["status"] == "none" and "from another publisher: sand-lab/Sahra-3-32B-Base" in got["message"]


def test_modelscope_can_be_turned_off(web):
    web.modelscope = False
    assert engine.lookup("Mirage 2 30B")["by_name"]["status"] == "none" and not any("modelscope" in u for u in web.seen)
