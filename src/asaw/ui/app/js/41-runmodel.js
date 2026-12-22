  // ============================================================ run model
  // deriveRun(job) turns one job record and its audit events into the structure the trace view and
  // the agent workspace draw: who acted, in which order, for how long, with which tools. It reads
  // only what the server recorded. It has no access to the page, so it can be checked on its own.
  const ROLE_LABEL = { router: "Router", reader: "Reader", planner: "Planner", extractor: "Extractor", executor: "Executor", desktop: "Desktop agent", verifier: "Verifier", writer: "Writer", assistant: "Assistant", orchestrator: "Orchestrator",
    memory_keeper: "Memory keeper" };
  const ROLE_ICON = { router: "route", reader: "scan", planner: "list", extractor: "file", executor: "terminal", desktop: "monitor", verifier: "approvals", writer: "message", outcome: "target", assistant: "bot", memory_keeper: "database" };
  const CHECK_LABEL = { evidence_check: "Evidence check", recomputation: "Recomputation", report_check: "Report check", orchestrator: "Verification",
    verifier: "Verifier's verdict", program_checks: "Program checks", final_checks: "Citation and file checks" };
  const EVENT_LABEL = { llm_call: "Model call", tool_call: "Tool call", policy_decision: "Policy decision", security_flag: "Security flag", structured_output: "Structured answer",
    verification: "Check", phase_done: "Phase finished", routing: "Routing decision", plan_accepted: "Plan accepted", plan_rejected: "Plan rejected", job_finished: "Run finished",
    execution: "Execution path", evidence: "Evidence prepared", documents: "Documents", memory_recall: "Memory look-up", memory_write: "Memory write" };
  function eventLabel(type) { return own(EVENT_LABEL, type) || human(type); }
  // A step of self-correction is named after what it follows: "s3r1" reworks what the check in step s3
  // found and "s3c1" checks it again (round 1); "end1f" and "end1r" write files and the report again
  // after the checks at the end of the run.
  function correctionOf(key) {
    const k = String(key || "");
    let m = /^(s\d+)([rc])(\d+)$/.exec(k);
    if (m) return { kind: m[2] === "r" ? "rework" : "recheck", of: m[1], round: Number(m[3]) };
    m = /^end(\d+)([fr])$/.exec(k);
    return m ? { kind: m[2] === "f" ? "repair" : "rewrite", of: "report", round: Number(m[1]) } : null;
  }
  function correctionText(f) {
    if (f.kind === "rework") return "Corrects what the check in " + f.of + " found (round " + f.round + ").";
    if (f.kind === "recheck") return "Checks the corrected results again (round " + f.round + " after " + f.of + ").";
    if (f.kind === "repair") return "Writes the files that would not load again (round " + f.round + ").";
    return "Writes the report again without the citations that have no document behind them (round " + f.round + ").";
  }
  function correctionSub(f) {
    return f.kind === "rework" ? "rework " + f.round + " after " + f.of : f.kind === "recheck" ? "check again " + f.round + " after " + f.of
      : f.kind === "repair" ? "files again, round " + f.round : "report again, round " + f.round;
  }
  function stageKeyOfLabel(label) {
    const s = String(label || "");
    if (s === "plan") return "plan";
    const generic = /^(s\d+(?:[rc]\d+)?|end\d+[fr])_/.exec(s);
    if (generic) return generic[1];
    const fixed = /^(extraction|analysis|verification|report|memory)(?:_|$)/.exec(s);
    return fixed ? fixed[1] : null;
  }
  function stepNameOfLabel(label, key) {
    let s = String(label || "");
    if (key && s.indexOf(key + "_") === 0) s = s.slice(key.length + 1);
    return s.replace(/_/g, " ").replace(/step(\d+)/, "step $1");
  }
  function evMs(e) { const d = parseTime(e.ts); return d ? d.getTime() : null; }
  function deriveRun(job) {
    const events = Array.isArray(job.events) ? job.events : [];
    const result = job.result && typeof job.result === "object" ? job.result : {};
    const budgets = job.budgets && typeof job.budgets === "object" ? job.budgets : {};
    const kind = budgets.kind || (result.phases && own(result.phases, "extraction") ? "vendor_review" : "generic");
    const active = jobActive(job);
    // Step keys and tool names come from the run (a tool name is whatever the model asked for), so the
    // lookups below are objects without a prototype: no name can collide with a built-in property.
    const run = { id: job.id, status: job.status, active: active, kind: kind, routing: null, plan: null, finished: null, execution: null, stages: [], byKey: Object.create(null), calls: 0, toolCalls: 0, denials: 0, flags: 0,
      modelSeconds: 0, promptTokens: 0, completionTokens: 0, t0: null, t1: null, model: (result.model && result.model.model_id) || null,
      memory: { start: null, writes: [], skipped: null } };
    const planSteps = result.plan && Array.isArray(result.plan.subtasks) ? result.plan.subtasks : null;
    const stage = function (key, type, role) {
      if (run.byKey[key]) return run.byKey[key];
      const s = { key: key, type: type || null, role: role || (type ? MIRROR.type_role[type] : null) || null, description: null, calls: [], tools: Object.create(null), toolCalls: 0, denials: 0, flags: [], checks: [],
        structured: [], events: [], start: null, end: null, seconds: null, info: null, done: false, started: false, status: "queued", error: null, fix: correctionOf(key) };
      run.byKey[key] = s;
      if (key === "documents") run.stages.unshift(s); else run.stages.push(s);          // the documents are read before anything is planned
      return s;
    };
    const dropStage = function (key) { run.stages = run.stages.filter(function (s) { return s.key !== key; }); delete run.byKey[key]; };
    const reading = function () { return stage("documents", "documents", "reader"); };
    // A live run always has a planner step, even before its first event: created up front, it keeps its
    // place and the steps after it do not shift when the planner's first call is recorded.
    if (active) stage("plan", "plan", "planner");
    let cur = null, curCall = null;
    for (const e of events) {
      const p = e.payload && typeof e.payload === "object" ? e.payload : {}, ms = evMs(e);
      if (ms !== null) { if (run.t0 === null || ms < run.t0) run.t0 = ms; if (run.t1 === null || ms > run.t1) run.t1 = ms; }
      if (e.type === "routing") { run.routing = { seq: e.seq, ts: ms, payload: p }; if (p.model_id) run.model = p.model_id; continue; }
      // Which path the run takes, and every time it moved to a deeper one.
      if (e.type === "execution") {
        if (p.action === "escalated" && run.execution) { run.execution.path = p.to; run.execution.escalations.push({ from: p.from, to: p.to, why: p.why }); }
        else run.execution = { requested: p.requested, path: p.path, why: Array.isArray(p.why) ? p.why : [], escalations: [] };
        if (run.execution.path !== "deep" && p.action !== "escalated" && run.byKey.plan && !run.byKey.plan.calls.length) dropStage("plan");      // a plan made later stands where it was made
        continue;
      }
      if (e.type === "evidence") continue;
      if (e.type === "job_finished") { run.finished = { seq: e.seq, ts: ms, payload: p }; continue; }
      // What the orchestrator did with the agent memory belongs to the run, not to the step that happened to be working.
      if (e.type === "memory_recall" && e.actor === "orchestrator") { run.memory.start = { seq: e.seq, ts: ms, payload: p }; continue; }
      if (e.type === "memory_write" && e.actor === "orchestrator") { run.memory.skipped = p.reason ? String(p.reason) : null; continue; }
      if (e.type === "documents") {
        const ds = reading();
        ds.started = true; ds.events.push(e);
        if (ds.start === null) ds.start = ms;
        ds.reading = ds.reading || {};
        if (p.step === "read" && isNum(p.done)) { ds.reading.read = p.done; ds.reading.of = p.of; }
        else if (p.step === "pictures") { ds.reading.pictures = p.pages_done; ds.reading.picturesOf = p.of; }
        else if (p.step === "done") ds.reading.summary = p;
        if (p.error) ds.reading.error = String(p.error);
        continue;
      }
      if (e.type === "llm_call") {
        // A page read off a picture is the reader's call. Before planning it belongs to the reading of the
        // documents; later a tool asked for it, and it is listed with the step that was working without
        // becoming that step's current call (the tool result that follows belongs to the agent's call).
        const byReader = e.actor === "reader";
        const early = byReader && (!cur || (run.byKey.documents && !run.byKey.documents.done));
        const key = early ? "documents" : byReader ? cur.key : (stageKeyOfLabel(p.label) || (cur ? cur.key : "plan"));
        const m = /^s\d+_([a-z]+)_/.exec(String(p.label || "")), fix = correctionOf(key);
        const target = key === "plan" ? stage("plan", "plan", "planner") : key === "documents" ? reading()
          : stage(key, fix ? fix.kind : key === "memory" ? "memory" : m ? m[1] : (MIRROR.vendor_review_phases.indexOf(key) >= 0 ? key : null), e.actor);
        if (!byReader) { cur = target; if (!cur.role) cur.role = e.actor; }
        const lat = isNum(p.latency_s) ? p.latency_s : 0;
        const call = { seq: e.seq, ts: ms, label: String(p.label || ""), step: stepNameOfLabel(p.label, key === "plan" || byReader ? null : key), role: e.actor, start: ms !== null ? ms - lat * 1000 : null, end: ms, latency: lat,
          mode: p.mode, promptTokens: p.prompt_tokens, completionTokens: p.completion_tokens, finish: p.finish_reason, status: p.status_code, error: p.error || null,
          structured: !!p.structured, toolsOffered: Array.isArray(p.tools_offered) ? p.tools_offered : [], toolCalls: Array.isArray(p.tool_calls) ? p.tool_calls : [], tools: [], payload: p,
          failed: !!p.error || (isNum(p.status_code) && p.status_code !== 200), repair: /_repair_|_rewrite_|_rework_/.test(String(p.label || "")) };
        if (!byReader) curCall = call;
        target.calls.push(call); target.started = true; target.events.push(e);
        if (target.start === null || (call.start !== null && call.start < target.start)) target.start = call.start;
        run.calls += 1; run.modelSeconds += lat;
        if (isNum(p.prompt_tokens)) run.promptTokens += p.prompt_tokens;
        if (isNum(p.completion_tokens)) run.completionTokens += p.completion_tokens;
        if (run.t0 === null || (call.start !== null && call.start < run.t0)) run.t0 = call.start;
        continue;
      }
      if (e.type === "plan_accepted" || e.type === "plan_rejected") {
        // The fast and the standard path say what they do as a plan; no planner was asked, so no planner is drawn.
        const ps = e.actor === "engine" ? null : stage("plan", "plan", "planner");
        run.plan = { accepted: e.type === "plan_accepted", problems: Array.isArray(p.problems) ? p.problems : [], subtasks: Array.isArray(p.subtasks) ? p.subtasks : null, ts: ms };
        if (ps) { ps.events.push(e); ps.done = true; ps.end = ms; }
        continue;
      }
      if (e.type === "phase_done") {
        const key = String(p.phase), s = stage(key, own(p, "type") !== undefined ? p.type : (MIRROR.vendor_review_phases.indexOf(key) >= 0 ? key : null));
        s.done = true; s.started = true; s.end = ms; s.seconds = isNum(p.seconds) ? p.seconds : null;
        if (ms !== null && isNum(p.seconds)) s.start = ms - p.seconds * 1000;
        s.info = {};
        for (const k of Object.keys(p)) if (k !== "phase") s.info[k] = p[k];
        s.events.push(e);
        continue;
      }
      // everything else belongs to the stage that is working now
      let s = cur;
      if (e.type === "verification" && e.actor === "orchestrator" && kind === "vendor_review") s = stage("verification", "verification");
      if (e.type === "verification" && e.actor === "program_checks" && own(run.byKey, String(p.stage))) s = run.byKey[String(p.stage)];
      if (!s) s = stage("plan", "plan", "planner");
      s.events.push(e);
      if (e.type === "policy_decision") {
        const t = { seq: e.seq, ts: ms, tool: String(p.tool || "?"), allowed: !!p.allowed, reason: p.reason || "", arguments: p.arguments, ok: null, chars: null, preview: null, meta: null, done: false };
        if (curCall && s === cur) curCall.tools.push(t); else (s.loose = s.loose || []).push(t);
        const agg = s.tools[t.tool] = s.tools[t.tool] || { name: t.tool, calls: 0, failed: 0, refused: 0 };
        if (!t.allowed) { agg.refused += 1; s.denials += 1; run.denials += 1; }
      } else if (e.type === "tool_call") {
        const name = String(p.tool || "?");
        const pool = (curCall && s === cur ? curCall.tools : []).concat(s.loose || []);
        let t = pool.find(function (x) { return x.tool === name && x.allowed && !x.done; });
        if (!t) { t = { seq: e.seq, ts: ms, tool: name, allowed: true, reason: "", arguments: p.arguments, done: false }; (s.loose = s.loose || []).push(t); }
        t.done = true; t.ok = p.ok !== false; t.chars = p.output_chars; t.preview = p.output_preview; t.meta = p.meta || null; t.resultSeq = e.seq; t.by = e.actor;
        if (p.arguments !== undefined && p.arguments !== null) t.arguments = p.arguments;
        const agg = s.tools[name] = s.tools[name] || { name: name, calls: 0, failed: 0, refused: 0 };
        agg.calls += 1; if (!t.ok) agg.failed += 1;
        s.toolCalls += 1; run.toolCalls += 1;
      } else if (e.type === "security_flag") {
        s.flags.push({ seq: e.seq, source: p.source, patterns: Array.isArray(p.patterns) ? p.patterns : [], tool: p.tool }); run.flags += 1;
      } else if (e.type === "structured_output") {
        s.structured.push({ seq: e.seq, valid: p.valid !== false, errors: Array.isArray(p.errors) ? p.errors : [], label: p.label });
      } else if (e.type === "verification") {
        s.checks.push({ seq: e.seq, actor: e.actor, payload: p });
      } else if (e.type === "memory_write") {
        run.memory.writes.push({ seq: e.seq, by: e.actor, outcome: p.outcome, noteId: p.note_id, topic: p.topic, reason: p.reason, flags: Array.isArray(p.flags) ? p.flags : [] });
      }
    }
    // The fast and the standard path have no planning step unless the planner was really asked.
    const ps = run.byKey.plan;
    if (run.execution && run.execution.path !== "deep" && ps && !ps.calls.length) dropStage("plan");
    // Stages that are planned but have not produced an event yet. A plan the policy rejected is
    // replaced by the server's default plan; that plan is fixed, so it is known here before the run
    // reports it (mirrored from the server, and a unit test keeps the copy in step).
    const fallback = run.plan && !run.plan.accepted ? MIRROR.default_plan : null;
    const planned = planSteps || (run.plan && run.plan.subtasks) || fallback || [];
    if (kind === "vendor_review") {
      if (active || run.plan) MIRROR.vendor_review_phases.forEach(function (k) { stage(k, k); });
    } else {
      planned.forEach(function (st2) { stage(String(st2.id), st2.type); });
    }
    const stepsKnown = kind === "vendor_review" || planned.length > 0;
    // descriptions come from the plan
    run.stages.forEach(function (s) {
      if (s.key === "plan" || s.key === "documents") return;
      if (s.fix) { s.description = correctionText(s.fix); return; }
      if (s.key === "memory") { s.description = "Saves what is worth keeping from this run as notes for later runs."; return; }
      const hit = planned.find(function (x) { return String(x.id) === s.key; }) || planned.find(function (x) { return x.type === s.type; });
      if (hit) { s.description = hit.description || null; if (!s.type) s.type = hit.type; }
      if (!s.role && s.type) s.role = MIRROR.type_role[s.type] || null;
    });
    // status of every stage
    const ended = !active, failedRun = job.status === "failed", cancelled = job.status === "cancelled";
    let lastStarted = null;
    run.stages.forEach(function (s) { if (s.started || s.done) lastStarted = s; });
    // When a phase's own result stops the run, the server names the phase in the error
    // ("AgentError: analysis failed: ..."). Such a phase may already have reported its figures, so it
    // is found by that name. Any other failure stays with the step that was working when the run ended.
    const named = failedRun && typeof job.error === "string" ? /^(?:[A-Za-z]+: )?([a-z0-9_]+) failed\b/.exec(job.error) : null;
    const blamed = named ? own(run.byKey, named[1]) || null : null;
    run.stages.forEach(function (s) {
      const info = s.info || {};
      const rd = s.reading || {};                                  // a problem while reading is not the end of the run: the rest was read
      const trouble = s.calls.some(function (c) { return c.failed; }) || info.evidence_issues > 0 || info.differences > 0 || info.issues > 0 || info.passed === false
        || info.findings > 0 || info.kept === false || info.finished === false || info.held_back > 0
        || s.structured.some(function (x) { return !x.valid; }) || !!rd.error || !!(rd.summary && (rd.summary.problem || rd.summary.pictures_failed > 0));
      if (s.key === "plan") {
        if (run.plan) s.status = run.plan.accepted ? "completed" : "warning";
        else if (active && job.status === "running" && run.byKey.documents && !run.byKey.documents.done && !s.started) s.status = "queued";     // the documents are still being read
        else if (active && job.status === "running" && (run.routing || s.started)) s.status = "running";
        else if (ended && (s.started || run.routing)) { s.status = cancelled ? "cancelled" : "failed"; s.error = job.error || null; }
        else s.status = ended ? "skipped" : "queued";
        return;
      }
      if (s === blamed) { s.status = "failed"; s.error = job.error || null; }
      else if (s.done) s.status = trouble ? "warning" : "completed";
      else if (s.started || s === lastStarted) {
        if (active && job.status === "running") s.status = "running";
        else { s.status = cancelled ? "cancelled" : failedRun ? "failed" : "skipped"; if (failedRun) s.error = job.error || null; }
      }
      else if (active && run.plan && s === run.stages.filter(function (x) { return x.key !== "plan" && x.key !== "documents" && !x.done; })[0] && job.status === "running") s.status = "running";
      else s.status = ended ? "skipped" : "queued";
    });
    // the router and the outcome frame the pipeline
    let routerStatus = "queued", routerError = null;
    if (run.routing) routerStatus = "completed";
    else if (job.status === "running") routerStatus = "running";
    else if (ended) { routerStatus = cancelled ? "cancelled" : failedRun ? "failed" : "skipped"; routerError = job.error || null; }
    run.router = { status: routerStatus, error: routerError };
    const map = { completed: "completed", completed_with_warnings: "warning", awaiting_review: "waiting", failed: "failed", cancelled: "cancelled", rejected_in_review: "failed", queued: "queued", running: "queued" };
    run.outcome = { status: own(map, job.status) || "queued" };
    // every planned step has reported and the run has not ended yet: the orchestrator is writing the
    // result. Only said when the list of steps is known, never from the steps seen so far.
    const work = run.stages.filter(function (s) { return s.key !== "plan" && s.key !== "documents"; });
    if (job.status === "running" && stepsKnown && work.length && work.every(function (s) { return s.done; })) run.outcome.status = "running";
    // clock
    const started = parseTime(job.started_at), finished = parseTime(job.finished_at);
    if (started && (run.t0 === null || started.getTime() < run.t0)) run.t0 = started.getTime();
    if (finished) run.t1 = Math.max(run.t1 || 0, finished.getTime());
    else if (active && run.t0 !== null) run.t1 = Math.max(run.t1 || 0, Date.now());
    if (run.t0 !== null && run.t1 !== null && run.t1 <= run.t0) run.t1 = run.t0 + 1000;
    return run;
  }
  function stageTitle(s) {
    if (s.key === "plan") return "Planner";
    return own(ROLE_LABEL, s.role) || human(s.role || s.type || s.key);
  }
  function stageSub(s) {
    if (s.key === "plan") return "plan";
    if (s.fix) return correctionSub(s.fix);
    if (s.key === "memory") return "notes for later runs";
    return s.key === s.type ? String(s.type) : s.key + (s.type ? " · " + s.type : "");
  }
  // "3 steps · 11 tool calls · 40 s": only the parts the server recorded
  function stageFacts(s) {
    const bits = [];
    if (s.calls.length) bits.push(plural(s.calls.length, "model call"));
    if (s.toolCalls) bits.push(plural(s.toolCalls, "tool call"));
    if (isNum(s.seconds)) bits.push(duration(s.seconds));
    else if (s.calls.length) { const sum = s.calls.reduce(function (a, c) { return a + c.latency; }, 0); if (sum) bits.push(duration(sum) + " in model calls"); }
    return bits;
  }

  // ---- audit events as text
  function eventKind(e, p) {
    switch (e.type) {
      case "security_flag": case "plan_rejected": return "warn";
      case "policy_decision": return p.allowed ? "neutral" : "warn";
      case "tool_call": case "desktop_step": return p.ok === false ? "warn" : "neutral";
      case "desktop_question": return "info";
      case "desktop_connection": return p.allowed ? "neutral" : "warn";
      case "llm_call": return p.error || (isNum(p.status_code) && p.status_code !== 200) ? "bad" : "neutral";
      case "structured_output": return p.valid === false ? "warn" : "neutral";
      case "execution": return p.action === "escalated" ? "warn" : "info";
      case "verification": return (e.actor === "verifier" || e.actor === "final_checks" || e.actor === "program_checks") && Array.isArray(p.issues) && p.issues.length ? "warn" : "info";
      case "memory_recall": return "info";
      case "memory_write": return p.outcome === "saved" ? "ok" : p.outcome === "skipped" ? "neutral" : "warn";
      case "phase_done": case "routing": return "info";
      case "documents": return p.error || p.problem || p.status === "stored" || p.status === "partial" ? "warn" : p.step === "done" ? "info" : "neutral";
      case "plan_accepted": return "ok";
      case "job_finished": return p.status === "failed" ? "bad" : p.status === "completed" ? "ok" : "warn";
      default: return "neutral";
    }
  }
  function eventSummary(e, p) {
    const j = function (parts) { return parts.filter(function (x) { return x !== null && x !== undefined && x !== ""; }).join(", "); };
    switch (e.type) {
      case "routing": return j([p.model_id ? "model " + p.model_id : null, p.category ? "category " + p.category : null, isNum(p.score) ? "score " + p.score : null,
        p.switch_required ? "model switch required" : null, p.explanation ? compact(p.explanation, 140) : null]);
      case "llm_call": return j([p.label, p.mode ? "mode " + p.mode : null,
        isNum(p.prompt_tokens) ? p.prompt_tokens + " prompt and " + p.completion_tokens + " completion tokens" : null, isNum(p.latency_s) ? p.latency_s + " s" : null,
        p.finish_reason ? "finish " + p.finish_reason : null, Array.isArray(p.tool_calls) && p.tool_calls.length ? "calls " + p.tool_calls.join(" ") : null,
        p.error ? "error " + compact(p.error, 120) : null]);
      case "policy_decision": return j([p.tool, p.allowed ? "allowed" : "REFUSED", p.reason ? compact(p.reason, 140) : null]);
      case "desktop_step": return j([deskSay(p), p.ok ? null : "not done: " + compact(String(p.why || ""), 100)]);
      case "desktop_question": return j([deskSay(p), p.why]);
      case "desktop_answer": return j([p.answer === "deny" ? "refused" : p.answer === "site" ? "allowed on this site" : "allowed once", isNum(p.waited_s) ? "after " + p.waited_s + " s" : null]);
      case "desktop_connection": return j([p.site, p.allowed ? "let through" : "REFUSED", p.why]);
      case "tool_call": return j([p.tool, p.ok === false ? "failed" : "ok", isNum(p.output_chars) ? p.output_chars + " characters of output" : null,
        p.arguments ? compact(p.arguments, 100) : null]);
      case "security_flag": return j([p.source ? "document " + p.source : null, Array.isArray(p.patterns) ? "patterns " + p.patterns.join(" ") : null]);
      case "structured_output": return j([p.label, p.valid ? "valid" : "invalid", Array.isArray(p.errors) && p.errors.length ? compact(p.errors.join("; "), 140) : null]);
      case "plan_accepted": return Array.isArray(p.subtasks) ? plural(p.subtasks.length, "subtask") + " accepted" : "plan accepted";
      case "plan_rejected": return j([Array.isArray(p.problems) ? compact(p.problems.join("; "), 160) : null, p.replacement ? "replaced by the " + p.replacement : null]);
      case "phase_done": return j([p.phase, isNum(p.seconds) ? p.seconds + " s" : null, isNum(p.model_calls) ? plural(p.model_calls, "model call") : null]);
      case "documents":
        if (p.error) return "a problem while reading the documents: " + compact(p.error, 200);
        if (p.step === "read") return j([p.doc, p.type, p.status === "stored" ? "kept, not readable" : p.status === "visual" ? "pictures only" : p.status === "partial" ? "partly read" : "read",
          isNum(p.pages) ? plural(p.pages, "page") : null, p.from ? "from " + p.from : null, isNum(p.done) && isNum(p.of) ? p.done + " of " + p.of : null]);
        if (p.step === "pictures") return j([isNum(p.pages_done) ? p.pages_done + " of " + p.of + " pictures read" : null]);
        if (p.step === "index") return j([isNum(p.documents) ? p.documents + " of " + p.of + " documents indexed" : null, isNum(p.passages) ? p.passages + " passages" : null]);
        return j([isNum(p.documents) ? plural(p.documents, "document") : null, p.from_archives ? p.from_archives + " from archives" : null,
          p.not_readable ? p.not_readable + " not readable" : null, p.pictures_read ? plural(p.pictures_read, "picture") + " read by " + p.pictures_engine : null,
          p.pictures_left_for_later ? p.pictures_left_for_later + " pictures left for later" : null, isNum(p.passages_indexed) ? p.passages_indexed + " passages indexed" : null,
          p.reused ? p.reused + " taken from earlier runs" : null, p.isolation ? "parsers in a " + p.isolation : null, isNum(p.seconds) ? p.seconds + " s" : null,
          p.pictures_failed ? plural(p.pictures_failed, "picture") + " could not be read" : null, p.problem ? "problem: " + compact(p.problem, 160) : null]);
      case "execution": return p.action === "escalated" ? j([p.from + " to " + p.to, compact(p.why, 200)]) : j([p.path, p.requested === "auto" ? "chosen by Auto" : "chosen by the user", Array.isArray(p.why) ? compact(p.why.join(" "), 200) : null]);
      case "evidence": return j([isNum(p.documents) ? plural(p.documents, "document") : null, isNum(p.complete) ? p.complete + " shown in full" : null, isNum(p.chars) ? p.chars + " characters" : null, "no model call"]);
      case "job_finished": return j([p.status, p.error ? compact(p.error, 160) : null]);
      case "verification":
        if ((e.actor !== "verifier" && e.actor !== "final_checks" && e.actor !== "program_checks") || !Array.isArray(p.issues)) return compact(p, 180);
        return j([p.stage ? (e.actor === "verifier" ? "check in " + p.stage : "at the end of the run") : null, p.round ? "after round " + p.round : null,
          p.issues.length ? plural(p.issues.length, "finding") : "nothing found", p.action ? "next: " + p.action : null]);
      case "memory_recall": return j([p.how ? String(p.how) : null,
        Array.isArray(p.notes) ? (p.notes.length ? plural(p.notes.length, "note") + " given (" + p.notes.map(function (n) { return "#" + n.id; }).join(", ") + ")" : "no note matched") : null]);
      case "memory_write": return j([p.outcome ? String(p.outcome) : null, p.note_id ? "note #" + p.note_id : null, p.topic ? compact(p.topic, 60) : null,
        p.reason ? compact(p.reason, 160) : null, Array.isArray(p.flags) && p.flags.length ? p.flags.join(" ") : null]);
      default: return compact(p, 180);
    }
  }
  const EVENT_GROUP = { llm_call: "model", tool_call: "tool", policy_decision: "policy", security_flag: "check", structured_output: "check", verification: "check" };
