"""Recipes from places other than NVIDIA's catalog: how to run a model nobody has tested on this Spark.

Two sources, with a person's decision between them:

  vllm_recipe(...)   vLLM's own recipe collection. vLLM is the engine that runs here and its site is on the
                     trusted list, so it is read like the rest of the documentation.
  search(...)        model pages, code repositories and forums. Only after the approver said yes. Only the
                     model's name is sent out. What is found is rated from lowest to highest risk, and the
                     approver picks one.

Whatever the source, a page never decides how a container is started. All that is taken from it is the list
of options after "vllm serve <model>", and of those only the ones in OPTIONS below, each with a value of the
expected form. The container image, its isolation and its share of the memory are chosen here. Text from a
page is never given to a model and never run.
"""
from __future__ import annotations

import html
import ipaddress
import json
import math
import re
import shlex
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlparse

from .. import db
from ..config import settings
from ..logging_utils import get_logger, log
from .fetch import Fetcher, FetchResult
from .sanitizer import scan_untrusted

logger = get_logger("cookbooks.found_recipes")
HF = "https://huggingface.co"
LISTED = 12                  # sources shown
KV_GIB = 24.0                # memory kept for running requests when the model's own need is not known
SEQUENCES = 8                # requests at the same time, as in NVIDIA's recipes for this Spark
SPARK = re.compile(r"\b(dgx[ _-]?spark|gb10)\b", re.I)

_word = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,40}$").match


def _between(low: int, high: int) -> Callable[[str], bool]:
    return lambda value: value.isdigit() and low <= int(value) <= high


def _one_of(*names: str) -> Callable[[str], bool]:
    return lambda value: value in names


# The options a page may set: name -> None for a switch, else the test its value has to pass.
OPTIONS: dict[str, Any] = {
    "--tool-call-parser": _word, "--reasoning-parser": _word, "--enable-auto-tool-choice": None,
    "--max-model-len": _between(1024, 4_000_000), "--max-num-seqs": _between(1, 256), "--max-num-batched-tokens": _between(256, 1_000_000),
    "--quantization": _word, "--dtype": _one_of("auto", "bfloat16", "float16", "half"), "--kv-cache-dtype": _one_of("auto", "fp8", "fp8_e4m3"),
    "--tokenizer-mode": _one_of("auto", "hf", "mistral", "deepseek_v32"), "--config-format": _one_of("auto", "hf", "mistral"),
    "--load-format": _one_of("auto", "safetensors", "mistral"), "--enable-prefix-caching": None, "--async-scheduling": None, "--language-model-only": None,
}
OURS = {"--host": "", "--port": "", "--uds": "", "--api-key": "", "--served-model-name": "", "--download-dir": "", "--revision": "", "--model": "",
        "--gpu-memory-utilization": ""}        # set by this system in any case: not worth a remark
CODE = {"--trust-remote-code", "--tool-parser-plugin", "--reasoning-parser-plugin", "--logits-processors", "--middleware", "--worker-cls"}
MANY = {"--tensor-parallel-size", "--pipeline-parallel-size", "--data-parallel-size", "--nnodes"}


# ---------------------------------------------------------------------------- reading a command
def plain_text(page: str) -> str:
    """The text of an HTML page, one line per block, so that commands can be read in it."""
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    page = re.sub(r"(?i)<(br|/p|/pre|/div|/li|/tr|/h\d)\b[^>]*>", "\n", page)
    return html.unescape(re.sub(r"<[^>]+>", "", page))


