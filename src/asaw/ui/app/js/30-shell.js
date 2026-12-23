  // ============================================================ views and navigation
  // Each view file adds itself to VIEWS: {build(root), enter(arg, fromUser), leave(), reload(), crumbs(),
  // onSystem(), onTasks(), onActionLog(), onProfiles()}. A view's page is built the first time it is opened.
  const VIEWS = {};
  const NAV = [
    { group: "Operate" },
    { id: "overview", label: "Overview", icon: "overview", key: "o" },
    { id: "workspace", label: "Agent workspace", icon: "workspace", key: "w" },
    { id: "runs", label: "Runs & traces", icon: "runs", key: "r" },
    { id: "approvals", label: "Approvals", icon: "approvals", key: "a" },
    { id: "memory", label: "Agent memory", icon: "database", key: "n" },
    { group: "Models" },
    { id: "models", label: "Model registry", icon: "models", key: "m" },
    { id: "discovery", label: "Discovery & evaluation", icon: "discovery", key: "d" },
    { id: "cookbook", label: "Cookbooks & profiles", icon: "cookbook", key: "c" },
    { id: "benchmarks", label: "Benchmarks & routing", icon: "benchmarks", key: "b" },
    { group: "System" },
    { id: "health", label: "Spark health", icon: "health", key: "h" },
    { id: "tailscale", label: "Tailscale", icon: "route", key: "t", shown: function () { return tsShown(); } },
    { id: "sysadmin", label: "AI System Assistant", icon: "bot", key: "i" }
  ];
  // Addresses that existed before this layout keep working (#jobs was the old name of #runs).
  const ALIASES = { jobs: "runs", system: "health", settings: "health", agents: "workspace", registry: "models", cookbooks: "cookbook", routing: "benchmarks", notes: "memory" };
  const viewRoots = {}, navEls = {}, navCounts = {};
  const IS_MAC = /Mac|iPhone|iPad/.test(navigator.platform || "");
  const MOD = IS_MAC ? "⌘" : "Ctrl";

  function navShown(n) { return !n.shown || n.shown(); }
  function navItem(id) { return NAV.find(function (n) { return n.id === id; }) || null; }
  function navGroup(id) {
    let group = "";
    for (const n of NAV) { if (n.group) group = n.group; else if (n.id === id) return group; }
    return group;
  }
  function parseHash() {
    const raw = location.hash.replace(/^#/, "");
    const i = raw.indexOf("/");
    let id = i < 0 ? raw : raw.slice(0, i), arg = null;
    if (i >= 0) { try { arg = decodeURIComponent(raw.slice(i + 1)); } catch (_) { arg = null; } }
    if (own(ALIASES, id)) id = ALIASES[id];
    if (!own(VIEWS, id)) { id = "overview"; arg = null; }
    return { id: id, arg: arg || null };
  }
  function hashFor(id, arg) {
    return "#" + id + (arg !== null && arg !== undefined && arg !== "" ? "/" + encodeURIComponent(String(arg)) : "");
  }
  // go(view, arg): navigation started by the reader. The address changes, so Back and deep links work.
  function go(id, arg, replace) {
    const target = hashFor(id, arg);
    try {
      if (location.hash !== target) { if (replace) history.replaceState(null, "", target); else history.pushState(null, "", target); }
    } catch (_) { /* file: origins */ }
    showView(id, arg === undefined ? null : arg, true);
  }
  // Keep the address in step with a selection made inside a view, without adding a history entry.
  // While one view is being left for another, the address already belongs to the new view.
  let navigating = false;
  const lastArgs = {};                 // the selection a view had when it was left (restored by its nav link)
  function setArg(arg) {
    if (navigating) return;
    state.arg = arg === undefined ? null : arg;
    try { const target = hashFor(state.view, state.arg); if (location.hash !== target) history.replaceState(null, "", target); } catch (_) { /* file: origins */ }
    renderCrumbs();
  }
  function routeFromHash(initial) {
    if (!state.token) return;
    const r = parseHash();
    try { const canon = hashFor(r.id, r.arg); if (location.hash !== canon) history.replaceState(null, "", canon); } catch (_) { /* file: origins */ }
    if (!initial && r.id === state.view && r.arg === state.arg) return;
    showView(r.id, r.arg, !initial);
  }
  function showView(id, arg, fromUser) {
    if (!state.token || !own(VIEWS, id)) return;
    const prev = state.view, changed = prev !== id || !viewRoots[id] || viewRoots[id].hidden;
    // A dialog asks about what was on screen when it opened. Once the page moves on (Back, a link,
    // another selection), it is closed instead of being answered for something else.
    if (changed || arg !== state.arg) closeDialogs();
    if (changed) {
      const leaving = own(VIEWS, prev) && viewRoots[prev] ? VIEWS[prev] : null;
      if (leaving) lastArgs[prev] = state.arg;
      navigating = true;
      try {
        if (leaving && leaving.leave) leaving.leave();
        inspectorClose(false);
        closePopover(false);
      } finally { navigating = false; }
      els.app.classList.remove("side-open");
      syncSideScrim();
      // a view that keeps its selection in the inspector comes back the way it was left
      if (fromUser && arg === null && VIEWS[id].keepArg && lastArgs[id]) {
        arg = lastArgs[id];
        try { history.replaceState(null, "", hashFor(id, arg)); } catch (_) { /* file: origins */ }
      }
    }
    state.view = id; state.arg = arg;
    if (!viewRoots[id]) {
      viewRoots[id] = h("section", { class: "view", id: "view-" + id, "aria-label": navItem(id).label });
      els.views.appendChild(viewRoots[id]);
      VIEWS[id].build(viewRoots[id]);
    }
    for (const key of Object.keys(viewRoots)) viewRoots[key].hidden = key !== id;
    els.work.classList.toggle("float-insp", id === "workspace" || id === "sysadmin");
    for (const key of Object.keys(navEls)) {
      if (key === id) navEls[key].setAttribute("aria-current", "page"); else navEls[key].removeAttribute("aria-current");
    }
    document.title = navItem(id).label + " · Sovereign AI Workforce";
    if (changed) els.main.scrollTop = 0;
    VIEWS[id].enter(arg, fromUser);
    renderCrumbs();
    markScrollables();
    if (changed && fromUser) focusLater(viewRoots[id].querySelector("h1"));
  }
  function viewHook(name) {
    const v = own(VIEWS, state.view);
    if (!state.token || !v || !viewRoots[state.view] || typeof v[name] !== "function") return;
    v[name].apply(v, Array.prototype.slice.call(arguments, 1));
  }
  function discardViews() {
    for (const key of Object.keys(viewRoots)) { viewRoots[key].remove(); delete viewRoots[key]; }
    for (const key of Object.keys(ui)) delete ui[key];
  }
  function reloadCurrent() { refreshSystem(); viewHook("reload"); }

  // Shared jumps between views
  function openModel(id) { go("models", id); }
  function openCookbook(id) { go("cookbook", id); }
  function openJob(id) { go("runs", id); }
  function openJobTab(id, tab) { if (ui.runs) { ui.runs.tab = tab; ui.runs.tabsKey = null; ui.runs.panelKey = null; } else { pendingRunTab = tab; } go("runs", id); }
  let pendingRunTab = null;
  function openRun(id) { go("benchmarks", id === null || id === undefined ? null : String(id)); }
  function openWorkspace(jobId) { go("workspace", jobId || null); }

  // ============================================================ chrome: sidebar, breadcrumb, header status
  function buildChrome() {
    const nav = els.nav;
    let list = null;
    for (const n of NAV) {
      if (n.group) {
        nav.appendChild(h("div", { class: "nav-group", id: "nav-g-" + idOf(n.group) }, n.group));
        list = h("div", { role: "group", "aria-labelledby": "nav-g-" + idOf(n.group) });
        nav.appendChild(list);
        continue;
      }
      navCounts[n.id] = h("span", { class: "count", hidden: true });
      navEls[n.id] = h("a", { class: "nav-item", href: "#" + n.id, "data-tip": n.label, "data-tip-kbd": "G " + n.key.toUpperCase(), "data-tip-side": "right", "data-tip-min": "" },
        icon(n.icon), h("span", { class: "nav-label" }, n.label), navCounts[n.id], h("span", { class: "nav-dot", "aria-hidden": "true" }));
      list.appendChild(navEls[n.id]);
    }
    els.sideStatus = h("button", { type: "button", class: "side-status", onclick: function () { go("health"); } });
    els.sideFoot.appendChild(els.sideStatus);

    put(els.btnSide, icon("sidebar"));
    els.btnSide.setAttribute("data-tip", "Toggle sidebar");
    els.btnSide.setAttribute("data-tip-kbd", "[");
    els.btnSide.addEventListener("click", toggleSide);

    els.cmdBtn = h("button", { type: "button", class: "cmdk", id: "btn-cmd", "aria-label": "Search or run a command", "aria-haspopup": "dialog", onclick: openPalette },
      icon("search", "sm"), h("span", null, "Search or jump to…"), h("span", { class: "kbd" }, MOD + " K"));
    els.activity = h("button", { type: "button", class: "pill run", id: "top-activity", hidden: true, "aria-haspopup": "menu", "aria-expanded": "false" });
    els.activity.addEventListener("click", function () { openMenu(els.activity, activityItems(), { label: "Running now" }); });
    els.health = h("button", { type: "button", class: "pill", id: "top-health", onclick: function () { go("health"); } });
    els.refreshBtn = iconBtn("refresh", "Refresh", reloadCurrent, { id: "btn-refresh", kbd: "R" });
    els.userBtn = iconBtn("settings", "Preferences and session", null, { id: "btn-user" });
    menuBtn(els.userBtn, settingsItems, { label: "Preferences and session" });
    els.helpBtn = iconBtn("help", "Help", null, { id: "btn-help" });
    menuBtn(els.helpBtn, helpItems, { label: "Help" });
    put(els.topRight, els.cmdBtn, els.activity, els.health, h("span", { class: "top-sep", "aria-hidden": "true" }), els.refreshBtn, els.helpBtn, els.userBtn);
    applySide();
  }
  function setNavCount(id, n, word, attn) {
    const el = navCounts[id];
    if (!el) return;
    const on = isNum(n) && n > 0;
    el.hidden = !on;
    el.className = "count" + (attn ? " attn" : "");
    navEls[id].classList.toggle("has-attn", on && !!attn);
    if (on) el.replaceChildren(document.createTextNode(String(n)), h("span", { class: "vh" }, " " + word));
  }
  function renderChrome() {
    if (!state.token) return;
    const s = state.system || {}, hl = sparkHealth(), mem = s.memory || {};
    setNavCount("approvals", s.pending_approvals, "pending", true);
    setNavCount("runs", s.jobs_running, "queued or running", false);
    const notes = s.features && s.features.agent_memory && s.features.agent_memory.notes;      // notes an agent wrote that wait for a person
    setNavCount("memory", notes && isNum(notes.flagged) ? notes.flagged : 0, "held back", true);
    NAV.forEach(function (n) { if (n.id && navEls[n.id]) navEls[n.id].hidden = !navShown(n); });

    const updated = state.systemAt ? clock(state.systemAt) : null;
    els.sideStatus.replaceChildren(
      h("span", { class: "pulse p-" + (hl.level === "idle" ? "idle" : hl.level), "aria-hidden": "true" }),
      h("span", { class: "stack" }, h("span", { class: "side-status-title" }, (state.mode === "gateway" ? gwSparkName() : "Spark") + " · " + hl.word),
        h("span", { class: "side-status-sub" }, state.systemError ? (updated ? "Last good data " + updated : "No data yet")
          : updated ? "Updated " + updated + (prefs.refresh ? "" : " · refresh paused") : "Connecting…")));
    els.sideStatus.setAttribute("aria-label", "DGX Spark: " + hl.word + ". Open Spark health.");
    els.sideStatus.setAttribute("data-tip", hl.text);
    els.sideStatus.setAttribute("data-tip-side", "right");

    const memText = isNum(s.memory_used_gb) && isNum(mem.MemTotal) ? fnum(s.memory_used_gb, 1) + " / " + fnum(mem.MemTotal, 1) + " GiB" : null;
    els.health.replaceChildren(h("span", { class: "pulse p-" + (hl.level === "idle" ? "idle" : hl.level), "aria-hidden": "true" }),
      h("span", { class: "pill-text" }, hl.level === "ok" && memText ? memText : hl.word));
    els.health.setAttribute("aria-label", "DGX Spark: " + hl.word + (memText ? ", memory " + memText + " used" : "") + ". Open Spark health.");
    els.health.setAttribute("data-tip-title", "DGX Spark · " + hl.word);
    els.health.setAttribute("data-tip", hl.text + (memText ? "\nUnified memory " + memText + " used (measured)" : "") + (updated ? "\nUpdated " + updated : ""));

    const jobs = isNum(s.jobs_running) ? s.jobs_running : 0, running = runningTasks();
    const bits = [];
    if (jobs) bits.push(plural(jobs, "run"));
    if (running.length) bits.push(plural(running.length, "task"));
    els.activity.hidden = !bits.length;
    if (bits.length) {
      els.activity.replaceChildren(icon("st-running", "spin"), h("span", { class: "pill-text" }, bits.join(" · ")));
      els.activity.setAttribute("aria-label", "Running now: " + bits.join(", "));
    }
  }
  function activityItems() {
    const items = [], s = state.system || {};
    const active = (state.jobs.list || []).filter(jobActive);
    if (isNum(s.jobs_running) && s.jobs_running > 0) {
      items.push({ group: "Runs" });
      if (active.length) active.forEach(function (j) { items.push({ label: j.id, icon: "runs", hint: statusOf("job", j.status).label, onSelect: function () { openJob(j.id); } }); });
      else items.push({ label: plural(s.jobs_running, "run") + " queued or running", icon: "runs", onSelect: function () { go("runs"); } });
      items.push({ label: "Watch in the agent workspace", icon: "workspace", onSelect: function () { openWorkspace(active.length ? active[0].id : null); } });
    }
    const running = runningTasks();
    if (running.length) {
      items.push({ group: "Background tasks" });
      running.forEach(function (key) {
        const p = taskParts(key);
        items.push({ label: taskLabel(key), icon: "st-running", onSelect: function () { if (p.type === "discovery") go("discovery"); else if (p.model) openModel(p.model); else go("health"); } });
      });
    }
    return items;
  }
  function renderCrumbs() {
    const id = state.view, item = navItem(id);
    if (!item) return;
    const v = VIEWS[id], extra = v && v.crumbs ? v.crumbs() || [] : [];
    const parts = [h("span", null, navGroup(id))];
    parts.push(extra.length ? h("a", { href: "#" + id }, item.label) : h("span", { "aria-current": "page" }, item.label));
    extra.forEach(function (x, i) { parts.push(i === extra.length - 1 ? h("span", { "aria-current": "page" }, x) : h("span", null, x)); });
    els.crumbs.replaceChildren.apply(els.crumbs, parts.map(function (p, i) { return h("li", null, i ? icon("chev-right") : null, p); }));
  }

  // ---- sidebar width, small-screen drawer
  function applySide() {
    els.app.classList.toggle("side-min", prefs.side === "min");
    els.btnSide.setAttribute("aria-expanded", prefs.side === "min" ? "false" : "true");
  }
  function isNarrow() { return window.matchMedia("(max-width: 56rem)").matches; }
  function toggleSide() {
    if (isNarrow()) { els.app.classList.toggle("side-open"); syncSideScrim(); return; }
    prefs.side = prefs.side === "min" ? "full" : "min";
    savePrefs(); applySide();
    setTimeout(function () { viewHook("onResize"); }, 240);
  }
  function syncSideScrim() {
    const open = els.app.classList.contains("side-open");
    if (open && !els.sideScrim) {
      els.sideScrim = h("div", { class: "scrim", onclick: function () { els.app.classList.remove("side-open"); syncSideScrim(); } });
      document.body.appendChild(els.sideScrim);
    } else if (!open && els.sideScrim) { els.sideScrim.remove(); els.sideScrim = null; }
  }

  // ---- appearance and preferences
  function applyTheme() {
    let t = prefs.theme;
    if (t === "system") t = window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", t === "light" ? "light" : "dark");
  }
  function setTheme(t) { prefs.theme = t; savePrefs(); applyTheme(); viewHook("onResize"); }
  function setRefresh(seconds) {
    prefs.refresh = seconds; savePrefs();
    if (seconds) refreshSystem(); else clearTimeout(systemTimer);
    renderChrome();
    viewHook("onSystem");
  }
  function refreshLabel(seconds) { return seconds ? "Every " + seconds + " seconds" : "Paused"; }
  function settingsItems() {
    return [
      { group: "Appearance" },
      { label: "Dark", icon: "moon", checked: prefs.theme === "dark", onSelect: function () { setTheme("dark"); } },
      { label: "Light", icon: "sun", checked: prefs.theme === "light", onSelect: function () { setTheme("light"); } },
      { label: "Match system", icon: "monitor", checked: prefs.theme === "system", onSelect: function () { setTheme("system"); } },
      { sep: true },
      { group: "Status refresh" }
    ].concat(REFRESH_CHOICES.map(function (sec) {
      return { label: refreshLabel(sec), checked: prefs.refresh === sec, onSelect: function () { setRefresh(sec); },
        tip: sec ? null : "Stops the periodic status request. Use Refresh to update by hand." };
    })).concat([
      { sep: true },
      { label: "Single-key shortcuts", icon: "keyboard", checked: prefs.keys, onSelect: function () { prefs.keys = !prefs.keys; savePrefs(); },
        tip: "Turn off if single letters such as G or R get in the way of dictation or other input tools." }
    ]).concat(state.mode === "gateway" ? [
      { sep: true },
      { group: "Connected to " + gwSparkName() },
      { label: "Switch Spark…", icon: "spark", onSelect: gwSwitch, tip: "Disconnects and shows the Sparks on this network. Saved keys stay on this computer." },
    ].concat(swShown() ? [
      { label: "Software updates", icon: "upload", hint: swHint(), onSelect: function () { swOpen(); } }
    ] : []).concat(gwCanRestart() ? [
      { label: "Restart this Spark…", icon: "power", onSelect: gwRestartOpen, tip: "Restarts " + gwSparkName() + " with your password on it, then starts the AI Workforce again and reconnects." }
    ] : []).concat([
      { label: "Sign out of this browser", icon: "signout", onSelect: function () { signOut(); }, tip: "Ends this browser's session with the gateway. Open the dashboard from " + (!gwFromApp() ? "the launcher" : gwOnWindows() ? "its icon next to the clock" : "its menu bar icon") + " to sign in again." }
    ]) : [
      { label: "Sign out", icon: "signout", onSelect: function () { signOut("You are signed out. The API token was removed from this tab.", false); } }
    ]);
  }

  // ============================================================ command palette (Cmd/Ctrl + K)
  let palette = null;
  function paletteItems() {
    const items = [];
    NAV.forEach(function (n) {
      if (n.id && navShown(n)) items.push({ group: "Go to", label: n.label, icon: n.icon, sub: "G " + n.key.toUpperCase(), run: function () { go(n.id); } });
    });
    items.push({ group: "Actions", label: "Start a new run…", icon: "play", run: function () { go("runs"); openNewRun(); } });
    items.push({ group: "Actions", label: "Refresh data", icon: "refresh", sub: "R", run: reloadCurrent });
    if (mcHas() && !mcBusy() && !mcInUse().length) {
      const sys = state.system || {};
      if (sys.active_model && !(sys.loaded_model === sys.active_model && sys.healthy)) items.push({ group: "Actions", label: "Load the production model", icon: "play", sub: String(sys.active_model), run: function () { mcLoadOpen(null); } });
      if (sys.container && sys.container.running) items.push({ group: "Actions", label: "Unload the model…", icon: "stop", sub: String(sys.loaded_model || ""), run: mcUnloadOpen });
    }
    items.push({ group: "Actions", label: "Toggle sidebar", icon: "sidebar", sub: "[", run: toggleSide });
    items.push({ group: "Actions", label: prefs.theme === "light" ? "Switch to dark appearance" : "Switch to light appearance", icon: prefs.theme === "light" ? "moon" : "sun",
      run: function () { setTheme(prefs.theme === "light" ? "dark" : "light"); } });
    items.push({ group: "Actions", label: "Keyboard shortcuts", icon: "keyboard", sub: "?", run: openShortcuts });
    items.push({ group: "Actions", label: "Guided tour", icon: "play", sub: "a walk through the app", run: function () { tourStart(); } });
    if (state.mode === "gateway") {
      items.push({ group: "Actions", label: "Switch Spark…", icon: "spark", sub: gwSparkName(), run: gwSwitch });
      if (swShown()) items.push({ group: "Actions", label: "Software updates", icon: "upload", sub: swHint() || "check, update or roll back", run: function () { swOpen(); } });
      if (gwCanRestart()) items.push({ group: "Actions", label: "Restart this Spark…", icon: "power", sub: gwSparkName(), run: gwRestartOpen });
      items.push({ group: "Actions", label: "Sign out of this browser", icon: "signout", run: function () { signOut(); } });
    } else {
      items.push({ group: "Actions", label: "Sign out", icon: "signout", run: function () { signOut("You are signed out. The API token was removed from this tab.", false); } });
    }
    const models = modelList().length ? modelList() : (state.system && Array.isArray(state.system.models) ? state.system.models : []);
    models.forEach(function (m) {
      items.push({ group: "Models", label: String(m.model_id), icon: "models", sub: statusOf("modelState", m.state).label, run: function () { openModel(m.model_id); } });
      items.push({ group: "Cookbooks", label: String(m.model_id), icon: "cookbook", sub: "Cookbook & prompt profile", run: function () { openCookbook(m.model_id); } });
    });
    (state.jobs.list || []).forEach(function (j) {
      items.push({ group: "Runs", label: String(j.id), icon: "runs", sub: statusOf("job", j.status).label + (j.objective ? " · " + compact(j.objective, 60) : ""), run: function () { openJob(j.id); } });
    });
    (state.bench.runs || []).forEach(function (r) {
      items.push({ group: "Benchmark runs", label: "Run #" + r.id + " · " + r.model_id, icon: "benchmarks", sub: String(r.suite), run: function () { openRun(r.id); } });
    });
    (state.appr.list || []).filter(function (a) { return a.status === "pending"; }).forEach(function (a) {
      items.push({ group: "Pending approvals", label: "Approval #" + a.id + " · " + a.subject, icon: "approvals", sub: approvalKind(a.kind), run: function () { go("approvals", String(a.id)); } });
    });
    return items;
  }
  function openPalette() {
    if (palette || !state.token) return;
    closePopover(false); hideTip();
    const opener = document.activeElement;
    const all = paletteItems();
    let shown = [], active = 0;
    const listId = uid("cmdl");
    const input = h("input", { type: "text", role: "combobox", "aria-expanded": "true", "aria-controls": listId, "aria-autocomplete": "list", "aria-label": "Search views, models, runs and commands",
      placeholder: "Search views, models, runs and commands…", autocomplete: "off", spellcheck: "false" });
    const list = h("div", { class: "cmd-list", id: listId, role: "listbox", "aria-label": "Results" });
    const dlg = h("dialog", { class: "cmd", "aria-label": "Command palette" },
      h("div", { class: "cmd-input" }, icon("search"), input),
      list,
      h("div", { class: "cmd-foot" }, h("span", null, h("span", { class: "kbd" }, "↑"), h("span", { class: "kbd" }, "↓"), " to move"), h("span", null, h("span", { class: "kbd" }, "↵"), " to open"), h("span", null, h("span", { class: "kbd" }, "Esc"), " to close")));
    const render = function () {
      const q = input.value.trim().toLowerCase();
      shown = all.filter(function (it) { return matches(q, [it.label, it.sub, it.group]); });
      if (q) shown.sort(function (a, b) { return rank(a, q) - rank(b, q); });
      shown = shown.slice(0, 60);
      active = Math.min(active, Math.max(0, shown.length - 1));
      list.replaceChildren();
      if (!shown.length) { list.appendChild(h("div", { class: "cmd-empty" }, "Nothing matches “" + input.value.trim() + "”.")); input.removeAttribute("aria-activedescendant"); return; }
      let group = null;
      shown.forEach(function (it, i) {
        if (!q && it.group !== group) { group = it.group; list.appendChild(h("div", { class: "cmd-group", role: "presentation" }, group)); }
        const row = h("div", { class: "cmd-item", role: "option", id: listId + "-" + i, "aria-selected": i === active ? "true" : "false" },
          icon(it.icon), h("span", { class: "trunc" }, it.label), h("span", { class: "cmd-sub" }, q ? it.group + (it.sub ? " · " + it.sub : "") : (it.sub || "")));
        row.addEventListener("click", function () { choose(i); });
        row.addEventListener("pointermove", function () { if (active !== i) { active = i; mark(); } });
        list.appendChild(row);
      });
      input.setAttribute("aria-activedescendant", listId + "-" + active);
    };
    const rank = function (it, q) { const l = it.label.toLowerCase(); return l === q ? 0 : l.indexOf(q) === 0 ? 1 : l.indexOf(q) > 0 ? 2 : 3; };
    const mark = function () {
      list.querySelectorAll(".cmd-item").forEach(function (row, i) { row.setAttribute("aria-selected", i === active ? "true" : "false"); });
      input.setAttribute("aria-activedescendant", listId + "-" + active);
      const cur = document.getElementById(listId + "-" + active);
      if (cur) cur.scrollIntoView({ block: "nearest" });
    };
    const choose = function (i) {
      const it = shown[i];
      if (!it) return;
      palette.ran = true;
      dlg.close();
      it.run();
    };
    input.addEventListener("input", function () { active = 0; render(); });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown") { ev.preventDefault(); if (shown.length) { active = (active + 1) % shown.length; mark(); } }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); if (shown.length) { active = (active - 1 + shown.length) % shown.length; mark(); } }
      else if (ev.key === "Home" && !input.value) { ev.preventDefault(); active = 0; mark(); }
      else if (ev.key === "End" && !input.value) { ev.preventDefault(); active = Math.max(0, shown.length - 1); mark(); }
      else if (ev.key === "Enter") { ev.preventDefault(); choose(active); }
    });
    closeOnBackdrop(dlg, function () { dlg.close(); });
    dlg.addEventListener("close", function () {
      const ran = palette && palette.ran;
      releaseLayers(dlg);
      dlg.remove(); palette = null;
      if (!ran && opener && opener.isConnected) opener.focus({ preventScroll: true });
    });
    palette = { el: dlg, ran: false };
    document.body.appendChild(dlg);
    dlg.showModal();
    render();
    input.focus();
    // the palette can jump to runs, so make sure the list is there (one light request, only when missing)
    if (!state.jobs.list) fetchJobList().then(function () { if (palette && palette.el === dlg) { all.length = 0; Array.prototype.push.apply(all, paletteItems()); render(); } });
  }

  // ============================================================ keyboard shortcuts
  const SHORTCUTS = [
    [MOD + " K", "Search and commands"],
    ["/", "Focus the search field of the current view"],
    ["G then O W R A N", "Overview, Agent workspace, Runs, Approvals, Agent memory"],
    ["G then M D C B H", "Models, Discovery, Cookbooks, Benchmarks, Spark health"],
    ["G then T", "Tailscale (with the dashboard's gateway)"],
    ["G then I", "AI System Assistant"],
    ["R", "Refresh data"],
    ["[", "Collapse or expand the sidebar"],
    ["Esc", "Close the details panel, a menu or a dialog"],
    ["↑ ↓", "Move through the rows of a list"],
    ["?", "Show this list"]
  ];
  function openShortcuts() {
    openDialog({
      title: "Keyboard shortcuts",
      sub: "Single-key shortcuts are ignored while you type in a field.",
      body: h("dl", { class: "kv wide" }, SHORTCUTS.map(function (s) {
        return [h("dt", null, s[0].split(" ").map(function (k) { return k === "then" ? " then " : h("span", { class: "kbd", style: "margin-right:3px" }, k); })), h("dd", null, s[1])];
      })),
      foot: false
    });
  }
  let goPending = 0;
  function typingIn(el) {
    if (!el) return false;
    const tagName = el.tagName;
    return tagName === "INPUT" || tagName === "TEXTAREA" || tagName === "SELECT" || el.isContentEditable;
  }
  function onGlobalKey(ev) {
    if (!state.token) return;
    const key = ev.key;
    if ((ev.metaKey || ev.ctrlKey) && !ev.altKey && !ev.shiftKey && key.toLowerCase() === "k") {
      ev.preventDefault();
      if (palette) palette.el.close();
      else if (!document.querySelector("dialog[open]")) openPalette();       // not on top of a dialog that is asking something
      return;
    }
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    if (document.querySelector("dialog[open]")) return;         // dialogs handle their own keys
    if (key === "Escape") {
      if (tips.anchor) { hideTip(); return; }
      if (openPop) return;                                         // the popover's own handler closes it
      if (typingIn(ev.target) && ev.target.value) return;
      if (els.app.classList.contains("side-open")) { els.app.classList.remove("side-open"); syncSideScrim(); return; }
      if (insp.cfg) { ev.preventDefault(); inspectorClose(); return; }
      viewHook("onEscape");
      return;
    }
    if (typingIn(ev.target) || !prefs.keys) return;
    if (goPending && Date.now() - goPending < 1300) {
      goPending = 0;
      const hit = NAV.find(function (n) { return n.key === key.toLowerCase() && navShown(n); });
      if (hit) { ev.preventDefault(); go(hit.id); }
      return;
    }
    if (key === "g") { goPending = Date.now(); return; }
    if (key === "/") {
      const field = viewRoots[state.view] ? viewRoots[state.view].querySelector("[data-search]") : null;
      if (field && field.offsetParent !== null) { ev.preventDefault(); field.focus(); field.select(); }
      return;
    }
    if (key === "?") { ev.preventDefault(); openShortcuts(); return; }
    if (key === "[") { ev.preventDefault(); toggleSide(); return; }
    if (key === "r") { ev.preventDefault(); reloadCurrent(); notify("info", "Refreshing…", 1500); return; }
  }
