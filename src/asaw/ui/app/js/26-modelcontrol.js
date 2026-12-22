  // ============================================================ loading and unloading a model
  // The Spark's API loads the model it is asked for, or frees the memory, and refuses while a run, an
  // evaluation or a benchmark has the GPU. Neither is an approval: which models may be loaded is the
  // server's rule. A Spark with an earlier version has no such route; the page then says so instead of
  // showing a button that cannot work.
  function mcHas() { const f = state.system && state.system.features; return !!(f && f.model_control && f.model_control.enabled); }
  function mcState() { const m = state.system && state.system.model_control; return m && typeof m === "object" ? m : {}; }
  // What is happening to the model right now: {kind: "loading" | "unloading", model, since, by, replaces}, or null.
  function mcBusy() {
    const mc = mcState();
    if (mc.loading) return { kind: "loading", model: mc.loading.model || null, since: mc.loading.since || null, by: mc.loading.by || null, replaces: mc.loading.replaces || null };
    if (mc.unloading) return { kind: "unloading", model: mc.unloading.model || null, since: mc.unloading.since || null, by: "dashboard" };
    const mine = runningTasks().filter(function (k) { const t = taskParts(k).type; return t === "load" || t === "unload"; })[0];      // asked for here; the next status answer shows it
    if (!mine) return null;
    const p = taskParts(mine), seen = tasks.seen.get(mine) || {};
    return { kind: p.type === "load" ? "loading" : "unloading", model: p.model, since: seen.started_at || null, by: "dashboard" };
  }
  // How long a load takes. The server remembers it for the production model only; for another model the usual range is all there is to say.
  function mcExpect(model) {
    const sec = mcState().expected_load_seconds, s = state.system || {};
    return isNum(sec) && sec > 0 && (!model || model === s.active_model) ? "It took " + duration(sec) + " the last time." : "It usually takes 1.5 to 5 minutes.";
  }
  function mcInUse() { const u = mcState().in_use; return Array.isArray(u) ? u.map(String) : []; }
  // The Serving cell of a model row.
  function mcServing(modelId) {
    const s = state.system || {}, busy = mcBusy();
    if (busy && busy.model === modelId) return st("run", busy.kind === "loading" ? "Loading" : "Unloading");
    if (s.loaded_model === modelId) return st(s.healthy ? "ok" : "bad", s.healthy ? "Loaded" : "Loaded, unhealthy");
    return h("span", { class: "muted" }, "Not loaded");
  }
  // One line about a load or an unload that is under way.
  function mcProgress(busy) {
    const what = busy.kind === "loading" ? "Loading " : "Unloading ";
    return h("p", { class: "loading", id: "mc-progress" }, icon("st-running", "spin"),
      h("span", null, what, h("strong", null, String(busy.model || "the model")), busy.since ? [" · started ", timeEl(busy.since, true)] : null,
        busy.kind === "loading" ? [busy.replaces ? " · " + busy.replaces + " was unloaded first" : null, ". " + mcExpect(busy.model),
          busy.by === "spark" ? " It was started on the Spark, by a run or by the start script." : ""] : ". This takes up to a minute."));
  }
  // Load: straight away when nothing is lost by it (the production model, with nothing else loaded);
  // with a question first when another model would be unloaded, or when the model is not the one runs use.
  function mcLoadOpen(model, opener) {
    const s = state.system || {}, target = model || s.active_model;
    if (!target) { notify("info", "No production model is active. Approve and activate one in the Model registry."); return; }
    const other = s.loaded_model && s.loaded_model !== target ? String(s.loaded_model) : null, isProd = target === s.active_model;
    if (!other && isProd) { mcLoad(target, opener, false); return; }
    confirmDialog({ title: "Load " + shortModel(target) + "?", sub: String(target), confirmLabel: "Load model",
      lines: [other ? { warn: true, text: other + " is unloaded first: one model is in memory at a time." } : null,
        isProd ? "This is the production model, the one runs use."
          : s.active_model ? { warn: true, text: "Not the production model: the next run loads " + shortModel(s.active_model) + " back, which unloads this one." }
            : "No production model is active, so runs are refused either way.",
        mcExpect(target),
        "Loading approves nothing: its state in the registry stays."].filter(Boolean),
      run: function () { return mcLoad(target, null, true); } });
  }
  async function mcLoad(model, opener, rethrow) {
    if (opener) lock(opener, true);
    try {
      const r = (await api("/api/models/load", { method: "POST", body: { model: model } })) || {};
      if (r.already_loaded) notify("ok", model + " is loaded already.");
      else if (r.started) {
        noteTaskStarted(String(r.task));
        notify("info", "Loading " + model + (r.replaces ? " (" + r.replaces + " is unloaded first)" : "") + ". " + mcExpect(model) + " This page says when it is ready.", 12000);
      } else notify("info", "Loading was not started: the server reports that it is " + (r.status ? String(r.status) : "not possible right now") + ".");
      refreshSystem();
    } catch (err) {
      if (rethrow) throw err;
      if (!isAuth(err)) notify("error", "Could not load " + model + ": " + errText(err));
    } finally { if (opener) lock(opener, false); }
  }
  function mcUnloadOpen() {
    const s = state.system || {}, c = s.container || {}, loaded = String(s.loaded_model || c.model || "the model");
    confirmDialog({ title: "Unload " + shortModel(loaded) + "?", sub: loaded, confirmLabel: "Unload", danger: true,
      lines: ["Its memory is freed. Nothing is deleted.",
        s.active_model ? "Runs still work: the next run loads " + (loaded === s.active_model ? "it" : "the production model") + " again, which adds the loading time."
          : "No production model is active, so runs are refused either way."],
      run: async function () {
        const r = (await api("/api/models/unload", { method: "POST", body: {} })) || {};
        if (r.nothing_loaded) notify("info", "No model was loaded.");
        else if (r.started) { noteTaskStarted(String(r.task)); notify("info", "Unloading " + loaded + "…", 6000); }
        refreshSystem();
      } });
  }
  // The controls of the inference card on Spark health.
  function mcControls(s) {
    const c = s.container, running = !!(c && c.running);
    if (!mcHas()) {
      return h("div", { class: "stack g2" },
        muted("This Spark runs an earlier version of the app, without Load and Unload. A run loads its model by itself."),
        swShown() ? h("div", { class: "row" }, swButton("health-update-mc")) : null);
    }
    const busy = mcBusy();
    if (busy) return mcProgress(busy);
    const inUse = mcInUse(), isProd = running && s.loaded_model === s.active_model, buttons = [];
    if (s.active_model && !(isProd && s.healthy)) {
      buttons.push(btn(isProd ? "Load it again" : "Load production model" + (running ? "…" : ""), function (b) { mcLoadOpen(null, b); },
        { cls: "primary sm", icon: "play", id: "health-load", tip: isProd ? "The endpoint does not answer. This stops the container and starts the model again."
          : s.active_model + ". The next run loads it by itself; loading it now saves that run the wait. " + mcExpect() }));
    }
    if (running) buttons.push(btn("Unload…", function () { mcUnloadOpen(); }, { cls: "sm", icon: "stop", id: "health-unload", tip: "Stops the inference container and frees its memory. Nothing is deleted." }));
    if (inUse.length) buttons.forEach(function (b) { lock(b, true); });
    return h("div", { class: "stack g2" },
      buttons.length ? h("div", { class: "row wrap" }, buttons) : null,
      inUse.length ? muted("In use: " + inUse.join("; ") + ".")
        : !s.active_model && !running ? muted("A staged model can be loaded from its Actions menu in the Model registry.") : null);
  }