def commands(text: str, model_id: str) -> list[dict[str, Any]]:
    """Every command in a text that serves exactly this model with vLLM: its options and the image it names."""
    text = (text or "")[:2_000_000].replace("\r", "")
    for name, value in re.findall(r"(?m)^[ \t$>]*(?:export[ \t]+)?([A-Z][A-Z0-9_]{0,40})=[\"']?([A-Za-z0-9._/:-]{1,120})[\"']?[ \t]*$", text):
        text = text.replace("${%s}" % name, value)
        text = re.sub(r"\$%s\b" % name, lambda _m, v=value: v, text)
    text = re.sub(r"\\[ \t]*\n", " ", text)
    out = []
    for line in text.splitlines():
        if len(line) > 6000 or "vllm" not in line.lower():
            continue
        image = re.search(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]*vllm[\w.-]*(?:[:@][\w.:-]+)?)(?=\s|$)", line)
        start = (re.search(r"\bvllm\s+serve\s+(.*)", line) or re.search(r"\bvllm\.entrypoints\.openai\.api_server\s+(.*)", line)
                 or (re.match(r"\s*(.*)", line[image.end():]) if image and "docker" in line else None))
        if not start:
            continue
        rest = re.split(r"\s(?:&&|\|\||[;|&#]|\d?>)|[;`]", " " + start.group(1), maxsplit=1)[0]
        try:
            words = shlex.split(rest)
        except ValueError:
            continue
        flags: dict[str, Any] = {}
        model, i = None, 0
        while i < len(words):
            word = words[i]
            if word.startswith("--"):
                name, has, value = word.partition("=")
                name = name.replace("_", "-")
                if not has and i + 1 < len(words) and not words[i + 1].startswith("-"):
                    value, has = words[i + 1], "="
                    i += 1
                flags[name] = value if has else True
            elif not word.startswith("-") and model is None:
                model = word
            i += 1
        if str(flags.get("--model") or model or "").lower() != model_id.lower():
            continue
        out.append({"flags": flags, "image": image.group(1) if image else None, "raw": re.sub(r"\s+", " ", line).strip()[:700],
                    "privileged": "--privileged" in line})
    return out


def keep_known(flags: dict[str, Any]) -> tuple[dict[str, Any], list[str], list[str]]:
    """(options that are used, options that are left out, what those would have asked for)."""
    kept: dict[str, Any] = {}
    left, asks = [], []
    for name, value in flags.items():
        if name in OURS:
            continue
        if name in OPTIONS:
            test = OPTIONS[name]
            if test is None:
                if value is True or str(value).lower() == "true":
                    kept[name] = True
                    continue
            elif isinstance(value, str) and test(value):
                kept[name] = value
                continue
        if name in MANY and str(value) == "1":
            continue
        left.append(name[:60])
        if name in CODE:
            asks.append("running code that comes with the model")
        elif name in MANY:
            asks.append("more than one GPU")
    return kept, left, sorted(set(asks))


# ---------------------------------------------------------------------------- vLLM's own collection
def vllm_recipe(fetcher: Fetcher, model_id: str) -> tuple[dict[str, Any] | None, FetchResult | None]:
    """vLLM's recipe for exactly this checkpoint, the one for a DGX Spark when there is one."""
    base = str((settings().sources.get("vllm_recipes") or {}).get("url") or "").rstrip("/")
    if not base:
        return None, None
    doc, res = fetcher.get_json(f"{base}/{quote(model_id)}.json")
    if not isinstance(doc, dict) or str(doc.get("hf_id", "")).lower() != model_id.lower():
        return None, res
    best = doc.get("recommended_command") or {}
    hardware = (doc.get("meta") or {}).get("hardware") or {}
    spark = next((k for k in hardware if SPARK.search(k.replace("_", " "))), None)
    path = (best.get("by_hardware") or {}).get(spark) if spark else None
    if isinstance(path, str) and path.startswith("/") and ".." not in path:
        special, _ = fetcher.get_json(base + path)
        if isinstance(special, dict):
            best = special.get("recommended_command") or special
    argv = [str(a) for a in best.get("argv") or []]
    tools = [str(a) for a in (((doc.get("features") or {}).get("tool_calling") or {}).get("args")) or []]
    if argv and "--tool-call-parser" not in argv:
        argv += tools
    found = commands(shlex.join(argv), model_id) if argv else []
    if not found:
        return None, res
    tested = spark is not None and hardware.get(spark) == "verified"
    return _candidate("vllm", "vLLM recipes", str((doc.get("meta") or {}).get("title") or model_id), f"{base}/{model_id}", "vLLM, the engine that runs models here",
                      found[0], date=str((doc.get("meta") or {}).get("date_updated") or ""), on_spark=tested,
                      min_version=str((doc.get("model") or {}).get("min_vllm_version") or "")), res


