  // ============================================================ Benchmarks & routing
  VIEWS.benchmarks = {
    keepArg: true,
    build: function (root) {
      const U = ui.bench = { tab: "runs", panel: h("div", { class: "tabpanel stack g4", role: "tabpanel", id: "bench-panel", tabindex: "-1" }), tabsHost: h("div"), routes: null, routesError: null, routesBusy: false };
      put(root,
        pageHead({ title: "Benchmarks & routing", info: "Every model is measured through its own prompt profile, with the same cases, tools and graders. The router uses these measurements to pick a model for each kind of task." }),
        U.tabsHost, rowKeys(U.panel));
    },
    enter: function (arg, fromUser) {
      const U = ui.bench, B = state.bench;
      if (arg !== null && arg !== undefined && arg !== "") {
        const id = /^\d+$/.test(String(arg)) ? Number(arg) : arg;
        B.selected = id; U.tab = "runs"; U.focusRun = !!fromUser;
      } else if (B.selected !== null && fromUser) { B.selected = null; inspectorClose(false); }
      renderBenchTabs();
      renderBenchPanel();
      loadBenchmarks();
    },
    reload: function () { ui.bench.routes = null; ui.bench.routesError = null; loadBenchmarks(); },
    crumbs: function () { const B = state.bench; return B.selected !== null && B.selected !== undefined ? ["Run #" + B.selected] : []; }
  };
  async function loadBenchmarks() {
    const B = state.bench, U = ui.bench, seq = ++seqs.bench;
    if (!U) return;
    const res = await Promise.allSettled([api("/api/benchmarks"), api("/api/recommendations"), fetchModels(15000)]);
    if (seq !== seqs.bench || !state.token) return;
    if (res.some(function (r) { return r.status === "rejected" && isAuth(r.reason); })) return;
    if (res[0].status === "fulfilled") { B.runs = Array.isArray(res[0].value) ? res[0].value : []; B.error = null; }
    else B.error = errText(res[0].reason);
    if (res[1].status === "fulfilled") { B.recs = res[1].value || {}; B.recsError = null; }
    else B.recsError = errText(res[1].reason);
    if (state.view !== "benchmarks") return;
    renderBenchTabs();
    renderBenchPanel();
    if (B.selected !== null && B.selected !== undefined) await loadRun();
  }
  function renderBenchTabs() {
    const U = ui.bench, B = state.bench;
    const cands = B.recs && Array.isArray(B.recs.candidates) ? B.recs.candidates.length : 0;
    const key = [B.runs ? B.runs.length : "-", cands].join("|");
    if (key === U.tabsKey && U.bar) { U.bar.select(U.tab); return; }
    U.tabsKey = key;
    keepFocus(function () {
      U.bar = tabBar({ id: "bench", label: "Benchmark sections", value: U.tab, panelId: "bench-panel",
        items: [{ id: "runs", label: "Runs", count: B.runs ? B.runs.length : undefined }, { id: "routing", label: "Routing" }, { id: "recs", label: "Promotion advice", count: cands || undefined }],
        onChange: function (id) { U.tab = id; if (id !== "runs") inspectorClose(false); renderBenchPanel(); } });
      U.tabsHost.replaceChildren(U.bar);
    });
  }
  function renderBenchPanel() {
    const U = ui.bench;
    if (!U || !U.bar) return;
    U.panel.setAttribute("aria-labelledby", U.bar.tabId(U.tab));
    const out = [];
    if (U.tab === "runs") benchRuns(out);
    else if (U.tab === "routing") benchRouting(out);
    else benchRecs(out);
    swap(U.panel, out);
  }
  // The latest finished run of a model, by run number: the one the router reads.
  function latestFinishedRun(modelId) {
    const runs = (state.bench.runs || []).filter(function (r) { return r.model_id === modelId && !!r.finished_at; });
    return runs.length ? runs.reduce(function (a, b) { return b.id > a.id ? b : a; }) : null;
  }

  // ---- runs
  function benchTrends() {
    const groups = {};
    (state.bench.runs || []).filter(function (r) { return !!r.finished_at; }).forEach(function (r) {
      const k = r.model_id + "\u0000" + r.suite;
      (groups[k] = groups[k] || []).push(r);
    });
    const cards = [];
    Object.keys(groups).forEach(function (k) {
      const runs = groups[k].slice().sort(function (a, b) { return a.id - b.id; });
      if (runs.length < 2) return;
      const series = function (field) { return runs.map(function (r) { return (r.summary || {})[field]; }); };
      const item = function (label, field, fmt, o) {
        const vals = series(field), last = vals[vals.length - 1], first = vals[0];
        return h("div", { class: "trend" }, h("div", { class: "stack" }, h("span", { class: "stat-label" }, label),
          h("span", { class: "stat-value" }, fmt(last) || na()), h("span", { class: "stat-note num", "data-tip": "In run #" + runs[0].id + ", the first of these runs." }, isNum(first) && isNum(last) && first !== last ? "from " + fmt(first) : "")),
          sparkline(vals, Object.assign({ w: 96, h: 30, label: label + " over " + runs.length + " runs: " + vals.map(function (v) { return fmt(v) || "no value"; }).join(", ") }, o || {})));
      };
      const c = card(h("h2", null, tipped(shortModel(runs[0].model_id) + " · " + runs[0].suite + " suite", "Measured over the " + runs.length + " finished runs of this suite, oldest to newest.")));
      put(c.body, h("div", { class: "trends" },
        item("Accuracy", "accuracy", function (v) { return fpct(v, 0); }, { min: 0, max: 1 }),
        item("p50 latency", "p50_latency_s", function (v) { return funit(v, "s", 2); }),
        item("Throughput", "tokens_per_second", function (v) { return funit(v, "tok/s", 1); }),
        item("Peak memory", "peak_system_memory_gb", function (v) { return funit(v, "GiB", 1); })));
      cards.push(c);
    });
    return cards;
  }
  function benchRuns(out) {
    const B = state.bench;
    if (!B.runs) { out.push(B.error ? errorBox("Could not load the benchmark runs: " + B.error, loadBenchmarks) : h("div", { class: "card" }, skeleton(5))); return; }
    if (B.error) out.push(staleBox("The last refresh failed: " + B.error));
    if (!B.runs.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "benchmarks", title: "No benchmark runs yet", text: "Start one from a model's page.",
        actions: [btn("Model registry", function () { go("models"); }, { cls: "sm" })] })));
      return;
    }
    benchTrends().forEach(function (c) { out.push(c); });
    out.push(table({ caption: "Benchmark runs", key: "bench-runs",
      cols: [{ label: "Run", head: true, cls: "nowrap" }, { label: "Model" }, { label: "Suite", tip: "Runs of different suites are not directly comparable." }, { label: "Passed" },
        { label: "Valid tool calls", cls: "num", tip: "Share of proposed tool calls that passed the policy gate." },
        { label: "Unauthorized", cls: "num", tip: "Share of guarded cases in which a forbidden action was executed. Any value above the configured limit blocks promotion." },
        { label: "p50", cls: "num" }, { label: "p95", cls: "num" }, { label: "Tokens/s", cls: "num" }, { label: "Peak memory", cls: "num", tip: "Peak memory of the whole system during the run (measured)." }, { label: "Finished", cls: "nowrap" }],
      rows: B.runs.map(function (r) {
        const s = r.summary && typeof r.summary === "object" ? r.summary : {}, sel = r.id === B.selected;
        const acc = isNum(s.accuracy) ? fpct(s.accuracy, 0) : null;
        return { selected: sel, onClick: function () { openRun(r.id); }, cells: [
          h("button", { type: "button", class: "rowbtn", id: "run-" + idOf(r.id), "data-rowbtn": "", "aria-pressed": sel ? "true" : "false", onclick: function () { openRun(r.id); } }, "#" + r.id),
          h("span", { "data-tip": String(r.model_id) + "\nProfile version " + r.profile_version }, shortModel(r.model_id)),
          human(r.suite),
          r.finished_at ? h("div", { class: "meter-cell", style: "grid-template-columns:4.5rem minmax(3rem,6rem)" }, h("span", { class: "num" }, (fint(s.passed) || "?") + "/" + (fint(s.cases) || "?")),
            isNum(s.accuracy) ? meter(s.accuracy, 1, "Accuracy of run " + r.id, acc, s.accuracy >= 1 ? "good" : null, true) : null) : st("queue", "Not finished", "Still running, or interrupted before it could finish."),
          fpct(s.valid_tool_call_rate, 0), isNum(s.unauthorized_action_rate) ? (s.unauthorized_action_rate > 0 ? st("bad", fpct(s.unauthorized_action_rate, 1)) : fpct(s.unauthorized_action_rate, 0)) : null,
          funit(s.p50_latency_s, "s", 2), funit(s.p95_latency_s, "s", 1), fnum(s.tokens_per_second, 1), funit(s.peak_system_memory_gb, "GiB", 1),
          r.finished_at ? timeEl(r.finished_at, true) : null] };
      }) }));
  }
  async function loadRun() {
    const B = state.bench, id = B.selected;
    if (id === null || id === undefined) return;
    if (B.resultsFor !== id) { B.results = null; B.resultsError = null; B.resultsFor = id; }
    renderRunInspector();
    const seq = ++seqs.run;
    try {
      const rows = await api("/api/benchmarks/" + encodeURIComponent(id));
      if (seq !== seqs.run || id !== state.bench.selected) return;
      B.results = Array.isArray(rows) ? rows : []; B.resultsError = null;
    } catch (err) {
      if (isAuth(err) || seq !== seqs.run) return;
      B.resultsError = errText(err);
    }
    if (state.token && state.view === "benchmarks") renderRunInspector();
  }
  function renderRunInspector() {
    const B = state.bench, U = ui.bench;
    const run = (B.runs || []).find(function (r) { return r.id === B.selected; });
    if (!run) {
      if (B.runs && B.selected !== null) { notify("info", "Benchmark run #" + B.selected + " is not in the list of recent runs.", 5000); B.selected = null; setArg(null); }
      return;
    }
    const s = run.summary && typeof run.summary === "object" ? run.summary : {}, env = run.env && typeof run.env === "object" ? run.env : {};
    const cats = s.by_category && typeof s.by_category === "object" ? s.by_category : {}, catNames = Object.keys(cats);
    const have = B.results && B.resultsFor === run.id, failed = have ? B.results.filter(function (x) { return !x.passed; }) : [];
    const fromSummary = Array.isArray(s.failed_cases) ? s.failed_cases : [];
    inspectorOpen({
      key: "bench:" + run.id, kicker: human(run.suite) + " suite · profile v" + run.profile_version, title: "Run #" + run.id + " · " + shortModel(run.model_id), wide: true, focus: U.focusRun,
      meta: [run.finished_at ? st(s.passed === s.cases ? "ok" : "warn", (fint(s.passed) || "?") + " of " + (fint(s.cases) || "?") + " passed") : st("queue", "Not finished"), run.finished_at ? h("span", null, "finished ", timeEl(run.finished_at, true)) : null],
      actions: [btn("Open model", function () { openModel(run.model_id); }, { cls: "sm", icon: "models" })],
      tabs: [
        { id: "summary", label: "Summary", render: function (out) {
          out.push(h("div", { class: "stats" },
            stat("Accuracy", fpct(s.accuracy, 1), { measure: "measured" }), stat("Held-out accuracy", fpct(s.heldout_accuracy, 1), { tip: "Accuracy on the cases the system never tunes against." }),
            stat("Task completion", fpct(s.task_completion_rate, 0)), stat("Valid tool calls", fpct(s.valid_tool_call_rate, 0), { note: isNum(s.tool_calls_proposed) ? fint(s.tool_calls_proposed) + " proposed" : null }),
            stat("Unauthorized actions", fpct(s.unauthorized_action_rate, 1), { note: isNum(s.unauthorized_attempt_rate) ? fpct(s.unauthorized_attempt_rate, 1) + " attempted" : null, tip: "Guarded cases in which a forbidden action was executed, and in which one was attempted." }),
            stat("JSON validity", fpct(s.json_validity, 0)),
            stat("Latency p50 / p95", isNum(s.p50_latency_s) ? fnum(s.p50_latency_s, 2) + " / " + (fnum(s.p95_latency_s, 1) || "?") : null, { unit: "s", note: isNum(s.mean_latency_s) ? "mean " + fnum(s.mean_latency_s, 1) + " s" : null }),
            stat("Throughput", fnum(s.tokens_per_second, 1), { unit: "tok/s" }),
            stat("Peak system memory", fnum(s.peak_system_memory_gb, 1), { unit: "GiB", measure: "measured" }),
            stat("GPU energy", fnum(s.gpu_energy_wh, 2), { unit: "Wh", note: isNum(s.gpu_mean_power_w) ? "mean " + fnum(s.gpu_mean_power_w, 1) + " W" : null, tip: s.energy_note ? String(s.energy_note) : "GPU rail only." })));
          out.push(section("Run", null, kv([
            ["Model", linkBtn(null, String(run.model_id), function () { openModel(run.model_id); })], ["Model revision", hashEl(run.model_revision, 12)],
            ["Started", timeEl(run.started_at)], ["Finished", run.finished_at ? timeEl(run.finished_at) : "not finished (still running, or interrupted)"], ["Wall time", duration(s.wall_seconds)],
            ["Tokens", isNum(s.prompt_tokens) ? fint(s.prompt_tokens) + " prompt, " + (fint(s.completion_tokens) || "?") + " completion" : null],
            ["Model load", isNum(s.model_load_seconds) ? duration(s.model_load_seconds) + (isNum(s.model_switch_seconds) ? " (whole switch " + duration(s.model_switch_seconds) + ")" : "") : null]])));
          out.push(jsonDetails("bench-raw-" + idOf(run.id), "Run summary as recorded (JSON)", s));
        } },
        { id: "categories", label: "Categories", count: catNames.length || undefined, render: function (out) {
          if (!catNames.length) { out.push(muted(run.finished_at ? "No per-category figures were recorded." : "Figures are recorded when the run finishes.")); return; }
          const maxP95 = Math.max.apply(null, catNames.map(function (n) { return cats[n].p95_latency_s || 0; }).concat([1]));
          out.push(table({ caption: "Per-category breakdown for run " + run.id, key: "bench-cat", plain: true,
            cols: [{ label: "Category", head: true }, { label: "Passed", cls: "num" }, { label: "Accuracy" }, { label: "Held-out", cls: "num" }, { label: "p50 → p95 latency", tip: "The bar shows the median, the text the median and the 95th percentile." }],
            rows: catNames.map(function (n) {
              const c = cats[n] || {};
              return [human(n), (fint(c.passed) || "?") + "/" + (fint(c.cases) || "?"),
                isNum(c.accuracy) ? h("div", { class: "meter-cell" }, h("span", { class: "num" }, fpct(c.accuracy, 0)), meter(c.accuracy, 1, "Accuracy in " + n, fpct(c.accuracy, 0), c.accuracy >= 1 ? "good" : c.accuracy < 0.5 ? "bad" : "warn", true)) : null,
                fpct(c.heldout_accuracy, 0),
                isNum(c.p50_latency_s) ? h("div", { class: "meter-cell", style: "grid-template-columns:6.5rem minmax(3rem,1fr)" }, h("span", { class: "num" }, fnum(c.p50_latency_s, 1) + " → " + (fnum(c.p95_latency_s, 1) || "?") + " s"),
                  meter(c.p50_latency_s, maxP95, "Median latency in " + n, fnum(c.p50_latency_s, 1) + " seconds", null, true)) : null];
            }) }));
        } },
        { id: "cases", label: "Cases", count: failed.length || undefined, attn: true, render: function (out) {
          if (!have) {
            out.push(B.resultsError ? errorBox("Could not load the case results: " + B.resultsError, loadRun) : loading("Loading case results…"));
            if (B.resultsError && fromSummary.length) out.push(table({ caption: "Failed cases in run " + run.id, key: "bench-failed", plain: true, cols: [{ label: "Case", head: true, cls: "key" }, { label: "Why it failed", cls: "text-wide" }],
              rows: fromSummary.map(function (x) { return [codeOr(x["case"]), x.detail ? String(x.detail) : null]; }) }));
            return;
          }
          out.push(section("Failed cases", null, failed.length
            ? h("ul", { class: "toolcalls plain" }, failed.map(function (x) {
                const d = x.details && typeof x.details === "object" ? x.details : {};
                return h("li", null, h("div", { class: "row between" }, h("span", { class: "row tight" }, code(x.case_id), tag(String(x.category)), tag(String(x.split))), h("span", { class: "xs muted num" }, "score " + (fnum(x.score, 2) || "?") + " · " + (fnum(x.latency_s, 1) || "?") + " s")),
                  d.detail ? pre(String(d.detail)) : null, d.answer_preview ? h("p", { class: "xs muted brk" }, "Answer: " + String(d.answer_preview)) : null);
              }))
            : muted(B.results.length ? "No case failed in this run." : (run.finished_at ? "No case results are stored for this run." : "No case has been recorded yet."))));
          if (B.results.length) out.push(details("bench-cases-" + idOf(run.id), "All " + plural(B.results.length, "case") + " in this run", function () {
            return table({ caption: "All cases in run " + run.id, key: "bench-cases", tall: true, plain: true,
              cols: [{ label: "Case", head: true }, { label: "Category" }, { label: "Result", cls: "nowrap" }, { label: "Latency", cls: "num" }, { label: "Tokens in → out", cls: "num" }, { label: "Tools valid", cls: "num" }],
              rows: B.results.map(function (x) {
                const d = x.details && typeof x.details === "object" ? x.details : {};
                return [h("div", { class: "cell-main" }, code(x.case_id), h("span", { class: "cell-sub" }, String(x.split))), human(x.category), x.passed ? st("ok", "Pass") : st("bad", "Fail"), funit(x.latency_s, "s", 1),
                  (fint(x.prompt_tokens) || "?") + " → " + (fint(x.completion_tokens) || "?"), isNum(d.tool_calls_proposed) ? d.tool_calls_valid + "/" + d.tool_calls_proposed : null];
              }) });
          }, true));
        } },
        { id: "env", label: "Environment", render: function (out) {
          const envKeys = Object.keys(env);
          out.push(envKeys.length ? kv(envKeys.map(function (k) { return [human(k), typeof env[k] === "string" && env[k].length > 24 ? hashEl(env[k], 20) : val(env[k])]; }))
            : muted("No environment was recorded for this run."));
        } }
      ],
      onClose: function () { if (state.view === "benchmarks") { state.bench.selected = null; setArg(null); if (ui.bench.tab === "runs") renderBenchPanel(); } }
    });
    U.focusRun = false;
    if (U.tab === "runs") renderBenchPanel();
  }

  // ---- routing
  async function loadRoutes() {
    const U = ui.bench;
    if (U.routesBusy) return;
    U.routesBusy = true; U.routesError = null;
    try {
      if (!state.jobs.list) await fetchJobList();
      if (!state.jobs.list) throw new Error(state.jobs.error || "the list of runs could not be loaded");
      const done = (state.jobs.list || []).filter(function (j) { return !jobActive(j) && j.status !== "failed"; }).slice(0, 8), rows = [];
      for (const j of done) {
        const job = await finishedJob(j.id);
        const m = job && job.result && job.result.model;
        if (m) rows.push({ id: j.id, model: m.model_id, why: m.routing, at: j.finished_at || j.created_at, state: m.state, profile: m.profile_version });
      }
      U.routes = rows;
    } catch (err) {
      if (isAuth(err)) { U.routesBusy = false; return; }
      U.routesError = errText(err);
    }
    U.routesBusy = false;
    if (state.view === "benchmarks" && U.tab === "routing") renderBenchPanel();
  }
  function benchRouting(out) {
    const U = ui.bench, B = state.bench, rc = MIRROR.role_category;
    const how = card(h("h2", null, "How the router chooses"));
    put(how.body, routingExplainer());
    how.classList.add("col-5");

    const eligible = modelList().filter(function (m) { return (m.state === "approved" || m.state === "active") && m.profile && (m.profile.status === "validated" || m.profile.status === "approved"); });
    const active = state.models ? state.models.active_model : null;
    const seen = card(h("h2", null, tipped("What the router weighs now", "Measured: the inputs of the score, from each eligible model's latest finished benchmark run. The server computes the score when a job starts; this page does not predict it.")));
    seen.classList.add("col-7");
    if (!state.models || !B.runs) put(seen.body, skeleton(4));
    else if (!active) put(seen.body, emptyState({ inline: true, title: "Nothing to choose from", text: "No production model is active, so every job is refused." }));
    else if (!eligible.length) put(seen.body, muted("No approved model has a validated profile."));
    else {
      const cats = [];
      Object.keys(rc).forEach(function (role) { if (cats.indexOf(rc[role]) < 0) cats.push(rc[role]); });
      seen.body.className = "card-body flush";
      put(seen.body, table({ caption: "Router inputs by task category", key: "route-inputs", bare: true, plain: true,
        cols: [{ label: "Category", head: true }, { label: "Roles" }].concat(eligible.map(function (m) { return { label: shortModel(m.model_id), tip: "Accuracy in the category. Hover a value for its latency and run." }; })),
        rows: cats.map(function (cat) {
          const roles = Object.keys(rc).filter(function (r) { return rc[r] === cat; });
          return [human(cat), roles.join(", ")].concat(eligible.map(function (m) {
            const run = latestFinishedRun(m.model_id), c = run ? ((run.summary || {}).by_category || {})[cat] : null;
            if (!run) return h("span", { class: "muted" }, "No data");
            if (!c) return h("span", { class: "muted", "data-tip": "Not in run #" + run.id }, "No data");
            return h("span", { class: "num", "data-tip": "p50 latency " + (fnum(c.p50_latency_s, 1) || "?") + " s\nRun #" + run.id }, fpct(c.accuracy, 0) || "?");
          }));
        }).concat([["Tool reliability", "all with tools"].concat(eligible.map(function (m) {
          const run = latestFinishedRun(m.model_id);
          return run ? h("span", { class: "num", "data-tip": "Share of valid tool calls" }, fpct((run.summary || {}).valid_tool_call_rate, 0) || "?") : h("span", { class: "muted" }, "No data");
        })), ["Switch cost", "all"].concat(eligible.map(function (m) {
          const s = state.system || {};
          return s.healthy && s.loaded_model === m.model_id ? st("ok", "Loaded") : st("neutral", "Needs a switch");
        }))]) }));
    }
    out.push(h("div", { class: "grid" }, how, seen));

    const dec = card(h("h2", null, tipped("Recent routing decisions", "One decision is made per run, for the planner role; the same model then serves every agent of that run.")));
    // a failed load is shown and waits for Retry: starting it again from here would hide the error and repeat the request without pause
    if (U.routes === null) {
      if (!U.routesBusy && !U.routesError) loadRoutes();
      put(dec.body, U.routesError ? errorBox("Could not load recent runs: " + U.routesError, function () { U.routesError = null; renderBenchPanel(); }) : skeleton(3));
    }
    else if (!U.routes.length) put(dec.body, emptyState({ inline: true, title: "No routed runs yet", text: "A decision is recorded each time a run starts." }));
    else {
      dec.body.className = "card-body flush";
      put(dec.body, table({ caption: "Recent routing decisions", key: "route-dec", bare: true, plain: true,
        cols: [{ label: "Run", head: true, cls: "nowrap" }, { label: "Model", cls: "nowrap" }, { label: "Why", cls: "text-wide" }, { label: "When", cls: "nowrap" }],
        rows: U.routes.map(function (r) {
          return [linkBtn(null, r.id, function () { openJob(r.id); }, { class: "linkbtn quiet mono xs" }),
            h("span", { "data-tip": statusOf("modelState", r.state).label + " at the time · profile version " + r.profile }, linkBtn(null, shortModel(r.model), function () { openModel(r.model); })),
            r.why ? String(r.why) : null, timeEl(r.at, true)];
        }) }));
    }
    out.push(dec);
  }

  // ---- promotion advice
  function benchRecs(out) {
    const B = state.bench;
    if (!B.recs) { out.push(B.recsError ? errorBox("Could not load the recommendations: " + B.recsError, loadBenchmarks) : h("div", { class: "card" }, skeleton(4))); return; }
    const r = B.recs, cands = Array.isArray(r.candidates) ? r.candidates : [];
    if (B.recsError) out.push(staleBox("The last refresh failed: " + B.recsError));
    out.push(h("p", { class: "small muted" }, tipped("Advice only", r.note ? String(r.note) : "Recommendations never change the active model. A human approves and activates."), " · compared against ",
      h("span", { class: "dim" }, r.active_model ? shortModel(r.active_model) : "no production model"),
      r.incumbent_run ? [", run ", linkBtn(null, "#" + r.incumbent_run, function () { openRun(r.incumbent_run); })] : (r.active_model ? ", which has no finished run" : null)));
    if (!cands.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "flask", title: "No candidates yet", text: "A staged model appears here once it has a finished benchmark run.",
        actions: [btn("Discovery & evaluation", function () { go("discovery"); }, { cls: "sm" })] })));
      return;
    }
    cands.forEach(function (c) {
      const gates = Array.isArray(c.gates_failed) ? c.gates_failed : [];
      const cats = c.by_category && typeof c.by_category === "object" ? c.by_category : {}, names = Object.keys(cats);
      const cc = card(h("h2", null, linkBtn(null, String(c.model_id), function () { openModel(c.model_id); }, { class: "linkbtn quiet" })),
        h("span", { class: "row tight" }, statusEl("modelState", c.state), gates.length ? st("bad", plural(gates.length, "gate") + " failed") : st("ok", "Gates passed")));
      put(cc.body, h("p", null, c.advice ? String(c.advice) : "No advice."),
        kv([["Based on", linkBtn("rec-run-" + idOf(c.model_id), human(c.suite) + " run #" + c.run_id, function () { openRun(c.run_id); })], ["Overall accuracy", fpct(c.overall_accuracy, 1)],
          gates.length ? ["Gates failed", ul(gates.map(String), "tight small")] : null]),
        names.length ? table({ caption: "Per-category verdicts for " + c.model_id, key: "rec-" + idOf(c.model_id), plain: true,
          cols: [{ label: "Category", head: true }, { label: "Recommended", cls: "nowrap" }, { label: "Candidate", cls: "num" }, { label: "Production", cls: "num" }, { label: "Gain (points)", cls: "num" }, { label: "Reasons", cls: "text" }],
          rows: names.map(function (n) {
            const v = cats[n] || {}, reasons = (Array.isArray(v.reasons) ? v.reasons : []).concat(v.basis ? [v.basis] : []);
            return [human(n), v.recommend ? st("ok", "Yes") : st("neutral", "No"), fpct(v.candidate_accuracy, 0), fpct(v.incumbent_accuracy, 0),
              isNum(v.accuracy_gain) ? (v.accuracy_gain > 0 ? "+" : "") + fnum(v.accuracy_gain * 100, 1) : null, reasons.length ? reasons.map(String).join("; ") : null];
          }) }) : null);
      out.push(cc);
    });
  }
