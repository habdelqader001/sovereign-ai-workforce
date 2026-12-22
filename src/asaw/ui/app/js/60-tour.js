  // ============================================================ welcome and guided tour
  // Teaching happens here, so that the working pages can stay quiet. The tour walks through the real
  // application: it opens each page, dims it and points at one thing at a time. While it runs the page
  // underneath cannot be operated (the tour is a modal layer), so nothing is started, installed or
  // decided by it. Where a tour stands is kept with the other preferences on this computer.
  const TOUR_MODULES = [["basics", "Getting around"], ["operate", "Running agents"], ["models", "Models"], ["system", "The Spark"]];
  // {m: module, view: page to open, target: what to point at, side: where the note goes, title, text}
  const TOUR_STEPS = [
    { m: "basics", view: "overview", target: "#nav", side: "right", title: "Three areas", text: "Operate is the daily work, Models is what runs it, System is the Spark itself." },
    { m: "basics", view: "overview", target: "#btn-cmd", side: "bottom", title: "Jump anywhere", text: "Search pages and actions from the keyboard." },
    { m: "basics", view: "overview", target: "#top-health", side: "bottom", title: "Status at a glance", text: "Memory in use and the health of the Spark. Select it for the details." },
    { m: "operate", view: "overview", nav: "overview", title: "Overview", text: "What needs you comes first. The production model, the Spark and recent runs follow." },
    { m: "operate", view: "overview", target: "#ov-new-run", side: "bottom", title: "Start a run", text: "Give the workforce an objective and, if you like, documents. Agents plan, work and check the result." },
    { m: "operate", view: "workspace", nav: "workspace", title: "Agent workspace", text: "Ask in the bar below, with files if you like. The agents' work is drawn as it happens; select any step to look inside, and Outcome for the full result." },
    { m: "operate", view: "runs", nav: "runs", title: "Runs & traces", text: "Every run with its figures, its trace and its checks." },
    { m: "operate", view: "approvals", nav: "approvals", title: "Approvals", text: "Promoting a model and releasing a held result wait here for a person." },
    { m: "operate", view: "memory", nav: "memory", title: "Agent memory", text: "Short notes agents keep between runs. You decide which ones they may use." },
    { m: "models", view: "models", nav: "models", title: "Model registry", text: "Every model and where it stands on the way to production." },
    { m: "models", view: "discovery", nav: "discovery", title: "Discovery & evaluation", text: "Find models, check whether they fit this Spark, and take one further." },
    { m: "models", view: "cookbook", nav: "cookbook", title: "Cookbooks & profiles", text: "How each model is talked to, and which test confirmed it." },
    { m: "models", view: "benchmarks", nav: "benchmarks", title: "Benchmarks & routing", text: "Measured results, and how they decide which model gets a task." },
    { m: "system", view: "health", nav: "health", title: "Spark health", text: "Memory, GPU and disk, and loading or unloading the model." },
    { m: "system", view: "tailscale", nav: "tailscale", title: "Tailscale", text: "Reach this Spark from anywhere on your private network.", when: function () { return tsShown(); } },
    { m: "system", view: "sysadmin", nav: "sysadmin", title: "AI System Assistant", text: "Ask the production model to check or fix this Spark. Each change asks you in the conversation. With the screen turned on it can use programs too." },
    { m: "system", view: "health", target: "#btn-user", side: "bottom", title: "Preferences", text: "Appearance, switching Spark, restarting it and Software updates." },
    { m: "system", view: "health", target: "#btn-help", side: "bottom", title: "Help", text: "This tour, a tour of the page you are on, and the keyboard shortcuts." }
  ];
  let tour = null;                        // the running tour: {steps, i, el, hole, pop, whole}
  function tourPrefs() {
    if (!prefs.tour || typeof prefs.tour !== "object") prefs.tour = { status: "new", at: 0, done: [] };
    return prefs.tour;
  }
  function tourSteps(filter) { return TOUR_STEPS.filter(function (s) { return (!s.when || s.when()) && (!filter || filter(s)); }); }
  function tourModuleName(id) { const m = TOUR_MODULES.find(function (x) { return x[0] === id; }); return m ? m[1] : ""; }
  // Offered once, to somebody who has not seen it. Never on top of something that is asking a question.
  function tourWelcomeMaybe() {
    if (!state.token || tour || tourPrefs().status !== "new" || document.querySelector("dialog[open]")) return;
    tourWelcome();
  }
  function tourWelcome() {
    const t = tourPrefs();
    if (t.status === "new") { t.status = "skipped"; savePrefs(); }          // offered: a reload does not ask again
    const start = btn("Start guided tour", function () { d.close(); tourStart(); }, { cls: "primary block", icon: "arrow-right", id: "tour-start" });
    const roam = btn("Free roam", function () { d.close(); }, { cls: "block", id: "tour-roam" });
    const d = openDialog({ title: h("span", { class: "vh" }, "Welcome"), cls: "sw-dlg welcome", foot: false, body: [h("div", { class: "sw" },
      h("div", { class: "sw-hero s-info" }, h("span", { class: "sw-mark brandmark" }, icon("workspace")),
        h("h3", null, "Welcome to", h("br"), "Sovereign AI Workforce"), h("p", null, "Run and govern AI agents on your own DGX Spark.")),
      start, roam, h("p", { class: "sw-note" }, "Restart the tour anytime from Help."))] });
    focusLater(start);
    return d;
  }
  // The whole tour (resuming where it was left), one module, or the steps of one page.
  function tourStart(module, view) {
    if (tour || !state.token) return;
    const t = tourPrefs(), whole = !module && !view;
    const steps = tourSteps(view ? function (s) { return s.view === view && (!!s.nav || s.target === "#ov-new-run"); } : module ? function (s) { return s.m === module; } : null);
    if (!steps.length) return;
    closePopover(false); hideTip(); inspectorClose(false);
    const el = h("dialog", { class: "tour", "aria-labelledby": "tour-title", "aria-describedby": "tour-text" });
    const hole = h("div", { class: "tour-hole", "aria-hidden": "true" }), pop = h("div", { class: "tour-pop" });
    put(el, hole, pop);
    document.body.appendChild(el);
    tour = { steps: steps, i: whole && t.status === "paused" && t.at > 0 && t.at < steps.length ? t.at : 0, el: el, hole: hole, pop: pop, whole: whole, back: { view: state.view, arg: state.arg } };
    el.addEventListener("cancel", function (ev) { ev.preventDefault(); tourEnd("paused"); });       // Escape: leave, and remember where
    el.addEventListener("close", function () { if (tour && tour.el === el) tourEnd("paused"); });     // closed by anything else: the same
    el.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowRight") { ev.preventDefault(); tourGo(1); }
      else if (ev.key === "ArrowLeft") { ev.preventDefault(); tourGo(-1); }
    });
    el.showModal();
    if (whole) { t.status = "paused"; savePrefs(); }
    tourShow();
  }
  function tourTarget(step) {
    const el = step.nav ? navEls[step.nav] : step.target ? document.querySelector(step.target) : null;
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return r.width > 2 && r.height > 2 && r.bottom > 0 && r.top < window.innerHeight && r.right > 0 && r.left < window.innerWidth ? r : null;
  }
  function tourShow() {
    if (!tour) return;
    const step = tour.steps[tour.i], n = tour.steps.length, last = tour.i === n - 1;
    if (step.view && state.view !== step.view) go(step.view);
    const next = btn(last ? "Done" : "Next", function () { tourGo(1); }, { cls: "primary sm", id: "tour-next" });
    swap(tour.pop, [
      h("div", { class: "tour-kicker" }, h("span", null, tourModuleName(step.m)), h("span", { class: "num", "aria-label": "Step " + (tour.i + 1) + " of " + n }, (tour.i + 1) + " / " + n)),
      h("h3", { id: "tour-title" }, step.title), h("p", { id: "tour-text" }, step.text),
      h("div", { class: "tour-bar", "aria-hidden": "true" }, tour.steps.map(function (_, k) { return h("i", { class: k <= tour.i ? "on" : null }); })),
      h("div", { class: "tour-actions" },
        btn(last ? "Close" : "Skip tour", function () { tourEnd(last ? "done" : "skipped"); }, { cls: "ghost sm", id: "tour-skip" }),
        h("span", { class: "spacer" }),
        tour.i > 0 ? btn("Back", function () { tourGo(-1); }, { cls: "sm", id: "tour-back" }) : null, next)]);
    tour.pop.classList.add("moving");
    // the page that was opened needs a moment to draw before its parts can be pointed at
    const mine = tour, at = tour.i;
    setTimeout(function () { if (tour === mine && tour.i === at) { tourPlace(); next.focus({ preventScroll: true }); } }, 60);
    setTimeout(function () { if (tour === mine && tour.i === at) tourPlace(); }, 420);
  }
  function tourPlace() {
    if (!tour) return;
    const step = tour.steps[tour.i], r = tourTarget(step), pop = tour.pop, hole = tour.hole, vw = window.innerWidth, vh = window.innerHeight, gap = 14, pad = 6;
    pop.classList.remove("moving");
    const pw = pop.offsetWidth, ph = pop.offsetHeight;
    if (!r) {                            // nothing to point at (a narrow screen hides the sidebar): the note stands alone
      hole.style.cssText = "left:50%;top:50%;width:0;height:0";
      pop.style.left = Math.max(12, (vw - pw) / 2) + "px"; pop.style.top = Math.max(12, (vh - ph) / 2) + "px";
      return;
    }
    hole.style.cssText = "left:" + (r.left - pad) + "px;top:" + (r.top - pad) + "px;width:" + (r.width + 2 * pad) + "px;height:" + (r.height + 2 * pad) + "px";
    let side = step.nav ? "right" : step.side || "bottom";
    if (side === "right" && r.right + gap + pw > vw - 12) side = "bottom";
    if (side === "bottom" && r.bottom + gap + ph > vh - 12) side = r.top - gap - ph > 12 ? "top" : "right";
    let x, y;
    if (side === "right") { x = r.right + gap; y = r.top + r.height / 2 - Math.min(ph / 2, 56); }
    else if (side === "top") { x = r.left + r.width / 2 - pw / 2; y = r.top - gap - ph; }
    else { x = r.left + r.width / 2 - pw / 2; y = r.bottom + gap; }
    pop.style.left = Math.max(12, Math.min(vw - pw - 12, x)) + "px";
    pop.style.top = Math.max(12, Math.min(vh - ph - 12, y)) + "px";
  }
  function tourGo(delta) {
    if (!tour) return;
    const t = tourPrefs(), from = tour.steps[tour.i], to = tour.i + delta;
    if (to < 0) return;
    // a module counts as seen once its last step was passed
    if (delta > 0 && (to >= tour.steps.length || tour.steps[to].m !== from.m) && t.done.indexOf(from.m) < 0) { t.done.push(from.m); savePrefs(); }
    if (to >= tour.steps.length) { tourEnd("done"); return; }
    tour.i = to;
    if (tour.whole) { t.at = to; savePrefs(); }
    tourShow();
  }
  function tourEnd(how) {
    if (!tour) return;
    const t = tourPrefs(), mine = tour;
    tour = null;
    if (mine.whole) {
      t.status = how; t.at = how === "paused" ? mine.i : 0;
      if (how === "done") TOUR_MODULES.forEach(function (m) { if (t.done.indexOf(m[0]) < 0) t.done.push(m[0]); });
      savePrefs();
    }
    if (mine.el.open) mine.el.close();
    mine.el.remove();
    if (how === "done" && mine.whole) { go("overview"); notify("ok", "Tour finished. It stays under Help.", 5000); }
    focusLater(document.getElementById("btn-help") || els.main);
  }
  function helpItems() {
    const t = tourPrefs(), resume = t.status === "paused" && t.at > 0, here = tourSteps(function (s) { return s.view === state.view && !!s.nav; });
    return [
      { label: resume ? "Resume guided tour" : "Guided tour", icon: "play", hint: resume ? "step " + (t.at + 1) : t.status === "done" ? "done" : null, onSelect: function () { tourStart(); } },
      resume ? { label: "Start again", icon: "refresh", onSelect: function () { t.status = "skipped"; t.at = 0; savePrefs(); tourStart(); } } : null,
      here.length ? { label: "About this page", icon: "info", onSelect: function () { tourStart(null, state.view); } } : null,
      { sep: true }, { group: "Topics" }
    ].filter(Boolean).concat(TOUR_MODULES.map(function (m) {
      return { label: m[1], checked: t.done.indexOf(m[0]) >= 0, onSelect: function () { tourStart(m[0]); } };
    })).concat([{ sep: true }, { label: "Keyboard shortcuts", icon: "keyboard", hint: "?", onSelect: openShortcuts }]);
  }
  window.addEventListener("resize", function () { if (tour) tourPlace(); });