# ---------------------------------------------------------------------------- rating a source
def _candidate(kind: str, site: str, title: str, url: str, publisher: str, command: dict[str, Any], who: int = 0, why: str = "", date: str = "",
               on_spark: bool = False, min_version: str = "", text: str = "") -> dict[str, Any]:
    """One source with its settings and its risk: `who` is how little is known about the author (0 to 4)."""
    kept, left, asks = keep_known(command["flags"])
    if command.get("privileged"):
        asks = sorted(set(asks + ["full access to the machine"]))
    risk, reasons = who, [why] if why else []
    if on_spark:
        risk -= 1
        reasons.append("written for or tried on a DGX Spark")
    else:
        reasons.append("says nothing about a DGX Spark")
    old = _age_days(date)
    if old is not None and old > 365:
        risk += 1
        reasons.append("older than a year")
    for ask in asks:
        risk += 1
        reasons.append("asks for %s, which is left out" % ask)
    bad = [f for f in scan_untrusted(text, url) if f["pattern"] in ("instruction_override", "role_hijack", "exfiltration")] if text else []
    if bad:
        risk += 2
        reasons.append("the page has text of the kind used to trick AI systems; that text is not used")
    risk = max(0, risk)
    notes = []
    if "--tool-call-parser" not in kept:
        notes.append("does not say how the model calls tools, so agents may not be able to use it")
    return {"id": "", "kind": kind, "site": site, "title": title[:160], "url": url[:400], "publisher": publisher[:120], "date": (date or "")[:10], "on_spark": on_spark,
            "settings": kept, "left_out": left[:12], "image_named": command.get("image"), "min_version": min_version, "raw": command["raw"],
            "risk": risk, "level": "low" if risk <= 1 else "medium" if risk <= 3 else "high", "reasons": reasons, "notes": notes}


def _age_days(date: str) -> int | None:
    try:
        when = datetime.fromisoformat(date[:10]).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - when).days


