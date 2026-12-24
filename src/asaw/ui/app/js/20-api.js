  // ============================================================ API
  function ApiError(message, status, kind, payload) {
    const e = new Error(message);
    e.name = "ApiError"; e.status = status || 0; e.kind = kind || "http"; e.payload = payload === undefined ? null : payload;
    return e;
  }
  function isAuth(err) { return !!err && err.kind === "auth"; }
  function detailText(payload) {
    if (!payload || typeof payload !== "object") return "";
    const d = payload.detail;
    if (typeof d === "string") return d;
    if (Array.isArray(d)) {
      return d.map(function (item) {
        if (item && typeof item === "object") {
          const loc = Array.isArray(item.loc) ? item.loc.join(".") : "";
          return (loc ? loc + ": " : "") + (item.msg ? String(item.msg) : compact(item, 200));
        }
        return String(item);
      }).join("; ");
    }
    if (d !== undefined && d !== null) return compact(d, 300);
    return typeof payload.error === "string" ? payload.error : "";
  }
  function errText(err) {
    if (err && err.name === "ApiError") return err.status ? err.message + " (HTTP " + err.status + ")" : err.message;
    return err && err.message ? String(err.message) : String(err);
  }
  // Every request goes to this page's own origin. opts: {method, body, raw, approverToken, token, as, quietAuth}
  // raw: a File or Blob sent as the request body itself (one uploaded document).
  // Behind the local gateway the page sends no key at all: the gateway adds them. An approver
  // request then carries a one-time confirmation the gateway issued for exactly that request.
  async function api(path, opts) {
    const o = opts || {}, viaGateway = state.mode === "gateway";
    const token = o.token !== undefined ? o.token : state.token;
    const headers = { "Accept": o.as === "text" ? "text/plain" : o.as === "blob" ? "*/*" : "application/json" };
    let body;
    if (o.body !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(o.body); }
    else if (o.raw !== undefined) { headers["Content-Type"] = "application/octet-stream"; body = o.raw; }
    if (viaGateway) {
      headers["X-ASAW-Gateway"] = "1";
      if ("approverToken" in o) headers["X-ASAW-Confirm"] = await gwConfirm(o.method || "POST", path, body || "");
    } else {
      if (token) headers["Authorization"] = "Bearer " + token;
      if (o.approverToken) headers["X-Approver-Token"] = o.approverToken;
    }
    const ctl = new AbortController();
    const timer = setTimeout(function () { ctl.abort(); }, REQUEST_TIMEOUT_MS);
    let res;
    try {
      res = await fetch(path, { method: o.method || "GET", headers: headers, body: body, signal: ctl.signal, cache: "no-store", credentials: "same-origin", redirect: "error", referrerPolicy: "no-referrer" });
    } catch (err) {
      throw ApiError(ctl.signal.aborted
        ? "The server did not answer within " + Math.round(REQUEST_TIMEOUT_MS / 1000) + " seconds."
        : viaGateway ? "The gateway on this computer does not answer. " + gwOpenAgain()
          : "Cannot reach the server (network error). Check that the API is running and the connection or tunnel is up.", 0, "network");
    } finally {
      clearTimeout(timer);
    }
    if (res.status === 401) {
      if (viaGateway) { gwSessionLost(); throw ApiError("This browser is no longer signed in.", 401, "auth"); }
      if (!o.quietAuth) signOut("The server rejected the API token (HTTP 401). Enter it again to continue.", true);
      throw ApiError("The API token was rejected.", 401, "auth");
    }
    if (!res.ok) {
      let raw = "", payload = null;
      try { raw = await res.text(); payload = JSON.parse(raw); } catch (_) { /* not JSON */ }
      if (viaGateway && payload && payload.gateway && (res.status === 502 || res.status === 503)) setTimeout(gwRefresh, 0);      // the link to the Spark changed: look at once
      const plain = raw.trim().charAt(0) === "<" ? "" : raw.trim().slice(0, 300);      // skip HTML error pages from a proxy
      throw ApiError(detailText(payload) || plain || res.statusText || "The request failed.", res.status, "http", payload);
    }
    if (o.as === "text") {
      try { return await res.text(); } catch (_) { throw ApiError("The response could not be read.", res.status, "parse"); }
    }
    if (o.as === "blob") {
      try { return await res.blob(); } catch (_) { throw ApiError("The file could not be read.", res.status, "parse"); }
    }
    try { return await res.json(); } catch (_) { throw ApiError("The server sent a response that is not valid JSON.", res.status, "parse"); }
  }
  function qs(model) { return "model=" + encodeURIComponent(model); }

  // ============================================================ sign-in / sign-out
  function storedToken() { try { return sessionStorage.getItem(TOKEN_KEY); } catch (_) { return null; } }
  function showAuth(message, isError) {
    closePopover(false); hideTip();
    document.querySelectorAll("dialog[open]").forEach(function (d) { d.close(); });
    els.app.hidden = true;
    els.auth.hidden = false;
    els.authMsg.textContent = isError ? message || "" : "";
    els.authNote.textContent = isError ? "" : message || "";
    els.authNote.hidden = isError || !message;
    els.authToken.value = "";
    focusLater(els.authToken);
  }
  async function submitAuth(ev) {
    ev.preventDefault();
    const candidate = els.authToken.value.trim();
    if (!candidate) { els.authMsg.textContent = "Enter the API token."; els.authToken.focus(); return; }
    if (!PRINTABLE.test(candidate)) { els.authMsg.textContent = "The token may only contain printable ASCII characters."; els.authToken.focus(); return; }
    els.authSubmit.disabled = true;
    els.authMsg.textContent = "";
    try {
      const sentAt = Date.now();
      const sys = await api("/api/system", { token: candidate, quietAuth: true });
      state.token = candidate;
      try { sessionStorage.setItem(TOKEN_KEY, candidate); } catch (_) { notify("info", "Session storage is not available, so the token is kept in memory until this page is reloaded."); }
      els.authToken.value = "";
      enterApp(sys, sentAt);
      focusLater(els.main);                      // the form is gone; keep keyboard focus somewhere sensible
    } catch (err) {
      els.authMsg.textContent = isAuth(err) ? "The server rejected this token (HTTP 401)." : errText(err);
      els.authToken.focus();
      els.authToken.select();
    } finally {
      els.authSubmit.disabled = false;
    }
  }
  function enterApp(sys, sentAt) {
    signedOutOnce = false;
    els.auth.hidden = true;
    els.app.hidden = false;
    if (sys) acceptSystem(sys, sentAt || Date.now());
    renderChrome();
    routeFromHash(true);
    if (sys) scheduleSystem(); else refreshSystem();
    setTimeout(tourWelcomeMaybe, 1200);            // a first visit is offered the guided tour, once
  }
  // Forget the token (memory and session storage), drop all loaded data and show the form again.
  // Behind the gateway there is no token to forget: signing out ends this browser's session there.
  function signOut(message, isError) {
    if (state.mode === "gateway") { gwSignOut(); return; }
    if (signedOutOnce && !state.token) return;       // several requests can report 401 at once
    signedOutOnce = true;
    state.token = null;
    try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) { /* nothing stored */ }
    stopTimers();
    resetData();
    clearNotices();
    showAuth(message || "", !!isError);
  }
  function resetData() {
    state.system = null; state.systemError = null; state.systemAt = null; state.systemMs = null; state.history = [];
    state.models = null; state.modelsError = null; state.modelsAt = 0; state.selectedModel = null;
    state.detail = null; state.detailError = null; state.cook = null;
    state.profiles.clear(); state.runCache.clear();
    state.jobs = { list: null, examples: null, error: null, selected: null, detail: null, detailError: null, artifact: null };
    state.bench = { runs: null, error: null, selected: null, results: null, resultsFor: null, resultsError: null, recs: null, recsError: null };
    state.disc = { scans: null, error: null, last: null, scanError: null };
    state.appr = { list: null, error: null };
    state.mem = { list: null, facts: null, log: null, error: null, missing: false, tried: null };
    state.uploads = undefined;
    state.ts = null;
    actionLog.clear(); openKeys.clear(); closedKeys.clear();
    tasks.seen.clear(); tasks.unroutable.clear();
    for (const key of Object.keys(seqs)) seqs[key] += 1;      // drop responses still in flight
    inspectorClose(false);
    discardViews();                                            // discard rendered data
  }

  // ============================================================ system status (shared by the header, the overview and the health page)
  let systemTimer = null, systemBusy = false, jobTimer = null;
  function stopTimers() {
    clearTimeout(systemTimer); clearTimeout(jobTimer); jobTimer = null;
    for (const id of tasks.fast.values()) clearTimeout(id);
    tasks.fast.clear();
  }
  // Each status request makes the Spark gather memory, container, endpoint and GPU figures (about a
  // second of work there), so it is only asked at the chosen pace where the figures are on screen or
  // something is running. Elsewhere, while the system is idle, every 30 seconds is enough for the header.
  function refreshDelay() {
    const s = state.system || {};
    const watching = state.view === "overview" || state.view === "health" || s.jobs_running > 0 || runningTasks().length > 0 || !!state.systemError;
    return (watching ? prefs.refresh : Math.max(prefs.refresh, 30)) * 1000;
  }
  function scheduleSystem() {
    clearTimeout(systemTimer);
    if (!state.token || document.hidden || !prefs.refresh) return;
    systemTimer = setTimeout(refreshSystem, refreshDelay());
  }
  function acceptSystem(sys, sentAt) {
    state.system = sys; state.systemAt = new Date(); state.systemError = null;
    state.systemMs = Date.now() - sentAt;
    const mem = sys.memory || {};
    state.history.push({ t: Date.now(), used: isNum(sys.memory_used_gb) ? sys.memory_used_gb : null, total: isNum(mem.MemTotal) ? mem.MemTotal : null,
      power: isNum(sys.gpu_power_w) ? sys.gpu_power_w : null, engine: isNum(sys.engine_memory_gb) ? sys.engine_memory_gb : null, ms: state.systemMs });
    while (state.history.length > HISTORY_POINTS) state.history.shift();
    trackTasks(sys.background_tasks, sentAt);
  }
  async function refreshSystem() {
    if (!state.token || systemBusy) return;
    systemBusy = true;
    const sentAt = Date.now();
    try {
      const sys = await api("/api/system");
      if (!state.token) return;
      const wasDown = !!state.systemError;
      acceptSystem(sys, sentAt);
      if (wasDown) notify("ok", "The connection to the server is back.");
    } catch (err) {
      if (isAuth(err) || !state.token) return;
      if (!state.systemError) notify("error", "Status refresh failed: " + errText(err) + (prefs.refresh ? " The page keeps retrying every " + prefs.refresh + " seconds." : ""));
      state.systemError = errText(err);
    } finally {
      systemBusy = false;
      if (state.token) {
        renderChrome();
        viewHook("onSystem");
        scheduleSystem();
      }
    }
  }
  // Severity for the memory figures, derived from the server's own memory policy when it is present.
  function memoryLevel(s) {
    const mem = s.memory || {}, pol = s.memory_policy || {};
    const total = mem.MemTotal, avail = mem.MemAvailable, used = s.memory_used_gb, margin = pol.os_margin_gb;
    const reserve = isNum(margin) && isNum(pol.sandbox_reserve_gb) && isNum(pol.control_plane_gb) ? margin + pol.sandbox_reserve_gb + pol.control_plane_gb : null;
    if (isNum(avail) && isNum(margin) && avail < margin) {
      return { level: "bad", word: "Critical", text: "Available memory is below the configured OS margin of " + fnum(margin, 1) + " GiB." };
    }
    if (isNum(avail) && reserve !== null && avail < reserve) {
      return { level: "warn", word: "Low headroom", text: "Available memory is below the configured reserves of " + fnum(reserve, 1) + " GiB (OS margin, sandbox and control plane)." };
    }
    if (reserve === null && isNum(used) && isNum(total) && total > 0) {
      if (used / total >= 0.95) return { level: "bad", word: "Critical", text: "More than 95% of memory is in use." };
      if (used / total >= 0.85) return { level: "warn", word: "Low headroom", text: "More than 85% of memory is in use." };
    }
    return { level: "ok", word: "Normal", text: "Available memory is above the configured reserves." };
  }
  // One verdict for the whole device, used by the header and the sidebar. Always carries words, not only a colour.
  function sparkHealth() {
    const s = state.system;
    if (state.systemError) return { level: "bad", word: "Unreachable", text: "The last status refresh failed: " + state.systemError };
    if (!s) return { level: "idle", word: "Connecting", text: "Waiting for the first status answer." };
    const c = s.container, running = !!(c && c.running), lv = memoryLevel(s), busy = mcBusy();
    if (busy && lv.level !== "bad") {                      // a model on its way in or out is not a fault
      return busy.kind === "loading" ? { level: "idle", word: "Model loading", text: (busy.model || "The model") + " is loading. " + mcExpect(busy.model) }
        : { level: "idle", word: "Model unloading", text: (busy.model || "The model") + " is being unloaded." };
    }
    if (running && !s.healthy) return { level: "bad", word: "Endpoint not healthy", text: "The inference container is running but its endpoint does not answer." };
    if (lv.level === "bad") return { level: "bad", word: "Memory critical", text: lv.text };
    if (lv.level === "warn") return { level: "warn", word: "Low memory headroom", text: lv.text };
    if (!s.active_model) return { level: "warn", word: "No active model", text: "No production model is active, so jobs cannot run." };
    if (!running) return { level: "warn", word: "No model loaded", text: mcHas() ? "The production model is not loaded. The next run loads it by itself."
      : "No model is loaded. A run loads it by itself." };
    if (s.loaded_model !== s.active_model) return { level: "warn", word: "Serving another model", text: "The endpoint serves " + s.loaded_model + ", not the active production model." };
    return { level: "ok", word: "Healthy", text: "The API answers and the endpoint serves the active production model." };
  }

  // ============================================================ background tasks
  // Task state comes from background_tasks in /api/system. /api/tasks/{key} is tried as well for
  // the full result, but the server cannot route keys that contain "/" (every model-scoped task,
  // for example "validate:org/name"), so that call is optional and its 404 is remembered.
  const tasks = { seen: new Map(), unroutable: new Set(), fast: new Map() };
  function taskParts(key) {
    const i = key.indexOf(":");
    return i < 0 ? { type: key, model: null } : { type: key.slice(0, i), model: key.slice(i + 1) };
  }
  function taskLabel(key) {
    const p = taskParts(key);
    const name = own({ discovery: "Discovery scan", "discovery-by-name": "Model lookup by name", "discovery-by-need": "Model search by use case", document: "Documentation refresh", validate: "Profile validation", benchmark: "Benchmark", load: "Model load", unload: "Model unload" }, p.type) || ("Task " + p.type);
    return p.model ? name + " for " + p.model : name;
  }
  function taskRunning(key) { const s = tasks.seen.get(key); return !!s && s.status === "running"; }
  function runningTasks() {
    return Array.from(tasks.seen.entries()).filter(function (e) { return e[1].status === "running"; }).map(function (e) { return e[0]; });
  }
  function taskUrl(key) { return "/api/tasks/" + encodeURIComponent(key); }
  function noteTaskStarted(key) {
    tasks.seen.set(key, { status: "running", localStart: Date.now() });
    fastWatch(key);
    setTimeout(refreshSystem, 1500);
    onTasksChanged();
  }
  function trackTasks(bg, sentAt) {
    const map = bg && typeof bg === "object" ? bg : {};
    let changed = false;
    for (const key of Object.keys(map)) {
      const t = map[key] || {};
      const prev = tasks.seen.get(key);
      if (prev && prev.localStart && prev.localStart > sentAt) continue;     // snapshot is older than our own start request
      if (!prev || prev.status !== t.status) changed = true;
      if (prev && prev.step !== t.step) changed = true;
      tasks.seen.set(key, { status: t.status, started_at: t.started_at, step: t.step });
      if (prev && prev.status === "running" && t.status !== "running") settleTask(key, t, null);
    }
    for (const entry of Array.from(tasks.seen.entries())) {
      const key = entry[0], prev = entry[1];
      if (own(map, key) !== undefined) continue;
      if (prev.localStart && prev.localStart > sentAt) continue;
      tasks.seen.delete(key);
      changed = true;
      if (prev.status === "running") {
        stopFast(key);
        Object.keys(FM_TASK).forEach(function (k) { if (FM_TASK[k] === key) fmDone(k); });
        notify("error", taskLabel(key) + " is no longer tracked by the server (the API process may have restarted). Check the result before starting it again.");
      }
    }
    if (changed) onTasksChanged();
  }
  function stopFast(key) {
    const id = tasks.fast.get(key);
    if (id) clearTimeout(id);
    tasks.fast.delete(key);
  }
  // Quicker polling of /api/tasks/{key} for keys the server can route (the discovery scan).
  function fastWatch(key) {
    if (tasks.unroutable.has(key) || tasks.fast.has(key)) return;
    const every = key === FM_TASK.need || key === FM_TASK.name ? 1000 : TASK_POLL_MS;      // someone is watching these
    const tick = async function () {
      tasks.fast.delete(key);
      if (!state.token || !taskRunning(key)) return;
      let t;
      try { t = await api(taskUrl(key)); }
      catch (err) { if (!isAuth(err) && err.status === 404) tasks.unroutable.add(key); return; }
      if (!state.token || !taskRunning(key)) return;       // settled meanwhile through the status poll
      if (t && t.status === "running" && t.step && t.step !== tasks.seen.get(key).step) { tasks.seen.get(key).step = t.step; onTasksChanged(); }
      if (!t || t.status === "running") { tasks.fast.set(key, setTimeout(tick, every)); return; }
      tasks.seen.set(key, { status: t.status, started_at: t.started_at });
      settleTask(key, t, t);
    };
    tasks.fast.set(key, setTimeout(tick, every));
  }
  async function settleTask(key, brief, full) {
    stopFast(key);
    let t = full || brief;
    if (!full && !tasks.unroutable.has(key)) {
      try { t = await api(taskUrl(key)); }
      catch (err) { if (isAuth(err)) return; if (err.status === 404) tasks.unroutable.add(key); t = brief; }
    }
    if (!state.token) return;
    const out = describeTask(key, t);
    const p = taskParts(key), search = key === FM_TASK.name ? "name" : key === FM_TASK.need ? "need" : null;
    if (p.model) logAction(p.model, out.kind, out.text);
    else if (!search) notify(out.kind, out.text);
    else if (!fmOn()) notify(out.kind, out.text, undefined, { label: "Show", onClick: function () { go("discovery"); fmOpen(search); } });      // the open dialog shows it itself
    if (key === "discovery" && t && t.result && typeof t.result === "object") state.disc.last = t.result;
    if (search) fmDone(search);
    if (key === FM_TASK.need) {
      if (t && t.status !== "failed" && t.result && typeof t.result === "object") state.disc.lastNeed = t.result;
      else state.disc.needError = "The search did not finish: " + ((t && t.error) || "the server recorded no error message") + ". Try again.";
    }
    if (key === FM_TASK.name) {                            // found or not, the dialog shows the outcome
      if (t && t.status !== "failed" && t.result && typeof t.result === "object") state.disc.lastAdd = t.result;
      else state.disc.addError = "The lookup did not finish: " + ((t && t.error) || "the server recorded no error message") + ". Nothing was changed. Try again.";
    }
    state.modelsAt = 0;                                    // a finished task may have changed registry data
    if (p.model) state.profiles.delete(p.model);
    if (p.type === "load" || p.type === "unload") refreshSystem();      // what is loaded changed: show it now, not at the next refresh
    onTasksChanged();
    viewHook("reload");
  }
  function describeTask(key, t) {
    const label = taskLabel(key), type = taskParts(key).type;
    const n = function (x) { return x === null || x === undefined ? "?" : String(x); };
    const model = taskParts(key).model || "The model";
    if ((type === "load" || type === "unload") && (!t || t.status === "failed")) {      // said in the server's own words, without the name of its error class
      return { kind: "error", text: model + " was not " + (type === "load" ? "loaded" : "unloaded") + ": " + String((t && t.error) || "the server recorded no reason").replace(/^[A-Za-z]+(Error|Exception): /, "") };
    }
    if (!t || t.status === "failed") return { kind: "error", text: label + " failed: " + ((t && t.error) || "the server recorded no error message") };
    const r = t.result;
    if (type === "load") {
      const took = r && typeof r === "object" && isNum(r.load_seconds) ? " It took " + duration(r.load_seconds) + "." : "";
      return { kind: "ok", text: model + " is loaded and its endpoint answers." + took + (r && r.replaced ? " " + r.replaced + " was unloaded first." : "") };
    }
    if (type === "unload") {
      return { kind: "ok", text: model + " was unloaded." + (r && typeof r === "object" && isNum(r.freed_gb) && r.freed_gb > 0 ? " " + fnum(r.freed_gb, 1) + " GiB of memory are free again." : "") };
    }
    if (r === null || r === undefined || typeof r !== "object") {
      return { kind: "info", text: label + " finished. The server does not expose this task's result through the API, so check the reloaded data (state, profile, benchmark runs) for the outcome." };
    }
    if (r.ok === false) {
      const why = r.error || (Array.isArray(r.errors) && r.errors.join("; ")) || (Array.isArray(r.problems) && r.problems.join("; ")) || "the server reported ok=false without a reason";
      return { kind: "error", text: label + " did not succeed: " + why };
    }
    if (type === "discovery-by-name") {
      const b = r.by_name || {};
      return { kind: b.status === "found" ? "ok" : "error", text: String(b.message || (label + " finished.")) + (b.status === "found" ? " Nothing was installed." : " Nothing was scanned in its place.") };
    }
    if (type === "discovery-by-need") { const b = r.by_need || {}; return { kind: b.status === "found" || b.status === "closest" ? "ok" : "error", text: String(b.message || (label + " finished.")) }; }
    if (type === "discovery") return { kind: "ok", text: "Discovery scan finished: " + n(r.candidates) + " candidates ranked, " + n(r.recorded_as_discovered) + " recorded in the registry, " + n(r.installed) + " installed. Nothing was downloaded." };
    if (type === "validate") return { kind: r.required_passed ? "ok" : "error", text: label + " finished: required tests " + (r.required_passed ? "passed" : "did not all pass") + "; profile version " + n(r.profile_version) + " is '" + n(r.profile_status) + "'." };
    if (type === "benchmark") { const s = r.summary || {}; return { kind: "ok", text: label + " finished: run #" + n(r.run_id) + " (" + n(r.suite) + "), " + n(s.passed) + " of " + n(s.cases) + " cases passed." }; }
    if (type === "document") {
      if (r.note) return { kind: "info", text: label + " finished: " + r.note + "." };
      return { kind: "ok", text: label + " finished: " + n(r.sources) + " sources, profile version " + n(r.profile_version) + " (" + n(r.profile_status) + ")"
        + (Array.isArray(r.unavailable) && r.unavailable.length ? "; unavailable: " + r.unavailable.join(", ") : "") + "." };
    }
    return { kind: "ok", text: label + " finished." };
  }
  function onTasksChanged() {
    renderChrome();
    viewHook("onTasks");
  }
  // Per-model result log. "quiet" skips the page-level message when a dialog already shows the text.
  function logAction(model, kind, text, quiet) {
    const list = actionLog.get(model) || [];
    list.push({ at: new Date(), kind: kind, text: String(text) });
    while (list.length > 8) list.shift();
    actionLog.set(model, list);
    if (!quiet) notify(kind, text);
    viewHook("onActionLog");
  }

  // ============================================================ approver confirmation (shared)
  // Every consequential change (stage, approve, activate, reject, roll back, decide an approval) goes
  // through this dialog. The approver token lives in a local variable for the duration of one
  // request. It is never put in state or storage, and the field is emptied as soon as the form is
  // submitted. cfg: {title, sub, lines, reasonLabel, submitLabel, danger, run(token, reason)}
  // Behind the local gateway nobody types a token: the dialog still says what the action does and
  // still has to be confirmed, and the gateway attaches the approver key to that one confirmed
  // request only. The safe choice (Cancel) has the focus when the dialog opens.
  function approverDialog(cfg) {
    const id = uid("af"), viaGateway = state.mode === "gateway";
    const tok = viaGateway ? null : h("input", { type: "password", id: id + "-tok", autocomplete: "off", autocapitalize: "off", spellcheck: "false", required: true, "aria-describedby": id + "-help " + id + "-msg" });
    const reason = cfg.reasonLabel ? h("input", { type: "text", id: id + "-reason", maxlength: "300", autocomplete: "off" }) : null;
    const msg = h("p", { class: "form-msg", id: id + "-msg", role: "alert" });
    const submit = h("button", { type: "submit", class: "btn " + (cfg.danger ? "danger solid" : "primary"), form: id + "-form" }, icon(viaGateway ? "shield" : "lock"), cfg.submitLabel);
    const cancel = btn("Cancel", function () { d.close(); }, { cls: "ghost" });
    const form = h("form", { class: "stack g4", id: id + "-form", novalidate: true },
      cfg.lines && cfg.lines.length ? effects(cfg.lines) : null,
      cfg.extra || null,
      viaGateway
        ? null
        : h("div", { class: "field" }, h("label", { for: id + "-tok" }, "Approver token"), tok,
          h("span", { class: "field-hint", id: id + "-help" }, "Used for this one request. Not stored.")),
      reason ? h("div", { class: "field" }, h("label", { for: id + "-reason" }, cfg.reasonLabel), reason) : null,
      msg);
    const d = openDialog({
      title: cfg.title, sub: cfg.sub, cls: cfg.cls || null, body: form, dismissable: false,
      foot: [h("span", { class: "grow" }, viaGateway ? "Recorded as your decision" : "Needs the approver token"), cancel, submit]
    });
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      let token = null;
      if (!viaGateway) {
        token = tok.value.trim();
        tok.value = "";
        if (!token) { msg.textContent = "Enter the approver token."; tok.focus(); return; }
        if (!PRINTABLE.test(token)) { token = null; msg.textContent = "The token may only contain printable ASCII characters."; tok.focus(); return; }
      }
      if (submit.disabled) return;
      submit.disabled = true;
      msg.textContent = "";
      try {
        await cfg.run(token, reason ? reason.value.trim() : "");
        d.close();
      } catch (err) {
        if (isAuth(err)) return;
        msg.textContent = errText(err) + (!viaGateway && err && err.status === 403 ? " Check the approver token and try again." : "");
        if (form.isConnected) (tok || submit).focus();
      } finally {
        token = null;
        submit.disabled = false;
      }
    });
    focusLater(tok || cancel);
    return d;
  }

  // ============================================================ shared loaders
  // /api/models is used by several views. A copy younger than maxAge milliseconds is reused.
  async function fetchModels(maxAge) {
    if (state.models && maxAge && Date.now() - state.modelsAt < maxAge) return true;
    const seq = ++seqs.models;
    try {
      const data = await api("/api/models");
      if (seq !== seqs.models) return false;
      state.models = data; state.modelsError = null; state.modelsAt = Date.now();
    } catch (err) {
      if (isAuth(err) || seq !== seqs.models) return false;
      state.modelsError = errText(err);
    }
    return !!state.token;
  }
  function modelList() { return state.models && Array.isArray(state.models.models) ? state.models.models : []; }
  function modelById(id) { return modelList().find(function (m) { return m.model_id === id; }) || null; }
  // The latest prompt profile of each model, fetched one at a time and kept. It fills the registry's
  // quantization column and the cookbook index without loading every profile up front.
  let profileQueue = Promise.resolve();
  function ensureProfile(model, version) {
    const cur = state.profiles.get(model);
    if (cur && (cur.loading || cur.version === version || (version === undefined && !cur.error))) return;
    state.profiles.set(model, { loading: true });
    profileQueue = profileQueue.then(async function () {
      if (!state.token) return;
      try {
        const r = await api("/api/profiles?" + qs(model));
        const p = (r && r.profile) || {};
        state.profiles.set(model, { version: p.profile_version, status: p.profile_status, quantization: p.quantization || null, architecture: p.architecture || null,
          backendVersion: p.backend_version || null, toolsAllowed: !!r.tools_allowed, sources: Array.isArray(p.sources) ? p.sources.length : null,
          template: p.native_chat_template || {}, toolCalling: p.tool_calling || {}, structured: p.structured_output || {}, lastVerified: p.last_verified_at || null });
      } catch (err) {
        if (isAuth(err)) return;
        state.profiles.set(model, err && err.status === 404 ? { missing: true } : { error: errText(err) });
      }
      viewHook("onProfiles");
    });
  }
  // A finished job never changes, so its record (without events) is fetched once and kept.
  async function finishedJob(id) {
    if (state.runCache.has(id)) return state.runCache.get(id);
    const job = await api("/api/jobs/" + encodeURIComponent(id) + "?events=false");
    if (job && !jobActive(job)) {
      state.runCache.set(id, job);
      while (state.runCache.size > 40) state.runCache.delete(state.runCache.keys().next().value);
    }
    return job;
  }
  function jobActive(j) { return !!j && (j.status === "queued" || j.status === "running"); }
  // The job list (the server returns the 30 most recent) is shared by the overview, the runs page,
  // the workspace and the command palette.
  async function fetchJobList() {
    const J = state.jobs, seq = ++seqs.jobs;
    try {
      const data = (await api("/api/jobs")) || {};
      if (seq !== seqs.jobs) return false;
      J.list = Array.isArray(data.jobs) ? data.jobs : [];
      J.examples = data.examples && typeof data.examples === "object" ? data.examples : {};
      J.error = null; J.at = Date.now();
    } catch (err) {
      if (isAuth(err) || seq !== seqs.jobs) return false;
      J.error = errText(err);
    }
    return !!state.token;
  }
