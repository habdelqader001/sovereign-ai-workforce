"""Finding models: the one engine behind "Search by model name" and "Describe your use case".

  1. find      every source is asked (`SOURCES`): NVIDIA's recipes, this Spark's shortlist and registry, and the whole
               Hugging Face Hub, whoever published there. Nobody is left out for not being on a list.
  2. resolve   what belongs together: the publisher's own repository, copies in other formats, models made from it.
               ModelScope is asked when nothing else has it (`fallback`).
  3. assess    who published it, license, harmful files, the engine that runs it (provenance.py), and whether it fits.

What a source is, is its class: one that finds models by name and by need. Another source is another class in SOURCES
(its host has to be in `fetch_allowlist`). Nothing is downloaded or installed, and what is found still takes the whole
way of evaluation and approval.
"""
from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable
from urllib.parse import quote

from .. import db
from ..config import settings
from ..inference import resources
from ..logging_utils import get_logger, log
from ..model_registry import registry
from . import modelscope, provenance
from .hub import HF, HOUR, TEXT, Limited, Sources
from .names import Query, compare, name_key, parse_name, respell, take_apart

logger = get_logger("discovery")
_KEPT = ("tags", "pipeline_tag", "downloads", "likes", "lastModified", "createdAt", "gated", "safetensors")
Rows = dict[str, dict[str, Any]]


# ---------------------------------------------------------------------------- the sources
class Catalog:
    """NVIDIA's recipe catalog: models somebody has already made run on this hardware."""
    origin = "NVIDIA's recipes for this Spark"

    def rows(self, src: Sources) -> list[dict[str, Any]]:
        hardware, rows = settings().get("hardware.target", "dgx-spark"), {}
        for model in src.recipes()[0]:
            for rec in model.get("recipes") or []:
                label = str((rec.get("checkpoint") or {}).get("target_label") or "")
                repo, here = "/".join(label.split("/")[:2]), rec.get("hardware") == hardware
                if repo.count("/") != 1:
                    continue
                row = rows.setdefault(repo, {"id": repo, "recipes": [], "origin": "NVIDIA's recipes, for other hardware", "modalities": model.get("modalities") or []})
                if here:
                    row["recipes"].append(rec)
                    row["origin"] = self.origin
        return list(rows.values())

    def by_name(self, src: Sources, query: Query) -> Iterable[dict[str, Any]]:
        return self.rows(src)

    def by_need(self, src: Sources, needs: list[Any]) -> Iterable[dict[str, Any]]:
        return [r for r in self.rows(src) if r["recipes"] and all(str((rec.get("checkpoint") or {}).get("target_label")).count("/") == 1 for rec in r["recipes"])]


class Here:
    """What this Spark already knows: its shortlist and its registry."""

    def by_name(self, src: Sources, query: Query) -> Iterable[dict[str, Any]]:
        return [{"id": c["model_id"], "origin": "this Spark's shortlist", "listed": True} for c in settings().candidates] + \
               [{"id": m["model_id"], "origin": "this Spark's model registry", "listed": True} for m in registry.list_models()]

    by_need = by_name


class Hub:
    """The Hugging Face Hub, all publishers."""

    def _all(self, src: Sources, asks: list[tuple[str, int, str, str]]) -> list[dict[str, Any]]:
        with ThreadPoolExecutor(max_workers=8) as workers:
            return [m | {"origin": a[3]} for a, got in zip(asks, workers.map(lambda a: src.models(a[0], a[1], a[2]), asks)) for m in got]

    def by_name(self, src: Sources, query: Query) -> Iterable[dict[str, Any]]:
        asks = [(f"search={quote(term, safe='')}", 100, sort, "Hugging Face Hub") for term in query.terms() for sort in ("downloads", "likes")]
        if query.org:
            asks += [(f"author={quote(query.org, safe='')}&search={quote(term, safe='')}", 100, "downloads", "Hugging Face Hub") for term in query.terms()]
        return self._all(src, asks)

    def by_need(self, src: Sources, needs: list[Any]) -> Iterable[dict[str, Any]]:
        asks: list[tuple[str, int, str, str]] = []
        for kind in TEXT[:2]:
            asks += [(f"pipeline_tag={kind}", 150, sort, "noticed on the Hub") for sort in ("trendingScore", "likes")]
        asks += [(f"author={org}", 40, "trendingScore", f"noticed on the Hub, from {org}") for org in settings().sources.get("publishers", {}).get("official", [])]
        spoken = [n for n in needs if n.kind == "language"]
        for n in spoken:
            asks += [(f"filter={n.code}&pipeline_tag={TEXT[0]}", 1000, "downloads", f"Hub search: language {n.name}"), (f"filter={n.code}&pipeline_tag={TEXT[1]}", 300, "downloads", f"Hub search: language {n.name}"),
                     (f"search={quote(n.words[0])}", 200, "downloads", f"Hub search: named for {n.name}")]
        for n in needs:
            for word in [*n.wider, *n.words][:3] if n.kind != "language" else []:
                w = quote(word)
                asks += [(f"search={w}&pipeline_tag={TEXT[0]}", 100, "downloads", f"Hub search: named for {n.name}"), (f"filter={w}&pipeline_tag={TEXT[0]}", 100, "downloads", f"Hub search: tagged {word}"),
                         (f"filter={w}&pipeline_tag={TEXT[1]}", 60, "downloads", f"Hub search: tagged {word}")]
                asks += [(f"filter={s.code}&search={w}", 60, "downloads", f"Hub search: {s.name}, named for {n.name}") for s in spoken]
        return self._all(src, asks)


