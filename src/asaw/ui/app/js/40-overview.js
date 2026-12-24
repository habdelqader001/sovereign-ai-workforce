  // ============================================================ Overview
  // Answers four questions at a glance: what is active, what needs attention, which models are
  // available, and whether the Spark is healthy. Everything here comes from /api/system,
  // /api/models and /api/jobs; figures the server does not report are shown as unavailable.
  VIEWS.overview = {
    build: function (root) {
      const U = ui.overview = { body: h("div", { class: "stack g4" }), jobsRunning: null };
      put(root,
        pageHead({ title: "Overview",
          actions: [btn("New run", function () { go("runs"); openNewRun(); }, { cls: "primary", icon: "play", id: "ov-new-run" })] }),
        U.body);
    },
    enter: function () {
      renderOverview(false);
      loadOverview();
      if (!state.systemAt || Date.now() - state.systemAt.getTime() > 3000) refreshSystem(); else scheduleSystem();
    },
    reload: function () { state.modelsAt = 0; loadOverview(); },
    onSystem: function () {
      const U = ui.overview, s = state.system || {};
      renderOverview(true);
      // the job list is only asked for again when the number of live jobs changed or something is running
      if (s.jobs_running !== U.jobsRunning || s.jobs_running > 0) {
        U.jobsRunning = s.jobs_running;
        fetchJobList().then(function (ok) { if (ok && state.view === "overview") renderOverview(true); });
      }
    },
    onTasks: function () { renderOverview(true); },
    onUpdateHint: function () { renderOverview(true); }
  };
  async function loadOverview() {
    await Promise.all([fetchModels(30000), fetchJobList()]);
    if (state.token && state.view === "overview") {
      if (state.system) ui.overview.jobsRunning = state.system.jobs_running;
      renderOverview(true);
    }
  }
  // What needs a person. Each item is a real condition reported by the server, never a guess: a few
  // words on the page, and the explanation one hover away (`more`).
  function attentionItems(s) {
    const items = [], c = s.container, running = !!(c && c.running), lv = memoryLevel(s), busy = mcBusy();
    const health = ["Spark health", function () { go("health"); }];
    if (busy) {
      items.push({ kind: "run", text: shortModel(busy.model || "The model") + (busy.kind === "loading" ? " is loading" : " is unloading"),
        more: busy.kind === "loading" ? mcExpect(busy.model) + " Runs started now wait for it." : null, action: health });
    } else if (running && !s.healthy) items.push({ kind: "bad", text: "The model's endpoint does not answer", more: "The inference container is running but its endpoint does not answer.", action: health });
    if (lv.level !== "ok") items.push({ kind: lv.level === "bad" ? "bad" : "warn", text: "Memory: " + lv.word.toLowerCase(), more: lv.text, action: health });
    if (!s.active_model) {
      items.push({ kind: "warn", text: "No production model", more: "Jobs are refused until an approver activates an approved model.", action: ["Model registry", function () { go("models"); }] });
    } else if (busy) {
      /* said above */
    } else if (!running) {
      if (mcHas()) {
        const inUse = mcInUse();
        items.push({ kind: "warn", text: "The production model is not loaded", more: "The next run loads it by itself, which adds the loading time to that run. " + mcExpect(),
          action: inUse.length ? health : ["Load", function (b) { mcLoadOpen(null, b); }], id: "ov-load" });
      } else {
        // one Update button is enough: when the item about the differing files is shown as well, that one carries it
        items.push({ kind: "warn", text: "The production model is not loaded", more: "A run loads it by itself. This Spark runs an earlier version of the app, which has no Load button; "
          + (gwCanUpdate() ? "updating it adds one." : "to load it now, run scripts/start.sh --model on the Spark."),
          action: swShown() ? ["Software updates…", function () { swOpen(); }] : health });
      }
    } else if (s.loaded_model && s.loaded_model !== s.active_model) {
      items.push({ kind: "warn", text: "Serving " + shortModel(s.loaded_model) + ", not the production model", more: "The next run loads " + s.active_model + " back by itself.", action: health });
    }
    const soft = swShown() ? swStatus() : null;
    if (soft && soft.state === "available") {
      items.push({ kind: "info", text: soft.target ? "Version " + soft.target + " is available" : "A software update is available",
        action: ["Update…", function () { swOpen(); }], id: "ov-update" });
    }
    (state.jobs.list || []).filter(function (j) { return j.waits && jobActive(j); }).forEach(function (j) {
      items.push({ kind: "wait", text: "A run waits for your answer", more: j.objective ? compact(j.objective, 120) : null, action: ["Answer", function () { openWorkspace(j.id); }], id: "ov-answer-" + idOf(j.id) });
    });
    if (s.pending_approvals > 0) {
      items.push({ kind: "wait", text: plural(s.pending_approvals, "approval") + " waiting", more: "For an approver's decision.", action: ["Review", function () { go("approvals"); }] });
    }
    const bg = s.background_tasks && typeof s.background_tasks === "object" ? s.background_tasks : {};
    Object.keys(bg).forEach(function (key) {
      const t = bg[key] || {};
      if (t.status === "failed") { const said = describeTask(key, t).text; items.push({ kind: "bad", text: compact(said, 110), more: said.length > 110 ? said : null, action: null }); }
    });
    modelList().forEach(function (m) {
      const open = ["Open", function () { openModel(m.model_id); }];
      if (m.rolled_back) items.push({ kind: "warn", text: shortModel(m.model_id) + " was rolled back", more: "It needs a new approval and activation before it can serve production.", action: open });
      if (m.profile && m.profile.recheck && m.profile.recheck.confirmed === false) {
        items.push({ kind: "warn", text: "Profile re-check failed for " + shortModel(m.model_id), more: "A re-check did not confirm the approved prompt profile.", action: ["Cookbook", function () { openCookbook(m.model_id); }] });
      }
      if (m.metadata && m.metadata.upstream_revision_available) {
        items.push({ kind: "info", text: "Newer revision of " + shortModel(m.model_id) + " upstream", more: "The pinned revision stays in use.", action: open });
      }
    });
    return items;
  }
  // Suggested next steps, derived from registry states. Promotion steps stay with the approver.
  function nextSteps(s) {
    const steps = [], list = modelList();
    const ready = list.filter(function (m) { return m.state === "compatibility_checked" && m.resources && m.resources.ok; });
    if (ready.length) steps.push({ text: plural(ready.length, "candidate") + " ready to stage", more: "They passed the compatibility check. Staging one needs an approver.", action: ["Review", function () { go("discovery"); }] });
    list.filter(function (m) { return m.state === "benchmarked"; }).forEach(function (m) {
      steps.push({ text: shortModel(m.model_id) + " is benchmarked", more: "Request approval to put its evidence in front of an approver.", action: ["Open", function () { openModel(m.model_id); }] });
    });
    list.filter(function (m) { return m.state === "approved"; }).forEach(function (m) {
      steps.push({ text: shortModel(m.model_id) + " is approved, not active", more: "An approver can make it the production model.", action: ["Open", function () { openModel(m.model_id); }] });
    });
    if (state.jobs.list && !state.jobs.list.length && s.active_model) steps.push({ text: "No runs yet", more: "Run the built-in example to watch the workforce end to end.", action: ["New run", function () { go("runs"); openNewRun(); }] });
    return steps.slice(0, 4);
  }
  // One list: what needs a decision first, then what could be done next. Nothing to show, nothing drawn.
  function attentionCard(s) {
    const items = attentionItems(s), steps = nextSteps(s);
    if (!items.length && !steps.length) return null;
    const row = function (it, kind, quiet) {
      return h("li", { class: quiet ? "next" : null }, kind ? st(kind, "") : icon("arrow-right", "sm muted"),
        h("span", { class: "grow attn-text" }, tipped(it.text, it.more || null)),
        it.action ? h("span", { class: "list-end" }, btn(it.action[0], it.action[1], { cls: "sm" + (quiet ? " ghost" : ""), id: it.id || null })) : null);
    };
    const c = h("section", { class: "card attn", "aria-label": "Needs attention" + (items.length ? ": " + plural(items.length, "item") : "") });
    put(c, h("ul", { class: "list attn-list" }, items.map(function (it) { return row(it, it.kind, false); }), steps.map(function (it) { return row(it, null, true); })));
    return c;
  }
  function productionCard(s) {
    const active = s.active_model, m = active ? modelById(active) : null;
    const c = card("Production model");
    c.classList.add("col-4");
    if (!active) {
      put(c.body, emptyState({ inline: true, title: "None active", text: "Runs need an approved, active model.",
        actions: [btn("Model registry", function () { go("models"); }, { cls: "sm" })] }));
      return c;
    }
    const loaded = s.loaded_model === active, p = m ? m.profile : null, b = m ? m.benchmark : null, busy = mcBusy();
    put(c.body,
      h("div", { class: "stack g2" },
        linkBtn("ov-open-active", shortModel(active), function () { openModel(active); }, { class: "linkbtn quiet big-link", "data-tip": String(active) }),
        h("div", { class: "row" }, busy && busy.model === active ? st("run", busy.kind === "loading" ? "Loading" : "Unloading")
          : loaded ? (s.healthy ? st("ok", "Loaded") : st("bad", "Loaded, not answering")) : st("warn", "Not loaded"),
          !loaded && !busy && mcHas() && !mcInUse().length ? btn("Load", function (b2) { mcLoadOpen(null, b2); }, { cls: "sm", icon: "play", id: "ov-prod-load", tip: "Load the production model now. " + mcExpect() }) : null)),
      kv([
        ["Profile", p ? h("span", { class: "row tight" }, "v" + p.version, statusEl("profile", p.status),
          p.recheck && !p.recheck.confirmed ? st("bad", "re-check failed") : null) : (m ? "none" : null)],
        ["Benchmark", b ? linkBtn("ov-open-bench", (isNum(b.passed) ? b.passed + "/" + b.cases : "?") + (isNum(b.tokens_per_second) ? " · " + fnum(b.tokens_per_second, 1) + " tok/s" : ""),
          function () { openRun(b.run_id); }, { "data-tip": String(b.suite) + " suite, run #" + b.run_id }) : (m ? "none yet" : null)]
      ]));
    return c;
  }
  function activityCard(s) {
    const J = state.jobs, list = J.list || [], active = list.filter(jobActive);
    const running = runningTasks();
    const c = card("Now", active.length ? btn("Workspace", function () { openWorkspace(active[0].id); }, { cls: "sm ghost", icon: "workspace" }) : null);
    c.classList.add("col-4");
    c.body.className = "card-body flush";
    const rows = [];
    active.forEach(function (j) {
      rows.push(h("li", { class: "clickable", onclick: function () { openWorkspace(j.id); } }, h("span", { "data-tip": statusOf("job", j.status).label }, st(statusOf("job", j.status).kind, "")),
        h("span", { class: "grow" }, h("button", { type: "button", class: "rowbtn trunc", onclick: function (ev) { ev.stopPropagation(); openWorkspace(j.id); } }, j.objective ? compact(j.objective, 60) : j.id, h("span", { class: "vh" }, ", " + statusOf("job", j.status).label)),
          h("span", { class: "list-sub trunc" }, j.id)),
        h("span", { class: "list-end num" }, j.started_at ? between(j.started_at) : "queued")));
    });
    running.forEach(function (key) {
      const t = tasks.seen.get(key) || {};
      rows.push(h("li", null, st("run", ""), h("span", { class: "grow" }, h("span", { class: "list-title trunc" }, taskLabel(key))),
        h("span", { class: "list-end num" }, t.started_at ? between(t.started_at) : "")));
    });
    if (!rows.length) {
      const jobsKnown = isNum(s.jobs_running);
      rows.push(h("li", null, st("idle", jobsKnown && s.jobs_running > 0 ? plural(s.jobs_running, "run") + " queued or running" : "Idle")));
      const last = list.find(function (j) { return !jobActive(j); });
      if (last) {
        const ls = statusOf("job", last.status);
        rows.push(h("li", { class: "clickable", onclick: function () { openJob(last.id); } }, h("span", { "data-tip": ls.label }, st(ls.kind, "")),
          h("span", { class: "grow" }, h("button", { type: "button", class: "rowbtn trunc", onclick: function (ev) { ev.stopPropagation(); openJob(last.id); } }, last.objective ? compact(last.objective, 60) : last.id, h("span", { class: "vh" }, ", " + ls.label)),
            h("span", { class: "list-sub trunc" }, "Last run")),
          h("span", { class: "list-end" }, timeEl(last.finished_at || last.created_at, true))));
      }
    }
    put(c.body, h("ul", { class: "list" }, rows));
    if (J.error && !J.list) put(c.body, h("div", { class: "card-pad" }, errorBox("Could not load the runs: " + J.error, loadOverview)));
    return c;
  }
  function sparkCard(s) {
    const hl = sparkHealth(), mem = s.memory || {}, total = mem.MemTotal, used = s.memory_used_gb, lv = memoryLevel(s);
    const c = card(state.mode === "gateway" ? gwSparkName() : "DGX Spark", h("span", { "data-tip": hl.text }, st(hl.level === "ok" ? "ok" : hl.level === "warn" ? "warn" : hl.level === "bad" ? "bad" : "idle", hl.word)));
    c.classList.add("col-4");
    if (!isNum(total) || total <= 0 || !isNum(used)) {
      put(c.body, muted("No memory figures."));
    } else {
      const text = fnum(used, 1) + " of " + fnum(total, 1) + " GiB used (" + fnum(used / total * 100, 0) + "%)";
      const hist = state.history.map(function (x) { return x.used; });
      put(c.body,
        h("div", { class: "stack g2" },
          h("div", { class: "row between nowrap" },
            stat("Memory", [fnum(used, 1), h("span", { class: "unit" }, "/ " + fnum(total, 1) + " GiB")], { big: true, measure: "measured",
              tip: "The GPU and CPU share one memory pool on this device, so this figure is also the GPU memory. Read from /proc/meminfo on the Spark." }),
            h("span", { "data-tip": "Memory used while this page has been open" }, sparkline(hist, { w: 110, h: 30, min: 0, max: total, label: "Memory used during this session: " + plural(hist.length, "sample") + ", now " + fnum(used, 1) + " GiB" }))),
          meter(used, total, "Unified memory in use", text, lv.level)));
    }
    put(c.body, h("div", { class: "stats three" },
      stat("Model", isNum(s.engine_memory_gb) ? fnum(s.engine_memory_gb, 1) : null, { unit: "GiB", measure: isNum(s.engine_memory_gb) ? "measured" : null,
        tip: "Memory of the model container as counted by the container runtime. GPU allocations made through the driver are not included in this figure." }),
      stat("GPU", isNum(s.gpu_power_w) ? fnum(s.gpu_power_w, 1) : null, { unit: "W", measure: isNum(s.gpu_power_w) ? "measured" : null,
        tip: "GPU rail only, instantaneous reading from nvidia-smi. Not whole-system power." }),
      stat("Disk free", isNum(s.disk_free_gb) ? fnum(s.disk_free_gb, 0) : null, { unit: "GiB", tip: "Free space on the volume that holds this deployment." })));
    return c;
  }
  function overviewModelsCard(s) {
    const rich = modelList(), list = rich.length ? rich : (Array.isArray(s.models) ? s.models : []);
    const c = card("Models", btn("All", function () { go("models"); }, { cls: "sm ghost", icon: "arrow-right", aria: "Model registry" }));
    c.classList.add("col-6");
    c.body.className = "card-body flush";
    if (!list.length) {
      put(c.body, emptyState({ icon: "models", title: "No models yet", actions: [btn("Find models", function () { go("discovery"); }, { cls: "sm" })] }));
      return c;
    }
    put(c.body, rowKeys(h("ul", { class: "list" }, list.map(function (m) {
      return h("li", { class: "clickable", onclick: function () { openModel(m.model_id); } },
        h("span", { class: "grow" },
          h("button", { type: "button", class: "rowbtn trunc", id: "ov-m-" + idOf(m.model_id), "data-rowbtn": "", onclick: function (ev) { ev.stopPropagation(); openModel(m.model_id); } }, shortModel(m.model_id)),
          h("span", { class: "list-sub trunc" }, [human(m.role || "other"), funit(m.size_gb, "GB", 1)].filter(Boolean).join(" · "))),
        h("span", { class: "list-end" }, s.loaded_model === m.model_id || (mcBusy() || {}).model === m.model_id ? mcServing(m.model_id) : null, statusEl("modelState", m.state)));
    }))));
    return c;
  }
  function recentRunsCard() {
    const J = state.jobs;
    const c = card("Recent runs", btn("All", function () { go("runs"); }, { cls: "sm ghost", icon: "arrow-right", aria: "All runs" }));
    c.classList.add("col-6");
    c.body.className = "card-body flush";
    if (!J.list) { put(c.body, J.error ? h("div", { class: "card-pad" }, errorBox("Could not load the runs: " + J.error, loadOverview)) : skeleton(4)); return c; }
    if (!J.list.length) {
      put(c.body, emptyState({ icon: "runs", title: "No runs yet", actions: [btn("New run", function () { go("runs"); openNewRun(); }, { cls: "sm primary" })] }));
      return c;
    }
    put(c.body, rowKeys(h("ul", { class: "list" }, J.list.slice(0, 6).map(function (j) {
      const s = statusOf("job", j.status);
      return h("li", { class: "clickable", onclick: function () { openJob(j.id); } },
        h("span", { "data-tip": s.label }, st(s.kind, "")),
        h("span", { class: "grow" },
          h("button", { type: "button", class: "rowbtn trunc", "data-rowbtn": "", onclick: function (ev) { ev.stopPropagation(); openJob(j.id); } }, j.objective ? compact(j.objective, 70) : j.id, h("span", { class: "vh" }, ", " + s.label)),
          j.error ? h("span", { class: "list-sub trunc" }, compact(j.error, 70)) : null),
        h("span", { class: "list-end num" }, j.started_at && j.finished_at ? h("span", null, between(j.started_at, j.finished_at)) : null, timeEl(j.finished_at || j.created_at, true)));
    }))));
    return c;
  }
  function renderOverview(auto) {
    const U = ui.overview;
    if (!U) return;
    const body = U.body;
    if (auto && busyIn(body)) return;                // the next refresh catches up
    const s = state.system;
    if (!s) {
      swap(body, [state.systemError ? errorBox("Could not load the system status: " + state.systemError, refreshSystem)
        : h("div", { class: "grid" }, [0, 1, 2].map(function () { const c = card(null, null, skeleton(4)); c.classList.add("col-4"); return c; }))]);
      return;
    }
    const out = [];
    if (state.systemError) out.push(staleBox("The last refresh failed: " + state.systemError + " These figures are from " + (state.systemAt ? stamp(state.systemAt) : "an earlier load") + "."));
    out.push(attentionCard(s));                      // nothing when all is well
    out.push(h("div", { class: "grid" }, productionCard(s), sparkCard(s), activityCard(s)));
    out.push(h("div", { class: "grid" }, overviewModelsCard(s), recentRunsCard()));
    swap(body, out);
  }
