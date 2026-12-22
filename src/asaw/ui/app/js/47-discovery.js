  // ============================================================ Discovery & evaluation
  // The path a model takes from "found" to "in production", and where each one stands. Every
  // step that trusts, promotes or deploys a model stays with a human approver.
  const PIPELINE_STEP = {
    discovered: "Refresh documentation", documented: "Check compatibility", compatibility_checked: "Stage (approver)", staged: "Validate, then benchmark",
    benchmarked: "Request approval", awaiting_approval: "Approve (approver)", approved: "Activate (approver)", active: "In production",
    rejected: "Off the path", quarantined: "Off the path"
  };
  VIEWS.discovery = {
    build: function (root) {
      const U = ui.disc = { tab: "pipeline", stage: null, tabsHost: h("div"), panel: h("div", { class: "tabpanel stack g4", role: "tabpanel", id: "disc-panel", tabindex: "-1" }), scanHost: h("div", { class: "page-actions" }),
        addHost: h("div", { class: "add-model-host" }) };
      put(root,
        h("header", { class: "page-head" },
          h("div", { class: "page-title" }, h("h1", { tabindex: "-1" }, "Discovery & evaluation"),
            hint("Candidates move through documentation, a compatibility check, staging, validation and benchmarks before an approver can approve and activate them. Nothing is promoted automatically.\n"
              + "Nothing is installed by a scan: it reads public metadata from the server's allow-listed sources, checks whether each candidate fits this device and ranks the results. It downloads no weights, containers or code, and records nothing in the registry. "
              + "Evaluate on a result takes one model further, and asks you before it downloads anything.", "Discovery & evaluation")),
          h("div", { class: "page-actions" }, U.addHost, U.scanHost)),
        U.tabsHost, rowKeys(U.panel));
    },
    enter: function () { renderDiscovery(); loadDiscovery(); },
    reload: function () { state.modelsAt = 0; loadDiscovery(); },
    onTasks: function () { renderScanControls(); renderAddForm(); if (ui.disc && ui.disc.tab === "scans" && state.view === "discovery") renderDiscovery(); },
    onSystem: function () { renderScanControls(); }
  };
  async function loadDiscovery() {
    const D = state.disc, seq = ++seqs.disc;
    if (!ui.disc) return;
    if (taskRunning("discovery")) fastWatch("discovery");
    if (taskRunning("discovery-by-name")) fastWatch("discovery-by-name");
    const res = await Promise.allSettled([api("/api/discovery/scans"), fetchModels(15000), state.bench.recs ? null : api("/api/recommendations"), api("/api/evaluations")]);
    if (seq !== seqs.disc || !state.token) return;
    if (res.some(function (r) { return r.status === "rejected" && isAuth(r.reason); })) return;
    if (res[0].status === "fulfilled") { D.scans = Array.isArray(res[0].value) ? res[0].value : []; D.error = null; }
    else D.error = errText(res[0].reason);
    if (res[2].status === "fulfilled" && res[2].value) { state.bench.recs = res[2].value; state.bench.recsError = null; }
    if (res[3].status === "fulfilled") { D.evals = Array.isArray(res[3].value) ? res[3].value : []; D.evalsMissing = false; }
    else D.evalsMissing = !!(res[3].reason && res[3].reason.status === 404);      // an API from before "Evaluate this model"
    if (state.view === "discovery") renderDiscovery();
    evalWatch();
  }
  // ---- "Evaluate this model": one candidate from a scan to an approval request (evaluation/onboard.py on the Spark)
  const EVAL_ACTIVE = ["preparing", "searching", "running"];
  const RISK = { low: ["ok", "Low risk"], medium: ["warn", "Medium risk"], high: ["bad", "High risk"] };
  function evalRec(model) { return (state.disc.evals || []).filter(function (r) { return r.model_id === model; })[0] || null; }
  function evalWatch() {
    const D = state.disc;
    clearTimeout(D.evalTimer);
    if (state.view !== "discovery" || !(D.evals || []).some(function (r) { return EVAL_ACTIVE.indexOf(r.phase) >= 0; })) return;
    D.evalTimer = setTimeout(async function () {
      if (state.view !== "discovery" || !state.token) return;
      try { D.evals = (await api("/api/evaluations")) || []; } catch (err) { if (isAuth(err)) return; }
      const before = D.evalsDone || "";
      D.evalsDone = (D.evals || []).filter(function (r) { return EVAL_ACTIVE.indexOf(r.phase) < 0; }).map(function (r) { return r.model_id + ":" + r.phase; }).join(",");
      if (D.evalsDone !== before) { state.modelsAt = 0; fetchModels(15000).then(function () { if (state.view === "discovery") renderDiscovery(); }, function () {}); }
      renderDiscovery();
      evalWatch();
    }, 3000);
  }
  async function evalPrepare(model, button) {
    if (button && locked(button)) return;
    if (button) lock(button, true);
    try {
      const r = await api("/api/models/evaluate/prepare", { method: "POST", body: { model: model } });
      state.disc.evals = [r].concat((state.disc.evals || []).filter(function (x) { return x.model_id !== model; }));
      notify("info", "Checking " + shortModel(model) + ". Nothing is downloaded yet.", 6000);
      if (ui.disc) ui.disc.tab = "scans";
      renderDiscovery();
      evalWatch();
    } catch (err) { if (!isAuth(err)) notify("error", errText(err)); }
    finally { if (button) lock(button, false); }
  }
  async function evalStop(model) {
    confirmDialog({ title: "Stop evaluating " + model + "?", confirmLabel: "Stop it", danger: true,
      lines: ["The running step ends now. The production model is loaded back if it was unloaded.", "Downloads stay on the Spark."],
      run: async function () { await api("/api/models/evaluate/stop", { method: "POST", body: { model: model } }); state.disc.evals = (await api("/api/evaluations")) || []; renderDiscovery(); evalWatch(); } });
  }
  // Neither NVIDIA nor vLLM says how to run it: the approver decides whether to look elsewhere.
  function evalSearch(rec) {
    const f = rec.facts || {}, sites = Array.isArray(f.search_sites) && f.search_sites.length ? f.search_sites.map(String) : ["Hugging Face", "GitHub"];
    const page = h("input", { type: "text", inputmode: "url", id: "eval-page", autocomplete: "off", spellcheck: "false", maxlength: "500", placeholder: "https://", "aria-describedby": "eval-page-help" });
    approverDialog({
      title: "Search outside the trusted lists?", sub: rec.model_id,
      lines: ["Neither NVIDIA nor vLLM has a recipe for this model.",
        "The Spark searches " + sites.slice(0, -1).join(", ") + " and " + sites[sites.length - 1] + ". Only the model's name is sent.",
        "You choose the source. Nothing is downloaded before that."],
      extra: h("div", { class: "field" }, h("label", { for: "eval-page" }, "Also read this page (optional)"), page,
        h("span", { class: "field-hint", id: "eval-page-help" }, "A public page you know of that shows how to run the model.")),
      submitLabel: "Search",
      run: async function (token) {
        const r = await api("/api/models/evaluate/search", { method: "POST", body: { model: rec.model_id, page: page.value.trim() || null }, approverToken: token });
        state.disc.evals = [r].concat((state.disc.evals || []).filter(function (x) { return x.model_id !== rec.model_id; }));
        renderDiscovery();
        evalWatch();
      }
    });
  }
  function evalAddress(url) { return h("span", { class: "copyrow" }, h("span", { class: "grow mono xs dim break" }, String(url)), copyBtn(String(url), "Address")); }
  function evalSettings(s) {
    const set = s.settings || {}, left = Array.isArray(s.left_out) ? s.left_out : [];
    return [kv([["Settings taken", Object.keys(set).length ? h("span", { class: "mono xs break" }, Object.keys(set).map(function (k) { return k + (set[k] === true ? "" : " " + set[k]); }).join("  ")) : "none: the page only names the model"],
        ["Left out", left.length ? h("span", { class: "mono xs break" }, left.map(String).join("  ")) : "nothing"],
        ["Container", s.image ? [code(String(s.image.name)), s.image.present ? " (already on the Spark)" : " (is downloaded)"] : null]]),
      h("span", { class: "sub-label" }, "The command on the page"), pre(String(s.raw || ""), "logtail"),
      h("span", { class: "sub-label" }, "What will run instead, without any network access"), pre(String(s.command || ""), "logtail")];
  }
  // The one decision after a search: which source. Everything else follows from it.
  function evalChoose(rec) {
    const f = rec.facts || {}, sources = Array.isArray(rec.sources) ? rec.sources : [], risks = Array.isArray(f.risks) ? f.risks.map(String).filter(function (r) { return r.indexOf("how to run it comes from") !== 0; }) : [];
    let pick = null;
    const list = h("ul", { class: "src-list plain", role: "radiogroup", "aria-label": "Sources, lowest risk first" }, sources.map(function (s) {
      const id = "eval-src-" + s.id, r = RISK[s.level] || RISK.high;
      const radio = h("input", { type: "radio", name: "eval-source", id: id, value: String(s.id) });
      radio.addEventListener("change", function () { pick = s.id; });
      return h("li", null, h("label", { class: "check", for: id }, radio, h("span", { class: "stack g1" },
          h("span", { class: "src-head" }, h("strong", null, String(s.title)), st(r[0], r[1]), s.on_spark ? st("info", "DGX Spark") : null),
          h("span", { class: "xs muted" }, String(s.site) + " · " + String(s.publisher) + (s.date ? " · " + String(s.date) : "")),
          h("span", { class: "small" }, (function (t) { return t.charAt(0).toUpperCase() + t.slice(1); })((s.reasons || []).map(String).join("; ")) + "." + (s.agree ? " " + plural(s.agree, "other page") + (s.agree === 1 ? " says" : " say") + " the same." : "")),
          (s.notes || []).length ? h("span", { class: "small src-note" }, "It " + s.notes.map(String).join("; ") + ".") : null)),
        h("div", { class: "src-more" }, evalAddress(s.url), details("src-" + rec.model_id + s.id, "Settings", function () { return evalSettings(s); }, false)));
    }));
    const lines = ["Only the listed settings are taken from the page. The container and its isolation are set here.",
      "Downloads the model" + (isNum(f.weights_gb) ? ", about " + fnum(f.weights_gb, 1) + " GB" : "") + ", from Hugging Face, and the container if it is not on the Spark yet."
        + (isNum(f.disk_free_gb) ? " " + fnum(f.disk_free_gb, 0) + " GB are free." : "")];
    if (f.loaded_model && f.loaded_model !== rec.model_id) lines.push({ warn: true, text: shortModel(f.loaded_model) + " is unloaded while it is measured (often 10 to 30 minutes), then loaded back. Runs wait meanwhile." });
    lines.push("It is used for runs only after your approval.");
    approverDialog({
      title: "How should " + rec.model_id + " be run?", sub: plural(sources.length, "source") + ", lowest risk first" + (isNum(f.pages_read) ? " · " + f.pages_read + " pages read" : ""), lines: lines, cls: "wide",
      extra: [list, risks.length ? callout("warn", [h("p", null, h("strong", null, "Also noted about the model: ")), ul(risks, "tight small")]) : null],
      submitLabel: "Use this source and evaluate",
      run: async function (token) {
        if (!pick) throw new Error("Choose a source first.");
        await api("/api/models/evaluate", { method: "POST", body: { model: rec.model_id, source: pick }, approverToken: token });
        state.disc.evals = (await api("/api/evaluations")) || [];
        renderDiscovery();
        evalWatch();
      }
    });
  }
  function evalConfirm(rec) {
    const f = rec.facts || {}, img = f.image || {}, repos = Array.isArray(f.repos) ? f.repos : [], risks = Array.isArray(f.risks) ? f.risks.map(String) : [];
    const lines = [];
    const want = repos.filter(function (r) { return !r.present; });
    if (!img.matches) lines.push("Downloads the container image " + (img.name || "?") + (img.pinned ? " (pinned digest " + String(img.pinned).slice(7, 19) + "…)" : "") + ". Docker shows its size while it downloads.");
    want.forEach(function (r) { lines.push("Downloads " + r.repo + (r.revision ? " at revision " + String(r.revision).slice(0, 12) : "") + (r.repo === rec.model_id && isNum(f.weights_gb) ? ", about " + fnum(f.weights_gb, 1) + " GB" : "") + " from Hugging Face."); });
    if (img.matches && !want.length) lines.push("Nothing to download: the image and the weights are already on the Spark.");
    if (isNum(f.disk_free_gb)) lines.push(fnum(f.disk_free_gb, 0) + " GB are free on the Spark now.");
    lines.push("Stages it: the files are checked against the pinned digest. Recorded as your decision.");
    if (f.loaded_model && f.loaded_model !== rec.model_id) lines.push({ warn: true, text: shortModel(f.loaded_model) + " is unloaded while it is measured (often 10 to 30 minutes), then loaded back"
      + (isNum(f.production_load_seconds) ? " (about " + Math.round(f.production_load_seconds / 60) + " min)" : "") + ". Runs wait meanwhile." });
    if (isNum(f.jobs_running) && f.jobs_running) lines.push(plural(f.jobs_running, "run") + " queued or running now: the measurement waits for them.");
    lines.push("Approving and activating stay separate decisions.");
    const seen = risks.length ? h("input", { type: "checkbox", id: "eval-risks-seen" }) : null;
    const extra = risks.length ? callout("warn", [h("p", null, h("strong", null, "Review flags from the check. "), "Each needs a human look before the model is trusted:"), ul(risks, "tight small"),
      h("label", { class: "check", for: "eval-risks-seen" }, seen, h("span", null, "I have read these and want to go ahead"))]) : null;
    approverDialog({
      title: "Download and evaluate " + rec.model_id + "?", sub: (f.license ? f.license + " · " : "") + "revision " + String(f.revision || "?").slice(0, 12), lines: lines, extra: extra,
      reasonLabel: "Reason (optional, recorded with the staging)", submitLabel: img.matches && !want.length ? "Evaluate" : "Download and evaluate",
      run: async function (token, reason) {
        if (seen && !seen.checked) throw new Error("Tick that you have read the review flags, or cancel.");
        const body = { model: rec.model_id };
        if (reason) body.reason = reason;
        await api("/api/models/evaluate", { method: "POST", body: body, approverToken: token });
        state.disc.evals = (await api("/api/evaluations")) || [];
        renderDiscovery();
        evalWatch();
      }
    });
  }
  function evalCard(rec) {
    const steps = Array.isArray(rec.steps) ? rec.steps : [], f = rec.facts || {}, phase = rec.phase;
    const kind = { preparing: "run", searching: "run", running: "run", prepared: "info", no_recipe: "info", sources: "info", done: "ok", blocked: "bad", failed: "bad", stopped: "neutral", interrupted: "warn" }[phase] || "neutral";
    const label = { preparing: "Looking at it", searching: "Searching", no_recipe: "No recipe yet", sources: "Choose a source", running: "Evaluating", prepared: "Waiting for your decision", done: "Waiting for your approval", blocked: "Cannot be evaluated",
      failed: "Stopped with a problem", stopped: "Stopped", interrupted: "Interrupted" }[phase] || phase;
    const early = ["preparing", "blocked", "no_recipe", "searching", "sources"].indexOf(phase) >= 0 || !rec.confirmed_at && phase !== "prepared";
    const shown = early ? steps.filter(function (s2) { return ["document", "check", "search"].indexOf(s2.id) >= 0; }) : steps;
    const again = ["failed", "stopped", "interrupted", "blocked"].indexOf(phase) >= 0, sources = Array.isArray(rec.sources) ? rec.sources : [];
    const c = card(h("span", { class: "row nowrap" }, h("span", { class: "trunc" }, String(rec.model_id))), st(kind, label));
    const actions = [];
    if (phase === "prepared") actions.push(btn("Review and confirm…", function () { evalConfirm(rec); }, { cls: "primary sm", icon: "shield", id: "eval-go-" + idOf(rec.model_id) }));
    if (phase === "no_recipe" || again && rec.needs_source && !sources.length) actions.push(btn(phase === "no_recipe" ? "Search other sources…" : "Search again…", function () { evalSearch(rec); }, { cls: "primary sm", icon: "search", id: "eval-search-" + idOf(rec.model_id) }));
    if (phase === "sources" || again && sources.length) actions.push(btn(phase === "sources" ? "Choose a source…" : "Choose another source…", function () { evalChoose(rec); }, { cls: "primary sm", icon: "shield", id: "eval-choose-" + idOf(rec.model_id) }));
    if (phase === "searching" || phase === "running") actions.push(btn("Stop…", function () { evalStop(rec.model_id); }, { cls: "ghost sm" }));
    if (phase === "done") actions.push(btn("Open approvals", function () { go("approvals"); }, { cls: "primary sm", icon: "check" }));
    if (again) actions.push(btn("Evaluate again", function (b) { evalPrepare(rec.model_id, b); }, { cls: "sm", icon: "refresh" }));
    actions.push(btn("Open in registry", function () { go("models", rec.model_id); }, { cls: "ghost sm" }));
    put(c.body,
      h("ol", { class: "gw-steps plain" }, shown.map(function (s2) {
        const done = s2.status === "done", now = s2.status === "running", bad = s2.status === "failed" || s2.status === "stopped";
        return h("li", { class: done ? "done" : now ? "current" : null, "aria-current": now ? "step" : null },
          icon(done ? "check" : now ? "st-running" : bad ? "x" : "dot", now ? "spin" : null),
          h("span", { class: "stack" }, h("span", null, String(s2.title)), s2.note ? h("span", { class: "xs muted" }, String(s2.note)) : null));
      })),
      phase === "no_recipe" ? callout("info", h("p", null, h("strong", null, "Neither NVIDIA nor vLLM says how to run this model. "), "Other sites may. Searching them needs your approval.")) : null,
      phase === "sources" ? callout("info", h("p", null, h("strong", null, plural(sources.length, "source") + " found. "), "Choose the one to use; they are listed from lowest to highest risk.")) : null,
      phase === "prepared" && f.recipe_from ? callout("info", h("p", null, h("strong", null, "The settings come from " + String(f.recipe_from.site) + ", not from NVIDIA."), evalAddress(f.recipe_from.url))) : null,
      rec.error ? callout(phase === "interrupted" || phase === "stopped" ? "warn" : "bad", h("p", null, String(rec.error))) : null,
      Array.isArray(rec.tail) && rec.tail.length && phase !== "done" ? h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "Latest output"), pre(rec.tail.join("\n"), "logtail")) : null,
      phase === "done" && f.benchmark ? muted("Smoke benchmark: " + f.benchmark.passed + " of " + f.benchmark.cases + " cases passed" + (isNum(f.benchmark.tokens_per_second) ? ", " + fnum(f.benchmark.tokens_per_second, 1) + " tokens/s" : "")
        + ". Approval #" + f.approval_id + " has the evidence; approving and activating are your decisions.") : null,
      h("div", { class: "row wrap" }, actions));
    return c;
  }
  function discEvaluations(out) {
    const recent = (state.disc.evals || []).filter(function (r) {
      if (EVAL_ACTIVE.indexOf(r.phase) >= 0 || ["prepared", "no_recipe", "sources"].indexOf(r.phase) >= 0) return true;
      const t = Date.parse(r.updated_at || "");
      return isFinite(t) && Date.now() - t < 24 * 3600 * 1000;
    });
    recent.forEach(function (r) { out.push(evalCard(r)); });
  }
  function renderScanControls() {
    const U = ui.disc;
    if (!U) return;
    const running = taskRunning("discovery");
    const b = btn(running ? "Scanning…" : "Scan sources", startScan, { cls: "primary", icon: running ? "st-running" : "scan", id: "scan-run",
      tip: "A dry run: reads public metadata only and ranks the candidates. Installs nothing and records nothing in the registry." });
    lock(b, running);
    if (running) b.querySelector(".ic").classList.add("spin");
    swap(U.scanHost, [b]);
  }
  // ---- a model added by name: looked up in the scan's own sources, every version evaluated like a scan result
  function renderAddForm() {
    const U = ui.disc, D = state.disc;
    if (!U) return;
    const running = taskRunning("discovery-by-name") || D.addBusy;
    const input = h("input", { type: "text", id: "disc-add-name", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "120",
      placeholder: "Add a model by name", "aria-label": "Add a model by name, for example DeepSeek-V4.1-Flash", "aria-describedby": "disc-add-help disc-add-msg" });
    input.value = D.addName || "";
    input.addEventListener("input", function () { D.addName = input.value; });
    const go2 = btn(running ? "Looking…" : "Add", null, { type: "submit", icon: running ? "st-running" : "plus", id: "disc-add-go",
      tip: "Looks the name up in the sources the scan uses and checks every version it finds against this Spark's memory. Capital letters, dashes and spaces make no difference. Nothing is installed or recorded." });
    lock(go2, running);
    if (running) go2.querySelector(".ic").classList.add("spin");
    const form = h("form", { class: "add-model", novalidate: true, "aria-label": "Add a model by name" },
      h("div", { class: "row nowrap add-model-row" }, input, go2),
      h("span", { class: "vh", id: "disc-add-help" }, "Looks the name up in the sources the scan uses: NVIDIA's recipe catalog, the configured shortlist and the trusted publishers on the Hugging Face Hub. "
        + "Every version it finds is checked against this Spark's memory and ranked like a scan result. Nothing is installed or recorded."),
      h("p", { class: "form-msg", id: "disc-add-msg", role: "alert" }, D.addError || ""));
    form.addEventListener("submit", function (ev) { ev.preventDefault(); addByName(input.value); });
    swap(U.addHost, [form]);
  }
  async function addByName(raw) {
    const D = state.disc, name = String(raw || "").replace(/\s+/g, " ").trim();
    if (taskRunning("discovery-by-name") || D.addBusy) return;
    D.addName = name;
    if (!name) { D.addError = "Enter the name of a model, for example DeepSeek-V4.1-Flash."; renderAddForm(); const f = document.getElementById("disc-add-name"); if (f) f.focus(); return; }
    D.addBusy = true; D.addError = null; D.lastAdd = null; D.addFor = name;
    renderAddForm();
    let refused = false;
    try {
      const r = (await api("/api/discovery/add", { method: "POST", body: { name: name, dry_run: true } })) || {};
      if (r.task && (r.started || r.status === "already running")) noteTaskStarted(String(r.task));
      if (!r.started) notify("info", "A lookup by name is already running; this page is following it.");
      ui.disc.tab = "scans";
    } catch (err) {
      if (isAuth(err)) { D.addBusy = false; return; }
      refused = true;
      // A Spark that has not been updated yet has no such address: say that, not "not found".
      D.addError = err.status === 404 || err.status === 405 ? "This Spark runs an earlier version, which cannot add a model by name. Update it in Software updates."
        : err.status === 400 ? String(err.message) : "The lookup could not be started: " + errText(err);
      D.addFor = null;
    }
    D.addBusy = false;
    renderDiscovery();
    if (refused) { const f = document.getElementById("disc-add-name"); if (f) f.focus(); }
  }
  // What the last lookup from this page found, or that it found nothing: said here, where the name was typed.
  function addOutcome() {
    const D = state.disc, running = taskRunning("discovery-by-name") || D.addBusy, r = D.lastAdd, b = r && r.by_name ? r.by_name : null;
    if (running) return loading("Looking up “" + (D.addFor || D.addName || "the name") + "”…");
    if (!b) return null;
    if (b.status === "found") return callout(b.fit === 0 ? "warn" : "ok", h("p", null, String(b.message || "Added by name.")));
    const tries = Array.isArray(b.suggestions) ? b.suggestions.map(String) : [], out2 = Array.isArray(b.outside_trusted_list) ? b.outside_trusted_list.map(String) : [];
    return callout(b.status === "unreachable" ? "bad" : "warn", [
      h("p", null, h("strong", null, b.status === "unreachable" ? "The lookup could not be done. " : "No match. "), String(b.message || "")),
      tries.length ? h("div", { class: "row wrap suggest-row" }, h("span", { class: "small" }, "Close matches:"),
        tries.map(function (id) { return btn(id, function () { state.disc.addName = id; addByName(id); }, { cls: "sm", tip: "Look this one up instead." }); })) : null,
      out2.length ? h("p", { class: "small" }, h("span", { class: "tipped", tabindex: "0", "data-tip": "They were not evaluated. Trusted publishers are listed in config/trusted_sources.yaml on the Spark." }, "Under untrusted publishers: "), out2.join(", ")) : null]);
  }
  async function startScan() {
    const b = document.getElementById("scan-run");
    if (taskRunning("discovery") || locked(b)) return;
    lock(b, true);
    state.disc.scanError = null;
    try {
      const r = (await api("/api/discovery/scan", { method: "POST", body: { dry_run: true } })) || {};
      if (r.task && (r.started || r.status === "already running")) noteTaskStarted(String(r.task));
      notify("info", r.started ? "Scan started. Nothing will be installed." : "A scan is already running.");
      ui.disc.tab = "scans";
    } catch (err) {
      if (isAuth(err)) return;
      state.disc.scanError = errText(err);
    }
    renderDiscovery();
  }
  function renderDiscovery() {
    const U = ui.disc, D = state.disc;
    if (!U) return;
    renderScanControls();
    renderAddForm();
    const list = modelList(), scans = D.scans ? D.scans.length : undefined;
    const key = [list.length, scans].join("|");
    if (key !== U.tabsKey || !U.bar) {
      U.tabsKey = key;
      keepFocus(function () {
        U.bar = tabBar({ id: "disc", label: "Discovery sections", value: U.tab, panelId: "disc-panel",
          items: [{ id: "pipeline", label: "Pipeline", count: list.length || undefined }, { id: "scans", label: "Scout scans", count: scans || undefined }],
          onChange: function (id) { U.tab = id; renderDiscovery(); } });
        U.tabsHost.replaceChildren(U.bar);
      });
    } else U.bar.select(U.tab);
    U.panel.setAttribute("aria-labelledby", U.bar.tabId(U.tab));
    const out = [];
    if (D.scanError) out.push(errorBox("The scan could not be started: " + D.scanError, null));
    discEvaluations(out);
    if (U.tab === "pipeline") discPipeline(out); else discScans(out);
    swap(U.panel, out);
  }
  // Risk notes of the compatibility check, sorted into the three things a reviewer looks for.
  function riskFlags(m) {
    const risks = (m.resources && Array.isArray(m.resources.risks)) ? m.resources.risks.map(String) : [], meta = m.metadata || {};
    const lic = risks.filter(function (r) { return /license/i.test(r); });
    const sec = risks.filter(function (r) { return /custom python code|trust_remote_code|not an official image|gated|no verified/i.test(r); });
    return { license: lic, security: sec, other: risks.filter(function (r) { return lic.indexOf(r) < 0 && sec.indexOf(r) < 0; }), trust: meta.publisher_trust || null, all: risks };
  }
  function miniSteps(stateName) {
    const idx = STATE_PATH.indexOf(stateName);
    return h("ol", { class: "steps" + (idx < 0 ? " off" : ""), "aria-hidden": "true" }, STATE_PATH.map(function (s, i) { return h("li", { class: idx >= 0 && i < idx ? "done" : i === idx ? "current" : null }); }));
  }
  function discPipeline(out) {
    const U = ui.disc, list = modelList();
    if (!state.models) { out.push(state.modelsError ? errorBox("Could not load the model registry: " + state.modelsError, loadDiscovery) : h("div", { class: "card" }, skeleton(5))); return; }
    if (state.modelsError) out.push(staleBox("The last refresh failed: " + state.modelsError));
    const counts = Object.create(null);
    list.forEach(function (m) { counts[m.state] = (counts[m.state] || 0) + 1; });
    const off = (counts.rejected || 0) + (counts.quarantined || 0);
    const cell = function (key, label, n, tip) {
      const on = U.stage === key;
      return h("button", { type: "button", class: "pipe-step" + (n ? "" : " zero") + (on ? " on" : ""), "aria-pressed": on ? "true" : "false", "data-tip": tip,
        onclick: function () { U.stage = on ? null : key; renderDiscovery(); } }, h("span", { class: "pipe-label" }, label), h("span", { class: "pipe-count num" }, String(n)));
    };
    out.push(h("div", { class: "pipe", role: "group", "aria-label": "Models by lifecycle stage. Select a stage to filter the list." },
      STATE_PATH.map(function (s, i) { return [i ? icon("chev-right", "pipe-sep") : null, cell(s, statusOf("modelState", s).label, counts[s] || 0, "Next: " + PIPELINE_STEP[s])]; }),
      h("span", { class: "pipe-gap" }), cell("off", "Off the path", off, "Rejected or quarantined. Only an approver can return a model to discovered.")));
    if (!list.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "discovery", title: "No candidates yet", text: "Scan the sources, or add a model by name.",
        actions: [btn("Scan sources", startScan, { cls: "sm primary", icon: "scan" })] })));
      return;
    }
    const shown = list.filter(function (m) { return !U.stage || (U.stage === "off" ? (m.state === "rejected" || m.state === "quarantined") : m.state === U.stage); });
    const recs = state.bench.recs && Array.isArray(state.bench.recs.candidates) ? state.bench.recs.candidates : [];
    if (!shown.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "filter", title: "No model in this stage", text: "", actions: [btn("Show all", function () { U.stage = null; renderDiscovery(); }, { cls: "sm" })] })));
      return;
    }
    out.push(table({ caption: "Models and where they stand", key: "disc-pipeline",
      cols: [{ label: "Model", head: true, cls: "key" }, { label: "Stage", cls: "nowrap" },
        { label: "Fit", cls: "nowrap", tip: "Projected footprint against this device's memory, from the compatibility check. An estimate." },
        { label: "To review", cls: "text", tip: "License, publisher trust and security notes from the compatibility check. Each one needs a human look before staging." },
        { label: "Benchmark", cls: "nowrap", tip: "The latest finished benchmark run. Hover for the profile and the promotion advice derived from it." },
        { label: "Next", cls: "nowrap", tip: byMode("Steps marked approver ask for the approver token; nothing is promoted without it.", "Steps marked approver ask you to confirm; nothing is promoted without that.") }],
      rows: shown.map(function (m) {
        const f = riskFlags(m), r = m.resources || {}, e = r.estimate, rec = recs.find(function (c) { return c.model_id === m.model_id; }), b = m.benchmark, pv = profileVerdict(m.profile);
        const flags = [];
        if (f.trust) { const ts = statusOf("trust", f.trust); flags.push(st(ts.kind, ts.label, "Publisher trust tier from the trusted-sources list.")); }
        if (f.license.length) flags.push(st("warn", "License", f.license.join("\n")));
        if (f.security.length) flags.push(st("warn", plural(f.security.length, "security note"), f.security.join("\n")
          + (m.profile && m.profile.security_notes ? "\nThe documentation scan recorded " + plural(m.profile.security_notes, "note") + " more; see the cookbook." : "")));
        if (f.other.length) flags.push(st("info", plural(f.other.length, "note"), f.other.join("\n")));
        if (r.needs_download_approval) flags.push(st("info", "Download", "The weights are larger than the automatic-download limit, so an operator has to approve the download."));
        const issues = r.ok === false && Array.isArray(r.issues) && r.issues.length ? r.issues.join("; ") : null;
        return { onClick: function () { openModel(m.model_id); }, cells: [
          h("div", { class: "cell-main" }, h("button", { type: "button", class: "rowbtn", "data-rowbtn": "", id: "disc-m-" + idOf(m.model_id), onclick: function () { openModel(m.model_id); } }, shortModel(m.model_id)),
            h("span", { class: "cell-sub" }, [m.provider, human(m.role || "other")].filter(Boolean).join(" · "))),
          h("div", { class: "cell-main" }, statusEl("modelState", m.state), miniSteps(m.state)),
          r.ok === null || r.ok === undefined || !e ? h("span", { class: "muted" }, "Not checked")
            : st(e.fits ? "ok" : "bad", e.fits ? "Fits" : "Does not fit", fnum(e.required_total_gb, 1) + " of " + fnum(e.mem_total_gb, 1) + " GiB · " + (e.fits ? fnum(e.headroom_gb, 1) + " GiB headroom" : "short by " + fnum(-e.headroom_gb, 1) + " GiB") + (issues ? "\n" + issues : "")),
          flags.length ? h("div", { class: "flagrow" }, flags) : (r.ok === null || r.ok === undefined ? h("span", { class: "muted" }, "Not checked") : h("span", { class: "muted" }, "Nothing")),
          h("span", { class: "num", "data-tip": "Profile: " + pv.label.toLowerCase() + (b ? "\n" + human(b.suite) + " suite, run #" + b.run_id : "") + (rec ? "\nAdvice: " + String(rec.advice) : "") },
            b ? (isNum(b.passed) ? b.passed + "/" + b.cases : "?") : h("span", { class: "muted" }, "None")),
          h("span", { class: "small" }, PIPELINE_STEP[m.state] || "")] };
      }) }));
  }
  function scanTitle(scan) {
    const d = parseTime(scan.ts), n = Array.isArray(scan.shortlist) ? scan.shortlist.length : 0, when = d ? ago(d) : String(scan.ts);
    if (scan.kind === "by_name") {
      const b = scan.by_name || {};
      return "“" + String(b.query || "?") + "” · " + when + " · " + (n ? plural(n, "version") : b.status === "unreachable" ? "sources not reachable" : "nothing matched");
    }
    return "Scan #" + scan.id + " · " + when + " · " + plural(n, "candidate") + (scan.dry_run ? "" : " · recorded");
  }
  // Does it fit? For a model added by name the figures are shown as well, and a GGUF repository lists each of its packings with its own answer.
  function fitCell(c, key) {
    const packs = Array.isArray(c.packings) ? c.packings : null, m = c.memory && typeof c.memory === "object" ? c.memory : null;
    if (packs && packs.length) {
      const ok = packs.filter(function (p) { return p.fits; }).length;
      const list = function () {
        return h("ul", { class: "pack-list plain" }, packs.map(function (p) {
          return h("li", { class: p.fits ? null : "no" }, h("span", { class: "mono", "data-tip": String(p.file || "") + (p.parts > 1 ? "\nin " + p.parts + " parts" : "") + (p.recipe ? "\nNVIDIA's catalog has a recipe for this packing on this hardware." : "") }, String(p.label), p.recipe ? " ★" : ""),
            h("span", { class: "num" }, funit(p.size_gb, "GB", 1)),
            p.fits ? st("ok", "Fits") : st("bad", "Does not fit", Array.isArray(p.reasons) ? p.reasons.join("\n") : null)); }));
      };
      // one of the packings is loaded at a time, so each has its own answer; a long list opens on demand
      return h("div", { class: "cell-main" }, st(ok === packs.length ? "ok" : ok ? "warn" : "bad", ok === packs.length ? (packs.length === 1 ? "Fits" : "All " + packs.length + " packings fit") : ok ? ok + " of " + packs.length + " packings fit" : (packs.length === 1 ? "Does not fit" : "None of " + packs.length + " packings fits")),
        packs.length > 4 ? details("packs-" + key, "Each packing", list) : list());
    }
    const mark = c.fits_128gb ? st("ok", "Fits") : st("bad", "Does not fit", Array.isArray(c.blocking) && c.blocking.length ? c.blocking.join("\n") : null);
    if (!c.added_by_name || !m || !isNum(m.required_total_gb) || !isNum(m.device_gb)) return mark;
    return h("div", { class: "cell-main" }, mark, h("span", { class: "cell-sub num" }, fnum(m.required_total_gb, 0) + " of " + fnum(m.device_gb, 0) + " GiB"));
  }
  function scanBody(scan) {
    const list = Array.isArray(scan.shortlist) ? scan.shortlist : [], notes = Array.isArray(scan.notes) ? scan.notes : [];
    const named = scan.kind === "by_name", b = named ? (scan.by_name || {}) : null;
    const tries = b && Array.isArray(b.suggestions) ? b.suggestions.map(String) : [], out2 = b && Array.isArray(b.outside_trusted_list) ? b.outside_trusted_list.map(String) : [];
    return [
      scan.dry_run ? null : h("div", { class: "row wrap" }, st("warn", "Candidates were recorded as discovered")),
      b && b.message && b.status !== "found" ? h("p", { class: "small" }, String(b.message)) : null,
      tries.length ? h("div", { class: "row wrap suggest-row" }, h("span", { class: "small" }, "Close matches:"),
        tries.map(function (id) { return btn(id, function () { state.disc.addName = id; addByName(id); }, { cls: "sm", tip: "Look this one up instead." }); })) : null,
      out2.length ? details("scan-out-" + idOf(scan.id), plural(out2.length, "more") + " under untrusted publishers, not evaluated", function () { return ul(out2, "tight small"); }) : null,
      notes.length ? details("scan-notes-" + idOf(scan.id), plural(notes.length, "note"), function () { return ul(notes.map(String), "tight small"); }) : null,
      list.length
        ? table({ caption: "Shortlist of scan " + scan.id, key: "scan-" + idOf(scan.id), plain: true, bare: true,
            cols: [{ label: "Model", head: true, cls: "key" }, { label: "Score", cls: "num", tip: "The scout's ranking; higher is better." }, { label: "Fit", cls: "nowrap", tip: "Against this device's memory." }, { label: "Publisher", cls: "nowrap" },
              { label: "Registry", cls: "nowrap" },
              { label: "Next", cls: "nowrap", tip: "Evaluate: records and checks the model, then asks you once before it downloads, stages and benchmarks it." }],
            rows: list.map(function (c) {
              const key = idOf(scan.id) + "-" + idOf(c.model_id);
              const more = function () {
                return kv([
                  Array.isArray(c.why) && c.why.length ? ["Why", ul(c.why.map(String), "tight")] : null,
                  ["Approvals needed", Array.isArray(c.approvals_needed) && c.approvals_needed.length ? c.approvals_needed.map(function (x) { return human(x); }).join(", ") : "none"],
                  Array.isArray(c.suggested_roles) && c.suggested_roles.length ? ["Suggested roles", c.suggested_roles.join(", ")] : null,
                  ["Revision", c.revision ? hashEl(c.revision, 10) : "unknown"],
                  ["Recipe image", c.recipe_image ? code(c.recipe_image) : "none"],
                  c.added_by_name && c.origin ? ["Source", String(c.origin)] : null,
                  c.added_by_name && Array.isArray(c.version) && c.version.length ? ["Version", c.version.join(" · ")] : null]);
              };
              return [
                h("div", { class: "cell-main" }, h("span", { class: "cell-title" }, String(c.model_id)),
                  h("span", { class: "cell-sub" }, [funit(c.size_gb, "GB", 1), c.license ? String(c.license) : null].filter(Boolean).join(" · ")),
                  details("why-" + key, "Details", more)),
                fnum(c.score, 3), c.added_by_name ? fitCell(c, key) : (c.fits_128gb ? st("ok", "Fits") : st("bad", "Does not fit")), statusEl("trust", c.publisher_trust),
                c.registry_state ? statusEl("modelState", c.registry_state) : h("span", { class: "muted" }, "Not registered"),
                evalCell(c)];
            }) })
        : (named ? null : muted("No candidates."))];
  }
  function evalCell(c) {
    const id = String(c.model_id), rec = evalRec(id), far = ["awaiting_approval", "approved", "active"].indexOf(c.registry_state) >= 0;
    if (far) return linkBtn(null, "Open in registry", function () { go("models", id); });
    if (rec && (EVAL_ACTIVE.indexOf(rec.phase) >= 0 || ["prepared", "no_recipe", "sources"].indexOf(rec.phase) >= 0)) return st("run", EVAL_ACTIVE.indexOf(rec.phase) >= 0 ? (rec.phase === "searching" ? "Searching" : "Evaluating") : "Your decision");
    if (!c.fits_128gb || state.disc.evalsMissing || c.registry_state === "rejected" || c.registry_state === "quarantined") return null;
    return btn("Evaluate…", function (b) { evalPrepare(id, b); }, { cls: "sm", icon: "play", id: "eval-" + idOf(id),
      tip: "Records " + id + " and checks it (nothing is downloaded), then asks you once before it downloads, stages and benchmarks it." });
  }
  function discScans(out) {
    const D = state.disc, running = taskRunning("discovery"), last = D.last;
    const added = addOutcome();
    if (added) out.push(added);
    if (running) out.push(loading("Scanning the sources…"));
    else if (last) out.push(muted("Last scan: " + (last.candidates === undefined ? "?" : last.candidates) + " ranked, " + (last.recorded_as_discovered || 0) + " recorded, " + (last.installed || 0) + " installed."));
    if (!D.scans) { out.push(D.error ? errorBox("Could not load the scans: " + D.error, loadDiscovery) : h("div", { class: "card" }, skeleton(4))); return; }
    if (D.error) out.push(staleBox("The last refresh failed: " + D.error));
    if (!D.scans.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "scan", title: "No scans yet", text: "A scan ranks candidate models against this device's memory. It changes nothing.",
        actions: [btn("Scan sources", startScan, { cls: "primary", icon: "scan" })] })));
      return;
    }
    D.scans.forEach(function (scan, i) {
      if (i === 0) { const c = card(scanTitle(scan)); c.body.className = "card-body"; put(c.body, scanBody(scan)); out.push(c); }
      else out.push(details("scan-" + idOf(scan.id), scanTitle(scan), function () { return scanBody(scan); }));
    });
  }
