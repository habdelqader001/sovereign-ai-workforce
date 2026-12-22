"""`ai-workforce` command line. Thin wrapper over the same service layer the API uses."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from .config import settings


def _out(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def _approver(args: argparse.Namespace) -> tuple[str, str]:
    """Human-only actions need the approver token from the operator's environment or flag."""
    settings()
    expected = os.environ.get("ASAW_APPROVER_TOKEN", "")
    given = getattr(args, "approver_token", None) or os.environ.get("ASAW_APPROVER_TOKEN_INPUT", "")
    if not expected or given != expected:
        sys.exit("This action needs --approver-token (the value of ASAW_APPROVER_TOKEN in .env).")
    return getattr(args, "approver", None) or "operator", "human"


def cmd_models(args: argparse.Namespace) -> None:
    from . import pipeline
    from .model_registry import registry
    if args.action == "list":
        rows = registry.list_models()
        if args.json:
            return _out(rows)
        active = registry.active_model()
        print(f"{'MODEL':<52} {'STATE':<22} {'REV':<13} {'BACKEND':<9} {'GB':>6}  ROLE")
        for m in rows:
            mark = "*" if m["model_id"] == active else " "
            print(f"{mark}{m['model_id']:<51} {m['state']:<22} {(m['revision'] or '')[:12]:<13} {m['backend'] or '':<9} "
                  f"{m['size_gb'] or 0:>6.1f}  {m['role']}")
        print("\n* = active production model")
        for m in rows:
            rb = registry.last_rollback(m["model_id"])
            if rb:
                print(f"! {m['model_id']} was rolled back by {rb['by']} at {rb['at']}; it needs a new approval and activation")
    elif args.action == "discover":
        from .discovery.scout import scan
        _out(scan(dry_run=args.dry_run, query=args.query))
    elif args.action == "check":
        _out(pipeline.check_compatibility(args.model))
    elif args.action == "verify":
        _out(pipeline.verify_artifacts(args.model))
    elif args.action == "stage":
        actor, kind = _approver(args)
        _out(pipeline.stage_model(args.model, actor, kind, args.reason or "operator approved staging"))
    elif args.action == "serve":
        from .inference.manager import ModelManager
        _out(ModelManager().start(args.model, purpose=args.purpose, wait=not args.no_wait))
    elif args.action == "stop":
        from .inference.manager import ModelManager
        _out(ModelManager().stop("cli"))
    elif args.action == "validate":
        from .prompt_adapters.validation import validate_profile
        _out(validate_profile(args.model))
    elif args.action == "benchmark":
        from .evaluation.harness import run_benchmark
        _out(run_benchmark(args.model, suite=args.suite))
    elif args.action == "recommend":
        from .evaluation.recommend import recommendations
        _out(recommendations())
    elif args.action == "request-approval":
        from .evaluation.recommend import request_promotion
        _out(request_promotion(args.model, "cli"))
    elif args.action == "approve":
        actor, kind = _approver(args)
        row = registry.approve_model(args.model, actor, kind, args.reason or "operator approval")
        for a in registry.approvals("pending"):
            if a["subject"] == args.model:
                registry.decide_approval(a["id"], True, actor, args.reason or "")
        _out({"model": args.model, "state": row["state"]})
    elif args.action == "activate":
        actor, kind = _approver(args)
        _out({"model": args.model, "state": registry.activate(args.model, actor, kind, args.reason or "operator activation")["state"]})
    elif args.action == "reject":
        actor, kind = _approver(args)
        _out({"model": args.model, "state": registry.transition(args.model, "rejected", actor, kind, args.reason or "rejected")["state"]})
    elif args.action == "rollback":
        actor, kind = _approver(args)
        _out(registry.rollback(actor, kind, args.reason or "operator rollback"))
    elif args.action == "history":
        _out(registry.history(args.model))