def ranked(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lowest risk first; among equals the one that says how tools are called, then the one for a Spark, then the
    newest. Pages with the very same settings lead to the same result, so only the one with the lowest risk is
    listed, with the number of others that agree."""
    out = sorted(found, key=lambda c: c["date"], reverse=True)
    out.sort(key=lambda c: (c["risk"], bool(c["notes"]), not c["on_spark"]))
    short: list[dict[str, Any]] = []
    for item in out:
        twin = next((s for s in short if s["settings"] == item["settings"]), None)
        if twin is None:
            short.append(dict(item, others=[]))
        elif item["url"] != twin["url"] and item["url"] not in twin["others"]:
            twin["others"].append(item["url"])
    short = short[:LISTED]
    for number, item in enumerate(short, 1):
        item["id"] = "s%d" % number
        item["agree"] = len(item["others"])
        item["others"] = item["others"][:5]
    return short


# ---------------------------------------------------------------------------- the search outside
def sites() -> list[str]:
    """What the approver is told will be read."""
    cfg = settings().sources.get("recipe_search") or {}
    return ["Hugging Face model pages", "GitHub project pages"] + [str(f.get("name")) for f in cfg.get("forums") or []]


def public_page(url: str) -> str:
    """A page the approver named. It has to be an ordinary public https address: the Spark must not be made to
    look at something inside the local network. Returns the address to read."""
    url = (url or "").strip()
    parts = urlparse(url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme != "https" or not parts.hostname or parts.username or port not in (None, 443) or len(url) > 500:
        raise ValueError("Give the full address of a public page, starting with https://.")
    try:
        places = {item[4][0] for item in socket.getaddrinfo(parts.hostname, 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        raise ValueError(f"{parts.hostname} was not found.")
    if not places or not all(ipaddress.ip_address(p.split("%")[0]).is_global for p in places):
        raise ValueError("That address is not a public page.")
    blob = re.match(r"^https://github\.com/([\w.-]+/[\w.-]+)/blob/(.+)$", url)
    return "https://raw.githubusercontent.com/%s/%s" % blob.groups() if blob else url


def search(model_id: str, card: str = "", card_date: str = "", extra: str = "", stop: threading.Event | None = None,
           fetcher: Fetcher | None = None) -> dict[str, Any]:
    """Look for commands that serve this model. Returns {"sources": ranked, "unreachable": [...], "read": pages}."""
    cfg = settings().sources
    conf = cfg.get("recipe_search") or {}
    pubs = cfg.get("publishers") or {}
    official, known = {str(p).lower() for p in pubs.get("official") or []}, {str(p).lower() for p in pubs.get("known_third_party") or []}
    org, name = model_id.split("/", 1)
    forums = [f for f in conf.get("forums") or [] if f.get("host")]
    web = fetcher or Fetcher(allow=["huggingface.co", "api.github.com", "raw.githubusercontent.com"] + [f["host"] for f in forums], timeout=20.0)
    found: list[dict[str, Any]] = []
    unreachable: list[str] = []
    pages = [0]

    def get(url: str, site: str, first: bool = False) -> FetchResult | None:
        if stop is not None and stop.is_set():
            return None
        res = web.get(url)
        pages[0] += 1
        if not res.ok and first and site not in unreachable:
            unreachable.append(site)
        return res if res.ok else None

    def listing(url: str, site: str) -> Any:
        res = get(url, site, first=True)
        try:
            return json.loads(res.content) if res else None
        except ValueError:
            return None

    def add(kind: str, site: str, title: str, url: str, publisher: str, text: str, who: int, why: str, date: str = "", spark: bool = False) -> None:
        for command in commands(text, model_id)[:4]:
            found.append(_candidate(kind, site, title, url, publisher, command, who, why, date, spark or bool(SPARK.search(text[:200_000]) and _near(text, command)), text=text))

    if org.lower() in official:
        add("card", "Hugging Face", "The model's own page", f"{HF}/{model_id}", org, card, 0, "written by the model's publisher", card_date)
    else:
        add("card", "Hugging Face", "The model's own page", f"{HF}/{model_id}", org, card, 2, "written by the model's publisher, who is not on the trusted list", card_date)

    def hub_page(repo: dict[str, Any]) -> None:
        rid = str(repo.get("id") or "")
        if not re.match(r"^[\w.-]+/[\w.-]+$", rid) or rid.lower() == model_id.lower():
            return
        res = get(f"{HF}/{rid}/resolve/main/README.md", "Hugging Face")
        owner = rid.split("/")[0]
        who, why = ((0, "a trusted publisher") if owner.lower() in official else (2, "a known third party") if owner.lower() in known else (3, "its publisher is not on the trusted list"))
        if res:
            add("card", "Hugging Face", rid, f"{HF}/{rid}", owner, res.text, who, why, str(repo.get("lastModified") or ""))

    def project(repo: dict[str, Any]) -> None:
        full, branch = str(repo.get("full_name") or ""), str(repo.get("default_branch") or "main")
        if not re.match(r"^[\w.-]+/[\w.-]+$", full) or not re.match(r"^[\w./-]+$", branch):
            return
        res = get(f"https://raw.githubusercontent.com/{full}/{branch}/README.md", "GitHub")
        owner, stars = full.split("/")[0], int(repo.get("stargazers_count") or 0)
        if owner.lower() in official | {"nvidia", "vllm-project"}:
            who, why = 0, "a project of a trusted publisher"
        else:
            who, why = (3, f"its author is not on the trusted list; a widely used project ({stars:,} stars)") if stars >= 1000 else (4, f"its author is not on the trusted list; a little-used project ({stars:,} stars)")
        if res:
            add("project", "GitHub", full, f"https://github.com/{full}", owner, res.text, who, why, str(repo.get("pushed_at") or ""))

    sections: dict[tuple[str, int], bool] = {}

    def about_spark(forum: dict[str, Any], doc: dict[str, Any]) -> bool:
        """A topic in a forum's section for the DGX Spark is about one, also when no post says so."""
        section = doc.get("category_id")
        if SPARK.search(str(doc.get("title") or "")):
            return True
        if not forum.get("spark") or not isinstance(section, int):
            return False
        place = (forum["host"], section)
        if place not in sections:
            sections[place] = False
            for _ in range(2):                                # the section, and the one it belongs to
                res = get(f"https://{forum['host']}/c/{section}/show.json", forum["name"])
                try:
                    info = (json.loads(res.content).get("category") or {}) if res else {}
                except ValueError:
                    info = {}
                if SPARK.search("%s %s" % (info.get("name"), info.get("slug"))):
                    sections[place] = True
                section = info.get("parent_category_id")
                if sections[place] or not isinstance(section, int):
                    break
        return sections[place]

    def topic(forum: dict[str, Any], item: dict[str, Any]) -> None:
        host, tid = forum["host"], item.get("id")
        res = get(f"https://{host}/t/{tid}.json", forum["name"]) if isinstance(tid, int) else None
        try:
            doc = json.loads(res.content) if res else {}
        except ValueError:
            return
        posts = [p for p in ((doc.get("post_stream") or {}).get("posts") or [])[:20] if isinstance(p, dict)]
        here = bool(posts) and about_spark(forum, doc)
        for post in posts:
            staff = bool(post.get("staff") or post.get("admin") or post.get("moderator"))
            solved = bool(post.get("accepted_answer"))
            who, why = (1, f"a post by the staff of the {forum['name']}") if staff else (2, "a forum post marked as the solution") if solved else (3, "a forum post by a user")
            text = plain_text(str(post.get("cooked") or ""))
            add("forum", forum["name"], str(doc.get("title") or "A forum topic"), f"https://{host}/t/{tid}/{int(post.get('post_number') or 1)}",
                str(post.get("username") or "unknown"), text, who, why, str(post.get("created_at") or ""), here)

    jobs: list[tuple[Callable[..., None], tuple]] = []
    hub = listing(f"{HF}/api/models?search={quote(name)}&sort=downloads&direction=-1&limit=10&full=true", "Hugging Face")
    jobs += [(hub_page, (repo,)) for repo in (hub if isinstance(hub, list) else []) if isinstance(repo, dict)]
    seen: set[str] = set()
    for query in (f"{name} vllm in:name,description,readme", f"{name} org:{org}", f"{name} spark in:name,description,readme"):
        answer = listing(f"https://api.github.com/search/repositories?q={quote(query)}&per_page=8", "GitHub")
        for repo in (answer.get("items") or []) if isinstance(answer, dict) else []:
            if repo.get("full_name") not in seen:
                seen.add(repo.get("full_name"))
                jobs.append((project, (repo,)))
    for forum in forums:
        answer = listing(f"https://{forum['host']}/search.json?q={quote(name + ' vllm serve')}", forum["name"])
        jobs += [(topic, (forum, item)) for item in ((answer.get("topics") or [])[:8] if isinstance(answer, dict) else []) if isinstance(item, dict)]

    def work(job: tuple[Callable[..., None], tuple]) -> None:
        try:
            job[0](*job[1])
        except Exception as exc:                              # one odd page must not end the search
            log(logger, "recipe_page_failed", model=model_id, error=f"{type(exc).__name__}: {exc}"[:200])

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(work, jobs))
    if extra and not (stop is not None and stop.is_set()):
        address = public_page(extra)
        host = str(urlparse(address).hostname)
        res = (fetcher or Fetcher(allow=[host], redirect_allow=[host], timeout=20.0)).get(address)
        pages[0] += 1
        if res.ok:
            text = plain_text(res.text) if re.search(r"(?i)<(html|body|pre|p)\b", res.text[:20000]) else res.text
            add("link", host, "The page you named", extra.strip(), host, text, 3, "a page you named; its author is not known here")
        else:
            unreachable.append(host)
    log(logger, "recipe_search", model=model_id, pages=pages[0], found=len(found), unreachable=unreachable)
    return {"sources": ranked(found), "unreachable": unreachable, "read": pages[0]}