SOURCES: list[Any] = [Catalog(), Here(), Hub()]


def _merge(rows: Rows, found: Iterable[dict[str, Any]]) -> Rows:
    for item in found:
        row = rows.setdefault(item["id"], {"id": item["id"], "recipes": [], "origin": item.get("origin") or "Hugging Face Hub"})
        row["recipes"] = row["recipes"] or item.get("recipes") or []
        for key in (*_KEPT, "listed", "modalities", "site"):
            if row.get(key) is None and item.get(key) is not None:
                row[key] = item[key]
    return rows


def by_need(src: Sources, needs: list[Any]) -> Rows:
    rows: Rows = {}
    for source in SOURCES:
        _merge(rows, source.by_need(src, needs))
    return rows


def fallback(src: Sources, asks: list[str], wanted: Any, rows: Rows, limit: int = 20) -> Rows:
    """What only ModelScope has: `wanted` picks and orders among its answers. A model that is on the Hub too is left out,
    also when it has another account's name there: the Hub's is the one that can be assessed and evaluated."""
    if not modelscope.allowed(src):
        return {}
    with ThreadPoolExecutor(max_workers=4) as workers:
        got = _merge({}, [m for found in workers.map(lambda ask: _unless_limited(modelscope.search, src, ask) or [], list(dict.fromkeys(asks))[:12]) for m in found])
        first = [m for m in wanted(got) if m not in rows][:limit]
        on_hub = lambda m: any(name_key(h["id"].split("/")[1]) == name_key(m.split("/")[1]) for h in _unless_limited(src.models, f"search={quote(m.split('/')[1], safe='')}", 20) or [])      # noqa: E731
        new = [m for m, there in zip(first, workers.map(on_hub, first)) if not there]
    src.elsewhere.update(new)
    return {m: got[m] for m in new}


# ---------------------------------------------------------------------------- one repository, looked at
def describe(src: Sources, row: dict[str, Any], info: dict[str, Any] | None = None, scan: bool = True) -> dict[str, Any] | None:
    """The facts of one repository with its assessment, or None when it cannot be read."""
    from .scout import Scout
    info = info or src.about(row["id"])
    if not info:
        return None
    assessed = provenance.assess(src, row["id"], info, bool(row.get("recipes")), scan)
    return Scout().describe(row["id"], row.get("recipes") or [], row["origin"], info=info, assessed=assessed)


# ---------------------------------------------------------------------------- a model by its name
def _original(rows: Rows, mid: str) -> str:
    """The repository a copy says it was made from; itself when it is no copy."""
    made = provenance.origin(mid, [str(t) for t in rows[mid].get("tags") or []])
    return made["of"] if made["kind"] == "copy" else mid


def matching(rows: Rows, query: Query, called: dict[str, str]) -> list[tuple[str, int]]:
    """The repositories that carry the name, with how many words more their own name has."""
    out = []
    for mid in rows:
        org, repo = mid.split("/", 1)
        if query.org and org.lower() != query.org.lower():
            continue
        got = compare(query.name, repo, org + " " + called.get(org, ""))
        if got:
            out.append((mid, got[1]))
    return out