def cmd_cookbooks(args: argparse.Namespace) -> None:
    from . import pipeline
    from .cookbooks.report import profile_markdown
    from .model_registry import registry
    if args.action == "inspect":
        result = pipeline.document_model(args.model)
        if args.json or not result.get("ok"):
            return _out(result)
        prof = registry.latest_profile(args.model)
        print(profile_markdown(prof) if prof else "no profile")
        print(f"\nSaved: {result['report']}")
    elif args.action == "sources":
        _out(registry.db.query("SELECT source_key, kind, trust, status, source_revision, sha256, bytes, changed, fetched_at, url "
                               "FROM cookbook_sources WHERE model_id=? ORDER BY id DESC LIMIT 60", [args.model]))


def cmd_prompts(args: argparse.Namespace) -> None:
    from .model_registry import registry
    from .prompt_adapters.compiler import compile_request
    prof = registry.effective_profile(args.model) if args.version is None else registry.latest_profile(args.model, args.version)
    if not prof:
        sys.exit("no profile; run: ai-workforce cookbooks inspect <model>")
    if args.action == "show":
        if args.json:
            return _out(prof.model_dump())
        req = compile_request(prof, args.role, "<the task content goes here>", task_instruction="<task instruction>")
        print(f"# {prof.model_id}  profile v{prof.profile_version} ({prof.profile_status})  role={args.role}  mode={req.mode}\n")
        for m in req.messages:
            print(f"--- {m['role']} ---\n{m['content']}\n")
        print("--- request parameters ---")
        _out(req.params)
        print("\n--- guidance ---")
        for g in prof.system_prompt_guidance:
            print(f"- {g}")
    elif args.action == "versions":
        _out(registry.profile_versions(args.model))
    elif args.action == "diff":
        _out(registry.diff_profiles(args.model, args.a, args.b))
    elif args.action == "tests":
        _out(registry.db.query("SELECT profile_version, test_name, passed, score, runtime_version, ts FROM profile_tests "
                               "WHERE model_id=? ORDER BY id DESC LIMIT 40", [args.model]))


def cmd_tasks(args: argparse.Namespace) -> None:
    from .orchestrator.workflow import get_job, list_jobs, run_job, submit_job
    if args.action == "run":
        job_id = submit_job(args.objective or "", example=args.example, evaluation_model=args.evaluate,
                            self_correction=args.self_correction, memory=args.memory, execution_mode=args.mode)
        result = run_job(job_id)
        _out(result)
    elif args.action == "list":
        _out(list_jobs())
    elif args.action == "show":
        _out(get_job(args.job, events=True))


def cmd_memory(args: argparse.Namespace) -> None:
    """The agent memory from the command line. A change made here is logged as made by the operator."""
    from .agent_memory import store
    needs_id = {"show", "edit", "enable", "disable", "delete"}
    if args.action in needs_id and args.note is None:
        raise ValueError(f"memory {args.action} needs the number of a note")
    if args.action == "list":
        _out({"counts": store.counts(), "notes": store.list_notes(args.status)})
    elif args.action == "add":
        _out(store.add(args.text or "", args.topic or ""))
    elif args.action == "show":
        note = store.get(args.note)
        if not note:
            raise ValueError("no such note")
        _out(note | {"log": store.log(100, args.note)})
    elif args.action == "edit":
        _out(store.edit(args.note, args.text, args.topic))
    elif args.action in ("enable", "disable"):
        _out(store.set_status(args.note, store.ACTIVE if args.action == "enable" else store.DISABLED))
    elif args.action == "delete":
        _out(store.delete(args.note))
    elif args.action == "recall":
        _out(store.recall(args.text or "", args.limit))
    elif args.action == "log":
        _out(store.log(args.limit or 200))