def _near(text: str, command: dict[str, Any]) -> bool:
    """Is the Spark mentioned around the command, not somewhere else in a long page?"""
    if len(text) < 6000:
        return True
    first = str(next(iter(command["flags"]), "")) or "vllm serve"
    at = text.find(first)
    return bool(SPARK.search(text[max(0, at - 2500):at + 2500])) if at >= 0 else False


# ---------------------------------------------------------------------------- from settings to a runtime
PROBE = r"""
import importlib.metadata as m, importlib.util as u, json, os, re
root = u.find_spec("vllm").submodule_search_locations[0]
def names(*paths):
    for path in paths:
        try:
            with open(os.path.join(root, path)) as f:
                got = re.findall(r'^\s+"([\w.-]+)": ?\(', f.read(), re.M)
            if got: return got
        except OSError: pass
    return []
print(json.dumps({"version": m.version("vllm"), "models": names("model_executor/models/registry.py"),
    "tools": names("tool_parsers/__init__.py"), "reasoning": names("reasoning/__init__.py")}))
"""


def probe_image(image: str, digest: str) -> dict[str, Any]:
    """What an image that is on this machine can run: read from its files, with no network and no GPU."""
    kept = db.kv_get("image_probe:" + digest)
    if isinstance(kept, dict):
        return kept
    try:
        done = subprocess.run(["docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL", "--entrypoint", "python3", image, "-c", PROBE],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        facts = json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        facts = {}
    if facts:
        db.kv_set("image_probe:" + digest, facts)
    return facts


def _version(text: str) -> tuple[int, ...]:
    found = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(p or 0) for p in found.groups()) if found else ()