def vocabulary(src: Sources) -> list[str]:
    """Words that models people use are called by, the most used first."""
    count: Counter[str] = Counter()
    for sort in ("downloads", "likes"):
        for m in src.json(f"/api/models?limit=1000&sort={sort}&direction=-1&expand[]=downloads", 7 * 24 * HOUR) or []:
            count.update({p for p in take_apart(str(m.get("id") or "").split("/")[-1]).parts if p.isalpha()} if isinstance(m, dict) else ())
    return [w for w, n in count.most_common() if n >= 2]


def announced(src: Sources, query: Query, publishers: list[str]) -> list[dict[str, Any]]:
    """Releases under this name that a publisher or a paper tells about. `repositories`: those the announcement leads to."""
    wanted = [p for p in query.name.parts if not (p[0].isdigit() and p[-1] in "bmt")]      # an announcement is about all sizes
    if not any(p.isalpha() and len(p) > 2 for p in wanted):
        return []
    says = lambda title: all(p in take_apart(title).parts or p in take_apart(title.replace(":", " ").replace(",", " ")).parts for p in wanted)      # noqa: E731
    out = []
    with ThreadPoolExecutor(max_workers=4) as workers:
        for who, listed in zip(publishers, workers.map(src.articles, publishers)):
            for art in listed:
                if says(art["title"] + " " + art["path"].split("/")[-1]):
                    page = src.text(art["path"])
                    linked = {m for m in re.findall(r"huggingface\.co/([\w.-]+/[\w.-]+)", page) if compare(query.name, m.split("/")[-1], who)}
                    out.append(art | {"publisher": who, "fullname": src.publisher(who).get("fullname") or who, "kind": "article", "repositories": sorted(linked)[:5]})
    if not out:
        for item in (src.json(f"/api/papers/search?q={quote(query.model)}", 24 * HOUR) or [])[:10]:
            paper = item.get("paper") if isinstance(item, dict) else None
            if paper and paper.get("id") and says(str(paper.get("title") or "")):
                out.append({"date": str(paper.get("publishedAt") or "")[:10], "title": " ".join(str(paper["title"]).split()), "url": f"{HF}/papers/{paper['id']}", "publisher": "", "fullname": "A research paper", "kind": "paper", "repositories": []})
    return sorted(out, key=lambda a: a["date"], reverse=True)[:3]


def relatives(src: Sources, query: Query) -> tuple[Rows, str | None]:
    """When nothing carries the name: models that share most of it, and the name as it was probably meant."""
    meant = respell(query, vocabulary(src))
    asks = [(f"search={quote(term, safe='')}", 60, "downloads", "Hugging Face Hub") for term in ([meant] if meant else []) + query.wider()]
    return _merge({}, Hub()._all(src, asks)), meant


