  // ============================================================ Agent workspace
  // One run drawn as a workflow: router -> planner -> the agents that worked on each subtask ->
  // outcome. Every node, figure and edge comes from the run's audit events; nothing is simulated.
  // A node shows only its name, state, task and progress. Everything else is in the inspector.
  const WS = { NODE_W: 236, NODE_H: 112, GAP_X: 48, GAP_Y: 56, CHILD_W: 204, CHILD_H: 36, CHILD_GAP: 8, CHILD_TOP: 20, CHILD_INDENT: 24, PAD: 40, MIN: 0.3, MAX: 1.5, FIT_MIN: 0.78 };
  const WS_FILTERS = [
    { value: "all", label: "All" },
    { value: "live", label: "Running or queued", test: function (n) { return n.status === "running" || n.status === "queued" || n.status === "waiting" || n.status === "blocked" || n.status === "paused"; } },
    { value: "done", label: "Completed", test: function (n) { return n.status === "completed"; } },
    { value: "issues", label: "Issues", test: function (n) { return n.status === "failed" || n.status === "warning" || n.status === "cancelled" || n.badges.length > 0; }, tip: "Failed, cancelled, warnings, repairs and refused tool calls" }
  ];
  VIEWS.workspace = {
    build: function (root) {
      root.classList.add("fill");
      const W = ui.ws = { job: null, pinned: null, detail: null, error: null, run: null, nodes: [], k: 1, tx: 0, ty: 0, autoFit: true, expanded: new Set(), selected: null,
        filter: "all", query: "", mode: isNarrow() ? "list" : "graph", prompts: new Map(), jobsRunning: null, drawn: "" };
      W.headHost = h("div", { class: "ws-head" });
      W.composer = buildComposer();
      // the graph dims what does not match; the list has no room for that, so it leaves those rows out
      W.search = searchBox({ id: "ws-search", label: "Find a step", placeholder: "Find a step or tool",
        onInput: function (q) { W.query = q; if (W.mode === "graph") applyWsDim(); else { W.drawn = ""; renderWorkspace(); } } });
      W.search.input.addEventListener("keydown", function (ev) {
        if (ev.key !== "Enter") return;
        const hit = W.mode === "graph" ? W.world.querySelector(".ws-node:not(.dim) > .ws-node-main, .ws-child:not(.dim)") : W.listHost.querySelector("[data-rowbtn]");
        if (hit) { ev.preventDefault(); hit.focus(); }
      });
      W.filterHost = h("div");
      W.zoomLabel = h("span", { class: "ws-zoom num", "aria-live": "off" }, "100%");
      W.modeHost = h("div");
      W.graphTools = h("div", { class: "row tight" },
        iconBtn("unfold", "Expand all groups", function () { W.nodes.forEach(function (n) { if (n.children.length) W.expanded.add(n.id); }); W.drawn = ""; renderWorkspace(); }, { cls: "sm" }),
        iconBtn("fold", "Collapse all groups", function () { W.expanded.clear(); W.drawn = ""; renderWorkspace(); }, { cls: "sm" }),
        h("span", { class: "top-sep", "aria-hidden": "true" }),
        iconBtn("zoom-out", "Zoom out", function () { wsZoomBy(1 / 1.2); }, { cls: "sm", kbd: "−" }), W.zoomLabel,
        iconBtn("zoom-in", "Zoom in", function () { wsZoomBy(1.2); }, { cls: "sm", kbd: "+" }),
        iconBtn("fit", "Fit to view", function () { W.autoFit = true; wsFit(); }, { cls: "sm", kbd: "0" }));
      W.legend = infoPop("Legend", "How to read the graph", wsLegend);
      W.toolbar = h("div", { class: "ws-toolbar" }, W.filterHost, W.search, h("span", { class: "spacer" }), W.legend, W.modeHost, W.graphTools);
      W.edges = sv("svg", { class: "ws-edges", "aria-hidden": "true", focusable: "false" });
      W.world = h("div", { class: "ws-world" });
      W.note = h("div", { class: "ws-note" });
      W.canvas = h("div", { class: "ws-canvas", role: "group", "aria-label": "Workflow graph", tabindex: "-1" }, W.world, W.note);
      W.listHost = rowKeys(h("div", { class: "ws-list", hidden: true }));
      // The graph is the page. The composer lies over its lower edge, always in reach; the graph is fitted above it.
      W.ask = h("div", { class: "ws-ask", role: "status" });
      W.askTool = h("div", { class: "ws-ask", role: "status" });
      W.dock = h("div", { class: "ws-dock" }, W.askTool, W.ask, W.composer.el);
      W.stage = h("div", { class: "ws-stage" }, W.canvas, W.listHost, W.dock);
      put(root, W.headHost, W.toolbar, W.stage);
      wsBindCanvas();
      // fitted again whenever the room for it changes: the window, the sidebar, a composer that grows with its text
      if (window.ResizeObserver) {
        const watch = new ResizeObserver(function () {
          const tall = W.dock.offsetHeight, size = tall + "|" + W.canvas.clientWidth + "|" + W.canvas.clientHeight;
          if (!tall || size === W.sized) return;
          W.sized = size;
          document.documentElement.style.setProperty("--dock-h", tall + "px");
          if (W.autoFit) wsFit();
        });
        watch.observe(W.dock); watch.observe(W.canvas);
      }
    },
    enter: function (arg) {
      const W = ui.ws;
      W.pinned = arg || null;
      renderWorkspace();
      loadWorkspace();
    },
    leave: function () { clearTimeout(jobTimer); jobTimer = null; },
    reload: function () { const W = ui.ws; if (W.detail && !jobActive(W.detail)) W.detail = null; loadWorkspace(); },
    crumbs: function () { const W = ui.ws; return W && W.job ? [code(W.job)] : []; },
    onSystem: function () {
      const W = ui.ws, s = state.system || {};
      if (s.jobs_running !== W.jobsRunning) { W.jobsRunning = s.jobs_running; if (!jobTimer) loadWorkspace(); }
    },
    onVisible: function () { loadWorkspace(); },
    onResize: function () {
      const W = ui.ws;
      if (!W) return;
      const cols = wsCols();
      if (cols !== W.cols) { W.cols = cols; W.drawn = ""; W.autoFit = true; renderWorkspace(); }
      else if (W.autoFit) wsFit();
    }
  };
  async function loadWorkspace() {
    clearTimeout(jobTimer); jobTimer = null;
    const W = ui.ws;
    if (!W) return;
    const seq = ++seqs.ws;
    await fetchJobList();
    if (seq !== seqs.ws || state.view !== "workspace" || !state.token) return;
    const list = state.jobs.list || [];
    let id = W.pinned;
    if (!id) { const live = list.find(jobActive); id = live ? live.id : (list.length ? list[0].id : null); }
    if (id !== W.job) {
      W.job = id; W.detail = null; W.error = null; W.run = null; W.autoFit = true; W.selected = null; W.expanded.clear(); W.drawn = "";
      inspectorClose(false);
      renderWorkspace();
      renderCrumbs();
    }
    // A finished run is fetched once, unless the list says it has moved on since (a review was
    // decided, for example): then the copy held here is out of date.
    const row = list.find(function (j) { return j.id === id; });
    const moved = !!W.detail && W.detail.id === id && !!row && row.status !== W.detail.status;
    if (id && (!W.detail || W.detail.id !== id || jobActive(W.detail) || moved)) {
      const wasActive = jobActive(W.detail);
      try {
        const job = await api("/api/jobs/" + encodeURIComponent(id));
        if (seq !== seqs.ws || W.job !== id) return;
        W.detail = job; W.error = null;
        // a quick run can be over before it was seen working: the one just asked for here counts as watched
        if ((wasActive || W.asked === id) && !jobActive(job)) { W.ended = id; refreshSystem(); }
      } catch (err) {
        if (isAuth(err) || seq !== seqs.ws) return;
        W.error = errText(err);
      }
    }
    renderWorkspace();
    deskWatch(W.detail, W.run, W.ask);
    abilityWatch(W.detail, W.askTool);
    if (W.ended && W.ended === W.job && W.detail) wsAnnounce(W.detail);
    if (state.token && !document.hidden && state.view === "workspace" && (jobActive(W.detail) || list.some(jobActive))) {
      jobTimer = setTimeout(function () { jobTimer = null; loadWorkspace(); }, JOB_POLL_MS);
    }
  }

  // A run ended while it was being watched: its Outcome node is selected and the result opens beside the graph, so
  // nobody has to know where to look. Two readers are not interrupted: one with another step open gets a notice with
  // "Open" instead, and one who is writing the next request keeps the cursor. A run they cancelled needs no result.
  function wsAnnounce(job) {
    const W = ui.ws, node = document.getElementById("ws-n-outcome"), here = "stage:" + job.id + ":";
    W.ended = null; W.asked = null;
    const fitted = W.autoFit;
    if (node && W.mode === "graph") { wsReveal(node.parentElement); W.autoFit = fitted; }
    const elsewhere = insp.cfg && insp.cfg.key !== here + "outcome";
    if (!elsewhere && !topDialog() && job.status !== "cancelled") {
      const writing = W.composer.el.contains(document.activeElement);
      openStageInspector(job, W.run, "outcome", "ws", "answer", writing);
      if (writing) wsRevealSelected();
      return;
    }
    notify(job.status === "failed" ? "error" : "ok", job.status === "failed" ? "The run failed." : runAnswer(job) ? "The result is ready." : "The run ended: " + statusOf("job", job.status).label.toLowerCase() + ".", null,
      { label: "Open", onClick: function () { if (ui.ws.run && ui.ws.detail && ui.ws.detail.id === job.id && state.view === "workspace") openStageInspector(ui.ws.detail, ui.ws.run, "outcome", "ws"); else openJob(job.id); } });
  }

  // ---- graph model: what each node shows
  function wsBuildNodes(job, run) {
    const nodes = [], budgets = job.budgets && typeof job.budgets === "object" ? job.budgets : {}, r = job.result || {};
    const rt = run.routing ? run.routing.payload : null;
    nodes.push({ id: "router", kind: "router", title: "Router", sub: "model selection", icon: ROLE_ICON.router, status: run.router.status,
      summary: rt ? "Chose " + shortModel(rt.model_id) + (isNum(rt.score) ? " · score " + fnum(rt.score, 3) : "") : (run.router.error ? compact(run.router.error, 110) : run.router.status === "running" ? "Selecting an approved model" : "Waiting to start"),
      facts: rt ? [rt.switch_required ? "model switch required" : "no model switch", rt.category ? String(rt.category) : null].filter(Boolean) : [], badges: [], children: [], search: [rt ? rt.model_id : "", rt ? rt.explanation : ""] });
    run.stages.forEach(function (s) {
      const badges = [], kids = [];
      const repairs = s.calls.filter(function (c) { return c.repair; }).length;
      if (((s.info && s.info.repaired) || repairs) && !s.fix) badges.push({ kind: "warn", text: "repaired", tip: "A deterministic check found a problem and the agent was asked to correct its work once." });
      if (s.denials) badges.push({ kind: "warn", text: s.denials + " refused", tip: plural(s.denials, "tool call") + " refused by the policy gate before running." });
      if (s.flags.length) badges.push({ kind: "warn", text: plural(s.flags.length, "flag"), tip: "The scanner flagged instructions inside a document that was read. The content is treated as data." });
      if (s.fix) badges.push({ kind: "info", text: "correction " + s.fix.round, tip: "Self-correction, round " + s.fix.round + ": a check found problems and the work was sent back." });
      if (s.info && s.info.findings > 0) badges.push({ kind: "warn", text: plural(s.info.findings, "finding"), tip: "The verifier listed discrepancies. With correction rounds left, they were sent back to be corrected." });
      if (s.info && s.info.kept === false) badges.push({ kind: "warn", text: "not kept", tip: "The corrected version was no better than what was there, so the earlier one was kept." });
      if (s.key === "memory" && s.info) {
        if (s.info.saved > 0) badges.push({ kind: "ok", text: plural(s.info.saved, "note") + " saved", tip: "Saved in the agent memory of this Spark for later runs." });
        if (s.info.held_back > 0) badges.push({ kind: "warn", text: s.info.held_back + " held back", tip: "The text reads like an instruction, or carries a link or an address. No run is given it until a person has released it." });
      }
      const desk = deskSteps(s), notDone = desk.filter(function (p) { return !p.ok; }).length;
      if (desk.length) kids.push({ id: s.key + "/desktop", kind: "tool", icon: "monitor", title: "Desktop", tab: "screen", meta: plural(desk.length, "step") + (notDone ? " · " + notDone + " not done" : ""), status: notDone ? "warning" : "completed" });
      Object.keys(s.tools).forEach(function (name) {
        if (desk.length && DESK_TOOLS.indexOf(name) >= 0) return;             // the desktop is one thing to a reader, not nine tools
        const t = s.tools[name];
        kids.push({ id: s.key + "/tool/" + name, kind: "tool", icon: name === "run_python" ? "terminal" : name === "query_table" ? "database" : name === "write_artifact" ? "download" : name === "search_documents" ? "search" : name === "view_document" ? "eye" : "file", title: name, tab: "tools",
          meta: "×" + (t.calls + t.refused) + (t.refused ? " · " + t.refused + " refused" : "") + (t.failed ? " · " + t.failed + " failed" : ""), status: t.refused || t.failed ? "warning" : "completed" });
      });
      s.checks.forEach(function (c, i) {
        const p = c.payload || {}, issues = (Array.isArray(p.issues) ? p.issues.length : 0) + (Array.isArray(p.differences) ? p.differences.length : 0);
        kids.push({ id: s.key + "/check/" + i, kind: "check", icon: "approvals", title: own(CHECK_LABEL, c.actor) || human(c.actor), tab: "output",
          meta: c.actor === "orchestrator" ? (p.passed ? "passed" : "did not pass") : (issues ? plural(issues, "finding") : "no findings"),
          status: c.actor === "orchestrator" ? (p.passed ? "completed" : "warning") : (issues ? "warning" : "completed") });
      });
      if (s.flags.length) kids.push({ id: s.key + "/flags", kind: "flag", icon: "shield", title: "Injection scanner", tab: "output", meta: plural(s.flags.length, "flag"), status: "warning" });
      s.structured.forEach(function (x, i) {
        kids.push({ id: s.key + "/structured/" + i, kind: "structured", icon: "braces", title: "Structured answer", tab: "output", meta: x.valid ? "valid" : "invalid", status: x.valid ? "completed" : "warning" });
      });
      let summary = s.description;
      if (s.key === "plan") {
        summary = run.plan ? (run.plan.accepted ? "Plan accepted by policy" + (run.plan.subtasks ? " · " + plural(run.plan.subtasks.length, "subtask") : "") : "Plan rejected by policy; the default plan is used")
          : (s.status === "running" ? "Breaking the objective into bounded subtasks" : s.error ? compact(s.error, 110) : "Plans the subtasks");
      }
      if (s.key === "documents") {
        const rd = s.reading || {}, sum = rd.summary, problem = (sum && sum.problem) || rd.error || null, going = s.status === "running";
        // A problem while reading does not end the reading: what could be read was read. Only a run that
        // ended without the reader's summary did not get its documents.
        summary = sum ? plural(sum.documents || 0, "document") + " read" + (sum.pictures_read ? " · " + plural(sum.pictures_read, "picture") + " read by the model" : "") + (sum.not_readable ? " · " + sum.not_readable + " not readable" : "")
          : (problem || s.error) && !going ? "The documents could not be read: " + compact(s.error || problem, 100)
          : isNum(rd.pictures) ? "Reading pictures: " + rd.pictures + " of " + rd.picturesOf
          : isNum(rd.read) ? "Reading the documents: " + rd.read + " of " + rd.of : "Reads every document before the plan is made";
        if (problem && (sum || going)) badges.push({ kind: "warn", text: "a problem while reading", tip: compact(String(problem), 300) });
        if (sum && sum.pictures_failed > 0) badges.push({ kind: "warn", text: plural(sum.pictures_failed, "picture") + " not read", tip: "The model or the OCR engine could not read these pages. The tools say so when an agent asks for one, and try again." });
        if (sum && sum.not_readable) badges.push({ kind: "warn", text: sum.not_readable + " not readable", tip: "These files are kept and listed for the agents, but no parser here could read them." });
        if (sum && sum.pictures_left_for_later) badges.push({ kind: "info", text: sum.pictures_left_for_later + " pictures later", tip: "Pages that are pictures are read up to a limit when a run starts; the rest are read when an agent asks for them." });
      }
      const facts = stageFacts(s);
      if (s.status === "running" && s.start !== null) facts.push("running for " + duration(Math.max(0, (Date.now() - s.start) / 1000)));
      nodes.push({ id: s.key, kind: "agent", stage: s, title: stageTitle(s), sub: stageSub(s), icon: own(ROLE_ICON, s.role) || "bot", status: s.status, summary: summary || (s.error ? compact(s.error, 110) : ""),
        facts: facts, badges: badges, children: kids, search: [s.description, s.role, s.type].concat(Object.keys(s.tools)) });
    });
    const v = r.verification, arts = Array.isArray(r.artifacts) ? r.artifacts.length : 0, said = runAnswer(job), t = job.timing || {}, x = execOf(job);
    const review = job.status === "awaiting_review";
    nodes.push({ id: "outcome", kind: "outcome", result: !!said && !jobActive(job), title: review ? "Human review" : "Outcome", sub: budgets.require_review ? "held for review" : said ? "select to read it all" : "result", icon: review ? "user" : ROLE_ICON.outcome, status: run.outcome.status,
      summary: jobActive(job) ? (run.outcome.status === "running" ? "Writing the result" : "Written when the run finishes") : job.error ? compact(job.error, 110) : said ? answerLine(said)
        : statusOf("job", job.status).label + (v && typeof v === "object" ? (v.passed ? " · verification passed" : " · verification did not pass") : ""),
      facts: jobActive(job) ? [] : [x && x.path ? execLabel(x.path) : null, isNum(t.active_s) ? duration(t.active_s) : null, arts ? plural(arts, "file") : null].filter(Boolean), badges: [], children: outcomeParts(job), search: [job.status, said || ""] });
    return nodes;
  }
  // The pipeline is laid out in rows that wrap, so nodes stay readable at 100% instead of shrinking
  // to fit one long line. The number of columns depends on the width of the work area, not on
  // whether the inspector is open, so selecting a node never rearranges the graph.
  function wsCols() {
    const width = els.work.clientWidth || window.innerWidth;
    return Math.max(1, Math.min(8, Math.floor((width - WS.PAD * 2 + WS.GAP_X) / (WS.NODE_W + WS.GAP_X))));
  }
  function wsLayout(nodes, expanded, cols) {
    let y = 0, maxX = WS.NODE_W, rowBottom = 0;
    nodes.forEach(function (n, i) {
      const col = i % cols;
      if (col === 0 && i > 0) y = rowBottom + WS.GAP_Y;
      if (col === 0) rowBottom = y + WS.NODE_H;
      n.col = col; n.row = Math.floor(i / cols);
      n.x = col * (WS.NODE_W + WS.GAP_X); n.y = y; n.w = WS.NODE_W; n.h = WS.NODE_H;
      n.open = n.children.length > 0 && expanded.has(n.id);
      if (n.open) {
        n.children.forEach(function (c, j) {
          c.x = n.x + WS.CHILD_INDENT; c.y = n.y + WS.NODE_H + WS.CHILD_TOP + j * (WS.CHILD_H + WS.CHILD_GAP); c.w = WS.CHILD_W; c.h = WS.CHILD_H;
          rowBottom = Math.max(rowBottom, c.y + c.h);
        });
      }
      maxX = Math.max(maxX, n.x + n.w);
    });
    // every node of a row needs to know where the row ends, for the connector that wraps to the next row
    let bottom = 0;
    for (let i = nodes.length - 1; i >= 0; i--) {
      const n = nodes[i];
      if (i === nodes.length - 1 || nodes[i + 1].row !== n.row) bottom = n.y + n.h;
      if (n.open) n.children.forEach(function (c) { bottom = Math.max(bottom, c.y + c.h); });
      n.rowBottom = bottom;
    }
    nodes.forEach(function (n) { const peers = nodes.filter(function (m) { return m.row === n.row; }); n.rowBottom = Math.max.apply(null, peers.map(function (m) { return m.rowBottom; })); });
    return { w: maxX, h: nodes.length ? nodes[nodes.length - 1].rowBottom : WS.NODE_H };
  }

  // ---- drawing
  function renderWorkspace() {
    const W = ui.ws;
    if (!W) return;
    renderWsHead();
    W.composer.refresh();
    const job = W.detail && W.detail.id === W.job ? W.detail : null;
    const graph = W.mode === "graph";
    W.canvas.hidden = !graph; W.listHost.hidden = graph; W.graphTools.hidden = !graph; W.legend.hidden = !graph;
    if (W.modeShown !== W.mode) {
      W.modeShown = W.mode;
      keepFocus(function () {
        swap(W.modeHost, [segmented({ label: "Layout", value: W.mode, options: [{ value: "graph", label: "Graph", icon: "workspace" }, { value: "list", label: "List", icon: "list" }],
          onChange: function (v) { W.mode = v; W.drawn = ""; renderWorkspace(); if (v === "graph") wsFit(); } })]);
      });
    }
    if (!job) {
      W.run = null; W.nodes = []; W.drawn = "";
      W.world.replaceChildren(); W.listHost.replaceChildren();
      const list = state.jobs.list;
      // built once per place it is shown: a copied node would lose its buttons' handlers
      const message = function () {
        if (W.error) return errorBox("Could not load this run: " + W.error, loadWorkspace);
        if (W.job || !list) return h("div", { class: "ws-center" }, loading(W.job ? "Loading run " + W.job + "…" : "Loading runs…"));
        return h("div", { class: "ws-center" }, emptyState({ icon: "workspace", title: "What would you like to accomplish?",
          text: "Ask below. The agents' work is drawn here as it happens." }));
      };
      W.note.replaceChildren(message());
      W.note.hidden = false;
      if (!graph) W.listHost.replaceChildren(message());
      W.filterHost.removeAttribute("data-sig");
      swap(W.filterHost, []);
      return;
    }
    W.note.hidden = true; W.note.replaceChildren();
    W.run = deriveRun(job);
    W.nodes = wsBuildNodes(job, W.run);
    const counts = WS_FILTERS.map(function (f) { return f.test ? W.nodes.filter(f.test).length : undefined; });
    swapIfChanged(W.filterHost, counts.join(","), function () {
      return [segmented({ label: "Filter steps by state", value: W.filter,
        options: WS_FILTERS.map(function (f, i) { return { value: f.value, label: f.label, tip: f.tip, count: counts[i] }; }),
        onChange: function (v) { W.filter = v; applyWsDim(); if (ui.ws.mode !== "graph") { W.drawn = ""; renderWorkspace(); } } })];
    });
    if (W.filterHost.firstChild && W.filterHost.firstChild.set) W.filterHost.firstChild.set(W.filter);
    const sig = W.mode + "|" + W.nodes.map(function (n) { return [n.id, n.status, n.summary, n.facts.join(","), n.badges.length, n.children.map(function (c) { return c.id + c.meta; }).join(","), W.expanded.has(n.id) ? 1 : 0].join("~"); }).join("|");
    if (sig !== W.drawn) {
      const structure = W.nodes.map(function (n) { return n.id + (W.expanded.has(n.id) ? "+" + n.children.length : ""); }).join("|");
      const grew = structure !== W.structure;
      W.structure = structure; W.drawn = sig;
      if (graph) { drawWsGraph(job); if (grew && W.autoFit) wsFit(); else wsApply(); }
      else drawWsList(job);
    }
    applyWsDim();
    if (W.selected) refreshStageInspector(job, W.run, "ws");
  }
  function renderWsHead() {
    const W = ui.ws, job = W.detail && W.detail.id === W.job ? W.detail : null, list = state.jobs.list || [];
    const sig = [W.job, W.pinned, job ? job.status : "", job ? (job.cancel_requested ? 1 : 0) : "", job ? job.finished_at || "" : "", list.length, list.length ? list[0].id : ""].join("|");
    if (sig === W.headSig) return;
    W.headSig = sig;
    const picker = h("button", { type: "button", class: "btn ws-picker", id: "ws-picker", "aria-haspopup": "menu", "aria-expanded": "false", "aria-label": "Choose a run" + (W.job ? ", showing " + wsRunName(job || { id: W.job }) : ""), "data-tip": W.job || null },
      icon("runs"), h("span", { class: "trunc" }, W.job ? wsRunName(job || list.find(function (j) { return j.id === W.job; }) || { id: W.job }) : "No run"), icon("chev-down", "sm"));
    picker.addEventListener("click", function () {
      openHistory(picker, { label: "Choose a run", placeholder: "Search runs", empty: "No runs yet.",
        top: [{ label: "Follow the latest run", icon: "st-running", checked: !W.pinned, tip: "Shows the run that is in progress, or the most recent one when nothing is running.", onSelect: function () { go("workspace"); } }],
        items: (state.jobs.list || []).map(function (j) {
          const s = statusOf("job", j.status);
          return { id: j.id, title: wsRunName(j), at: j.created_at, tip: j.id + "\n" + s.label, on: W.job === j.id, state: j.status === "completed" ? null : st(s.kind, s.label), onPick: function () { go("workspace", j.id); },
            keep: keepRun(j), onDelete: canDeleteRuns() ? function () { deleteRuns([j], function () { if (W.job === j.id) { W.job = null; W.detail = null; W.drawn = ""; go("workspace"); } loadWorkspace(); }); } : null };
        }) });
    });
    const active = jobActive(job);
    let context = null;
    if (job) {
      context = active ? h("span", { class: "ws-context", "data-tip": "Checked every 3 seconds." }, "Live")
        : h("span", { class: "ws-context", "data-tip": W.pinned ? null : "No run is in progress. This is the latest one." }, W.pinned ? "Finished " : "Latest · finished ", timeEl(job.finished_at || job.created_at, true));
    }
    swap(W.headHost, [
      h("div", { class: "page-title" }, h("h1", { tabindex: "-1" }, "Agent workspace"),
        hint("A run drawn as a workflow. Drag to pan, " + MOD + " + scroll or pinch to zoom, and select a node to inspect it. Every node comes from the run's audit events.", "Agent workspace")),
      picker, job ? statusBadge("job", job.status) : null, context,
      h("span", { class: "spacer" }),
      job && active && !job.cancel_requested ? btn("Cancel run…", function () { confirmCancel(job); }, { cls: "danger", id: "ws-cancel" }) : null,
      job ? btn("Run details", function () { openJob(job.id); }, { icon: "open", id: "ws-details" }) : null]);
  }
  function wsRunName(j) { return j.objective ? compact(String(j.objective).replace(/\s+/g, " "), 160) : j.example ? "Example: " + String(j.example) : String(j.id); }
  function wsNodeLabel(n) {
    return [n.title, n.result ? n.summary : null, n.sub, statusOf("node", n.status).label].concat(n.facts).concat(n.badges.map(function (b) { return b.text; })).filter(Boolean).join(", ");
  }
  function drawWsGraph(job) {
    const W = ui.ws, bounds = wsLayout(W.nodes, W.expanded, W.cols || (W.cols = wsCols()));
    W.bounds = bounds;
    const els2 = [], paths = [];
    const edge = function (d, cls) { paths.push(sv("path", { d: d, class: "ws-edge" + (cls ? " " + cls : "") })); };
    W.nodes.forEach(function (n, i) {
      const stn = statusOf("node", n.status);
      const node = h("div", { class: "ws-node s-" + stn.kind + (W.selected === n.id ? " selected" : "") + (n.kind !== "agent" ? " frame" : "") + (n.result ? " result" : ""), "data-node": n.id });
      node.style.left = n.x + "px"; node.style.top = n.y + "px"; node.style.width = n.w + "px"; node.style.height = n.h + "px";
      const open = function () { openStageInspector(job, W.run, n.id, "ws"); };
      const main = h("button", { type: "button", class: "ws-node-main", id: "ws-n-" + idOf(n.id), "aria-label": wsNodeLabel(n), "aria-pressed": W.selected === n.id ? "true" : "false", onclick: open },
        h("span", { class: "ws-node-top" }, h("span", { class: "ws-node-icon" }, icon(n.icon)),
          h("span", { class: "ws-node-name" }, h("span", { class: "ws-node-title trunc" }, n.title), h("span", { class: "ws-node-sub trunc" }, n.sub)),
          // a finished step is the usual case: its mark alone says so; any other state is named
          h("span", { class: "ws-node-state", "data-tip": stn.label }, st(stn.kind, n.status === "completed" ? "" : n.status === "warning" ? "Warnings" : stn.label))),
        h("span", { class: "ws-node-task clamp-2" }, n.summary || ""));
      const bottom = h("div", { class: "ws-node-bottom", onclick: function (ev) { if (!ev.target.closest("button")) open(); } },
        h("span", { class: "ws-node-facts trunc", "data-tip": n.facts.join(" · ") || null }, n.badges.length > 1 ? "" : n.badges.length ? (n.facts[0] || "") : n.facts.join(" · ")),
        n.badges.map(function (b) { return h("span", { class: "ws-flag", "data-tip": b.tip }, icon("st-warn", "sm"), b.text); }));
      if (n.children.length) {
        bottom.appendChild(h("button", { type: "button", class: "ws-toggle", id: "ws-t-" + idOf(n.id), "aria-expanded": n.open ? "true" : "false",
          "aria-label": (n.open ? "Collapse " : "Expand ") + n.title + ": " + (n.children.length === 1 ? "1 tool or check" : n.children.length + (n.kind === "outcome" ? " checks, sources and files" : " tools and checks")), "data-tip": (n.open ? "Hide " : "Show ") + (n.kind === "outcome" ? "checks, sources and files" : "tools and checks"),
          onclick: function () { if (n.open) W.expanded.delete(n.id); else W.expanded.add(n.id); W.drawn = ""; renderWorkspace(); focusLater(document.getElementById("ws-t-" + idOf(n.id))); } },
          String(n.children.length), icon(n.open ? "chev-up" : "chev-down", "sm")));
      }
      put(node, main, bottom);
      els2.push(node);
      const next = W.nodes[i + 1];
      if (next) {
        const y = n.y + 40, x1 = n.x + n.w, x2 = next.x, y2 = next.y + 40;
        const cls = next.status === "running" ? "live" : (next.status === "queued" || next.status === "skipped") ? "pending" : next.status === "failed" ? "fail" : "";
        const head = "M" + (x2 - 11) + " " + (y2 - 4) + "L" + (x2 - 5) + " " + y2 + "L" + (x2 - 11) + " " + (y2 + 4);
        if (next.row === n.row) edge("M" + (x1 + 4) + " " + y + "H" + (x2 - 6) + head, cls);
        else {
          // wrap to the next row: out to the right, down between the rows, back to the left edge
          const r = 8, xr = x1 + 20, xl = x2 - 22, ym = n.rowBottom + WS.GAP_Y / 2;
          edge("M" + (x1 + 4) + " " + y + "H" + (xr - r) + "Q" + xr + " " + y + " " + xr + " " + (y + r) + "V" + (ym - r) + "Q" + xr + " " + ym + " " + (xr - r) + " " + ym
            + "H" + (xl + r) + "Q" + xl + " " + ym + " " + xl + " " + (ym + r) + "V" + (y2 - r) + "Q" + xl + " " + y2 + " " + (xl + r) + " " + y2 + "H" + (x2 - 6) + head, cls);
        }
      }
      if (n.open) {
        const px = n.x + 12;
        n.children.forEach(function (c) {
          const cs = statusOf("node", c.status), cy = c.y + c.h / 2;
          edge("M" + px + " " + (n.y + n.h) + "V" + (cy - 6) + "Q" + px + " " + cy + " " + (px + 6) + " " + cy + "H" + (c.x - 3), "delegate");
          const child = h("button", { type: "button", class: "ws-child k-" + c.kind + " s-" + cs.kind, id: "ws-n-" + idOf(c.id), "data-node": c.id, "data-parent": n.id, "aria-label": c.title + ", " + c.meta + ", part of " + n.title,
            onclick: function () { if (c.file) showResultFile(job, c.file); openStageInspector(job, W.run, n.id, "ws", c.tab); } },
            icon(c.icon, "sm"), h("span", { class: "ws-child-title trunc" }, c.title), h("span", { class: "ws-child-meta" }, c.meta), c.status === "warning" ? icon("st-warn", "sm ws-child-warn") : null);
          child.style.left = c.x + "px"; child.style.top = c.y + "px"; child.style.width = c.w + "px"; child.style.height = c.h + "px";
          els2.push(child);
        });
      }
    });
    W.edges.replaceChildren.apply(W.edges, paths);
    W.edges.setAttribute("width", bounds.w); W.edges.setAttribute("height", bounds.h);
    W.edges.setAttribute("viewBox", "0 0 " + bounds.w + " " + bounds.h);
    W.world.style.width = bounds.w + "px"; W.world.style.height = bounds.h + "px";
    swap(W.world, [W.edges].concat(els2));
    W.canvas.setAttribute("aria-label", "Workflow graph of run " + job.id + ": " + plural(W.nodes.length, "step"));
  }
  // The same content as rows: the layout for small screens and for anyone who prefers a list to a canvas.
  function drawWsList(job) {
    const W = ui.ws, rows = [], hit = wsHits();
    W.nodes.forEach(function (n) {
      if (!hit[n.id]) return;
      const stn = statusOf("node", n.status);
      const open = function () { openStageInspector(job, W.run, n.id, "ws"); };
      rows.push({ selected: W.selected === n.id, onClick: open, cells: [
        h("div", { class: "cell-main" }, h("button", { type: "button", class: "rowbtn", "data-rowbtn": "", id: "ws-l-" + idOf(n.id), onclick: open }, n.title), h("span", { class: "cell-sub" }, n.sub)),
        st(stn.kind, stn.label),
        h("div", { class: "stack" }, h("span", { class: "clamp-2" }, n.summary || ""), n.badges.length ? h("span", { class: "row tight" }, n.badges.map(function (b) { return st(b.kind, b.text, b.tip); })) : null),
        n.facts.join(" · ") || null,
        n.children.length ? h("span", { class: "xs muted" }, n.children.map(function (c) { return c.title + " " + c.meta; }).join(" · ")) : null] });
    });
    swap(W.listHost, [rows.length ? table({ caption: "Steps of run " + job.id, key: "ws-list",
      cols: [{ label: "Step", head: true, cls: "nowrap" }, { label: "State", cls: "nowrap" }, { label: "Task", cls: "text" }, { label: "Progress", cls: "nowrap" }, { label: "Tools and checks", cls: "text" }], rows: rows })
      : h("div", { class: "card" }, emptyState({ icon: "filter", title: W.query ? "No step matches “" + W.query + "”" : "No step matches this filter",
        text: W.query ? "The search looks at step names, tasks, roles and tool names" + (W.filter !== "all" ? ", within the chosen filter." : ".") : "" }))]);
  }
  // Which steps (and which of their tools and checks) pass the state filter and the search. Ids hold
  // names from the run, so the map has no prototype.
  function wsHits() {
    const W = ui.ws, hit = Object.create(null);
    const test = (WS_FILTERS.find(function (f) { return f.value === W.filter; }) || {}).test;
    W.nodes.forEach(function (n) {
      const okFilter = !test || test(n);
      const okQuery = matches(W.query, [n.title, n.sub, n.summary].concat(n.search || []));
      hit[n.id] = okFilter && okQuery;
      n.children.forEach(function (c) { hit[c.id] = okFilter && matches(W.query, [c.title, c.meta, n.title]); if (hit[c.id] && W.query) hit[n.id] = hit[n.id] || okFilter; });
    });
    return hit;
  }
  function applyWsDim() {
    const W = ui.ws;
    if (!W || !W.nodes) return;
    const hit = wsHits();
    W.world.querySelectorAll("[data-node]").forEach(function (el) { el.classList.toggle("dim", !hit[el.getAttribute("data-node")]); });
  }
  function wsLegend() {
    const rowOf = function (kind, label, text) { return h("li", null, st(kind, label), h("span", { class: "xs muted" }, text)); };
    return [
      h("p", null, "Left to right is the order of work. A node is one agent on one subtask."),
      h("ul", { class: "ws-legend plain" },
        rowOf("run", "Running", "working now"), rowOf("queue", "Queued", "planned, not started"), rowOf("ok", "Completed", "finished without findings"),
        rowOf("warn", "Completed with warnings", "a check found something"), rowOf("wait", "Waiting", "needs a human decision"), rowOf("bad", "Failed", "the run stopped here"),
        rowOf("neutral", "Not run / Cancelled", "never started or stopped by the operator")),
      h("ul", { class: "ws-legend plain" },
        h("li", null, h("span", { class: "ws-key solid" }), h("span", { class: "xs" }, "Sequence: the next step depends on this one")),
        h("li", null, h("span", { class: "ws-key dashed" }), h("span", { class: "xs" }, "Delegation: a tool the agent called, or a check of its work"))),
      h("p", { class: "xs muted" }, "A refused tool call is a count on the node. A run held for review waits at the last node.")];
  }

  // ---- pan and zoom
  function wsApply() {
    const W = ui.ws;
    W.world.style.transform = "translate(" + Math.round(W.tx) + "px," + Math.round(W.ty) + "px) scale(" + W.k.toFixed(4) + ")";
    W.canvas.style.backgroundSize = (22 * W.k) + "px " + (22 * W.k) + "px";
    W.canvas.style.backgroundPosition = Math.round(W.tx) + "px " + Math.round(W.ty) + "px";
    W.zoomLabel.textContent = Math.round(W.k * 100) + "%";
  }
  function wsFit() {
    const W = ui.ws;
    if (!W || !W.bounds || W.canvas.hidden) return;
    const cw = W.canvas.clientWidth, ch = W.canvas.clientHeight - (W.dock.offsetHeight || 0);      // what the composer leaves free
    if (!cw || ch <= 0) return;
    // readable first: the automatic fit never goes below FIT_MIN; a taller graph is panned or scrolled instead
    W.k = Math.max(WS.FIT_MIN, Math.min(1, (cw - WS.PAD * 2) / W.bounds.w, (ch - WS.PAD * 1.5) / W.bounds.h));
    W.tx = Math.max(WS.PAD * 0.6, (cw - W.bounds.w * W.k) / 2);
    W.ty = Math.max(32, (ch - W.bounds.h * W.k) * 0.4);
    wsApply();
  }
  function wsZoomAt(cx, cy, factor) {
    const W = ui.ws, k2 = Math.max(WS.MIN, Math.min(WS.MAX, W.k * factor));
    W.tx = cx - (cx - W.tx) * (k2 / W.k);
    W.ty = cy - (cy - W.ty) * (k2 / W.k);
    W.k = k2; W.autoFit = false;
    wsApply();
  }
  function wsZoomBy(factor) { const W = ui.ws; wsZoomAt(W.canvas.clientWidth / 2, (W.canvas.clientHeight - W.dock.offsetHeight) / 2, factor); }
  // Bring a focused node into view (keyboard users move through nodes without dragging the canvas).
  function wsReveal(el) {
    const W = ui.ws, c = W.canvas.getBoundingClientRect(), r = el.getBoundingClientRect(), m = 24, floor = c.bottom - W.dock.offsetHeight;
    let dx = 0, dy = 0;
    if (r.left < c.left + m) dx = c.left + m - r.left; else if (r.right > c.right - m) dx = c.right - m - r.right;
    if (r.top < c.top + m) dy = c.top + m - r.top; else if (r.bottom > floor - m) dy = floor - m - r.bottom;
    if (dx || dy) { W.tx += dx; W.ty += dy; W.autoFit = false; wsApply(); }
  }
  function wsBindCanvas() {
    const W = ui.ws, canvas = W.canvas;
    let drag = null;
    canvas.addEventListener("pointerdown", function (ev) {
      if (ev.button !== 0 || ev.target.closest("button, a, input")) return;
      drag = { x: ev.clientX, y: ev.clientY, tx: W.tx, ty: W.ty, id: ev.pointerId };
      try { canvas.setPointerCapture(ev.pointerId); } catch (_) { /* older engines */ }
      canvas.classList.add("panning");
    });
    canvas.addEventListener("pointermove", function (ev) {
      if (!drag || ev.pointerId !== drag.id) return;
      W.tx = drag.tx + ev.clientX - drag.x; W.ty = drag.ty + ev.clientY - drag.y; W.autoFit = false;
      wsApply();
    });
    const end = function (ev) { if (drag && ev.pointerId === drag.id) { drag = null; canvas.classList.remove("panning"); } };
    canvas.addEventListener("pointerup", end);
    canvas.addEventListener("pointercancel", end);
    canvas.addEventListener("wheel", function (ev) {
      if (W.note && !W.note.hidden) return;
      ev.preventDefault();
      const r = canvas.getBoundingClientRect();
      if (ev.ctrlKey || ev.metaKey) wsZoomAt(ev.clientX - r.left, ev.clientY - r.top, Math.exp(-ev.deltaY * 0.0028));
      else { W.tx -= ev.deltaX; W.ty -= ev.deltaY; W.autoFit = false; wsApply(); }
    }, { passive: false });
    canvas.addEventListener("focusin", function (ev) {
      const n = ev.target.closest ? ev.target.closest(".ws-node, .ws-child") : null;
      let viaKeyboard = false;
      try { viaKeyboard = ev.target.matches(":focus-visible"); } catch (_) { viaKeyboard = true; }
      if (n && viaKeyboard) wsReveal(n);
    });
    canvas.addEventListener("keydown", function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      if (ev.key === "+" || ev.key === "=") { ev.preventDefault(); wsZoomBy(1.2); return; }
      if (ev.key === "-" || ev.key === "_") { ev.preventDefault(); wsZoomBy(1 / 1.2); return; }
      if (ev.key === "0") { ev.preventDefault(); W.autoFit = true; wsFit(); return; }
      const dirs = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
      const d = own(dirs, ev.key);
      if (!d) return;
      const cur = ev.target.closest ? ev.target.closest("[data-node]") : null;
      if (!cur) { ev.preventDefault(); W.tx -= d[0] * 60; W.ty -= d[1] * 60; W.autoFit = false; wsApply(); return; }
      // arrows walk the graph: left/right along the pipeline, down into an open group, up back to the agent
      const id = cur.getAttribute("data-node"), parentId = cur.getAttribute("data-parent");
      const spine = W.nodes.map(function (n) { return n.id; });
      let target = null;
      if (parentId) {
        const p = W.nodes.find(function (n) { return n.id === parentId; }), i = p.children.findIndex(function (c) { return c.id === id; });
        if (d[1] === 1) target = p.children[i + 1] ? p.children[i + 1].id : null;
        else if (d[1] === -1) target = i > 0 ? p.children[i - 1].id : parentId;
        else { const pi = spine.indexOf(parentId) + d[0]; target = spine[pi] || null; }
      } else {
        const i = spine.indexOf(id), n = W.nodes[i], cols = W.cols || 1;
        if (d[0]) target = spine[i + d[0]] || null;
        else if (d[1] === 1) target = n && n.open ? n.children[0].id : (spine[i + cols] || null);
        else target = spine[i - cols] || null;
      }
      if (target) { ev.preventDefault(); focusLater(document.getElementById("ws-n-" + idOf(target))); }
    });
  }

  // ============================================================ stage inspector (shared by the workspace and the trace)
  // openStageInspector(job, run, key, origin, tab, refresh): key is "router", "outcome" or a stage key.
  function wsRevealSelected() {
    const W = ui.ws;
    if (!W || !W.selected || W.canvas.hidden || els.inspector.hidden) return;
    // compared as a value, never built into a selector: a step key can come from the server
    const el = Array.prototype.find.call(W.world.querySelectorAll(".ws-node"), function (n) { return n.getAttribute("data-node") === W.selected; });
    if (!el) return;
    const r = el.getBoundingClientRect(), c = W.canvas.getBoundingClientRect(), edgeX = els.inspector.getBoundingClientRect().left - 24;
    if (r.right > edgeX && edgeX - r.width > c.left) {
      const fitted = W.autoFit || !!W.moved;
      W.tx -= r.right - edgeX; W.autoFit = false; wsApply();
      W.moved = fitted ? W.tx + "|" + W.ty + "|" + W.k : null;            // moved for the panel only: put back when it closes
    }
  }
  // What an open step shows, as one string: the inspector is rebuilt only when this changes.
  function stageSig(job, run, key) {
    if (key === "router") return ["router", run.router.status, run.routing ? run.routing.seq : "", run.router.error || ""].join("|");
    if (key === "outcome") return ["outcome", job.status, job.finished_at || "", job.error || "", job.result ? 1 : 0].join("|");
    const s = own(run.byKey, key);
    if (!s) return key + "|gone";
    return [key, s.status, s.events.length, s.calls.length, s.done ? 1 : 0, s.error || "", s.description || "", run.plan ? (run.plan.accepted ? "a" : "r") : "", job.status, job.result ? 1 : 0].join("|");
  }
  // Keeps an open step in step with a live run. It rebuilds only when that step changed, and it
  // waits while the reader is selecting text, reading a tooltip or using the keyboard inside it.
  function refreshStageInspector(job, run, origin) {
    const prefix = "stage:" + job.id + ":";
    if (!insp.cfg || String(insp.cfg.key).indexOf(prefix) !== 0) return;
    const key = String(insp.cfg.key).slice(prefix.length);
    if (insp.cfg.sig === stageSig(job, run, key) || busyIn(els.inspector)) return;
    openStageInspector(job, run, key, origin, null, true);
  }
  function openStageInspector(job, run, key, origin, tab, refresh) {
    const W = ui.ws;
    if (origin === "ws" && W) {
      W.selected = key;
      W.world.querySelectorAll(".ws-node").forEach(function (el) { const on = el.getAttribute("data-node") === key; el.classList.toggle("selected", on); const b = el.querySelector(".ws-node-main"); if (b) b.setAttribute("aria-pressed", on ? "true" : "false"); });
    }
    const onClose = function () { if (origin === "ws" && ui.ws) { const w = ui.ws; if (w.moved && w.moved === w.tx + "|" + w.ty + "|" + w.k) { w.autoFit = true; wsFit(); } w.moved = null; ui.ws.selected = null; ui.ws.world.querySelectorAll(".ws-node.selected").forEach(function (el) { el.classList.remove("selected"); }); } };
    const base = { key: "stage:" + job.id + ":" + key, sig: stageSig(job, run, key), onClose: onClose, focus: refresh ? false : true, wide: true };
    if (key === "router") {
      const rt = run.routing ? run.routing.payload : null, alts = rt && Array.isArray(rt.alternatives) ? rt.alternatives : [];
      inspectorOpen(Object.assign(base, { kicker: "Run " + job.id, title: "Router", meta: [statusEl("node", run.router.status)],
        render: function (out) {
          if (run.router.error) out.push(callout("bad", h("p", null, String(run.router.error))));
          if (rt) {
            out.push(section("Decision", null, kv([
              ["Model", linkBtn(null, String(rt.model_id), function () { openModel(rt.model_id); })],
              ["For role", rt.role ? String(rt.role) : null], ["Task category", rt.category ? String(rt.category) : null],
              ["Score", isNum(rt.score) ? fnum(rt.score, 4) : (rt.score === null ? "not scored (explicit evaluation target)" : null)],
              ["Why", rt.explanation ? String(rt.explanation) : null],
              ["Model switch", rt.switch_required ? "required: another model was loaded first" : "not needed"],
              ["Profile version", isNum(rt.profile_version) ? String(rt.profile_version) : null],
              ["Alternatives", alts.length ? ul(alts.map(function (a) { return [code(a.model_id), " score " + a.score, Array.isArray(a.reasons) ? h("span", { class: "xs muted" }, " · " + a.reasons.join("; ")) : null]; })) : "none eligible"]])));
          } else if (!run.router.error) {
            out.push(muted(run.router.status === "running" ? "Choosing among the approved models. Loading another model first can take a few minutes."
              : "No routing decision was recorded."));
          }
          out.push(details("router-how", "How the router chooses", routingExplainer));
        } }));
      if (origin === "ws" && !refresh) wsRevealSelected();
      return;
    }
    if (key === "outcome") {
      const said = runAnswer(job), t = job.timing || {}, x = execOf(job);
      inspectorOpen(Object.assign(base, { kicker: "Run " + job.id, title: job.status === "awaiting_review" ? "Human review" : "Outcome",
        meta: [statusEl("job", job.status), x && x.path ? h("span", null, execLabel(x.path)) : null, isNum(t.active_s) && !jobActive(job) ? h("span", { class: "num" }, duration(t.active_s)) : null].filter(Boolean),
        actions: [job.status === "awaiting_review" ? btn("Open approvals", function () { go("approvals"); }, { cls: "sm" }) : null, said ? copyBtn(said, "Answer") : null, btn("Run details", function () { openJob(job.id); }, { cls: "sm", icon: "open" })].filter(Boolean),
        tabs: outcomeTabs(job), tab: tab || undefined }));
      if (origin === "ws" && !refresh) wsRevealSelected();
      return;
    }
    const s = run.byKey[key];
    if (!s) return;
    const stn = statusOf("node", s.status);
    const allTools = [];
    s.calls.forEach(function (c) { c.tools.forEach(function (t) { allTools.push(t); }); });
    (s.loose || []).forEach(function (t) { allTools.push(t); });
    const desk = s.role === "desktop" || deskSteps(s).length ? [{ id: "screen", label: "Screen", render: function (out) { deskScreen(job, s, out); } }] : [];
    const tabs = desk.concat([
      { id: "activity", label: "Activity", render: function (out) { stageActivity(job, s, out); } },
      { id: "calls", label: "Model calls", count: s.calls.length, render: function (out) { stageCalls(job, s, out); } },
      { id: "tools", label: "Tools", count: allTools.length, render: function (out) { stageTools(s, allTools, out); } },
      { id: "output", label: "Output", render: function (out) { stageOutput(job, run, s, out); } },
      { id: "prompt", label: "Prompt", render: function (out) { stagePrompt(job, run, s, out); } }
    ]);
    inspectorOpen(Object.assign(base, { kicker: stageSub(s) + " · run " + job.id, title: stageTitle(s), tabs: tabs, tab: tab || undefined,
      meta: [st(stn.kind, stn.label)].concat(stageFacts(s).map(function (f) { return h("span", null, f); })) }));
    if (origin === "ws" && !refresh) wsRevealSelected();
  }
  function routingExplainer() {
    const w = MIRROR.router_weights, rc = MIRROR.role_category;
    const parts = [["Quality", w.quality, "accuracy in the task category"], ["Tool reliability", w.tool_reliability, "share of valid tool calls"],
      ["Latency", w.latency, "median latency in the category"], ["Switch cost", w.switch_cost, "added when the model is already loaded"]];
    const bar = h("div", { class: "segbar", role: "img", "aria-label": "Weights of the router's score: " + parts.map(function (p) { return p[0] + " " + fpct(p[1], 0); }).join(", ") });
    parts.forEach(function (p) { const seg = h("span", { "data-tip": p[0] + " · " + fpct(p[1], 0) }); seg.style.width = ((isNum(p[1]) ? p[1] : 0) * 100).toFixed(2) + "%"; bar.appendChild(seg); });
    return [bar,
      kv(parts.map(function (p) { return [p[0], [h("span", { class: "num" }, fpct(p[1], 0)), h("span", { class: "muted" }, " · " + p[2])]]; })),
      h("p", { class: "xs muted" }, tipped("Which models, which roles", "Only approved models with a validated prompt profile are eligible, and only while a production model is active. Each one is scored from its latest finished benchmark run.\n"
        + "Roles map to task categories: " + Object.keys(rc).map(function (r) { return r + " → " + rc[r].replace(/_/g, " "); }).join(", ") + ".\nThe server computes the score; these weights mirror its code for explanation only."))];
  }
  function stageActivity(job, s, out) {
    if (s.description) out.push(section("Task", s.key === "plan" ? null : hint(
      s.fix ? "A step of self-correction: it is not in the plan, and runs only because a check found something."
        : s.key === "memory" ? "The last step of a run that may add to the agent memory. It runs only when the run's checks passed, and its only tools are the memory's."
        : "From the plan. For the built-in example the planner's text is context only: the phase instructions are fixed.", "This task"), h("p", { class: "small" }, String(s.description))));
    if (s.error) out.push(callout("bad", h("p", null, String(s.error))));
    if (!s.events.length) { out.push(muted(s.status === "queued" ? "This step has not started." : s.status === "running" ? "Waiting for the first event of this step." : "No events were recorded for this step.")); return; }
    out.push(section("Events", h("span", { class: "xs muted" }, plural(s.events.length, "event")),
      h("ol", { class: "timeline plain" }, s.events.map(function (e) {
        const p = e.payload && typeof e.payload === "object" ? e.payload : {}, d = parseTime(e.ts), kind = eventKind(e, p);
        return h("li", { class: "tl-" + kind }, h("span", { class: "tl-time num" }, d ? clock(d) : ""), h("span", { class: "tl-dot", "aria-hidden": "true" }),
          h("span", { class: "tl-body" }, h("span", { class: "tl-type" }, eventLabel(e.type)), h("span", { class: "tl-text" }, eventSummary(e, p) || "")));
      }))));
  }
  function stageCalls(job, s, out) {
    if (!s.calls.length) { out.push(muted(s.done ? "This step finished without a model call." : "No model call yet.")); return; }
    const total = s.calls.reduce(function (a, c) { return a + c.latency; }, 0);
    out.push(h("div", { class: "stats" }, stat("Calls", fint(s.calls.length)), stat("In model calls", duration(total)),
      stat("Tokens", (fk(s.calls.reduce(function (a, c) { return a + (c.promptTokens || 0); }, 0)) || "0") + " in · " + (fk(s.calls.reduce(function (a, c) { return a + (c.completionTokens || 0); }, 0)) || "0") + " out")));
    out.push(table({ caption: "Model calls of this step", key: "stage-calls", plain: true,
      cols: [{ label: "Step", head: true }, { label: "Mode" }, { label: "Tokens in → out", cls: "num" }, { label: "Latency", cls: "num" }, { label: "Finish" }],
      rows: s.calls.map(function (c) {
        return [h("div", { class: "cell-main" }, linkBtn(null, c.step || c.label, function () { openCallInspector(job, s, c); }, { class: "linkbtn quiet" }),
            c.repair ? h("span", { class: "cell-sub" }, "repair attempt") : null),
          c.mode ? String(c.mode).replace(/_/g, " ") : null, (fint(c.promptTokens) || "?") + " → " + (fint(c.completionTokens) || "?"), fnum(c.latency, 1) + " s",
          c.failed ? st("bad", "failed") : (c.finish ? String(c.finish).replace(/_/g, " ") : null)];
      }) }));
    const first = s.calls[0].payload || {};
    if (first.params) out.push(jsonDetails("stage-params-" + idOf(s.key), "Request parameters of the first call (as sent)", first.params));
  }
  function stageTools(s, allTools, out) {
    const offered = [];
    s.calls.forEach(function (c) { c.toolsOffered.forEach(function (t) { if (offered.indexOf(t) < 0) offered.push(t); }); });
    out.push(section("Offered to this agent", null, offered.length ? tags(offered) : muted(s.calls.length ? "No tools: this role works from the text it is given." : "Nothing recorded yet.")));
    if (!allTools.length) return;
    const names = Object.keys(s.tools);
    out.push(table({ caption: "Tool use in this step", key: "stage-tools", plain: true,
      cols: [{ label: "Tool", head: true }, { label: "Ran", cls: "num" }, { label: "Failed", cls: "num" }, { label: "Refused by policy", cls: "num" }],
      rows: names.map(function (n) { const t = s.tools[n]; return [code(n), fint(t.calls), fint(t.failed), fint(t.refused)]; }) }));
    out.push(section("Calls in order", h("span", { class: "xs muted" }, "each one passed the policy gate first"), toolList(allTools, "stage-" + idOf(s.key))));
  }
  function stageOutput(job, run, s, out) {
    const r = job.result || {};
    if (s.key === "plan") {
      if (!run.plan) { out.push(muted(s.status === "running" ? "The planner has not answered yet." : "No plan was recorded.")); return; }
      out.push(run.plan.accepted ? callout("ok", h("p", null, "The deterministic policy check accepted the model's plan."))
        : callout("warn", h("p", null, h("strong", null, "The policy check rejected the model's plan. "), "The default plan is used instead."), null));
      if (run.plan.problems.length) out.push(section("Why it was rejected", null, ul(run.plan.problems.map(String), "tight small")));
      const steps = (r.plan && Array.isArray(r.plan.subtasks) ? r.plan.subtasks : run.plan.subtasks) || [];
      if (steps.length) out.push(table({ caption: "Plan subtasks", key: "stage-plan", plain: true, cols: [{ label: "Step", head: true }, { label: "Type" }, { label: "Description", cls: "text" }],
        rows: steps.map(function (x) { return [code(x.id), String(x.type), x.description ? String(x.description) : null]; }) }));
      return;
    }
    if (s.info) out.push(section("Recorded when the phase finished", null, kvObject(s.info)));
    else out.push(muted(s.status === "running" ? "The result of this step is recorded when it finishes." : s.status === "queued" ? "This step has not started." : "This step did not finish."));
    s.checks.forEach(function (c) {
      const p = c.payload || {}, lists = [];
      ["issues", "differences", "evidence_issues", "recomputation_differences", "artifact_issues"].forEach(function (k) {
        const mine = c.actor === "verifier" || c.actor === "final_checks";       // what a check of a run with correction rounds found
        if (Array.isArray(p[k])) lists.push(h("div", { class: "stack" }, h("h4", null, mine && k === "issues" ? "Findings" : human(k)), p[k].length ? ul(p[k].map(function (x) { return typeof x === "string" ? x : compact(x, 300); }), "tight small") : muted("None.")));
      });
      out.push(section(own(CHECK_LABEL, c.actor) || human(c.actor), own(p, "passed") !== undefined ? st(p.passed ? "ok" : "warn", p.passed ? "Passed" : "Did not pass") : (p.action ? tag(String(p.action)) : null),
        lists.length ? lists : null, jsonDetails("stage-check-" + c.seq, "Check result as recorded (JSON)", p)));
    });
    if (s.key === "memory" && run.memory.writes.length) out.push(section("What it tried to save", null, ul(run.memory.writes.map(function (w) {
      return [st(w.outcome === "saved" ? "ok" : "warn", human(String(w.outcome || "?"))), " ",
        w.noteId ? linkBtn(null, "note #" + w.noteId, function () { go("memory", String(w.noteId)); }) : null, w.topic ? " · " + compact(w.topic, 80) : null,
        w.reason ? h("span", { class: "xs muted" }, " · " + human(String(w.reason)).toLowerCase()) : null, w.flags.length ? h("span", { class: "xs muted" }, " · " + noteFlags(w.flags).join(", ")) : null];
    }), "tight small")));
    if (s.structured.length) out.push(section("Structured answer", null, s.structured.map(function (x) {
      return h("div", { class: "stack" }, st(x.valid ? "ok" : "warn", x.valid ? "Valid against the schema" : "Not valid against the schema"), x.errors.length ? ul(x.errors.map(String), "tight small") : null);
    })));
    if (s.flags.length) out.push(section("Scanner flags", null, callout("warn", [h("p", null, "Text that tries to instruct the agent. Treated as data, never followed."),
      ul(s.flags.map(function (f) { return [code(f.source || "?"), " · " + f.patterns.join(", ")]; }), "tight small")])));
    if (s.role === "writer" && Array.isArray(r.artifacts) && r.artifacts.length) {
      out.push(section("Written files", null, ul(r.artifacts.map(function (a) { return code(a.name); }), "tight small"),
        h("p", null, linkBtn(null, "Open the artifacts in the run details", function () { openJobTab(job.id, "artifacts"); }))));
    }
  }
  // The prompt this role gets, compiled by the server from the model's cookbook-derived profile.
  function stagePrompt(job, run, s, out) {
    const W = ui.ws || (ui.ws = { prompts: new Map() }), model = run.model, role = s.role || "assistant";
    const used = s.calls.length ? s.calls[0].payload || {} : null;
    out.push(h("p", { class: "small muted" }, tipped("Compiled now, with a placeholder task", "The conversation of a run is stored as trace files on the Spark and is not served by the API. This is the prompt the server compiles for this role now.")));
    if (!model) { out.push(muted("No model was selected for this run, so no prompt was compiled.")); return; }
    if (!W.prompts) W.prompts = new Map();
    const key = model + "|" + role;
    let entry = W.prompts.get(key);
    if (!entry) {
      entry = { loading: true };
      W.prompts.set(key, entry);
      api("/api/profiles/prompt?" + qs(model) + "&role=" + encodeURIComponent(role)).then(function (r) { W.prompts.set(key, { data: r }); },
        function (err) { if (!isAuth(err)) W.prompts.set(key, { error: errText(err) }); }).then(function () { if (insp.cfg && insp.tab === "prompt") inspectorRender(); });
    }
    if (used) {
      out.push(section("Used in this run", null, kv([
        ["Profile", isNum(used.profile_version) ? ["version " + used.profile_version + " ", hashEl(used.profile_hash, 16)] : null],
        ["Policy hash", hashEl(used.policy_hash, 16)], ["Mode", used.mode ? String(used.mode) : null]])));
    }
    if (entry.loading) { out.push(loading("Compiling the prompt…")); return; }
    if (entry.error) { out.push(errorBox("Could not compile the prompt: " + entry.error, function () { W.prompts.delete(key); inspectorRender(); })); return; }
    out.push(section("Compiled now", linkBtn(null, "Open cookbook", function () { openCookbook(model); }), promptView(entry.data, used ? used.profile_version : null)));
  }