def lacks(facts: dict[str, Any], architecture: str, options: dict[str, Any], min_version: str = "") -> str | None:
    """Why an image cannot run this, or None. Where the image's files do not say, it is given the benefit of the doubt."""
    if facts.get("models") and architecture and architecture not in facts["models"]:
        return "does not know this kind of model"
    if facts.get("tools") and options.get("--tool-call-parser") and options["--tool-call-parser"] not in facts["tools"]:
        return "has no tool-call reader called %s" % options["--tool-call-parser"]
    if facts.get("reasoning") and options.get("--reasoning-parser") and options["--reasoning-parser"] not in facts["reasoning"]:
        return "has no reasoning reader called %s" % options["--reasoning-parser"]
    if min_version and facts.get("version") and _version(facts["version"]) < _version(min_version):
        return "is older than the version this model needs"
    return None


_images: dict[str, Any] = {}


def _catalog_images() -> set[str]:
    """The vLLM images of NVIDIA's recipes for this hardware. Kept for ten minutes: a search asks once per source."""
    if "names" not in _images or time.monotonic() - _images["at"] > 600:
        from ..discovery.scout import Scout
        index, _commit = Scout().recipe_index()
        _images.update(at=time.monotonic(), names={((r.get("runtime") or {}).get("image") or "") for recipes in index.values() for r in recipes
                                                   if r.get("backend") == "vllm"})
    return _images["names"]


def choose_image(architecture: str, options: dict[str, Any], min_version: str = "") -> dict[str, Any] | None:
    """The container: the one the production model already uses when it can run this model, else the newest
    official vLLM image that NVIDIA's own recipes use on this hardware. Never one that a page names."""
    from ..inference.manager import ModelManager
    from ..model_registry import registry
    mgr = ModelManager()
    allowed = tuple((settings().sources.get("container_trust") or {}).get("official") or [])
    active = registry.active_model()
    runtime = ((registry.get(active) or {}).get("runtime") or {}) if active else {}
    image = runtime.get("image")
    if image and str(image).startswith(allowed):
        digest = mgr.image_digest(image)
        facts = probe_image(image, digest) if digest else {}
        if facts and lacks(facts, architecture, options, min_version) is None:
            return {"image": image, "digest": digest, "version": facts.get("version"), "checked": True}
    names = _catalog_images()
    tagged = sorted((n for n in names if n.startswith("vllm/vllm-openai:v") and n.startswith(allowed) and re.search(r":v\d+\.\d+\.\d+$", n)), key=_version_of_tag, reverse=True)
    if not tagged or (min_version and _version_of_tag(tagged[0]) < _version(min_version)):
        return None
    digest = mgr.image_digest(tagged[0])
    facts = probe_image(tagged[0], digest) if digest else {}
    if facts and lacks(facts, architecture, options, min_version):
        return None
    return {"image": tagged[0], "digest": digest, "version": tagged[0].rsplit(":v", 1)[1], "checked": bool(facts)}


def _version_of_tag(image: str) -> tuple[int, ...]:
    return _version(image.rsplit(":", 1)[-1])