def cmd_system(args: argparse.Namespace) -> None:
    from . import pipeline
    if args.action == "status":
        _out(pipeline.status_summary())
    elif args.action == "approvals":
        from .model_registry import registry
        _out(registry.approvals(None if args.all else "pending"))
    elif args.action == "serve-api":
        import uvicorn
        cfg = settings()
        uvicorn.run("asaw.api.app:app", host=str(cfg.get("api.host", "127.0.0.1")), port=int(cfg.get("api.port", 8700)),
                    log_level="warning")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="ai-workforce", description="Sovereign AI Workforce (local, DGX Spark)")
    sub = p.add_subparsers(dest="group", required=True)

    m = sub.add_parser("models", help="registry, discovery, staging, serving, benchmarks, approvals")
    m.add_argument("action", choices=["list", "discover", "check", "verify", "stage", "serve", "stop", "validate", "benchmark",
                                      "recommend", "request-approval", "approve", "activate", "reject", "rollback", "history"])
    m.add_argument("model", nargs="?")
    m.add_argument("--dry-run", action="store_true")
    m.add_argument("--query", default=None)
    m.add_argument("--suite", default="smoke", choices=["smoke", "full", "heldout"])
    m.add_argument("--purpose", default="evaluation", choices=["evaluation", "production"])
    m.add_argument("--no-wait", action="store_true")
    m.add_argument("--reason", default=None)
    m.add_argument("--approver", default=None)
    m.add_argument("--approver-token", default=None)
    m.add_argument("--json", action="store_true")
    m.set_defaults(func=cmd_models)

    c = sub.add_parser("cookbooks", help="authoritative source retrieval and evidence")
    c.add_argument("action", choices=["inspect", "sources"])
    c.add_argument("model")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_cookbooks)

    pr = sub.add_parser("prompts", help="model-specific prompt profiles")
    pr.add_argument("action", choices=["show", "versions", "diff", "tests"])
    pr.add_argument("model")
    pr.add_argument("--role", default="executor")
    pr.add_argument("--version", type=int, default=None)
    pr.add_argument("-a", type=int, default=1)
    pr.add_argument("-b", type=int, default=2)
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(func=cmd_prompts)

    t = sub.add_parser("tasks", help="run and inspect agent jobs")
    t.add_argument("action", choices=["run", "list", "show"])
    t.add_argument("job", nargs="?")
    t.add_argument("--example", default=None)
    t.add_argument("--objective", default=None)
    t.add_argument("--evaluate", metavar="MODEL", default=None,
                   help="run a built-in synthetic example against a staged, validated model that is not approved yet")
    t.add_argument("--self-correction", type=int, default=None, metavar="ROUNDS",
                   help="with --objective: how often a check may send the work back for correction (0 = off; left out: the path the run takes decides)")
    t.add_argument("--mode", default="auto", choices=["auto", "fast", "standard", "deep"],
                   help="with --objective: how much planning, thinking and AI checking the run gets (auto: decided from the request and the documents)")
    t.add_argument("--memory", default="off", choices=["off", "read", "read_write"],
                   help="with --objective: use the notes in the agent memory (read), or use them and save new ones (read_write)")
    t.set_defaults(func=cmd_tasks)

    mem = sub.add_parser("memory", help="the notes agents keep between runs: list, add, edit, enable, disable, delete, log")
    mem.add_argument("action", choices=["list", "add", "show", "edit", "enable", "disable", "delete", "recall", "log"])
    mem.add_argument("note", nargs="?", type=int, help="the number of a note")
    mem.add_argument("--text", default=None, help="the note (add, edit), or the words to look for (recall)")
    mem.add_argument("--topic", default=None)
    mem.add_argument("--status", default=None, choices=["active", "disabled", "flagged"], help="list: only notes with this status")
    mem.add_argument("--limit", type=int, default=None)
    mem.set_defaults(func=cmd_memory)

    s = sub.add_parser("system", help="status, approvals, API server")
    s.add_argument("action", choices=["status", "approvals", "serve-api"])
    s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_system)

    args = p.parse_args(argv)
    needs_model = {"check", "verify", "stage", "serve", "validate", "benchmark", "request-approval", "approve", "activate",
                   "reject", "history"}
    if args.group == "models" and args.action in needs_model and not args.model:
        p.error(f"models {args.action} needs a model id")
    try:
        args.func(args)
    except Exception as exc:  # surface a clean message; details are in logs/asaw.jsonl
        sys.exit(f"error: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