def lookup(name: str, dry_run: bool = True) -> dict[str, Any]:
    """Find a model by name, whoever published it. Every repository that carries the name is resolved to its model and
    assessed; what cannot run here is said, never left out. When none does, the answer says which case it is: announced
    without weights, spelled differently, or unknown to every source. Nothing is downloaded or installed."""
    from .scout import gguf_packings, version_labels
    query, src, notes = Query.of(name), Sources(), []
    limit = max(1, int(settings().get("discovery.max_versions_by_name", 20)))
    device_gb = round(resources.meminfo().get("MemTotal", 0.0), 1)
    status, limited = "none", False
    rows: Rows = {}
    found: list[tuple[str, int]] = []
    shown: list[dict[str, Any]] = []
    unread: list[dict[str, str]] = []
    suggestions: list[str] = []
    news: list[dict[str, Any]] = []
    renamed = meant = None
    try:
        for source in SOURCES:
            _merge(rows, source.by_name(src, query))
        if query.org:                                          # an exact address, also one the repository had before
            info = src.about(f"{query.org}/{query.model.replace(' ', '-')}")
            now = str((info or {}).get("id") or (info or {}).get("modelId") or "")
            if info and now.count("/") == 1:
                _merge(rows, [{k: info.get(k) for k in _KEPT} | {"id": now, "origin": "Hugging Face Hub"}])
                if name_key(now) != name_key(f"{query.org}/{query.model}"):
                    renamed, query = now, Query(query.typed, now.split("/")[0], now.split("/")[1])
        found = matching(rows, query, {})
        near: Rows = {}
        if not found:
            near, meant = relatives(src, query)
            if not query.org:                                  # "google gemma 4": some of the words may name the publisher
                few = [o for o, _ in Counter(mid.split("/")[0] for mid in near if query.overlap(mid.split("/")[1]) >= 0.4).most_common(12)]
                with ThreadPoolExecutor(max_workers=8) as workers:
                    called = {o: str(who.get("fullname") or "") for o, who in zip(few, workers.map(src.publisher, few))}
                found = matching(near, query, called)
                _merge(rows, [near[m] for m, _ in found])
        for mid in [m for m, _ in found]:                       # the model a copy was made from belongs to the answer
            if rows[mid].get("tags") is None and len(found) <= 5:          # only a catalog named it so far
                rows[mid]["tags"] = (src.checked(mid) or {}).get("tags")
            first = _original(rows, mid)
            if first not in rows and not query.org and len(found) < limit and (got := compare(query.name, first.split("/")[-1], first.split("/")[0])):
                info = src.checked(first)
                if info:
                    _merge(rows, [{k: info.get(k) for k in _KEPT} | {"id": first, "origin": "the model other repositories were made from"}])
                    found.append((first, got[1]))
        if found:
            status = "found"
            shown, unread = _assessed(src, rows, found, limit, query)
            if shown and not renamed and all(d["publisher_trust"] == "unverified" for d in shown):      # only unknown accounts use this spelling
                near, meant = relatives(src, query)
                suggestions = sorted((m for m in near if meant and compare(Query(meant, None, meant).name, m.split("/")[1])), key=lambda m: (_original(near, m) != m, -(near[m].get("likes") or 0)))[:4]
                meant = meant if suggestions else None
        else:
            probable = Query(query.typed, None, meant) if meant else query
            scores = {mid: probable.overlap(mid.split("/")[1]) for mid in near}
            close = sorted((m for m in near if scores[m] >= 0.6 and near[m].get("pipeline_tag") in (*TEXT, None)), key=lambda m: (-round(scores[m], 1), -(near[m].get("likes") or 0) * 30 - (near[m].get("downloads") or 0)))
            who = [o for o, _ in Counter({m.split("/")[0]: 0 for m in close[:40]} | Counter(_original(near, m).split("/")[0] for m in close[:40])).most_common(12)]
            with ThreadPoolExecutor(max_workers=8) as workers:
                known = dict(zip(who, workers.map(lambda o: provenance.publisher(src, o), who)))
            houses = [o for o in who if provenance.RANK[known[o]["level"]] >= 2][:4]
            news = announced(src, query, ([query.org] if query.org else []) + [o for o in houses if o != query.org])
            level = lambda m: provenance.RANK[known[m.split("/")[0]]["level"]] if m.split("/")[0] in known else 0      # noqa: E731
            suggestions = list(dict.fromkeys(sorted(close[:40], key=lambda m: (-round(scores[m], 1), -min(2, level(m)), _original(near, m) != m, -(near[m].get("likes") or 0)))))[:4]
            status = "announced" if news else "none"
    except Limited:
        limited, status = True, "unreachable"
    if not shown and not found and not news and not src.answered:
        status = "unreachable"
    other = False
    if status != "found" or (shown and not suggestions and all(d["assessment"]["blocking"] for d in shown)):
        spelled = [query] + ([Query(query.typed, None, meant)] if meant and not any(compare(take_apart(meant), s.split("/")[1]) for s in suggestions) else [])
        more: list[tuple[str, int]] = []
        for asked in spelled:                                  # as it was typed first, then as it was probably meant
            only = fallback(src, asked.terms(), lambda got, q=asked: [m for m, _ in sorted(matching(got, q, {}), key=lambda x: x[1])], rows, limit)
            if only:
                _merge(rows, only.values())
                more = matching(only, asked, {})
                break
        if more:
            extra, left = _assessed(src, rows, more, limit, query)
            if extra:
                shown, unread, found, status, other = shown + extra, unread + left, found + more, "found", True

    recorded = 0
    for r in shown:
        info = r.pop("_info")
        known_here = registry.get(r["model_id"])
        r |= {"registry_state": known_here["state"] if known_here else None, "added_by_name": True, "version": version_labels(r["model_id"], info)}
        r["version"] += {"derived": [f"made from {r['assessment']['origin']['of']}"], "adapter": ["an adapter, not a whole model"]}.get(r["assessment"]["origin"]["kind"], [])
        packings, with_recipe = gguf_packings(info, r["model_id"]), {str((rec.get("checkpoint") or {}).get("target_label") or "").lower() for rec in rows[r["model_id"]]["recipes"]}
        for packing in packings:
            if (r["model_id"] + "/" + packing["file"]).lower() in with_recipe:
                packing["recipe"] = True                      # NVIDIA's catalog has a recipe for exactly this packing on this hardware
        if packings:                                          # one packing is loaded at a time, so each has its own answer
            fits = sum(1 for p in packings if p["fits"])
            r |= {"packings": packings, "fits_some_packing": fits > 0}
            if not r["fits_128gb"]:
                r["why"] = [w for w in r["why"] if not w.startswith("does not fit")] + ([f"{fits} of {len(packings)} packings fit; the largest does not"] if fits else ["none of its packings fits"])
        r["standing"] = provenance.standing(r["assessment"], bool(r["fits_128gb"] or r.get("fits_some_packing")), "; ".join(r["blocking"]))
        if not dry_run and not r["assessment"]["site"]:
            registry.upsert_discovered(r["model_id"], r["revision"], r["model_id"].split("/")[0], r["license"], r["suggested_roles"][0],
                                       (r["recipe"] or {}).get("backend") or ("llamacpp" if r["library"] == "llama.cpp" else "other"), r["size_gb"], [],
                                       {"publisher_trust": r["publisher_trust"], "custom_code": r["custom_code"], "gated": r["gated"], "downloads": r["downloads"], "last_modified": r["last_modified"],
                                        "scout_score": r["score"], "recipe_id": (r["recipe"] or {}).get("id"), "origin": "added by name: " + r["origin"]})
            recorded += 1
    runs = sum(1 for r in shown if r["standing"]["kind"] != "bad")
    by_name = {"query": query.typed, "publisher": query.org, "status": status, "message": _message(query, status, limited, shown, runs, news, renamed, meant, suggestions, other),
               "matched": len(found), "evaluated": len(shown), "fit": runs, "do_not_fit": len(shown) - runs, "suggestions": suggestions, "announced": news, "renamed_to": renamed, "meant": meant,
               "not_evaluated": unread[:40], "searched": {"repositories": len(rows), "questions": src.asked}}
    if unread:
        notes.append(f"{len(unread)} more repositor{'ies carry' if len(unread) != 1 else 'y carries'} the name: " + "; ".join(f"{i['model_id']} ({i['why']})" for i in unread[:6]))
    notes.append("No weights, containers or code were downloaded. Staging any candidate needs operator approval.")
    keep = ("model_id", "score", "size_gb", "license", "publisher_trust", "fits_128gb", "suggested_roles", "registry_state", "approvals_needed", "why", "origin", "added_by_name", "version", "packings",
            "fits_some_packing", "blocking", "pipeline_tag", "assessment", "standing")
    result = {"dry_run": dry_run, "scanned_at": db.now(), "recipes_commit": src.recipes()[1] if status != "unreachable" else None, "candidates": len(shown), "recorded_as_discovered": recorded, "installed": 0,
              "by_name": by_name, "notes": notes,
              "shortlist": [{k: r[k] for k in keep if k in r} | {"recipe_image": (r["recipe"] or {}).get("image"), "revision": r["revision"][:12], "memory": r["memory"] | {"device_gb": device_gb}} for r in shown]}
    db.insert("discovery_scans", {"ts": result["scanned_at"], "dry_run": int(dry_run), "params": {"query": query.typed, "by_name": True},
                                  "results": {"shortlist": result["shortlist"], "notes": notes, "by_name": by_name}})
    log(logger, "discovery_lookup", dry_run=dry_run, status=status, versions=len(shown), fit=runs, recorded=recorded, asked=src.asked)
    return result