def memory_plan(weights_gib: float, config: dict[str, Any], options: dict[str, Any], total_gib: float | None = None) -> dict[str, Any]:
    """This Spark's share of memory for the engine, and the context length that fits in it."""
    from ..inference import resources
    cfg = settings()
    total = total_gib or resources.meminfo().get("MemTotal", 0.0) or 121.0
    reserves = sum(float(cfg.get("memory." + k, d)) for k, d in (("runtime_overhead_gb", 6), ("control_plane_gb", 2), ("sandbox_reserve_gb", 4), ("os_margin_gb", 8)))
    text = config.get("text_config") if isinstance(config.get("text_config"), dict) else config
    native = text.get("max_position_embeddings")
    length = min([int(n) for n in (native, options.get("--max-model-len")) if str(n or "").isdigit()] or [0])
    heads = text.get("num_key_value_heads") or text.get("num_attention_heads")
    size = text.get("head_dim") or ((text.get("hidden_size") or 0) // (text.get("num_attention_heads") or 1))
    per_token = (text.get("num_hidden_layers") or 0) * (heads or 0) * (size or 0) * 4 / 2 ** 30       # keys and values, two bytes each
    most = (total - reserves) / total
    want = weights_gib * 1.1 + 2.0 + max(KV_GIB, 1.2 * per_token * length)
    share = math.floor(min(most, max(0.15, want / total)) * 100) / 100
    room = share * total - weights_gib * 1.1 - 2.0
    if per_token and length and per_token * length > room > 0:
        length = int(room / per_token) // 1024 * 1024
    return {"share": share, "max_model_len": length or None}


def as_recipe(source: dict[str, Any], model_id: str, weights_gb: float, config: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """(a recipe in the form of NVIDIA's catalog, the image's pinned digest in the form of its test report, why not)."""
    options = {name: value for name, value in source["settings"].items() if name in OPTIONS}       # looked at again: this is what runs
    options, _left, _asks = keep_known(options)
    architecture = str(((config.get("architectures") or [""]) or [""])[0])
    image = choose_image(architecture, options, source.get("min_version") or "")
    if image is None:
        return None, None, "No official container is known that can run this kind of model on a DGX Spark."
    plan = memory_plan(weights_gb * 1e9 / 2 ** 30, config, options)
    if plan["share"] <= 0:
        return None, None, "This machine has no memory left for a model once the app's reserves are kept free."
    if options.get("--tool-call-parser"):
        options["--enable-auto-tool-choice"] = True
    options.setdefault("--max-num-seqs", str(SEQUENCES))
    if plan["max_model_len"]:
        options["--max-model-len"] = str(plan["max_model_len"])
    words = ["vllm", "serve", model_id, "--host", "0.0.0.0", "--port", "8000", "--gpu-memory-utilization", "%.2f" % plan["share"]]
    for name in sorted(options):
        words += [name] if options[name] is True else [name, str(options[name])]
    origin = {k: source.get(k) for k in ("kind", "site", "title", "url", "publisher", "date", "on_spark", "risk", "level", "reasons", "left_out", "notes", "raw")}
    recipe = {
        "id": "found/%s/%s" % (source["kind"], model_id), "hardware": "dgx-spark", "backend": "vllm", "backend_version": image["version"],
        "status": "not from NVIDIA: " + source["site"], "checkpoint": {"target_label": model_id, "draft_label": None},
        "runtime": {"kind": "container", "image": image["image"], "setup_command":
                    "docker run --rm -it --gpus all --ipc host --network host --shm-size=16g --ulimit memlock=-1 --ulimit stack=67108864 "
                    "-v ~/.cache/huggingface:/root/.cache/huggingface --entrypoint /bin/bash " + image["image"]},
        "serve": {"command": shlex.join(words), "port": 8000, "api_model": model_id},
        "limitations": ["These settings come from %s (%s), not from NVIDIA." % (source["site"], source["url"])], "origin": origin,
    }
    return recipe, {"software": {"runtime_revision": image["digest"]}} if image["digest"] else None, ""


def is_found(recipe: dict[str, Any] | None) -> bool:
    return bool(recipe and recipe.get("origin"))
