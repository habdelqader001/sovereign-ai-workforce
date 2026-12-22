#!/usr/bin/env python3
"""Measure the running model's output speed on fixed prompts.

A quick before/after check for a runtime change (network, IPC, memory settings). It sends a few
synthetic prompts to the local model, changes nothing in the registry and stores nothing.

    .venv/bin/python scripts/throughput_probe.py            # the active model
    .venv/bin/python scripts/throughput_probe.py --json     # machine-readable

Every request asks for more text than --max-tokens allows, so each one produces the same number of
tokens and the runs are comparable. Speed still varies by a few percent between engine loads.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from asaw.config import settings
from asaw.inference.client import InferenceClient
from asaw.model_registry import registry
from asaw.prompt_adapters.compiler import compile_request

PROMPTS = [
    "Explain, in plain English and in at least 1,500 words, how a three-way match between a purchase order, "
    "a goods receipt and a supplier invoice works, and which errors it catches.",
    "Write a numbered list of 120 distinct one-line tips for reviewing supplier invoices. One tip per line.",
    "Write a long, fully commented Python module that parses a CSV of invoices, totals them by supplier and "
    "month, flags duplicates and prints a report. Include unit tests. Do not stop early.",
]


def ask(client: InferenceClient, profile, prompt: str, max_tokens: int, seed: int) -> dict:
    req = compile_request(profile, "assistant", prompt, thinking=False, max_tokens=max_tokens, seed=seed)
    res = client.chat(req)
    return {"status": res.status_code, "tokens": res.completion_tokens, "seconds": res.latency_s,
            "finish": res.finish_reason, "error": res.error if res.status_code != 200 else None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", default=None, help="model id (default: the active model)")
    parser.add_argument("--max-tokens", type=int, default=600)
    parser.add_argument("--repeats", type=int, default=2, help="sequential passes over the prompts")
    parser.add_argument("--parallel", type=int, default=4, help="requests sent at once in the concurrent pass")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    model = args.model or registry.active_model()
    profile = registry.effective_profile(model) if model else None
    if not profile:
        print("no active model with a prompt profile; pass --model", file=sys.stderr)
        return 2
    client = InferenceClient()
    if not client.health():
        print("the inference endpoint is not healthy; start the model first", file=sys.stderr)
        return 2
    seed = int(settings().get("evaluation.seed", 0))

    ask(client, profile, PROMPTS[0], 64, seed)                     # warm-up, not counted
    sequential = [ask(client, profile, p, args.max_tokens, seed) for _ in range(args.repeats) for p in PROMPTS]
    jobs = [PROMPTS[i % len(PROMPTS)] for i in range(args.parallel)]
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        concurrent = list(pool.map(lambda p: ask(client, profile, p, args.max_tokens, seed), jobs))
    wall = time.monotonic() - started

    failed = [r for r in sequential + concurrent if r["status"] != 200]
    seq_tokens, seq_seconds = sum(r["tokens"] for r in sequential), sum(r["seconds"] for r in sequential)
    summary = {
        "model": model, "endpoint": settings().inference_endpoint, "max_tokens": args.max_tokens,
        "sequential": {"requests": len(sequential), "tokens": seq_tokens, "seconds": round(seq_seconds, 2),
                       "tokens_per_second": round(seq_tokens / seq_seconds, 1) if seq_seconds else None,
                       "per_request_tokens_per_second": [round(r["tokens"] / r["seconds"], 1) if r["seconds"] else None
                                                         for r in sequential]},
        "concurrent": {"requests": len(concurrent), "tokens": sum(r["tokens"] for r in concurrent),
                       "wall_seconds": round(wall, 2),
                       "tokens_per_second": round(sum(r["tokens"] for r in concurrent) / wall, 1) if wall else None},
        "finish_reasons": sorted({str(r["finish"]) for r in sequential + concurrent}),
        "failed_requests": len(failed), "first_error": failed[0]["error"] if failed else None,
    }
    if args.json:
        print(json.dumps(summary, indent=1))
    else:
        s, c = summary["sequential"], summary["concurrent"]
        print(f"model {model} at {summary['endpoint']}")
        print(f"one at a time : {s['tokens_per_second']} tokens/s  ({s['requests']} requests, {s['tokens']} tokens, {s['seconds']} s)")
        print(f"{c['requests']} at once     : {c['tokens_per_second']} tokens/s in total  ({c['tokens']} tokens, {c['wall_seconds']} s)")
        print(f"finish reasons: {', '.join(summary['finish_reasons'])}; failed requests: {summary['failed_requests']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