def _unless_limited(ask: Any, *args: Any) -> Any:
    """What could be read is shown, also when the Hub stops answering halfway."""
    try:
        return ask(*args)
    except Limited:
        return None


def _assessed(src: Sources, rows: Rows, found: list[tuple[str, int]], limit: int, query: Query) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """The repositories that are looked at closely, in order: the model itself first, then its copies, then what was made
    from it; among equals the better known publisher, a recipe, and what most people use."""
    more, copies = dict(found), Counter(_original(rows, m) for m, _ in found)
    used = lambda m: (rows[m].get("likes") or 0) * 30 + (rows[m].get("downloads") or 0)      # noqa: E731
    first = sorted(more, key=lambda m: (more[m] > 0, rows[m].get("pipeline_tag") not in (*provenance.WRITES, None), not rows[m]["recipes"], _original(rows, m) != m, -copies[m], -used(m)))
    looked = first[:limit]
    with ThreadPoolExecutor(max_workers=8) as workers:
        infos = dict(zip(looked, workers.map(lambda m: _unless_limited(src.checked, m), looked)))
        described = dict(zip(looked, workers.map(lambda m: _unless_limited(describe, src, rows[m], infos[m]) if infos[m] else None, looked)))
    out = [d | {"_info": infos[m]} for m, d in described.items() if d]
    rank = lambda d: provenance.RANK[d["publisher_trust"]]      # noqa: E731
    for d in out:                                             # the same name from a less known account that names no origin
        if d["assessment"]["origin"]["kind"] == "original" and rank(d) < 4:
            twin = max((o for o in out if o is not d and rank(o) > rank(d) and o["assessment"]["origin"]["kind"] == "original" and not o["assessment"]["blocking"] and take_apart(o["model_id"].split("/")[1]).parts == take_apart(d["model_id"].split("/")[1]).parts), key=rank, default=None)
            if twin:
                provenance.doubt_origin(d["assessment"], twin["model_id"])
    asked = name_key(f"{query.org}/{query.model}")
    kinds = {"original": 0, "copy": 1, "derived": 2, "unclear": 3, "adapter": 4}

    def order(d: dict[str, Any]) -> tuple[Any, ...]:
        mid, made = d["model_id"], d["assessment"]["origin"]
        # NVIDIA's own copy with a recipe for this Spark is the one to run, so it comes before the original
        return (name_key(mid) != asked, rank(d) == 0, more[mid] > 0, bool(d["assessment"]["blocking"]), 0 if d["recipe"] else 1, kinds[made["kind"]], -rank(d),
                "conversational" not in (rows[mid].get("tags") or []), not d["fits_128gb"], more[mid], -used(mid))
    out.sort(key=order)
    unread = [{"model_id": m, "why": "it could not be read from the Hugging Face Hub just now"} for m, d in described.items() if not d]
    return out, unread + [{"model_id": m, "why": "not looked at closely"} for m in first[limit:]]


