  // ============================================================ Spark health & settings
  // The state leads: which Spark, whether it answers, which model it serves, how full it is. Where a
  // figure comes from (measured on the Spark, measured by this browser, an estimate, a configured
  // limit) is told with its explanation, one hover away. What the server does not report is not drawn.
  VIEWS.health = {
    build: function (root) {
      const U = ui.health = { body: h("div", { class: "stack g6" }) };
      put(root,
        pageHead({ title: "Spark health", info: "Status of the DGX Spark and of this control plane. The figures refresh on the interval set in the gear menu; each refresh asks the Spark for memory, container, endpoint and GPU power figures, so a slower interval is lighter on the device." }),
        U.body);
    },
    enter: function () { renderHealth(false); if (!state.systemAt || Date.now() - state.systemAt.getTime() > 3000) refreshSystem(); else scheduleSystem(); },
    reload: function () {},
    onSystem: function () { renderHealth(true); },
    onTasks: function () { renderHealth(true); },
    onUpdateHint: function () { renderHealth(true); }
  };
  function reserveTotal(pol) {
    return ["os_margin_gb", "control_plane_gb", "sandbox_reserve_gb"].reduce(function (a, k) { return a + (isNum(pol[k]) ? pol[k] : 0); }, 0);
  }
  // The Spark and the connection to it. Things done to the Spark sit here: the one that is due as a button, the rest in a menu.
  function healthSpark(s) {
    const viaGateway = state.mode === "gateway", sp = viaGateway ? (gwConn().spark || {}) : {}, down = !!state.systemError;
    const c = card(null);
    c.classList.add("col-6");
    const msHist = state.history.map(function (x) { return x.ms; });
    const facts = viaGateway ? [swFact()].filter(Boolean) : [];
    const soft = viaGateway && swShown() ? swStatus() : null;
    const due = soft && soft.state === "available" ? btn("Update…", function () { swOpen(); }, { cls: "sm primary", icon: "upload", id: "health-update" }) : null;
    const more = iconBtn("more", "More for this Spark", null, { cls: "sm outlined", id: "health-more", tip: false });
    menuBtn(more, function () {
      const items = [];
      if (swShown()) items.push({ label: "Software updates", icon: "upload", onSelect: function () { swOpen(); } });
      if (tsShown()) items.push({ label: "Tailscale", icon: "route", onSelect: function () { go("tailscale"); }, tip: "Put this Spark in a Tailscale network, or take it out." });
      if (gwCanRestart()) items.push({ sep: true }, { label: "Restart this Spark…", icon: "power", onSelect: function () { gwRestartOpen(); }, tip: "Restarts the Spark with your password on it, then starts the AI Workforce again and reconnects." });
      return items;
    }, { label: "More for this Spark" });
    put(c.body,
      h("div", { class: "row between start nowrap" },
        h("div", { class: "stack" }, h("span", { class: "big-link" }, viaGateway ? String(sp.name || "?") : "DGX Spark"),
          h("span", { class: "small muted" }, [sp.address, sp.product].filter(Boolean).join(" · ") || "Control plane")),
        st(down ? "bad" : "ok", down ? "Unreachable" : "Reachable")),
      h("div", { class: "row between nowrap" },
        stat("Round trip", isNum(state.systemMs) ? fint(state.systemMs) : null, { unit: "ms", measure: "measured by this browser", tip: "Time for the last status request, through the tunnel and back. It includes the Spark gathering the figures." }),
        h("span", { "data-tip": "Round trip of the status requests while this page has been open" }, sparkline(msHist, { w: 104, h: 30, min: 0, label: "Round-trip time of the status requests in this session: " + plural(msHist.length, "sample") }))),
      facts.length ? kv(facts) : null,
      viaGateway ? h("div", { class: "row wrap" }, due, btn("Switch Spark…", gwSwitch, { cls: "sm", icon: "spark", id: "health-switch" }), more) : null,
      details("h-conn", "Details", function () {
        const u = viaGateway ? sp.user : null;
        return kv([
          ["Last answer", state.systemAt ? clock(state.systemAt) : "none yet"],
          u ? ["Signed in as", String(u) + ", with a key kept on this computer"] : null,
          viaGateway ? ["API keys", "In " + gwKeysPlace() + "; never in this page"] : null,
          ["Refresh", prefs.refresh ? h("span", { "data-tip": "Every " + Math.max(prefs.refresh, 30) + " s on other pages while nothing runs; never in a hidden tab. Change it in the gear menu." }, "Every " + prefs.refresh + " s") : "Paused"],
          ["Runs queued or running", isNum(s.jobs_running) ? linkBtn(null, String(s.jobs_running), function () { go("runs"); }) : null],
          ["Pending approvals", isNum(s.pending_approvals) ? linkBtn(null, String(s.pending_approvals), function () { go("approvals"); }) : null]]);
      }));
    return c;
  }
  // The model that is in memory, and loading or unloading it.
  function healthModel(s) {
    const pol = s.memory_policy || {}, k = s.container, running = !!(k && k.running), busy = mcBusy();
    const c = card(null);
    c.id = "h-inference";
    c.classList.add("col-6");
    const shown = s.loaded_model || (busy && busy.model) || s.active_model;
    const isProd = !!shown && shown === s.active_model;
    const state2 = busy ? st("run", busy.kind === "loading" ? "Loading" : "Unloading")
      : s.healthy ? st("ok", "Healthy") : running ? st("bad", "Not answering", "The model is in the container, but its endpoint does not answer.") : st("idle", "Not loaded");
    put(c.body,
      h("div", { class: "row between start nowrap" },
        h("div", { class: "stack" }, h("span", { class: "big-link", "data-tip": shown ? String(shown) : null }, shown ? shortModel(shown) : "No model"),
          h("span", { class: "small muted" }, !s.active_model ? "No production model is active" : isProd ? "Production model" : ["Not the production model, which is ", shortModel(s.active_model)],
            running && k.started_at && !busy ? [" · loaded ", timeEl(k.started_at, true)] : null)),
        state2),
      mcControls(s),
      details("h-model", "Details", function () {
        return kv([
          shown ? ["Model", h("span", { class: "copyrow" }, h("span", { class: "grow mono xs" }, String(shown)), copyBtn(shown, "Model ID"))] : null,
          ["Endpoint", s.endpoint ? h("span", { class: "copyrow" }, h("span", { class: "grow mono xs" }, String(s.endpoint)), copyBtn(s.endpoint, "Endpoint")) : null],
          ["Served models", Array.isArray(s.served_models) && s.served_models.length ? s.served_models.join(", ") : "none"],
          ["Container", k ? h("span", { class: "row tight" }, st(running ? "ok" : "neutral", human(String(k.status || (running ? "running" : "stopped")))), !running && isNum(k.exit_code) ? h("span", { class: "muted" }, "exit code " + k.exit_code) : null) : "none"],
          k && k.image ? ["Image", code(k.image)] : null,
          k && (k.network_mode || k.ipc_mode || k.user) ? ["Isolation", [k.network_mode ? "network " + k.network_mode : null, k.ipc_mode ? "IPC " + k.ipc_mode : null, k.user ? "user " + k.user : null].filter(Boolean).join(" · ")] : null,
          isNum(pol.max_resident_models) ? ["In memory at once", plural(pol.max_resident_models, "model") + " at most"] : null]);
      }));
    return c;
  }
  // Memory leads; the GPU and the disk follow as figures. One pool on this device, so one panel.
  function healthResources(s) {
    const mem = s.memory || {}, pol = s.memory_policy || {}, lv = memoryLevel(s), hist = state.history;
    const total = mem.MemTotal, used = s.memory_used_gb;
    const c = card(h("h2", null, tipped("Memory", "The GPU and CPU share one memory pool on this device, so this is also the GPU memory. Read from /proc/meminfo on the Spark.")),
      lv.level === "ok" ? null : h("span", { "data-tip": lv.text }, badge(lv.level === "bad" ? "bad" : "warn", lv.word)));
    const pw = hist.map(function (x) { return x.power; });
    const gpu = h("div", { class: "row between nowrap" },
      stat("GPU power", isNum(s.gpu_power_w) ? fnum(s.gpu_power_w, 1) : null, { unit: "W", measure: isNum(s.gpu_power_w) ? "measured" : null,
        tip: "GPU rail only, instantaneous reading from nvidia-smi. Not whole-system power. GPU utilisation is not reported by the API; GPU memory is the memory shown here." }),
      h("span", { "data-tip": "GPU power while this page has been open" }, sparkline(pw, { w: 72, h: 24, min: 0, label: "GPU power during this session: " + plural(pw.filter(isNum).length, "sample") })));
    const disk = stat("Disk free", isNum(s.disk_free_gb) ? fnum(s.disk_free_gb, 0) : null, { unit: "GiB", tip: "Free space on the volume that holds this deployment." });
    if (!isNum(total) || total <= 0 || !isNum(used)) { put(c.body, muted("No memory figures."), h("div", { class: "stats" }, gpu, disk)); return c; }
    const text = fnum(used, 1) + " of " + fnum(total, 1) + " GiB used (" + fnum(used / total * 100, 0) + "%)";
    const reserve = reserveTotal(pol), usedHist = hist.map(function (x) { return x.used; });
    const bar = h("div", { class: "membar", role: "img", "aria-label": "Memory: " + text + (reserve ? ". Configured reserves " + fnum(reserve, 1) + " GiB." : "") });
    const seg = function (cls, gb, tipText) { const el = h("span", { class: cls, "data-tip": tipText }); el.style.width = Math.max(0, gb / total * 100).toFixed(2) + "%"; return el; };
    const engine = isNum(s.engine_memory_gb) ? Math.min(s.engine_memory_gb, used) : 0;
    put(bar, seg("m-used", used - engine, "In use, outside the container's own count: " + fnum(used - engine, 1) + " GiB"),
      engine ? seg("m-engine", engine, "Model container, as counted by the container runtime: " + fnum(engine, 1) + " GiB") : null,
      isNum(mem.MemAvailable) ? seg("m-free", Math.max(0, mem.MemAvailable - reserve), "Available beyond the configured reserves: " + fnum(Math.max(0, mem.MemAvailable - reserve), 1) + " GiB") : null,
      reserve ? seg("m-reserve", Math.min(reserve, isNum(mem.MemAvailable) ? mem.MemAvailable : reserve), "Configured reserves (OS margin, control plane, sandbox): " + fnum(reserve, 1) + " GiB") : null);
    put(c.body,
      h("div", { class: "stack g2" },
        h("div", { class: "row between nowrap" },
          h("div", { class: "stat" }, h("div", { class: "stat-value big" }, fnum(used, 1), h("span", { class: "unit" }, "/ " + fnum(total, 1) + " GiB · " + fnum(used / total * 100, 0) + "%"), h("span", { class: "vh" }, " used (measured)"))),
          h("span", { "data-tip": "Memory used while this page has been open" }, sparkline(usedHist, { w: 150, h: 32, min: 0, max: total, label: "Memory used during this session: " + plural(usedHist.length, "sample") + ", now " + fnum(used, 1) + " GiB" }))),
        bar,
        h("div", { class: "membar-key" }, h("span", null, h("i", { class: "m-used" }), "In use"), engine ? h("span", null, h("i", { class: "m-engine" }), "Model") : null,
          h("span", null, h("i", { class: "m-free" }), "Available"), reserve ? h("span", null, h("i", { class: "m-reserve" }), "Reserves") : null)),
      h("div", { class: "stats" },
        stat("Available", isNum(mem.MemAvailable) ? fnum(mem.MemAvailable, 1) : null, { unit: "GiB", measure: "measured",
          tip: [isNum(mem.MemFree) ? "Free: " + fnum(mem.MemFree, 1) + " GiB" + (isNum(mem.Cached) ? ", cached: " + fnum(mem.Cached, 1) + " GiB." : ".") : null,
            reserve ? "Reserves of " + fnum(reserve, 0) + " GiB (OS margin, control plane, sandbox; configured) are kept free: the estimator refuses a runtime that would eat into them." : null].filter(Boolean).join("\n") }),
        stat("Model", isNum(s.engine_memory_gb) ? fnum(s.engine_memory_gb, 1) : null, { unit: "GiB", measure: isNum(s.engine_memory_gb) ? "measured" : null,
          tip: "The model container, as counted by the container runtime. Memory the GPU driver allocates for the model is part of “in use” but not of this figure." }),
        stat("Swap", isNum(mem.SwapTotal) && isNum(mem.SwapFree) ? fnum(mem.SwapTotal - mem.SwapFree, 1) : null, { unit: isNum(mem.SwapTotal) ? "/ " + fnum(mem.SwapTotal, 0) + " GiB" : "GiB" }),
        gpu, disk));
    return c;
  }
  // What this Spark can read of a file given to a run: a row of checks, each with its detail one hover or focus away.
  function healthDocuments() {
    const sup = state.uploads;
    if (!state.uploadsAsking && (sup === undefined || (sup && Date.now() - (state.uploadsAt || 0) > 60000))) {
      state.uploadsAsking = true;                                  // the room on the disk changes: ask again after a minute
      if (sup !== undefined) state.uploads = undefined;
      uploadSupport().then(function () { state.uploadsAsking = false; if (state.view === "health") renderHealth(true); },
        function () { state.uploadsAsking = false; if (state.uploads === undefined) state.uploads = sup === undefined ? null : sup; });
    }
    const dc = card(h("h2", null, tipped("Documents", "What this Spark reads of a file given to a run, and how much may be uploaded. Reported by the API from what is installed on the Spark.")));
    dc.id = "h-documents";
    if (sup === undefined) put(dc.body, skeleton(2));
    else if (!sup) put(dc.body, muted("No uploads on this Spark: a run names a folder under data/."));
    else if (!sup.limits.part_bytes) put(dc.body, muted("This Spark runs an earlier version that takes text files only, up to " + fsize(sup.limits.max_file_bytes) + " each."));
    else {
      const rd = sup.reading || {}, room = sup.storage || {};
      put(dc.body, h("div", { class: "factline checks" },
        rd.problem ? stTip("bad", "Sandbox unknown", String(rd.problem)) : rd.isolation === "container" ? stTip("ok", "Sandboxed", "Each run's files are parsed in a throwaway container without network, which sees only the installed programs, the files and one output folder.")
          : stTip("warn", "Not sandboxed", "No container was available, so the parsers run under the operator account. A flaw in a parser is then a flaw in that account."),
        rd.pdf ? stTip("ok", "PDF", String(rd.pdf)) : stTip("warn", "PDF not read", "poppler is not installed on the Spark: PDF files are kept but not read."),
        rd.office ? stTip("ok", "Office", "Word, Excel, PowerPoint: built-in readers; old formats through " + String(rd.office).replace(/ \d+\(Build.*$/, "") + ".")
          : stTip("info", "Office, new formats", "LibreOffice is not installed: .docx, .xlsx and .pptx are read, .doc, .xls, .ppt and .rtf are kept but not read."),
        rd.vision_model ? stTip("ok", "Pictures", "Pictures and scanned pages are read by " + String(rd.vision_model) + ".") : rd.ocr ? stTip("ok", "Pictures", "OCR engine: " + String(rd.ocr) + ".")
          : stTip("warn", "Pictures not read", "No active model has verified image input and no OCR engine is installed: pictures and scanned pages are kept but not read."),
        isNum(room.available_bytes) ? h("span", { class: "push tipped", tabindex: "0", "data-tip": fsize(room.disk_free_bytes) + " free on the disk, " + fsize(room.keep_free_bytes) + " of it stay free."
          + (isNum(room.uploads_bytes) ? "\nHeld by uploads: " + fsize(room.uploads_bytes) + (room.max_store_bytes ? " of at most " + fsize(room.max_store_bytes) : "") + "." : "") }, fsize(room.available_bytes) + " for uploads") : null));
    }
    return dc;
  }
  // Background tasks of the API process. Drawn only when there are any.
  function healthTasks(s) {
    const bg = s.background_tasks && typeof s.background_tasks === "object" ? s.background_tasks : {};
    const keys = Object.keys(bg).sort(function (a, b) {
      const ta = bg[a] || {}, tb = bg[b] || {};
      return (ta.status === "running" ? 0 : 1) - (tb.status === "running" ? 0 : 1) || String(tb.started_at || "").localeCompare(String(ta.started_at || ""));
    });
    if (!keys.length) return null;
    const tcard = card(h("h2", null, tipped("Background tasks", "Documentation refreshes, profile validations, benchmarks, discovery scans and model loads started through the API since the API process started.")));
    tcard.body.className = "card-body flush";
    put(tcard.body, table({ caption: "Background tasks", key: "h-tasks", bare: true, plain: true,
      cols: [{ label: "Task", head: true, cls: "key" }, { label: "Status", cls: "nowrap" }, { label: "Started", cls: "nowrap" }, { label: "Finished", cls: "nowrap" }, { label: "Error", cls: "text" }],
      rows: keys.map(function (k) {
        const t = bg[k] || {};
        return [h("span", { "data-tip": k }, taskLabel(k)), statusEl("task", t.status), timeEl(t.started_at, true),
          t.finished_at ? timeEl(t.finished_at, true) : (t.status === "running" ? between(t.started_at) || "?" : null), t.error ? String(t.error) : null];
      }) }));
    return tcard;
  }
  function healthConfig(s) {
    const sb = s.sandbox || {}, budgets = s.budgets || {}, pol = s.memory_policy || {};
    return details("h-config", "Configuration", function () {
      return [muted("Read-only, from config/settings.yaml on the Spark."),
        h("div", { class: "grid" },
          (function () { const c2 = section("Safety switches"); c2.classList.add("col-4"); put(c2, kv([
            ["Web research", s.web_research_enabled ? st("warn", "On", "Agents may fetch pages from operator-approved domains.") : st("ok", "Off", "Agents have no web access.")],
            ["Scheduled discovery", s.discovery_schedule_enabled ? st("info", "On", "Scans run on the configured schedule and record candidates.") : st("neutral", "Off", "Scans run only when started by hand.")],
            ["Sandbox", sb.backend ? String(sb.backend) : "not configured"], ["Sandbox image", sb.image ? code(sb.image) : null]])); return c2; })(),
          (function () { const c2 = section("Run budgets"); c2.classList.add("col-4"); put(c2, Object.keys(budgets).length ? kvObject(budgets) : muted("Not reported.")); return c2; })(),
          (function () { const c2 = section("Memory policy (GiB)"); c2.classList.add("col-4"); put(c2, Object.keys(pol).length ? kvObject(pol) : muted("Not reported.")); return c2; })())];
    });
  }
  function renderHealth(auto) {
    const U = ui.health;
    if (!U) return;
    const body = U.body;
    if (auto && busyIn(body)) return;
    const s = state.system;
    if (!s) {
      swap(body, [state.systemError ? errorBox("Could not load the system status: " + state.systemError, refreshSystem) : h("div", { class: "grid" }, [0, 1].map(function (i) { const c = card(null, null, skeleton(4)); c.classList.add("col-6"); return c; }))]);
      return;
    }
    const out = [];
    if (state.systemError) out.push(staleBox("The last refresh failed: " + state.systemError + " These figures are from " + (state.systemAt ? stamp(state.systemAt) : "an earlier load") + "."));
    out.push(h("div", { class: "grid" }, healthSpark(s), healthModel(s)));
    out.push(healthResources(s));
    out.push(healthDocuments());
    out.push(healthAbilities());
    out.push(healthTasks(s));                        // nothing when no task has run
    out.push(healthConfig(s));
    swap(body, out);
  }
