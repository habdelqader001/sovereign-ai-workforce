  /* Safety rule for this page: text that comes from the server (model cards, job events,
     artifacts, document content, error messages) is only ever put into the page as text
     nodes or as plain attribute values. Nothing here parses a string as markup, and no link
     or script is ever built from server data. scripts/build_ui.py refuses a build that
     breaks this rule. */

  // ============================================================ constants
  const TOKEN_KEY = "asaw.apiToken";
  const PREF_KEY = "asaw.prefs";
  const THEME_KEY = "asaw.theme";
  const JOB_POLL_MS = 3000;
  const TASK_POLL_MS = 3000;
  const REQUEST_TIMEOUT_MS = 60000;
  const EXAMPLE_JOB = "synthetic-document-analysis";
  const SUITES = ["smoke", "heldout", "full"];
  const PRINTABLE = /^[\x20-\x7e]+$/;
  const MAX_TEXT = 400000;
  const HISTORY_POINTS = 90;                 // status samples kept for the sparklines (this tab only)
  const REFRESH_CHOICES = [10, 30, 60, 0];   // seconds between status refreshes; 0 pauses them

  // Tables that mirror the server's own rules. They are used for hints and labels only: the
  // server decides, and its answer is always shown as returned. tests/unit/test_ui_build.py
  // fails when this block and the Python sources drift apart.
  // <mirror>
  const MIRROR = {
    "state_path": ["discovered", "documented", "compatibility_checked", "staged", "benchmarked", "awaiting_approval", "approved", "active"],
    "allowed": {
      "discovered": ["documented", "rejected", "quarantined"],
      "documented": ["compatibility_checked", "discovered", "rejected", "quarantined"],
      "compatibility_checked": ["staged", "documented", "rejected", "quarantined"],
      "staged": ["benchmarked", "rejected", "quarantined"],
      "benchmarked": ["awaiting_approval", "staged", "rejected", "quarantined"],
      "awaiting_approval": ["approved", "benchmarked", "rejected", "quarantined"],
      "approved": ["active", "awaiting_approval", "rejected", "quarantined"],
      "active": ["approved", "awaiting_approval", "quarantined"],
      "rejected": ["discovered"],
      "quarantined": ["discovered"]
    },
    "human_only": ["compatibility_checked>staged", "awaiting_approval>approved", "approved>active", "active>approved", "active>awaiting_approval", "rejected>discovered", "quarantined>discovered"],
    "type_role": {"extraction": "extractor", "analysis": "executor", "verification": "verifier", "report": "writer"},
    "vendor_review_phases": ["extraction", "analysis", "verification", "report"],
    "default_plan": [
      {"id": "s1", "type": "extraction", "description": "Read every provided document and extract the structured facts with their source document."},
      {"id": "s2", "type": "analysis", "description": "Compute totals and discrepancies from the extracted facts in the sandbox and save the artifacts."},
      {"id": "s3", "type": "verification", "description": "Independently check the extracted facts and computed findings against the source documents."},
      {"id": "s4", "type": "report", "description": "Write a concise report that cites the source document for each finding."}
    ],
    "role_category": {"planner": "reasoning", "extractor": "extraction", "executor": "tool_use", "verifier": "reasoning", "writer": "structured_output", "assistant": "reasoning"},
    "router_weights": {"quality": 0.55, "tool_reliability": 0.20, "latency": 0.10, "switch_cost": 0.15},
    "skip_dirs": [".Trash", ".git", ".gradle", ".hg", ".idea", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".svn", ".terraform", ".tox", ".venv", "__MACOSX", "__pycache__", "node_modules", "venv"],
    "skip_files": [".DS_Store", ".localized", "Thumbs.db", "desktop.ini"]
  };
  // </mirror>
  const STATE_PATH = MIRROR.state_path;
  const ALLOWED = MIRROR.allowed;
  const HUMAN_ONLY = MIRROR.human_only;
  const STAGED_OR_LATER = ["staged", "benchmarked", "awaiting_approval", "approved", "active"];

  // status value -> [kind, label]. Each kind has its own icon shape; the label is always shown.
  const STATUS = {
    modelState: {
      discovered: ["neutral", "Discovered"], documented: ["neutral", "Documented"], compatibility_checked: ["info", "Checked"],
      staged: ["info", "Staged"], benchmarked: ["info", "Benchmarked"], awaiting_approval: ["wait", "Awaiting approval"],
      approved: ["ok", "Approved"], active: ["ok", "Active"], rejected: ["bad", "Rejected"], quarantined: ["serious", "Quarantined"]
    },
    profile: { draft: ["warn", "Draft"], validated: ["info", "Validated"], approved: ["ok", "Approved"], quarantined: ["serious", "Quarantined"] },
    job: {
      queued: ["queue", "Queued"], running: ["run", "Running"], completed: ["ok", "Completed"], completed_with_warnings: ["warn", "Completed with warnings"],
      awaiting_review: ["wait", "Awaiting review"], cancelled: ["neutral", "Cancelled"], failed: ["bad", "Failed"], rejected_in_review: ["bad", "Rejected in review"]
    },
    task: { running: ["run", "Running"], finished: ["ok", "Finished"], failed: ["bad", "Failed"] },
    approval: { pending: ["wait", "Pending"], approved: ["ok", "Approved"], denied: ["bad", "Denied"] },
    source: { fetched: ["ok", "Fetched"], cached: ["ok", "Cached"], stale: ["warn", "Stale"], unavailable: ["bad", "Unavailable"], skipped: ["neutral", "Skipped"] },
    trust: { official: ["ok", "Official"], verified: ["ok", "Verified"], established: ["info", "Established"], hardware_vendor: ["ok", "Hardware vendor"], backend: ["info", "Backend"], third_party: ["warn", "Third party"], community: ["warn", "Community"], unverified: ["warn", "Unverified"] },
    confidence: { high: ["ok", "High"], medium: ["info", "Medium"], low: ["warn", "Low"] },
    verdict: { confirmed: ["ok", "Confirmed"], disputed: ["bad", "Disputed"], unclear: ["warn", "Unclear"] },
    severity: { high: ["bad", "High"], medium: ["warn", "Medium"], low: ["neutral", "Low"] },
    note: { active: ["ok", "In use"], flagged: ["warn", "Held back"], disabled: ["neutral", "Disabled"] },
    // the node states of the agent workspace
    node: {
      running: ["run", "Running"], idle: ["idle", "Idle"], queued: ["queue", "Queued"], paused: ["paused", "Paused"], blocked: ["blocked", "Blocked"],
      waiting: ["wait", "Waiting"], failed: ["bad", "Failed"], completed: ["ok", "Completed"], warning: ["warn", "Completed with warnings"], cancelled: ["neutral", "Cancelled"], skipped: ["neutral", "Not run"]
    }
  };
  const STATUS_ICON = { ok: "st-done", run: "st-running", queue: "st-queued", wait: "st-waiting", warn: "st-warn", paused: "st-paused", bad: "st-failed", blocked: "st-blocked", serious: "st-serious", info: "st-info", idle: "st-idle", neutral: "st-neutral" };

  // ============================================================ state
  const state = {
    mode: "token",                      // "token": this page signs in to the Spark's API itself; "gateway": the local gateway holds the keys
    token: null,
    view: "overview", arg: null,
    system: null, systemError: null, systemAt: null, systemMs: null,
    history: [],                        // [{t, used, power, engine}] from the status refreshes
    models: null, modelsError: null, modelsAt: 0, selectedModel: null,
    detail: null, detailError: null,
    profiles: new Map(),                // model id -> {version, quantization, architecture, ...} (lazy, for the registry table)
    cook: null,
    jobs: { list: null, examples: null, error: null, selected: null, detail: null, detailError: null, artifact: null },
    runCache: new Map(),                // job id -> finished job record without events
    bench: { runs: null, error: null, selected: null, results: null, resultsFor: null, resultsError: null, recs: null, recsError: null },
    disc: { scans: null, error: null, last: null, scanError: null, addName: "", addError: null, addBusy: false, addFor: null, lastAdd: null, needText: "", needError: null, needBusy: false, needFor: null, lastNeed: null, evals: null, evalsMissing: false },
    appr: { list: null, error: null },
    mem: { list: null, facts: null, log: null, error: null, missing: false, tried: null },      // the agent memory: notes, limits and counts, change log
    uploads: undefined                  // {limits} once asked; null when this server does not take uploads
  };
  const seqs = { models: 0, detail: 0, cook: 0, prompt: 0, diff: 0, jobs: 0, job: 0, bench: 0, run: 0, disc: 0, appr: 0, ws: 0, mem: 0, memtry: 0 };
  const actionLog = new Map();        // model id -> [{at, kind, text}]
  const openKeys = new Set();         // <details> the reader opened (kept across re-renders)
  const closedKeys = new Set();       // default-open <details> the reader closed
  const els = {};                     // static elements
  const ui = {};                      // per-view elements and view-local interface state
  let uidCounter = 0;
  let signedOutOnce = false;

  // Interface preferences (never anything secret): kept in local storage when it is available.
  const prefs = { side: "full", refresh: 10, theme: "dark", keys: true, tour: null };
  function loadPrefs() {
    try {
      const raw = JSON.parse(localStorage.getItem(PREF_KEY) || "{}");
      if (raw && typeof raw === "object") {
        if (raw.side === "min" || raw.side === "full") prefs.side = raw.side;
        if (REFRESH_CHOICES.indexOf(raw.refresh) >= 0) prefs.refresh = raw.refresh;
        if (raw.keys === false) prefs.keys = false;
        // where the guided tour stands (60-tour.js): offered or not, where it was left, which topics were seen
        const t = raw.tour;
        if (t && typeof t === "object" && ["new", "skipped", "paused", "done"].indexOf(t.status) >= 0) {
          prefs.tour = { status: t.status, at: Number.isInteger(t.at) && t.at >= 0 && t.at < 100 ? t.at : 0,
            done: Array.isArray(t.done) ? t.done.filter(function (x) { return typeof x === "string" && x.length < 20; }).slice(0, 12) : [] };
        }
      }
      const t = localStorage.getItem(THEME_KEY);
      if (t === "light" || t === "dark" || t === "system") prefs.theme = t;
    } catch (_) { /* storage unavailable: defaults apply */ }
  }
  function savePrefs() {
    try {
      localStorage.setItem(PREF_KEY, JSON.stringify({ side: prefs.side, refresh: prefs.refresh, keys: prefs.keys, tour: prefs.tour || undefined }));
      localStorage.setItem(THEME_KEY, prefs.theme);
    } catch (_) { /* storage unavailable */ }
  }

  // ============================================================ DOM helpers
  function own(map, key) {
    return map && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
  }
  // put(el, ...children): appends nodes; strings and numbers become text nodes; arrays are flattened.
  function put(el) {
    for (let i = 1; i < arguments.length; i++) {
      const kid = arguments[i];
      if (kid === null || kid === undefined || kid === false || kid === true) continue;
      if (Array.isArray(kid)) { for (const k of kid) put(el, k); continue; }
      el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  function setAttrs(el, attrs) {
    if (!attrs) return;
    for (const key of Object.keys(attrs)) {
      const v = attrs[key];
      if (v === null || v === undefined || v === false) continue;
      if (key === "class") el.setAttribute("class", v);
      else if (key.length > 2 && key.slice(0, 2) === "on" && typeof v === "function") el.addEventListener(key.slice(2), v);
      else el.setAttribute(key, v === true ? "" : String(v));
    }
  }
  // h("tag", {attr: value, onclick: fn}, ...children). Children that are strings become text nodes.
  function h(tag, attrs) {
    const el = document.createElement(tag);
    setAttrs(el, attrs);
    for (let i = 2; i < arguments.length; i++) put(el, arguments[i]);
    return el;
  }
  const SVG_NS = "http://www.w3.org/2000/svg";
  function sv(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    setAttrs(el, attrs);
    for (let i = 2; i < arguments.length; i++) put(el, arguments[i]);
    return el;
  }
  function uid(prefix) { uidCounter += 1; return (prefix || "u") + "-" + uidCounter; }
  // Injective, selector-safe id fragment for any server string (model ids contain "/" and ".").
  function idOf(value) {
    return String(value).replace(/[^A-Za-z0-9]/g, function (c) { return "_" + c.charCodeAt(0).toString(16); });
  }
  // An icon from the sprite in this document. Decorative: the text next to it carries the meaning.
  function icon(name, cls) {
    return sv("svg", { class: "ic" + (cls ? " " + cls : ""), "aria-hidden": "true", focusable: "false" }, sv("use", { href: "#i-" + name }));
  }
  function human(value) {
    const s = String(value).replace(/_/g, " ");
    return s.charAt(0).toUpperCase() + s.slice(1);
  }
  function statusOf(group, value) {
    const v = value === null || value === undefined || value === "" ? "unknown" : String(value);
    const hit = own(STATUS[group], v);
    return hit ? { kind: hit[0], label: hit[1], raw: v } : { kind: "neutral", label: human(v), raw: v };
  }
  // st(kind, label): the quiet form (shape + word). badge(kind, label): the pill, for the few places that need weight.
  function st(kind, label, tip) {
    const k = own(STATUS_ICON, kind) ? kind : "neutral";
    return h("span", { class: "st s-" + k, "data-tip": tip || null }, icon(STATUS_ICON[k]), h("span", null, String(label)));
  }
  // A status whose explanation is only in its tooltip: reachable with the keyboard as well.
  function stTip(kind, label, tip) { const el = st(kind, label, tip); if (tip) { el.tabIndex = 0; el.classList.add("st-tip"); } return el; }
  function badge(kind, label, tip) {
    const k = own(STATUS_ICON, kind) ? kind : "neutral";
    return h("span", { class: "badge s-" + k, "data-tip": tip || null }, icon(STATUS_ICON[k]), h("span", null, String(label)));
  }
  function statusEl(group, value, tip) { const s = statusOf(group, value); return st(s.kind, s.label, tip); }
  function statusBadge(group, value, tip) { const s = statusOf(group, value); return badge(s.kind, s.label, tip); }
  function tri(value) {
    if (value === true) return st("ok", "Yes");
    if (value === false) return st("neutral", "No");
    return st("warn", value === null || value === undefined ? "Unknown" : human(value));
  }
  function yesNo(value, yesText, noText, noKind) {
    return value ? st("ok", yesText || "Yes") : st(noKind || "neutral", noText || "No");
  }
  function tag(text) { return h("span", { class: "tag" }, String(text)); }
  function tags(items) { return h("ul", { class: "tags" }, items.map(function (it) { return h("li", { class: "tag" }, String(it)); })); }
  function na() {
    return h("span", { class: "muted" }, h("span", { "aria-hidden": "true" }, "–"), h("span", { class: "vh" }, "not available"));
  }
  function code(text) { return h("code", { class: "code" }, String(text)); }
  function codeOr(v) { return v === null || v === undefined || v === "" ? na() : code(v); }
  function pre(text, cls) { return h("pre", { class: "pre scrolls" + (cls ? " " + cls : "") }, text); }
  function loading(text) { return h("p", { class: "loading" }, icon("st-running", "spin"), text || "Loading…"); }
  function skeleton(lines) {
    const widths = ["72%", "94%", "58%", "83%", "66%", "90%"];
    const box = h("div", { class: "skel-stack", "aria-hidden": "true" });
    for (let i = 0; i < (lines || 3); i++) { const b = h("span", { class: "skel" }); b.style.width = widths[i % widths.length]; box.appendChild(b); }
    return box;
  }
  // emptyState({icon, title, text, actions, inline})
  function emptyState(o) {
    return h("div", { class: "empty" + (o.inline ? " inline" : "") },
      o.inline ? null : icon(o.icon || "st-neutral", "xl"),
      o.title ? h("p", { class: "empty-title" }, o.title) : null,
      o.text ? h("p", { class: "empty-text" }, o.text) : null,
      o.actions && o.actions.length ? h("div", { class: "row" }, o.actions) : null);
  }
  function muted(text) { return h("p", { class: "small muted" }, text); }
  function callout(kind, parts, action) {
    const ic = kind === "warn" ? "st-warn" : kind === "bad" ? "st-failed" : kind === "ok" ? "st-done" : "st-info";
    return h("div", { class: "callout" + (kind && kind !== "info" ? " c-" + kind : "") }, icon(ic), h("div", { class: "callout-body" }, parts), action || null);
  }
  function errorBox(message, retry) {
    return callout("bad", h("p", null, h("strong", null, "Error. "), message),
      retry ? h("button", { type: "button", class: "btn sm", onclick: function () { retry(); } }, "Retry") : null);
  }
  function staleBox(message) {
    return callout("warn", h("p", null, h("strong", null, "Showing earlier data. "), message));
  }
  function ul(items, cls) {
    return h("ul", { class: cls || "tight" }, items.map(function (it) { return h("li", null, it); }));
  }
  function kv(pairs, cls) {
    const dl = h("dl", { class: "kv" + (cls ? " " + cls : "") });
    for (const p of pairs) {
      if (!p) continue;
      dl.appendChild(h("dt", null, p[0]));
      dl.appendChild(h("dd", null, p[1] === null || p[1] === undefined || p[1] === "" ? na() : p[1]));
    }
    return dl;
  }
  // Where a figure comes from is part of its explanation: one hover, focus or tap away, and read out to screen readers.
  const MEASURE = { measured: "Measured on the Spark.", "measured by this browser": "Measured by this browser.", estimate: "An estimate, not a measurement.",
    configured: "A configured limit.", derived: "Worked out from the figures of this run." };
  // tipped(label, tip): a label whose explanation is one hover, focus or tap away, without one more glyph on the screen.
  function tipped(label, tip) {
    return tip ? h("span", { class: "tipped", tabindex: "0", "data-tip": tip }, label) : h("span", null, label);
  }
  // stat(label, value, {unit, note, tip, big, measure}): one figure. "measure" says where it comes from
  // (measured / estimate / configured); it is told with the explanation instead of under every number.
  function stat(label, value, o) {
    const opt = o || {};
    const from = opt.measure ? (own(MEASURE, opt.measure) || human(opt.measure) + ".") : "";
    return h("div", { class: "stat" },
      h("div", { class: "stat-label" }, tipped(label, [opt.tip, from].filter(Boolean).join("\n")), opt.measure ? h("span", { class: "vh" }, " (" + opt.measure + ")") : null),
      h("div", { class: "stat-value" + (opt.big ? " big" : "") }, value === null || value === undefined || value === "" ? na() : value,
        opt.unit && value !== null && value !== undefined ? h("span", { class: "unit" }, opt.unit) : null),
      opt.note ? h("div", { class: "stat-note" }, opt.note) : null);
  }
  function section(title, tools) {
    const sec = h("section", { class: "section" }, h("div", { class: "section-head" }, h("h3", null, title), tools ? h("div", { class: "row", style: "margin-left:auto" }, tools) : null));
    for (let i = 2; i < arguments.length; i++) put(sec, arguments[i]);
    return sec;
  }
  function card(title, tools) {
    const body = h("div", { class: "card-body" });
    const c = h("section", { class: "card" },
      title || tools ? h("div", { class: "card-head" }, h("div", { class: "grow" }, typeof title === "string" ? h("h2", null, title) : title), tools || null) : null, body);
    for (let i = 2; i < arguments.length; i++) put(body, arguments[i]);
    c.body = body;
    return c;
  }
  function linkBtn(id, label, onclick, extra) {
    const attrs = { type: "button", class: "linkbtn", id: id || null, onclick: onclick };
    if (extra) for (const k of Object.keys(extra)) attrs[k] = extra[k];
    return h("button", attrs, label);
  }
  function btn(label, onclick, o) {
    const opt = o || {};
    const b = h("button", { type: opt.type || "button", class: "btn" + (opt.cls ? " " + opt.cls : ""), id: opt.id || null, "data-tip": opt.tip || null, "aria-label": opt.aria || null },
      opt.icon ? icon(opt.icon) : null, label);
    if (onclick) b.addEventListener("click", function (ev) { if (!locked(b)) onclick(b, ev); });
    return b;
  }
  function iconBtn(name, label, onclick, o) {
    const opt = o || {};
    const b = h("button", { type: "button", class: "iconbtn" + (opt.cls ? " " + opt.cls : ""), id: opt.id || null, "aria-label": label, "data-tip": opt.tip === false ? null : (opt.tip || label), "data-tip-kbd": opt.kbd || null }, icon(name));
    if (onclick) b.addEventListener("click", function (ev) { if (!locked(b)) onclick(b, ev); });
    return b;
  }
  // A ratio against a limit. The figures are always printed next to it as text as well.
  function meter(value, max, name, valueText, level, thin) {
    const ok = isNum(value) && isNum(max) && max > 0;
    const pct = ok ? Math.max(0, Math.min(100, value / max * 100)) : 0;
    const m = h("span", {
      class: "meter" + (level === "warn" ? " m-warn" : level === "bad" ? " m-bad" : level === "good" ? " m-ok" : "") + (thin ? " thin" : ""),
      role: "meter", "aria-label": name, "aria-valuemin": "0", "aria-valuemax": ok ? String(max) : "100",
      "aria-valuenow": ok ? String(value) : "0", "aria-valuetext": valueText
    }, h("span"));
    m.firstChild.style.width = pct.toFixed(1) + "%";
    return m;
  }
  // sparkline(values, {w, h, label, min, max}): a small trend of real samples. The summary is its text alternative.
  function sparkline(values, o) {
    const opt = o || {}, w = opt.w || 120, ht = opt.h || 28, pts = values.filter(isNum);
    const svg = sv("svg", { class: "spark" + (pts.length < 2 ? " flat" : ""), width: w, height: ht, viewBox: "0 0 " + w + " " + ht, role: "img", "aria-label": opt.label || "Trend" });
    if (pts.length < 2) {
      svg.appendChild(sv("path", { d: "M1 " + (ht / 2) + "H" + (w - 1), "stroke-dasharray": "2 4" }));
      return svg;
    }
    let lo = opt.min !== undefined ? opt.min : Math.min.apply(null, pts), hi = opt.max !== undefined ? opt.max : Math.max.apply(null, pts);
    if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
    const x = function (i) { return 2 + i * (w - 6) / (pts.length - 1); };
    const y = function (v) { return ht - 3 - (Math.max(lo, Math.min(hi, v)) - lo) / (hi - lo) * (ht - 6); };
    let d = "";
    pts.forEach(function (v, i) { d += (i ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1); });
    svg.appendChild(sv("path", { class: "area", d: d + "L" + x(pts.length - 1).toFixed(1) + " " + ht + "L" + x(0).toFixed(1) + " " + ht + "Z" }));
    svg.appendChild(sv("path", { d: d }));
    svg.appendChild(sv("circle", { cx: x(pts.length - 1).toFixed(1), cy: y(pts[pts.length - 1]).toFixed(1), r: "2" }));
    return svg;
  }
  // A <details> that remembers whether the reader opened it and builds its body on first open.
  function details(key, summary, build, defaultOpen) {
    const body = h("div", { class: "det-body" });
    const d = h("details", { class: "det" }, h("summary", null, summary), body);
    let built = false;
    const fill = function () { if (!built) { built = true; put(body, build()); markScrollables(); } };
    if (openKeys.has(key) || (defaultOpen && !closedKeys.has(key))) { d.open = true; fill(); }
    d.addEventListener("toggle", function () {
      if (d.open) { openKeys.add(key); closedKeys.delete(key); fill(); }
      else { openKeys.delete(key); if (defaultOpen) closedKeys.add(key); }
    });
    return d;
  }
  function pretty(value) {
    let s;
    try { s = JSON.stringify(value, null, 2); } catch (_) { s = String(value); }
    if (s === undefined) s = String(value);
    return s.length > MAX_TEXT ? s.slice(0, MAX_TEXT) + "\n… (shortened for display; " + s.length + " characters in total)" : s;
  }
  function clip(text) {
    const s = String(text);
    return s.length > MAX_TEXT ? s.slice(0, MAX_TEXT) + "\n… (shortened for display; " + s.length + " characters in total)" : s;
  }
  function jsonDetails(key, summary, value) {
    return details(key, summary, function () { return pre(pretty(value)); });
  }
  function compact(value, max) {
    let s;
    try { s = typeof value === "string" ? value : JSON.stringify(value); } catch (_) { s = String(value); }
    if (s === undefined) s = String(value);
    const limit = max || 160;
    return s.length > limit ? s.slice(0, limit) + "…" : s;
  }
  // Inline rendering of any JSON value as text.
  function val(v) {
    if (v === null || v === undefined || v === "") return na();
    if (typeof v === "boolean") return v ? "yes" : "no";
    if (typeof v === "number" || typeof v === "string") return String(v);
    if (Array.isArray(v) && v.every(function (x) { return x === null || typeof x !== "object"; })) {
      return v.length ? v.map(function (x) { return String(x); }).join(", ") : na();
    }
    return h("code", { class: "code" }, compact(v, 400));
  }
  // Generic object as a key/value list. File-like keys ("invoice_summary.csv") are shown unchanged.
  function kvObject(obj, cls) {
    return kv(Object.keys(obj || {}).map(function (k) { return [k.indexOf(".") >= 0 ? code(k) : human(k), val(obj[k])]; }), cls);
  }

  const SKIP = {};   // marks a table cell that is covered by a rowspan above it
  // table({caption, key, cols:[{label, cls, tip, head}], rows:[cells[] | {cells, selected, onClick}], tall, bare})
  function table(opts) {
    const cols = opts.cols;
    const thead = h("thead", null, h("tr", null, cols.map(function (c) {
      const cls = (c.cls || "").split(" ").filter(function (x) { return x === "num" || x === "opt" || x === "opt2" || x === "nowrap" || x === "st-cell"; }).join(" ");
      return h("th", { scope: "col", class: cls || null, "aria-sort": c.sorted || null },
        c.onSort ? h("button", { type: "button", class: "sortbtn", onclick: c.onSort }, c.label, icon(c.sorted === "ascending" ? "arrow-up" : c.sorted === "descending" ? "arrow-down" : "chev-sort"))
          : tipped(c.label, c.tip));
    })));
    const tbody = h("tbody");
    for (const r of opts.rows) tbody.appendChild(tableRow(r, cols));
    return h("div", { class: "table-wrap scrolls" + (opts.tall ? " tall" : "") + (opts.bare ? " bare" : ""), role: "region", "aria-label": opts.caption, "data-scroll-key": "t-" + idOf(opts.key || opts.caption) },
      h("table", { class: opts.plain ? null : "rows" }, h("caption", { class: "vh" }, opts.caption), thead, tbody));
  }
  function tableRow(r, cols) {
    const cells = Array.isArray(r) ? r : r.cells;
    const meta = Array.isArray(r) ? {} : r;
    const row = h("tr", { class: [meta.selected ? "selected" : null, meta.onClick ? "clickable" : null].filter(Boolean).join(" ") || null });
    if (meta.onClick) {
      // a mouse convenience only: the row's own button (first cell) is what the keyboard uses
      row.addEventListener("click", function (ev) {
        if (ev.target.closest("button, a, input, select, textarea, summary, details") || selectionInside(row)) return;
        meta.onClick(ev);
      });
    }
    cells.forEach(function (c, i) {
      if (c === SKIP) return;
      const col = cols[i] || {};
      let content = c, span = null;
      if (c && typeof c === "object" && !(c instanceof Node) && !Array.isArray(c) && own(c, "content") !== undefined) { content = c.content; span = c.rowspan || null; }
      row.appendChild(h(col.head ? "th" : "td", { class: col.cls || null, scope: col.head ? "row" : null, rowspan: span && span > 1 ? span : null },
        content === null || content === undefined || content === "" ? na() : content));
    });
    return row;
  }

  // An automatic refresh must not pull the page out from under the reader. It waits while they are
  // selecting text in this part, reading a tooltip in it, using a menu opened from it, or have
  // keyboard focus on a control that a rebuild could not give the focus back to.
  function busyIn(container) {
    if (!container) return false;
    if (selectionInside(container)) return true;
    if (tips.anchor && container.contains(tips.anchor)) return true;
    if (openPop && container.contains(openPop.anchor)) return true;
    const a = document.activeElement;
    if (!a || a === document.body || a === container || !container.contains(a) || a.id) return false;
    try { return a.matches(":focus-visible"); } catch (_) { return true; }
  }
  // Rebuild a small control (a filter bar, a toolbar) only when what it shows changed, so that polling
  // does not take the focus or an open tooltip away from it.
  function swapIfChanged(host, sig, build) {
    if (host.getAttribute("data-sig") === sig && host.firstChild) return;
    if (host.firstChild && busyIn(host)) return;
    host.setAttribute("data-sig", sig);
    swap(host, build());
  }
  // Replace a container's children without losing keyboard focus or scroll offsets.
  function swap(container, nodes) {
    if (tips.anchor && container.contains(tips.anchor)) hideTip();          // its anchor is about to be replaced
    const active = document.activeElement;
    const focusId = active && active.id && container.contains(active) ? active.id : null;
    const scrolls = [];
    container.querySelectorAll("[data-scroll-key]").forEach(function (el) {
      if (el.scrollLeft || el.scrollTop) scrolls.push([el.getAttribute("data-scroll-key"), el.scrollLeft, el.scrollTop]);
    });
    const frag = document.createDocumentFragment();
    put(frag, nodes);
    container.replaceChildren(frag);
    if (focusId) {
      const again = document.getElementById(focusId);
      if (again && container.contains(again) && !again.disabled) again.focus({ preventScroll: true });
    }
    for (const s of scrolls) {
      const el = container.querySelector('[data-scroll-key="' + s[0] + '"]');
      if (el) { el.scrollLeft = s[1]; el.scrollTop = s[2]; }
    }
    markScrollables();
  }
  // Scrollable regions (wide tables, long text blocks) are made keyboard-focusable only while they overflow.
  let scrollMarkQueued = false;
  function markScrollables() {
    if (scrollMarkQueued) return;
    scrollMarkQueued = true;
    setTimeout(function () {
      scrollMarkQueued = false;
      document.querySelectorAll(".scrolls").forEach(function (el) {
        const over = el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
        if (over) el.setAttribute("tabindex", "0"); else el.removeAttribute("tabindex");
      });
    }, 40);
  }
  function selectionInside(el) {
    const sel = window.getSelection ? window.getSelection() : null;
    return !!(sel && !sel.isCollapsed && sel.anchorNode && el.contains(sel.anchorNode));
  }
  // Callers insert the element first, so it can be focused at once (no animation-frame wait,
  // which would be postponed while the page is in a background tab).
  function focusLater(el) {
    if (el && el.isConnected) el.focus();
  }
  // Some parts are kept and moved into a rebuilt view. Moving a node drops its focus, so the
  // focused element is remembered around the rebuild and focused again.
  function keepFocus(rebuild) {
    const el = document.activeElement;
    rebuild();
    if (el && el !== document.body && el.isConnected && document.activeElement !== el) el.focus({ preventScroll: true });
  }
  // Buttons that are busy keep keyboard focus: they are marked aria-disabled instead of disabled.
  function lock(btnEl, on) {
    if (!btnEl) return;
    if (on) btnEl.setAttribute("aria-disabled", "true"); else btnEl.removeAttribute("aria-disabled");
  }
  function locked(btnEl) { return !!btnEl && btnEl.getAttribute("aria-disabled") === "true"; }

  // ============================================================ formatting
  function isNum(x) { return typeof x === "number" && isFinite(x); }
  function fnum(x, digits) {
    if (!isNum(x)) return null;
    return x.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: digits === undefined ? 2 : digits });
  }
  function fint(x) { return isNum(x) ? x.toLocaleString("en-US", { maximumFractionDigits: 0 }) : null; }
  function fpct(x, digits) { return isNum(x) ? fnum(x * 100, digits === undefined ? 1 : digits) + "%" : null; }
  function funit(x, unit, digits) { const s = fnum(x, digits === undefined ? 1 : digits); return s === null ? null : s + " " + unit; }
  function fbytes(n) {
    if (!isNum(n)) return null;
    const units = ["B", "kB", "MB", "GB", "TB"];
    let v = n, i = 0;
    while (v >= 1000 && i < units.length - 1) { v /= 1000; i += 1; }
    return (i === 0 ? String(v) : v.toFixed(v >= 100 ? 0 : 1)) + " " + units[i];
  }
  function fk(n) {                      // token counts: 76,443 -> 76.4k
    if (!isNum(n)) return null;
    return n >= 10000 ? fnum(n / 1000, 1) + "k" : fint(n);
  }
  function plural(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }
  function pad2(n) { return String(n).padStart(2, "0"); }
  function parseTime(s) {
    if (typeof s !== "string" || !s) return null;
    const d = new Date(s.replace(/(\.\d{3})\d+/, "$1"));
    return isNaN(d.getTime()) ? null : d;
  }
  function clock(d) { return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds()); }
  function stamp(d) { return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + clock(d); }
  function utcText(d) { return d.toISOString().replace(/\.\d{3}Z$/, "Z"); }
  function ago(d) {
    const s = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (s < 45) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    if (s < 86400 * 60) return Math.round(s / 86400) + " d ago";
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
  }
  // A time in this browser's zone. Hover or focus shows the exact local and UTC values.
  function timeEl(iso, relative) {
    if (iso === null || iso === undefined || iso === "") return na();
    const d = parseTime(iso);
    if (!d) return document.createTextNode(String(iso));
    return h("time", { datetime: utcText(d), "data-tip": stamp(d) + " local\nUTC " + utcText(d) }, relative ? ago(d) : stamp(d));
  }
  function duration(seconds) {
    if (!isNum(seconds)) return null;
    if (seconds < 90) return fnum(seconds, 1) + " s";
    const m = Math.floor(seconds / 60), s = Math.round(seconds - m * 60);
    return m < 90 ? m + " min " + s + " s" : Math.floor(m / 60) + " h " + (m % 60) + " min";
  }
  function secondsBetween(startIso, endIso) {
    const a = parseTime(startIso), b = endIso ? parseTime(endIso) : new Date();
    return a && b ? Math.max(0, (b.getTime() - a.getTime()) / 1000) : null;
  }
  function between(startIso, endIso) { return duration(secondsBetween(startIso, endIso)); }
  function shortModel(id) {            // "nvidia/Qwen3.8-27B-NVFP4" -> "Qwen3.8-27B-NVFP4"
    const s = String(id || ""), i = s.indexOf("/");
    return i >= 0 ? s.slice(i + 1) : s;
  }
  // Shortened hash / revision. The full value is in the tooltip, and a click copies it.
  function hashEl(value, keep) {
    if (value === null || value === undefined || value === "") return na();
    const s = String(value), n = keep || 12;
    const m = /^([A-Za-z0-9]{1,8}:)(.+)$/.exec(s);
    const prefix = m ? m[1] : "", body = m ? m[2] : s;
    const short = body.length <= n + 2 ? s : prefix + body.slice(0, n) + "…";
    return h("button", { type: "button", class: "hash", "data-tip": s + "\nClick to copy", "aria-label": "Copy " + s, onclick: function (ev) { ev.stopPropagation(); copyText(s, "Value"); } }, short, icon("copy"));
  }
  async function copyText(text, what) {
    try {
      await navigator.clipboard.writeText(String(text));
      notify("ok", (what || "Text") + " copied.", 2500);
    } catch (_) {
      notify("info", "Copying is not available in this browser context. Select the text and copy it by hand.");
    }
  }
  function copyBtn(text, what) {
    return iconBtn("copy", "Copy " + (what || "value").toLowerCase(), function () { copyText(typeof text === "function" ? text() : text, what); }, { cls: "sm" });
  }