def _message(query: Query, status: str, limited: bool, shown: list[dict[str, Any]], runs: int, news: list[dict[str, Any]], renamed: str | None, meant: str | None, close: list[str], other: bool) -> str:
    typed = query.typed
    if other:
        n = sum(1 for r in shown if r["assessment"]["site"])
        return ("The Hugging Face Hub did not answer. " if limited else f"{news[0]['fullname']} announced it ({news[0]['date']}), without weights on the Hugging Face Hub. " if news else "Not on the Hugging Face Hub. ") \
            + f"ModelScope has {n} repositor{'ies' if n != 1 else 'y'} by this name."
    if status == "found":
        head = f"\"{typed}\" is now {renamed}. " if renamed else ""
        if not shown:
            return head + "It was found, but the Hugging Face Hub limits how much can be read at once. Try again in about five minutes."
        return head + (f"{len(shown)} repositories found; {runs} can run on this Spark." if len(shown) > 1 else f"Found {shown[0]['model_id']}. It {'can' if runs else 'cannot'} run on this Spark.") + (f" Did you mean \"{meant}\"?" if meant else "")
    if status == "announced":
        a = news[0]
        if a["repositories"]:
            return f"{a['fullname']} announced it ({a['date']}) and points to {a['repositories'][0]}, which could not be read."
        return f"{a['fullname']} {'describes' if a['kind'] == 'paper' else 'announced'} it ({a['date']}), but no weights to download were found on the Hugging Face Hub."
    if status == "unreachable":
        return "The Hugging Face Hub limits how much can be asked at once. Try again in about five minutes." if limited else "The sources did not answer. Check the Spark's internet connection and try again."
    same = next((m for m in close if query.org and name_key(m.split("/")[1]) == name_key(query.model)), None)
    if same:
        return f"The Hugging Face Hub has a model of this name from another publisher: {same}."
    return f"No model called \"{typed}\" was found on the Hugging Face Hub, in NVIDIA's recipes or on ModelScope." + (f" Did you mean \"{meant}\"?" if meant and close else "")
