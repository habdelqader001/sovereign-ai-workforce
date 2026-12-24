  // ============================================================ Runs & traces
  function jobStatusEl(j) { return j.waits && jobActive(j) ? badge("wait", "Waiting for you") : statusEl("job", j.status); }
  const RUN_FILTERS = [
    { value: "all", label: "All", test: function () { return true; } },
    { value: "active", label: "Active", test: jobActive },
    { value: "done", label: "Completed", test: function (j) { return j.status === "completed"; } },
    { value: "attn", label: "Needs a look", test: function (j) { return j.status === "completed_with_warnings" || j.status === "awaiting_review" || !!j.waits; }, tip: "Completed with warnings, or held for human review" },
    { value: "failed", label: "Failed or cancelled", test: function (j) { return j.status === "failed" || j.status === "cancelled" || j.status === "rejected_in_review"; } }
  ];
  const EVENT_FILTERS = [["all", "All"], ["model", "Model calls"], ["tool", "Tools"], ["policy", "Policy"], ["check", "Checks"]];
  VIEWS.runs = {
    build: function (root) {
      const U = ui.runs = { filter: "all", query: "", tab: pendingRunTab || "summary", detailFor: null, evFilter: "all", evQuery: "", jobsRunning: null,
        listPage: h("div", { class: "stack g4" }), detailPage: h("div", { class: "stack g4", hidden: true }), filterHost: h("div"), listHost: h("div", { class: "stack g3" }) };
      U.search = searchBox({ id: "runs-search", label: "Search runs", placeholder: "Search objective or ID", onInput: function (q) { U.query = q; renderRunList(); } });
      put(U.listPage,
        pageHead({ title: "Runs & traces", info: "Every job the workforce ran, with its audit trail. The server lists the 30 most recent. A queued or running job is checked every 3 seconds while this page is visible.\nTimes are in this browser's time zone; hover a time for the exact local and UTC values.",
          actions: [btn("New run", function () { openNewRun(); }, { cls: "primary", icon: "play" })] }),
        h("div", { class: "toolbar" }, U.filterHost, h("span", { class: "spacer" }), U.search, U.pickHost = h("div")),
        rowKeys(U.listHost), U.goneHost = h("div"));
      put(root, U.listPage, U.detailPage);
    },
    enter: function (arg, fromUser) {
      const U = ui.runs, J = state.jobs;
      if (arg) {
        if (J.selected !== arg) { J.selected = arg; J.detail = null; J.detailError = null; J.artifact = null; }
        U.focusDetail = !!fromUser;
      }
      U.listPage.hidden = !!arg; U.detailPage.hidden = !arg;
      if (arg) renderRunDetail(); else renderRunList();
      loadRuns();
    },
    leave: function () { clearTimeout(jobTimer); jobTimer = null; },
    reload: function () { loadRuns(); },
    crumbs: function () { return state.arg ? [code(state.arg)] : []; },
    onSystem: function () {
      const U = ui.runs, s = state.system || {};
      if (s.jobs_running !== U.jobsRunning) { U.jobsRunning = s.jobs_running; if (!jobTimer) loadRuns(); }
    },
    onVisible: function () { loadRuns(); }
  };
  async function loadRuns() {
    clearTimeout(jobTimer); jobTimer = null;
    if (!ui.runs) return;
    const detail = state.view === "runs" && !!state.arg;
    await Promise.all([fetchJobList().then(function () { if (ui.runs && state.view === "runs" && !state.arg) renderRunList(); }), detail ? loadJobDetail() : null]);
    scheduleJobPoll();
  }
  function scheduleJobPoll() {
    // The timer is shared with the workspace. A load that finishes after the reader has moved there
    // must leave the workspace's timer alone.
    if (state.view !== "runs") return;
    clearTimeout(jobTimer); jobTimer = null;
    const J = state.jobs;
    if (!state.token || document.hidden) return;
    if (!((state.arg && jobActive(J.detail)) || (J.list || []).some(jobActive))) return;
    jobTimer = setTimeout(function () { jobTimer = null; loadRuns(); }, JOB_POLL_MS);
  }

  // ---- list
  function renderRunList() {
    const J = state.jobs, U = ui.runs;
    if (!U || U.listPage.hidden) return;
    const list = J.list || [];
    const counts = RUN_FILTERS.map(function (f) { return J.list ? list.filter(f.test).length : undefined; });
    swapIfChanged(U.filterHost, counts.join(","), function () {
      return [segmented({ label: "Filter runs by state", value: U.filter,
        options: RUN_FILTERS.map(function (f, i) { return { value: f.value, label: f.label, tip: f.tip, count: counts[i] }; }),
        onChange: function (v) { U.filter = v; renderRunList(); } })];
    });
    if (U.filterHost.firstChild && U.filterHost.firstChild.set) U.filterHost.firstChild.set(U.filter);
    const host = U.listHost, out = [], del = canDeleteRuns();
    // choosing several: a quiet button, and while it is on, one line with what can be done
    const picked = U.picked = U.picked ? new Set(Array.from(U.picked).filter(function (id) { return (J.list || []).some(function (j) { return j.id === id && !keepRun(j); }); })) : null;
    swapIfChanged(U.pickHost, [del, !!picked, picked ? picked.size : 0, (J.list || []).length > 1].join(), function () {
      if (!del || (J.list || []).length < 2) return [];
      if (!picked) return [btn("Select", function () { U.picked = new Set(); renderRunList(); }, { cls: "sm ghost", id: "runs-pick", tip: "Choose several runs to delete." })];
      return [h("div", { class: "row tight" }, btn(picked.size ? "Delete " + picked.size + "…" : "Delete…", function () {
        deleteRuns(J.list.filter(function (j) { return picked.has(j.id); }), function () { U.picked = null; renderRunList(); });
      }, { cls: "sm danger", id: "runs-pick-del", icon: "trash" }), btn("Cancel", function () { U.picked = null; renderRunList(); }, { cls: "sm ghost", id: "runs-pick" }))];
    });
    const pd = document.getElementById("runs-pick-del");
    if (pd) pd.disabled = !picked || !picked.size;
    swapIfChanged(U.goneHost, String(del), function () { return del ? [deletedRuns()] : []; });
    if (!J.list) {
      swap(host, [J.error ? errorBox("Could not load the runs: " + J.error, loadRuns) : h("div", { class: "card" }, skeleton(6))]);
      return;
    }
    if (J.error) out.push(staleBox("The last refresh failed: " + J.error));
    if (!list.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "runs", title: "No runs yet", text: "Start with the built-in example, or give it your own objective.",
        actions: [btn("New run", function () { openNewRun(); }, { cls: "primary", icon: "play" })] })));
      swap(host, out);
      return;
    }
    const test = RUN_FILTERS.find(function (f) { return f.value === U.filter; }).test;
    const rows = list.filter(function (j) { return test(j) && matches(U.query, [j.id, j.objective, j.example, j.status, j.error]); });
    if (!rows.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "search", title: "No run matches", text: "",
        actions: [btn("Clear filters", function () { U.filter = "all"; U.query = ""; U.search.input.value = ""; renderRunList(); }, { cls: "sm" })] })));
      swap(host, out);
      return;
    }
    out.push(table({ caption: "Runs", key: "runs",
      cols: (picked ? [{ label: "Select", cls: "nowrap pick-cell" }] : []).concat([{ label: "Status", cls: "nowrap st-cell" }, { label: "Run", head: true, cls: "fill" }, { label: "Started", cls: "nowrap" }, { label: "Duration", cls: "num opt2" }, { label: "", cls: "nowrap row-acts" }]),
      rows: rows.map(function (j) {
        const bits = [j.example ? "example " + String(j.example) : null].concat(runOptionBits(j)).filter(Boolean);
        const keep = keepRun(j), flip = function () { if (keep) return; if (picked.has(j.id)) picked.delete(j.id); else picked.add(j.id); renderRunList(); };
        const box = picked ? h("input", { type: "checkbox", id: "pick-" + idOf(j.id), "aria-label": "Select " + compact(wsRunName(j), 80), "data-tip": keep || null, onclick: function (ev) { ev.stopPropagation(); flip(); } }) : null;
        if (box) { box.checked = picked.has(j.id); box.disabled = !!keep; }
        return { selected: !!picked && picked.has(j.id), onClick: picked ? flip : function () { openJob(j.id); }, cells: (picked ? [box] : []).concat([
          jobStatusEl(j),
          h("div", { class: "cell-main" },
            h("button", { type: "button", class: "rowbtn clamp-1", id: "job-" + idOf(j.id), "data-rowbtn": "", "data-tip": j.objective && String(j.objective).length > 90 ? compact(j.objective, 600) : null,
              onclick: function () { openJob(j.id); } }, j.objective ? compact(j.objective, 200) : j.id),
            h("span", { class: "cell-sub" }, h("span", { class: "mono" }, j.id), bits.map(function (b) { return " · " + b; })),
            j.error ? h("span", { class: "cell-sub cell-err clamp-1", "data-tip": String(j.error).length > 90 ? compact(j.error, 600) : null }, compact(j.error, 180)) : null),
          timeEl(j.started_at || j.created_at, true),
          j.started_at ? between(j.started_at, j.finished_at || null) : null,
          h("span", { class: "row nowrap tight" }, iconBtn("workspace", "Open " + j.id + " in the agent workspace", function () { openWorkspace(j.id); }, { cls: "sm act-ws", tip: "Open in the agent workspace" }),
            del ? runBin(j, keep) : null)]) };
      }) }));
    swap(host, out);
  }

  function runBin(j, keep) {
    const b = iconBtn("trash", "Delete " + compact(wsRunName(j), 60), function () { if (!keep) deleteRuns([j], function () { renderRunList(); }); }, { cls: "sm act-del", tip: keep || "Delete…", id: "bin-" + idOf(j.id) });
    if (keep) b.setAttribute("aria-disabled", "true");
    return b;
  }
  // Which runs were deleted, when and by whom. It holds nothing of what they were about.
  function deletedRuns() {
    return details("runs-gone", "Deleted runs", function () {
      const host = h("div", null, loading());
      api("/api/deleted-jobs").then(function (r) {
        const rows = r.deleted || [];
        swap(host, [rows.length ? table({ caption: "Deleted runs", key: "runs-gone", plain: true, cols: [{ label: "Run", head: true }, { label: "Had ended as" }, { label: "Deleted" }, { label: "By" }, { label: "Removed", cls: "num" }, { label: "Record hash", tip: "SHA-256 of the record and its audit trail as they were. It can prove what a kept copy says." }],
          rows: rows.map(function (d) { return [h("span", { class: "mono xs" }, d.job_id), statusEl("job", d.status), timeEl(d.deleted_at, true), d.deleted_by === "operator" ? "you" : String(d.deleted_by), plural(d.files || 0, "file") + ", " + plural(d.events || 0, "event"), hashEl(d.record_sha256, 12)]; }) }) : muted("None.")]);
      }, function (err) { if (!isAuth(err)) swap(host, [errorBox(errText(err))]); });
      return host;
    });
  }

  // ---- what a run can be started with, and what it was started with
  // Self-correction rounds and the agent memory exist only on a server that says so (/api/system → features).
  // On a Spark that runs an earlier version the page does not offer them: that server would ignore them silently.
  const MEMORY_MODE = { off: "Off", read: "Uses notes", read_write: "Uses and adds notes" };
  function runFeatures() {
    const f = state.system && state.system.features && typeof state.system.features === "object" ? state.system.features : null;
    const sc = f && f.self_correction && typeof f.self_correction === "object" ? f.self_correction : null;
    const am = f && f.agent_memory && typeof f.agent_memory === "object" ? f.agent_memory : null;
    return { known: !!f, asked: !!state.system, maxRounds: sc && isNum(sc.max_rounds) ? Math.max(0, Math.min(5, Math.floor(sc.max_rounds))) : 0,
      memory: !!(am && am.enabled), memoryThere: !!am, notes: am && am.notes && typeof am.notes === "object" ? am.notes : null };
  }
  function memoryModeLabel(mode) { return own(MEMORY_MODE, mode) || String(mode); }
  // {known, rounds, memory} from a job record (its budgets) or from a row of the job list
  function runOptions(job) {
    const j = job && typeof job === "object" ? job : {}, b = j.budgets && typeof j.budgets === "object" ? j.budgets : j;
    return { known: own(b, "self_correction") !== undefined || own(b, "memory") !== undefined,
      auto: b.self_correction === null, rounds: isNum(b.self_correction) && b.self_correction > 0 ? b.self_correction : 0, memory: typeof b.memory === "string" && own(MEMORY_MODE, b.memory) ? b.memory : "off" };
  }
  function runOptionBits(job) {
    const o = runOptions(job), bits = [execBit(job)].filter(Boolean);
    if (o.rounds) bits.push(plural(o.rounds, "correction round"));
    if (o.memory !== "off") bits.push(memoryModeLabel(o.memory).toLowerCase());
    return bits;
  }

  // ---- new run
  // Returns true when the server accepted the run.
  async function submitJob(body, btnEl, msgEl, onOk, view) {
    if (locked(btnEl)) return false;
    lock(btnEl, true);
    msgEl.textContent = "";
    try {
      const r = (await api("/api/jobs", { method: "POST", body: body })) || {};
      if (onOk) onOk();
      if (view !== "workspace") notify("ok", "Run " + r.job_id + " submitted (" + (r.status || "queued") + ").");      // there the graph shows it
      refreshSystem();
      if (view === "workspace" && ui.ws) ui.ws.asked = r.job_id;
      if (r.job_id) go(view || "runs", r.job_id);
      return true;
    } catch (err) {
      if (!isAuth(err)) msgEl.textContent = "The run was not submitted: " + errText(err);
      return false;
    } finally {
      lock(btnEl, false);
    }
  }

  // ---- documents for a run: files and folders from this computer, or a folder that is already on the Spark
  function fsize(n) {                  // 1 MB = 1024 kB, as the server counts
    if (!isNum(n)) return "";
    if (n < 1024) return n + " B";
    if (n < 1048576) return Math.max(1, Math.round(n / 1024)) + " kB";
    const unit = n < 1073741824 ? [1048576, " MB"] : n < 1099511627776 ? [1073741824, " GB"] : [1099511627776, " TB"];
    return (n / unit[0]).toFixed(1).replace(/\.0$/, "") + unit[1];
  }
  // What this server takes as uploads: {limits, storage, reading}, or null for a server that only knows folders.
  async function uploadSupport() {
    if (state.uploads !== undefined) return state.uploads;
    try {
      const r = await api("/api/uploads");
      state.uploads = r && r.enabled && r.limits ? r : null;
      state.uploadsAt = Date.now();
    } catch (err) {
      if (isAuth(err) || (err.status !== 404 && err.status !== 405)) throw err;
      state.uploads = null;
    }
    return state.uploads;
  }
  // Resolves to true when the Spark confirmed that the upload is gone.
  function discardUpload(id) {
    return api("/api/uploads/" + encodeURIComponent(id) + "/discard", { method: "POST", quietAuth: true }).then(function () { return true; }, function () { return false; });
  }
  // Why a file that came inside a folder is left out, or null. The server applies the same rule
  // (the two lists are mirrored from it): version control, dependency caches, operating-system litter.
  function leftOut(path) {
    const parts = String(path).split("/");
    for (let i = 0; i < parts.length - 1; i++) if (MIRROR.skip_dirs.indexOf(parts[i]) >= 0) return parts[i];
    return MIRROR.skip_files.indexOf(parts[parts.length - 1]) >= 0 ? parts[parts.length - 1] : null;
  }
  // Every file under a dropped folder, as {file, path}. A folder that is left out is not even opened.
  function walkEntry(entry, prefix, out, tally) {
    return new Promise(function (resolve) {
      if (tally.stop) { resolve(); return; }
      if (entry.isFile) {
        entry.file(function (f) { out.push({ file: f, path: prefix + entry.name }); if (out.length >= tally.max) tally.stop = true; resolve(); },
          function () { tally.unread += 1; resolve(); });
        return;
      }
      if (!entry.isDirectory) { resolve(); return; }
      if (MIRROR.skip_dirs.indexOf(entry.name) >= 0) { tally.skipped[entry.name] = (tally.skipped[entry.name] || 0) + 1; resolve(); return; }
      const reader = entry.createReader();
      const more = function () {                                   // a folder is listed in batches until a batch comes back empty
        reader.readEntries(function (batch) {
          if (!batch.length || tally.stop) { resolve(); return; }
          Array.prototype.reduce.call(batch, function (p, child) { return p.then(function () { return walkEntry(child, prefix + entry.name + "/", out, tally); }); }, Promise.resolve()).then(more);
        }, function () { tally.unread += 1; resolve(); });
      };
      more();
    });
  }
  // Sends one file. A file larger than a part goes in parts, each continuing exactly where the last
  // one ended; a part that fails is asked about and sent again, so a dropped connection costs one part.
  async function sendFile(uploadId, e, lim, onBytes, alive) {
    // A Spark that still runs the earlier upload code knows no parts: it takes a file whole and its answer is final.
    const base = "/api/uploads/" + encodeURIComponent(uploadId) + "/files", size = e.file.size, part = lim.part_bytes || Infinity;
    const q = "name=" + encodeURIComponent(e.path) + (lim.part_bytes ? "&size=" + size : "");
    // Tried again: a connection that dropped, a gateway that could not reach the Spark, a part out of step. A refusal
    // (no room, too large, not signed in) is an answer and is not asked for again.
    const retry = function (err, tries) { return !isAuth(err) && (!err.status || err.status === 409 || err.status === 502 || err.status === 503 || err.status === 504) && tries <= 4; };
    let r = null, tries = 0;
    while (!r) {                                                      // the server answers a repeated first request as it did the first time
      try { r = (await api(base + "?" + q, { method: "POST", raw: size > part ? e.file.slice(0, part) : e.file })) || {}; }
      catch (err) {
        if (!alive() || !retry(err, ++tries) || err.status === 409) throw err;
        await new Promise(function (res) { setTimeout(res, 400 * tries * tries); });
      }
    }
    if (!lim.part_bytes) r.complete = true;
    onBytes(Math.min(size, part));
    let at = isNum(r.received) ? r.received : Math.min(size, part);
    tries = 0;
    while (!r.complete) {
      if (!alive()) throw ApiError("The dialog was closed.", 0, "cancelled");
      const stored = r.name, end = Math.min(size, at + part);
      try {
        r = (await api(base + "/" + encodeURIComponent(stored) + "/parts?offset=" + at + "&" + q, { method: "POST", raw: e.file.slice(at, end) })) || {};
        onBytes(end - at); at = isNum(r.received) ? r.received : end; tries = 0;
        if (!r.name) r.name = stored;
      } catch (err) {
        if (!retry(err, ++tries)) throw err;
        await new Promise(function (res) { setTimeout(res, 400 * tries * tries); });
        try {
          const seen = (await api(base + "/" + encodeURIComponent(stored))) || {};        // how much of it arrived
          if (isNum(seen.received)) at = seen.received;
          r = { name: stored, complete: !!seen.complete && at >= size };
        } catch (err2) {                                              // still no answer: the part is tried again, as often as allowed
          if (!retry(err2, tries)) throw err2;
        }
      }
    }
    return r;
  }
  // openNewRun({objective, review, documents, hadDocs}). Documents can be uploaded right here, any
  // kind of file and whole folders: they are sent when the run is started, and the run is created
  // only after the server has taken every one of them.
  // Sends every file of a run, three at a time. Returns {id, documents}; when a file is refused or the
  // connection is lost for good, nothing is kept on the Spark. alive(): is the form still there; say(text); draw().
  async function uploadFiles(docs, alive, tell, draw) {
    const made = await api("/api/uploads", { method: "POST" });
    const lim = made.limits || docs.support.limits, queue = docs.files.slice();
    const total = queue.reduce(function (a, e) { return a + e.file.size; }, 0);
    let done = 0, failed = null;
    docs.sent = 0;
    const say = function () { tell("Uploading: " + done + " of " + docs.files.length + " files, " + fsize(docs.sent) + " of " + fsize(total)); };
    const worker = async function () {
      while (queue.length && !failed) {
        const e = queue.shift();
        if (!alive()) { failed = ApiError("The dialog was closed.", 0, "cancelled"); return; }
        e.state = "uploading"; draw();
        try {
          const r = await sendFile(made.upload_id, e, lim, function (n) { docs.sent += n; say(); }, function () { return alive() && !failed; });
          if (r.skipped) { docs.files = docs.files.filter(function (x) { return x !== e; }); docs.refusedByServer = (docs.refusedByServer || 0) + 1; }
          else { e.state = "done"; e.stored = r.name || null; e.kind = r.type ? String(r.type) : null; e.note = r.note ? String(r.note) : null; }
          done += 1; say(); draw();
        } catch (err) {
          if (!failed) {
            if (!isAuth(err) && err.status >= 400 && err.status < 500) e.refused = "Not accepted";
            err.fileName = e.path;
            failed = err;
          }
          return;
        }
      }
    };
    say();
    try {
      await Promise.all([worker(), worker(), worker()]);
      if (failed) throw failed;
      return { id: made.upload_id, documents: made.documents };
    } catch (err) {
      err.removed = await discardUpload(made.upload_id);
      docs.files.forEach(function (e) { e.state = "ready"; e.stored = null; e.note = null; e.kind = null; });
      throw err;
    }
  }
  function openNewRun(prefill) {
    const pre = prefill || {}, s = state.system || {};
    const ex = state.jobs.examples && typeof state.jobs.examples === "object" ? state.jobs.examples : {};
    const names = Object.keys(ex);
    if (names.indexOf(EXAMPLE_JOB) < 0) names.unshift(EXAMPLE_JOB);
    const objective = h("textarea", { id: "job-objective", rows: "4", maxlength: "4000", required: true, placeholder: "Describe what the workforce should produce" });
    objective.value = pre.objective || "";
    const review = h("input", { type: "checkbox", id: "job-review" });
    review.checked = !!pre.review;
    const msg = h("p", { class: "form-msg", role: "alert" });
    const progress = h("p", { class: "small muted", role: "status" });
    const submit = h("button", { type: "submit", class: "btn primary", form: "job-form" }, icon("play"), "Start run");
    const live = { open: true };
    const docs = { mode: pre.documents ? "folder" : "upload", files: [], support: undefined, seq: 0, busy: false, skipped: Object.create(null), unread: 0, cut: false, sent: 0 };
    const folder = h("input", { type: "text", id: "job-documents", autocomplete: "off", spellcheck: "false", "aria-label": "Documents folder on the Spark", "aria-describedby": "job-documents-help", placeholder: "synthetic/vendor_review" });
    folder.value = pre.documents || "";
    const picker = h("input", { type: "file", id: "job-files", class: "vh", multiple: true, tabindex: "-1", "aria-hidden": "true" });
    const dirPicker = h("input", { type: "file", id: "job-folder", class: "vh", multiple: true, tabindex: "-1", "aria-hidden": "true" });
    dirPicker.webkitdirectory = true;
    const modeHost = h("div"), docsBody = h("div", { class: "stack g2" });
    const docsBox = h("fieldset", { class: "bare", "aria-labelledby": "job-docs-label" }, modeHost, docsBody, picker, dirPicker);
    const SHOWN = 40;

    const checkFiles = function () {
      const sup = docs.support, lim = sup ? sup.limits : null, room = sup && sup.storage ? sup.storage.available_bytes : null;
      let kept = 0, total = 0;
      docs.files.forEach(function (e) {
        e.error = e.refused || null;
        if (e.error) return;
        if (lim && lim.max_file_bytes && e.file.size > lim.max_file_bytes) e.error = "Larger than " + fsize(lim.max_file_bytes);
        else if (lim && kept >= lim.max_files) e.error = "More than " + fint(lim.max_files) + " files";
        else if (lim && lim.max_total_bytes && total + e.file.size > lim.max_total_bytes) e.error = "Over " + fsize(lim.max_total_bytes) + " in total";
        else if (isNum(room) && total + e.file.size > room) e.error = "No room on the Spark";
        else { kept += 1; total += e.file.size; }
      });
    };
    // list: [{file, path}], where path is the file's name or its path inside a folder that was chosen
    const addFiles = function (list) {
      const have = Object.create(null);
      docs.files.forEach(function (e) { have[e.path + "|" + e.file.size + "|" + e.file.lastModified] = true; });
      list.forEach(function (item) {
        const path = String(item.path || item.file.name).replace(/^\/+/, ""), key = path + "|" + item.file.size + "|" + item.file.lastModified;
        if (have[key]) return;
        const why = path.indexOf("/") >= 0 ? leftOut(path) : null;
        if (why) { docs.skipped[why] = (docs.skipped[why] || 0) + 1; return; }
        have[key] = true;
        docs.files.push({ id: ++docs.seq, file: item.file, path: path, state: "ready", stored: null, note: null, refused: null, error: null });
      });
      msg.textContent = "";
      checkFiles();
      drawDocs();
    };
    const fileRow = function (e) {
      const status = e.error ? st("bad", e.error) : e.state === "uploading" ? st("run", "Uploading") : e.state === "done" ? st("ok", e.kind || "Uploaded") : null;
      const remove = iconBtn("x", "Remove " + e.path, function () {
        docs.files = docs.files.filter(function (x) { return x !== e; });
        msg.textContent = "";
        checkFiles(); drawDocs();
        focusLater(document.getElementById("job-choose"));
      }, { cls: "sm", tip: false, id: "job-file-rm-" + e.id });
      return h("li", { class: e.error ? "bad" : null }, icon("file", "muted"),
        h("span", { class: "grow file-name" }, h("span", { class: "trunc", title: e.path }, e.path),
          e.stored && e.stored !== e.path ? h("span", { class: "xs muted" }, "stored as " + e.stored) : null,
          e.note ? h("span", { class: "xs muted" }, e.note) : null),
        h("span", { class: "num xs muted nowrap" }, fsize(e.file.size)), status, remove);
    };
    const readingNotes = function (rd) {
      const out = [];
      if (!rd) return out;
      if (rd.problem) out.push("The Spark could not check which files it can read (" + compact(rd.problem, 120) + ").");
      if (!rd.pdf) out.push("PDF files are kept but not read: no PDF reader on the Spark.");
      if (!rd.office) out.push("Old Office formats (.doc, .xls, .ppt, .rtf) are kept but not read: no LibreOffice on the Spark.");
      if (!rd.vision_model && !rd.ocr) out.push("Pictures and scans are kept but not read: no model with verified image input, and no OCR engine.");
      return out;
    };
    let drawAt = 0, drawTimer = null;
    const drawSoon = function () {                                    // while files are going out the list changes many times a second
      if (drawTimer) return;
      drawTimer = setTimeout(function () { drawTimer = null; if (live.open) drawDocs(); }, Math.max(0, 250 - (Date.now() - drawAt)));
    };
    const drawDocs = function () {
      const sup = docs.support, lim = sup ? sup.limits : null;
      drawAt = Date.now();
      docsBox.disabled = docs.busy;
      if (sup === undefined) { swap(docsBody, [skeleton(2)]); return; }
      const out = [];
      // A Spark that has not been updated yet takes text files only, whole, within its fixed limits. The page says
      // so instead of promising what that server will refuse.
      const early = !!sup && !lim.part_bytes;
      if (sup && docs.mode === "upload") {
        const choose = btn("Choose files…", function () { picker.click(); }, { cls: "sm", icon: "upload", id: "job-choose" });
        const chooseDir = early ? null : btn("Choose a folder…", function () { dirPicker.click(); }, { cls: "sm", icon: "layers", id: "job-choose-folder" });
        const zone = h("div", { class: "dropzone", id: "job-drop" }, icon("upload", "lg"),
          h("div", { class: "stack" }, h("span", { class: "row g2 wrap" }, early ? "Drop files here, or" : "Drop files or folders here, or", choose, chooseDir),
            h("span", { class: "xs muted" }, early
              ? "This Spark runs an earlier version that takes text files only (.txt, .md, .csv, .json and similar): up to " + fint(lim.max_files) + " files of " + fsize(lim.max_file_bytes) + " each."
              : "Any kind of file" + (sup.storage && isNum(sup.storage.available_bytes) ? " · " + fsize(sup.storage.available_bytes) + " free on the Spark" : ""))));
        zone.addEventListener("dragover", function (ev) { ev.preventDefault(); zone.classList.add("over"); });
        zone.addEventListener("dragleave", function (ev) { if (!zone.contains(ev.relatedTarget)) zone.classList.remove("over"); });
        zone.addEventListener("drop", function (ev) {
          ev.preventDefault();
          zone.classList.remove("over");
          if (docs.busy) return;
          const dt = ev.dataTransfer, found = [], waits = [];
          const tally = { max: (lim.max_files || 20000) + 1, stop: false, unread: 0, skipped: docs.skipped };
          Array.prototype.forEach.call(dt && dt.items ? dt.items : [], function (item, i) {
            const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
            if (entry && entry.isDirectory) waits.push(walkEntry(entry, "", found, tally));
            else if (item.kind === "file") { const f = item.getAsFile() || dt.files[i]; if (f) found.push({ file: f, path: f.name }); }
          });
          if (!(dt && dt.items && dt.items.length)) Array.prototype.forEach.call(dt ? dt.files : [], function (f) { found.push({ file: f, path: f.name }); });
          if (waits.length) progress.textContent = "Looking through the folder…";
          Promise.all(waits).then(function () {
            progress.textContent = "";
            docs.unread += tally.unread; docs.cut = docs.cut || tally.stop;
            if (live.open) addFiles(found);
          });
        });
        out.push(zone);
        if (docs.files.length) {
          const bad = docs.files.filter(function (e) { return e.error; });
          const first = bad.concat(docs.files.filter(function (e) { return !e.error; })).slice(0, SHOWN);      // what needs attention is listed first
          const total = docs.files.reduce(function (a, e) { return a + e.file.size; }, 0);
          const rows = first.map(fileRow);
          if (docs.files.length > first.length) rows.push(h("li", { class: "muted small" }, "… and " + fint(docs.files.length - first.length) + " more"));
          out.push(h("div", { class: "row g2 wrap small" }, h("span", { class: "grow", id: "job-files-total" }, plural(docs.files.length, "file") + ", " + fsize(total)
            + (bad.length ? " · " + bad.length + " cannot be sent" : "")),
            docs.files.length > 1 ? btn("Remove all", function () { docs.files = []; docs.skipped = Object.create(null); docs.unread = 0; docs.cut = false; msg.textContent = ""; drawDocs(); focusLater(document.getElementById("job-choose")); }, { cls: "sm ghost", id: "job-files-clear" }) : null));
          out.push(h("ul", { class: "file-list plain", "aria-label": "Files to upload" }, rows));
        }
        const skippedNames = Object.keys(docs.skipped);
        if (skippedNames.length) out.push(h("span", { class: "field-hint", id: "job-left-out" }, "Left out of the folders: "
          + skippedNames.map(function (k) { return MIRROR.skip_dirs.indexOf(k) >= 0 ? k + " folders" + (docs.skipped[k] > 1 ? " (" + docs.skipped[k] + ")" : "") : plural(docs.skipped[k], k + " file"); }).join(", ") + "."));
        if (docs.refusedByServer) out.push(h("span", { class: "field-hint" }, plural(docs.refusedByServer, "file") + " of a kind the Spark leaves out (version control, caches) " + (docs.refusedByServer === 1 ? "was" : "were") + " not taken."));
        if (docs.unread) out.push(h("span", { class: "field-hint" }, plural(docs.unread, "item") + " in the folder could not be opened by the browser and " + (docs.unread === 1 ? "is" : "are") + " not in the list."));
        if (docs.cut) out.push(h("span", { class: "field-hint" }, "The folder holds more files than one upload takes (" + fint(lim.max_files) + "); the rest is not in the list."));
        // what this Spark cannot read is said before the files go out; how uploading works is behind the label's hint
        const cannot = early ? [] : readingNotes(sup.reading);
        if (cannot.length) out.push(h("span", { class: "field-hint", id: "job-documents-help" }, cannot.join(" ")));
      } else {
        out.push(folder, h("span", { class: "field-hint", id: "job-documents-help" }, "A folder inside the server's data directory."
          + (pre.documents ? " The earlier run used this one." : pre.hadDocs ? " The earlier run had documents; its folder is not recorded, so enter it again." : "")));
      }
      swap(docsBody, out);
    };
    picker.addEventListener("change", function () { addFiles(Array.prototype.map.call(picker.files, function (f) { return { file: f, path: f.name }; })); picker.value = ""; });
    dirPicker.addEventListener("change", function () { addFiles(Array.prototype.map.call(dirPicker.files, function (f) { return { file: f, path: f.webkitRelativePath || f.name }; })); dirPicker.value = ""; });
    const uploadAll = function () { return uploadFiles(docs, function () { return live.open; }, function (t) { progress.textContent = t; }, drawSoon); };
    // How the agents work: both settings are off unless chosen, and are offered only when this server has them.
    const feat = runFeatures();
    const modes = execFeature();                      // with modes, how often a check may send work back is the path's to decide unless it is set here
    const opt = { mode: pre.mode || "auto", rounds: modes && (pre.rounds === undefined || pre.rounds === null) ? null : Math.min(feat.maxRounds, Math.max(0, Math.floor(Number(pre.rounds) || 0))), memory: feat.memory && own(MEMORY_MODE, pre.memory) ? pre.memory : "off" };
    const howParts = [];
    if (modes) {
      const says = h("p", { class: "field-hint", id: "job-mode-line" }, EXEC_MODES[own(EXEC_MODES, opt.mode) ? opt.mode : "auto"].line);
      howParts.push(h("div", { class: "field", id: "job-mode" }, h("span", { class: "row tight" }, h("span", { class: "field-label" }, "Execution"),
          hint("How much planning, thinking and AI checking the run gets. Every mode uses the same permissions, policy checks and approvals, and a program checks every answer.", "the execution mode")),
        h("div", null, execPicker("job-mode-pick", opt.mode, function (m) { opt.mode = m; says.textContent = EXEC_MODES[m].line; })), says));
    }
    if (feat.maxRounds > 0) {
      const choices = (modes ? [{ value: null, label: "By mode" }] : []).concat([{ value: 0, label: "Off" }]);
      for (let n = 1; n <= feat.maxRounds; n++) choices.push({ value: n, label: plural(n, "round") });
      howParts.push(h("div", { class: "field", id: "job-sc" }, h("span", { class: "row tight" }, h("span", { class: "field-label" }, "Self-correction"),
          hint("When a check finds problems, the work goes back to be corrected and is checked again, up to this many times for each check. "
            + (modes ? "By mode: Deep has one round, Standard one when a second agent checks, Fast none. " : "") + "Off: every step runs once. Rounds take more time on the GPU; the run's record shows what each round found and what it cost.", "self-correction")),
        segmented({ label: "Self-correction rounds", value: opt.rounds, options: choices, onChange: function (v) { opt.rounds = v; } })));
    }
    if (feat.memory) {
      const active = feat.notes && isNum(feat.notes.active) ? feat.notes.active : null, held = feat.notes && isNum(feat.notes.flagged) ? feat.notes.flagged : 0;
      howParts.push(h("div", { class: "field", id: "job-mem" }, h("span", { class: "row tight" }, h("span", { class: "field-label" }, "Agent memory"),
          hint("Notes that earlier runs saved, or that you wrote, are kept on this Spark. Use notes: the working agents are given the notes that match this objective "
            + "and can look up more. Use and add notes: a run that passed its checks may also save a few new notes at the end. The verifier never sees a note.", "the agent memory")),
        h("div", { class: "row g3 wrap" }, segmented({ label: "Agent memory", value: opt.memory, onChange: function (v) { opt.memory = v; },
          options: [{ value: "off", label: "Off" }, { value: "read", label: "Use notes" }, { value: "read_write", label: "Use and add notes" }] }),
          linkBtn("job-mem-open", active !== null ? plural(active, "note") + (held ? ", " + held + " held back" : "") : "Open memory", function () { d.close(); go("memory"); }))));
    } else if (feat.memoryThere) {
      howParts.push(h("p", { class: "field-hint", id: "job-mem-off", "data-tip": "agent_memory.enabled in the Spark's settings." }, "Agent memory is switched off on this Spark."));
    }
    if (!feat.known && feat.asked) howParts.push(h("p", { class: "field-hint", id: "job-how-early" }, "Self-correction rounds and the agent memory are not offered here: this Spark runs an earlier version of the software that does not have them."
      + (swShown() ? " Software updates, in the gear menu, brings it up to date." : "")));
    const form = h("form", { class: "stack g3", id: "job-form", novalidate: true },
      h("div", { class: "field" }, h("label", { for: "job-objective" }, "Objective"), objective),
      h("div", { class: "field" }, h("span", { class: "row tight" }, h("span", { class: "field-label", id: "job-docs-label" }, "Documents ", h("span", { class: "muted" }, "(optional)")),
        hint("Files are copied to the Spark (data/uploads) when the run starts and are read there; large files go in parts. A file is stored under a simplified name made from its name or folder path.", "documents")), docsBox),
      howParts,
      h("label", { class: "check", for: "job-review", "data-tip": "The result does not count as completed until an approver decides." }, review, h("span", null, "Hold the result for human review")),
      progress, msg);
    let d = null;
    const exampleRows = names.map(function (name) {
      const b = btn("Run example", null, { cls: "sm", id: "job-ex-" + idOf(name) });
      b.addEventListener("click", function () { if (!docs.busy) submitJob({ example: name }, b, msg, function () { d.close(); }); });
      return h("li", null, icon("flask", "muted"), h("span", { class: "grow" }, h("span", { class: "list-title" }, name), own(ex, name) ? h("span", { class: "list-sub" }, String(ex[name])) : null), h("span", { class: "list-end" }, b));
    });
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      if (docs.busy || locked(submit)) return;
      const text = objective.value.trim();
      if (!text) { msg.textContent = "Enter an objective."; objective.focus(); return; }
      const body = { objective: text, require_review: review.checked };
      if (feat.maxRounds > 0 && opt.rounds !== null) body.self_correction = opt.rounds;
      if (modes) body.execution_mode = opt.mode;
      if (feat.memory) body.memory = opt.memory;
      const uploading = !!docs.support && docs.mode === "upload" && docs.files.length > 0;
      if (!uploading && docs.mode === "folder" && folder.value.trim()) body.documents = folder.value.trim();
      let sent = null;
      if (uploading) {
        const bad = docs.files.filter(function (e) { return e.error; }).length;
        if (bad) { msg.textContent = "Remove the " + plural(bad, "file") + " marked as not usable, then start the run."; return; }
        docs.busy = true; lock(submit, true); msg.textContent = "";
        drawDocs();
        try {
          sent = await uploadAll();
        } catch (err) {
          docs.busy = false; lock(submit, false); progress.textContent = "";
          if (!live.open) return;
          checkFiles(); drawDocs();
          if (!isAuth(err)) msg.textContent = (err.fileName ? err.fileName + " was not accepted: " : "The files were not uploaded: ") + errText(err)
            + (err.removed ? " Nothing was kept on the Spark." : " What had arrived could not be removed just now; the Spark removes an upload that no run uses after a day.");
          return;
        }
        docs.busy = false; lock(submit, false);
        if (!live.open) { discardUpload(sent.id); return; }
        progress.textContent = plural(docs.files.length, "file") + " uploaded. Starting the run…";
        drawDocs();
        body.documents = sent.documents;
      }
      const ok = await submitJob(body, submit, msg, function () { d.close(); });
      if (!ok && sent) {                                             // the run was refused: do not leave its files behind
        await discardUpload(sent.id);
        docs.files.forEach(function (e) { e.state = "ready"; e.stored = null; e.note = null; e.kind = null; });
        progress.textContent = "";
        if (live.open) drawDocs();
      }
    });
    d = openDialog({
      title: "New run", cls: "wide",
      sub: s.active_model ? "Runs on " + shortModel(s.active_model) + " and occupies the GPU until it ends." : null,
      body: [
        s.active_model ? null : callout("warn", h("p", null, h("strong", null, "No production model is active. "), "Runs are refused until one is approved and activated.")),
        form,
        exampleRows.length ? h("section", { class: "section" }, h("h3", null, "Or try the built-in example"), h("ul", { class: "list example-list" }, exampleRows)) : null],
      foot: [btn("Cancel", function () { d.close(); }, { cls: "ghost" }), submit],
      onClose: function () { live.open = false; }
    });
    drawDocs();
    uploadSupport().then(function (sup) {
      docs.support = sup;
      if (!sup) docs.mode = "folder";
      else put(modeHost, segmented({ label: "Where the documents come from", value: docs.mode,
        options: [{ value: "upload", label: "Upload files", icon: "upload" }, { value: "folder", label: "Folder on the Spark", icon: "database" }],
        onChange: function (v) { docs.mode = v; msg.textContent = ""; drawDocs(); } }));
      if (live.open) { checkFiles(); drawDocs(); }
    }, function (err) {
      docs.support = null; docs.mode = "folder";                      // the folder field still works when the question itself failed
      if (live.open) { drawDocs(); if (!isAuth(err)) msg.textContent = "Could not ask the server about uploads (" + errText(err) + "). A folder on the Spark can still be named."; }
    });
    focusLater(objective);
    // the example descriptions come with the job list; ask for it when the dialog was opened from elsewhere
    if (!state.jobs.examples) fetchJobList();
    return d;
  }
  function runAgain(job) {
    const budgets = job.budgets && typeof job.budgets === "object" ? job.budgets : {}, r = job.result || {};
    if (job.example) {
      confirmDialog({ title: "Run this example again?", sub: String(job.example), confirmLabel: "Start run",
        lines: ["Submits the built-in example as a new run with the current production model.", "The run occupies the GPU until it ends."],
        run: async function () {
          const res = (await api("/api/jobs", { method: "POST", body: { example: job.example, require_review: !!budgets.require_review } })) || {};
          notify("ok", "Run " + res.job_id + " submitted (" + (res.status || "queued") + ").");
          refreshSystem();
          if (res.job_id) go("runs", res.job_id);
        } });
    } else {
      openNewRun({ objective: job.objective || "", review: !!budgets.require_review, documents: typeof budgets.documents === "string" ? budgets.documents : "",
        hadDocs: Array.isArray(r.documents) && r.documents.length > 0, rounds: runOptions(job).auto ? null : runOptions(job).rounds, memory: runOptions(job).memory, mode: (execOf(job) || {}).asked });
    }
  }
  function canDeleteRuns() { return !!(state.system && state.system.features && state.system.features.delete_runs); }
  function keepRun(j) { return jobActive(j) ? "Cancel the run first." : j.status === "awaiting_review" ? "Decide its approval first." : null; }
  // Deletes runs for good after one confirmation. done(ids) is told which ones are gone.
  function deleteRuns(jobs, done) {
    const many = jobs.length > 1, gone = [];
    approverDialog({ title: many ? "Delete " + jobs.length + " runs?" : "Delete this run?", sub: many ? null : wsRunName(jobs[0]), danger: true, submitLabel: "Delete",
      lines: [{ text: (many ? "Their" : "Its") + " answer, files, documents and audit trail are removed. This can't be undone.", warn: true },
        "Approval decisions and agent memory notes stay. The deletion itself is recorded."],
      run: async function (token) {
        const errors = [];
        for (const j of jobs.filter(function (x) { return gone.indexOf(x.id) < 0; })) {
          try { await api("/api/jobs/" + encodeURIComponent(j.id) + "/delete", { method: "POST", body: {}, approverToken: token }); }
          catch (err) { if (isAuth(err) || err.status === 403) throw err; if (err.status !== 404) { errors.push(errText(err)); continue; } }
          gone.push(j.id); state.runCache.delete(j.id);
        }
        if (state.jobs.list) state.jobs.list = state.jobs.list.filter(function (j) { return gone.indexOf(j.id) < 0; });
        if (gone.length) { done(gone); refreshSystem(); }
        if (errors.length) throw new Error((gone.length ? gone.length + " deleted. " : "") + errors.length + (errors.length === 1 ? " run was kept: " : " runs were kept: ") + errors[0]);
        notify("ok", many ? gone.length + " runs deleted." : "Run deleted.");
      } });
  }
  function confirmCancel(job) {
    confirmDialog({ title: "Cancel this run?", sub: job.id, confirmLabel: "Cancel the run", cancelLabel: "Keep it running", danger: true,
      lines: ["A queued run is cancelled at once; a running run stops before its next model call.", "Work recorded so far stays in the audit trail."],
      run: async function () {
        await api("/api/jobs/" + encodeURIComponent(job.id) + "/cancel", { method: "POST" });
        notify("ok", "Cancellation requested for run " + job.id + ".");
        if (state.view === "workspace") loadWorkspace(); else loadRuns();
      } });
  }

  // ---- detail
  async function loadJobDetail() {
    const J = state.jobs, id = J.selected;
    if (!id) return;
    if (!J.detail || J.detail.id !== id) renderRunDetail();
    const seq = ++seqs.job, wasActive = jobActive(J.detail) && J.detail.id === id;
    try {
      const job = await api("/api/jobs/" + encodeURIComponent(id));
      if (seq !== seqs.job || id !== state.jobs.selected) return;
      J.detail = job; J.detailError = null;
      if (wasActive && !jobActive(job)) {
        notify(job.status === "failed" ? "error" : "ok", "Run " + id + " ended: " + statusOf("job", job.status).label.toLowerCase() + (job.error ? " (" + job.error + ")." : "."));
        refreshSystem();
      }
    } catch (err) {
      if (isAuth(err) || seq !== seqs.job) return;
      J.detailError = errText(err);
    }
    if (state.token && state.view === "runs" && state.arg === id) renderRunDetail();
  }
  // The detail keeps its parts between polls: the head is refreshed every time, the open tab only
  // when what it shows changed, and event rows are appended, never rebuilt.
  function renderRunDetail() {
    const J = state.jobs, U = ui.runs, host = U.detailPage;
    if (!J.selected || host.hidden) return;
    const job = J.detail && J.detail.id === J.selected ? J.detail : null;
    if (!job) {
      U.detailFor = null;
      swap(host, [h("header", { class: "page-head" }, h("div", { class: "page-title" }, h("h1", { tabindex: "-1" }, "Run ", code(J.selected)))),
        J.detailError ? errorBox("Could not load this run: " + J.detailError, loadJobDetail) : h("div", { class: "card" }, skeleton(6))]);
      return;
    }
    if (U.detailFor !== job.id) {
      U.detailFor = job.id; U.panelKey = null; U.tabsKey = null; U.headSig = null; U.eventsBody = null; U.rendered = 0;
      U.head = h("div", { class: "stack g3" }); U.tabsHost = h("div");
      U.panel = h("div", { class: "tabpanel stack g4", role: "tabpanel", id: "run-panel", tabindex: "-1" });
      swap(host, [U.head, U.tabsHost, U.panel]);
    }
    U.run = deriveRun(job);
    renderRunHead(job);
    renderRunTabs(job);
    renderRunPanel(job);
    refreshStageInspector(job, U.run, "run");
    if (U.focusDetail) { U.focusDetail = false; focusLater(document.getElementById("run-title")); }
  }
  function jobMode(job) {
    const budgets = job.budgets && typeof job.budgets === "object" ? job.budgets : {};
    const mode = job.result && job.result.mode ? String(job.result.mode) : (budgets.mode ? String(budgets.mode) : null);
    return { mode: mode, evaluation: !!mode && /^evaluation/.test(mode), evaluationModel: budgets.evaluation_model || null, review: !!budgets.require_review };
  }
  function renderRunHead(job) {
    const U = ui.runs, run = U.run, active = jobActive(job), m = jobMode(job), r = job.result || {};
    const more = iconBtn("more", "More actions for this run", null, { cls: "outlined", id: "run-more" });
    menuBtn(more, function () {
      return [
        { label: "Copy run ID", icon: "copy", onSelect: function () { copyText(job.id, "Run ID"); } },
        r.trace_dir ? { label: "Copy trace folder path", icon: "copy", tip: "The request traces of this run are files on the Spark. The API does not serve them.", onSelect: function () { copyText(r.trace_dir, "Trace folder path"); } } : null,
        r.artifacts_dir ? { label: "Copy artifacts folder path", icon: "copy", onSelect: function () { copyText(r.artifacts_dir, "Artifacts folder path"); } } : null,
        canDeleteRuns() ? { sep: true } : null,
        canDeleteRuns() ? { label: "Delete run…", icon: "trash", danger: true, disabled: !!keepRun(job), tip: keepRun(job), onSelect: function () { deleteRuns([job], function () { state.jobs.detail = null; go("runs"); }); } } : null
      ];
    }, { label: "Run actions" });
    const facts = [statusBadge("job", job.status),
      m.evaluation ? badge("warn", "Evaluation", "An evaluation run, not production.") : null,
      job.cancel_requested && active ? badge("warn", "Cancelling", "Cancellation was requested. A running run stops before its next model call.") : null,
      h("span", { class: "mono", "data-tip": "Run ID" }, job.id)].filter(Boolean);
    if (job.started_at) facts.push(timeEl(job.started_at, true));
    if (job.started_at) facts.push(h("span", { class: "num", "data-tip": active ? "Running for" : "Duration" }, between(job.started_at, job.finished_at || null)));
    if (run.model) facts.push(linkBtn("run-model-link", shortModel(run.model), function () { openModel(run.model); }));
    const vd = r.verification && typeof r.verification === "object" ? r.verification : null;
    if (vd && vd.program) facts.push.apply(facts, checkMarks(job));
    else if (vd) facts.push(st(vd.passed ? "ok" : "warn", vd.passed ? "Verified" : "Verification did not pass"));
    // the title, buttons and notices are rebuilt only when what they say changed; the facts line follows the run
    const sig = [job.id, job.status, job.cancel_requested ? 1 : 0, m.evaluation ? 1 : 0, job.error || "", state.jobs.detailError || "", job.objective || ""].join("\u0000");
    if (sig === U.headSig && U.factsHost && U.factsHost.isConnected) {
      if (!busyIn(U.factsHost)) swap(U.factsHost, facts.map(function (f) { return h("span", null, f); }));
      return;
    }
    U.headSig = sig;
    U.factsHost = h("div", { class: "factline" }, facts.map(function (f) { return h("span", null, f); }));
    swap(U.head, [
      h("header", { class: "page-head run-head" },
        h("div", { class: "stack g2 grow" },
          h("div", { class: "page-title run-title" },
            h("h1", { id: "run-title", tabindex: "-1", class: "clamp-2", "data-tip": job.objective && String(job.objective).length > 160 ? compact(job.objective, 900) : null },
              job.objective ? String(job.objective) : job.example ? "Example: " + String(job.example) : ["Run ", h("span", { class: "mono" }, job.id)], h("span", { class: "vh" }, ", run " + job.id))),
          U.factsHost),
        h("div", { class: "page-actions" },
          btn(active ? "Watch in workspace" : "Open in workspace", function () { openWorkspace(job.id); }, { icon: "workspace", id: "run-open-ws", cls: active ? "primary" : "" }),
          active ? null : btn("Run again…", function () { runAgain(job); }, { icon: "refresh", id: "run-again" }),
          more,
          active && !job.cancel_requested ? btn("Cancel run…", function () { confirmCancel(job); }, { cls: "danger", id: "job-cancel" }) : null)),
      state.jobs.detailError ? staleBox("The last refresh failed: " + state.jobs.detailError) : null,
      job.error ? callout(job.status === "cancelled" ? "info" : "bad", h("p", null, String(job.error))) : null,
      active && job.waits ? callout("warn", h("p", null, h("strong", null, "Waiting for your answer. "), "The run has a question."), btn("Answer", function () { openWorkspace(job.id); }, { cls: "sm" })) : null,
      active ? null : abilityNotes(job),
      job.status === "awaiting_review" ? callout("warn", h("p", null, h("strong", null, "Held for review. "), "An approver decides whether it counts as completed."),
        btn("Open approvals", function () { go("approvals"); }, { cls: "sm" })) : null
    ]);
  }
  function renderRunTabs(job) {
    const U = ui.runs, r = job.result || {}, evs = Array.isArray(job.events) ? job.events.length : 0, arts = Array.isArray(r.artifacts) ? r.artifacts.length : 0;
    const v = r.verification, key = [evs > 0, arts, v ? v.passed : "-"].join("|");
    if (key === U.tabsKey) return;
    U.tabsKey = key;
    const items = [{ id: "summary", label: "Summary" }, { id: "trace", label: "Trace" }, { id: "events", label: "Events" },
      { id: "verification", label: "Verification" }, { id: "artifacts", label: "Artifacts", count: arts }, { id: "raw", label: "Raw" }];
    keepFocus(function () {
      U.bar = tabBar({ id: "run", label: "Run sections", items: items, value: U.tab, panelId: "run-panel",
        onChange: function (id) { U.tab = id; U.panelKey = null; renderRunPanel(state.jobs.detail); } });
      U.tabsHost.replaceChildren(U.bar);
    });
  }
  function renderRunPanel(job) {
    const U = ui.runs;
    if (!job || !U.panel) return;
    const r = job.result, evs = Array.isArray(job.events) ? job.events.length : 0;
    const resultKey = [job.status, job.finished_at || "", r ? "r" : "", job.error || ""].join("|");
    U.panel.setAttribute("aria-labelledby", U.bar.tabId(U.tab));
    if (U.tab === "events") { renderRunEvents(job); return; }
    const art = state.jobs.artifact;
    const live = jobActive(job) && (U.tab === "trace" || U.tab === "summary");
    const key = U.tab + "|" + resultKey + "|" + (live || U.tab === "trace" ? evs : "") + "|" + (U.tab === "artifacts" && art ? art.name + (art.loading ? "l" : art.error ? "e" : "t") : "");
    if (key === U.panelKey) return;
    if (live && U.panelKey && U.panelKey.indexOf(U.tab + "|") === 0 && selectionInside(U.panel)) return;      // do not wipe a selection during a live run
    U.panelKey = key; U.eventsBody = null;
    const out = [];
    if (U.tab === "summary") runSummary(job, out);
    else if (U.tab === "trace") runTrace(job, out);
    else if (U.tab === "verification") runVerification(job, out);
    else if (U.tab === "artifacts") runArtifacts(job, out);
    else out.push(h("div", { class: "row between" }, muted("The stored record, without the events."), copyBtn(function () { return pretty(jobWithoutEvents(job)); }, "Job record")),
      pre(pretty(jobWithoutEvents(job)), "tall"));
    swap(U.panel, out);
  }
  function jobWithoutEvents(job) {
    const copy = {};
    for (const k of Object.keys(job)) if (k !== "events") copy[k] = job[k];
    return copy;
  }

  // ---- summary tab
  function textList(title, items, none) {
    return h("div", { class: "stack" }, h("h4", null, title), Array.isArray(items) && items.length
      ? ul(items.map(function (x) { return typeof x === "string" ? x : compact(x, 300); }), "tight small")
      : muted(none));
  }
  function runSummary(job, out) {
    const U = ui.runs, run = U.run, r = job.result && typeof job.result === "object" ? job.result : null, m = jobMode(job), active = jobActive(job);
    const mt = r && r.metrics && typeof r.metrics === "object" ? r.metrics : null;
    const v = r && r.verification && typeof r.verification === "object" ? r.verification : null;

    // the answer leads, then which path the run took and what it cost; how it was started and its exact times are one step away
    const said = answerCard(job), exec = executionCard(job, run);
    if (said) out.push(said);
    if (exec) out.push(h("div", { class: "grid" }, exec));
    const metrics = card(null);
    if (mt) {
      const speed = run.modelSeconds > 0 && run.completionTokens > 0 ? run.completionTokens / run.modelSeconds : null;
      put(metrics.body, h("div", { class: "stats" },
        stat("Model calls", fint(mt.llm_calls)), stat("Tool calls", fint(mt.tool_calls), { tip: "Tool calls made by the agents. The orchestrator's own final write of report.md is in the audit trail but not in this count." }),
        stat("Refused by policy", fint(mt.policy_denials), { tip: "Tool calls refused by the policy gate before they could run." }),
        stat("Tokens in", fk(mt.prompt_tokens), { tip: "Prompt tokens of all model calls." }), stat("Tokens out", fk(mt.completion_tokens), { tip: "Completion tokens of all model calls." }),
        stat("Output speed", speed !== null ? fnum(speed, 1) : null, { unit: "tok/s", measure: speed !== null ? "derived" : null, tip: "Completion tokens divided by the time spent in model calls, both from this run's audit events." }),
        stat("Audit events", fint(mt.audit_events))));
    } else {
      put(metrics.body, active ? h("div", { class: "stats" }, stat("Model calls", fint(run.calls)), stat("Tool calls", fint(run.toolCalls)))
        : muted("No metrics: the run ended before a model was selected."));
    }
    put(metrics.body, details("run-facts", "Details", function () {
      return kv([
        ["Run", h("span", { class: "copyrow" }, h("span", { class: "grow mono xs" }, job.id), copyBtn(job.id, "Run ID"))],
        ["Example", job.example ? String(job.example) : "none"],
        m.mode ? ["Mode", m.mode + (m.evaluationModel ? " (evaluating " + m.evaluationModel + ")" : "")] : null,
        m.review ? ["Review", "Held for human review before it counts as completed"] : null,
        runOptions(job).known && !job.example ? ["Self-correction", runOptions(job).rounds ? "Up to " + plural(runOptions(job).rounds, "round") + " for each check" : runOptions(job).auto ? "Decided by the mode" : "Off"] : null,
        runOptions(job).known && !job.example ? ["Agent memory", memoryModeLabel(runOptions(job).memory)] : null,
        ["Created", timeEl(job.created_at)],
        ["Started", job.started_at ? timeEl(job.started_at) : "not started"],
        ["Finished", job.finished_at ? timeEl(job.finished_at) : (active ? "still " + job.status : null)]]);
    }));
    out.push(metrics);

    const mdl = r && r.model && typeof r.model === "object" ? r.model : null;
    const model = card("Model and routing");
    model.classList.add(exec ? "col-12" : "col-7");
    if (mdl) {
      const rt = run.routing ? run.routing.payload : null, alts = rt && Array.isArray(rt.alternatives) ? rt.alternatives : [];
      put(model.body, kv([
        ["Model", linkBtn(null, shortModel(mdl.model_id), function () { openModel(mdl.model_id); })],
        ["Profile", h("span", { class: "row tight" }, linkBtn(null, "Version " + mdl.profile_version, function () { openCookbook(mdl.model_id); }), statusEl("profile", mdl.profile_status))],
        ["Routing", mdl.routing ? String(mdl.routing) : null]]),
        details("run-model", "Details", function () {
          return kv([
            ["Model ID", String(mdl.model_id)], ["Revision", hashEl(mdl.revision, 12)], ["State at run time", statusEl("modelState", mdl.state)],
            ["Profile hash", hashEl(mdl.profile_hash, 16)], ["Policy hash", hashEl(mdl.policy_hash, 16)], ["Chat template", hashEl(mdl.chat_template_sha256, 16)],
            rt && isNum(rt.score) ? ["Router score", [fnum(rt.score, 4), rt.category ? " for " + rt.category : null, rt.switch_required ? " · model switch required" : " · no model switch"]] : null,
            rt ? ["Alternatives", alts.length ? ul(alts.map(function (a) { return a.model_id + " (score " + a.score + ")"; })) : "none eligible"] : null]);
        }));
    } else if (run.routing) {
      const rt = run.routing.payload, alts = Array.isArray(rt.alternatives) ? rt.alternatives : [];
      put(model.body, kv([
        ["Model", rt.model_id ? linkBtn(null, String(rt.model_id), function () { openModel(rt.model_id); }) : null],
        ["Prompt profile", isNum(rt.profile_version) ? "version " + rt.profile_version : null],
        ["Routing decision", rt.explanation ? String(rt.explanation) : null],
        ["Router score", isNum(rt.score) ? [fnum(rt.score, 4), rt.category ? " for " + rt.category : null, rt.switch_required ? " · model switch required" : " · no model switch"] : null],
        ["Alternatives", alts.length ? ul(alts.map(function (a) { return a.model_id + " (score " + a.score + ")"; })) : "none eligible"]]));
    } else {
      put(model.body, muted(active ? "The router has not picked a model yet." : "No model was selected for this run" + (r && r.error ? ": " + r.error : ".")));
    }
    const phases = card("Phase timings");
    phases.classList.add("col-5");
    let ph = r && r.phases && typeof r.phases === "object" ? r.phases : null;
    if (!ph) { ph = Object.create(null); run.stages.forEach(function (s) { if (s.key !== "plan" && s.done && s.info) ph[s.key] = s.info; }); }
    const phNames = Object.keys(ph);
    const total = phNames.reduce(function (a, k) { return a + (ph[k] && isNum(ph[k].seconds) ? ph[k].seconds : 0); }, 0);
    if (phNames.length && total > 0) {
      const bar = h("div", { class: "segbar", role: "img", "aria-label": "Share of time per phase: " + phNames.map(function (k) { return k + " " + fnum((ph[k].seconds || 0) / total * 100, 0) + "%"; }).join(", ") });
      phNames.forEach(function (k) { const seg = h("span", { "data-tip": k + " · " + duration(ph[k].seconds) }); seg.style.width = ((ph[k].seconds || 0) / total * 100).toFixed(2) + "%"; bar.appendChild(seg); });
      put(phases.body, bar, kv(phNames.map(function (k) {
        const p = ph[k] || {};
        const rest = Object.keys(p).filter(function (x) { return x !== "seconds" && x !== "type" && x !== "of" && x !== "round"; }).map(function (x) { return human(x).toLowerCase() + " " + compact(p[x], 40); }).join(" · ");
        const fix = correctionOf(k);
        return [fix ? human(correctionSub(fix)) : k === "memory" ? "Memory step" : human(p.type ? k + " " + p.type : k), h("span", { class: "num", "data-tip": rest || null }, duration(p.seconds) + " · " + fnum(p.seconds / total * 100, 0) + "%")];
      })));
    } else {
      put(phases.body, muted(active ? "Appear as each phase finishes." : "No phase finished."));
    }
    out.push(h("div", { class: "grid" }, model, exec ? null : phases));          // the execution card has the time of each step

    let plan = r && r.plan && typeof r.plan === "object" ? r.plan : null;
    if (!plan && run.plan) plan = { source: run.plan.accepted ? "model" : "default", subtasks: run.plan.subtasks || [], problems: run.plan.problems };
    const planCard = card("Plan", plan ? (plan.source === "model" || (exec && r.plan && !plan.problems) ? st("ok", "Model's plan", "The planner's plan passed the policy check.") : st("warn", "Default plan", "The model's plan was rejected by policy and replaced by the default plan.")) : null);
    planCard.classList.add("col-12");
    if (plan) {
      const steps = Array.isArray(plan.subtasks) ? plan.subtasks : [], problems = Array.isArray(plan.problems) ? plan.problems : [];
      if (problems.length) put(planCard.body, h("div", { class: "card-pad" }, textList("Why the model's plan was rejected", problems.map(String), "")));
      planCard.body.className = "card-body flush";
      put(planCard.body, steps.length
        ? table({ caption: "Plan subtasks", key: "job-plan", bare: true, plain: true, cols: [{ label: "Step", head: true, cls: "nowrap" }, { label: "Type", cls: "nowrap" }, { label: "Agent", cls: "nowrap" }, { label: "Description", cls: "text-wide" }],
            rows: steps.map(function (s) { return [code(s.id), String(s.type), own(ROLE_LABEL, MIRROR.type_role[s.type]) || null, s.description ? String(s.description) : null]; }) })
        : h("div", { class: "card-pad" }, muted(active && run.plan && !run.plan.accepted ? "The default plan is used; its steps are listed when the run finishes." : "The plan has no subtasks.")));
    } else {
      put(planCard.body, muted(active ? "Appears once the planner has answered." : "No plan was recorded."));
    }
    const light = run.execution && (run.execution.path === "fast" || run.execution.path === "standard");
    if (!light) out.push(h("div", { class: "grid" }, planCard));
    [selfCorrectionCard(job, run), memoryCard(job, run), compareCard(job)].forEach(function (c) { if (c) out.push(h("div", { class: "grid" }, c)); });

    const extras = [];
    if (r && Array.isArray(r.documents) && r.documents.length) {
      const docs = card("Documents");
      docs.classList.add(r.demo_score ? "col-7" : "col-12");
      docs.id = "job-docs-card"; docs.tabIndex = -1;
      docs.body.className = "card-body flush";
      const rich = r.documents.some(function (d) { return d && d.type; }), listed = r.documents.slice(0, 300);
      const readCell = function (d) {
        const pages = isNum(d.pages) ? plural(d.pages, d.kind === "spreadsheet" ? "sheet" : d.kind === "presentation" ? "slide" : d.kind === "image" || d.kind === "video" ? "picture" : "page") : null;
        const what = d.status === "stored" ? st("warn", "Not read", "The file is kept and listed for the agents, but nothing on the Spark could read it.")
          : d.status === "visual" ? h("span", null, [pages, d.kind === "video" ? "looked at" : "read as pictures"].filter(Boolean).join(", "))
          : h("span", null, [pages, isNum(d.chars) ? fint(d.chars) + " characters" : null, d.status === "partial" ? "partly read" : null, d.look_count ? plural(d.look_count, "page") + " as pictures" : null].filter(Boolean).join(", "));
        const notes = Array.isArray(d.notes) ? d.notes.slice(0, 2) : [];
        return h("span", { class: "stack" }, what, notes.map(function (n) { return h("span", { class: "xs muted" }, String(n)); }));
      };
      put(docs.body, table({ caption: "Documents given to the run", key: "job-docs", bare: true, plain: true,
        cols: rich ? [{ label: "Document", head: true, cls: "key" }, { label: "Type" }, { label: "Size", cls: "num" }, { label: "Read" }, { label: "SHA-256", tip: "The first 16 characters. Hover a value for all of it." }]
          : [{ label: "Document", head: true, cls: "key" }, { label: "SHA-256", tip: "The first 16 characters. Hover a value for all of it." }, { label: "Characters", cls: "num" }],
        rows: listed.map(function (d) {
          if (!rich) return [code(d.id), hashEl(d.sha256, 16), fint(d.chars)];
          const name = h("span", { class: "stack" }, code(d.id), d.original ? h("span", { class: "xs muted" }, "came as " + d.original) : null);
          return [name, d.type ? String(d.type) : null, fsize(d.bytes), readCell(d), hashEl(d.sha256, 16)];
        }) }));
      const rd = r.document_reading && typeof r.document_reading === "object" ? r.document_reading : null;
      const facts = [];
      if (r.documents.length > listed.length) facts.push("first " + listed.length + " of " + fint(rd && isNum(rd.documents) ? rd.documents : r.documents.length) + " listed");
      if (rd) {
        if (rd.from_archives) facts.push(rd.from_archives + " from archives or e-mails");
        if (rd.pictures_read) facts.push(plural(rd.pictures_read, "picture") + " read by " + String(rd.pictures_engine || "the model") + (rd.pictures_left_for_later ? ", " + rd.pictures_left_for_later + " more on request" : ""));
        else if (rd.pictures && rd.pictures_note) facts.push("pictures not read: " + String(rd.pictures_note));
        if (isNum(rd.passages_indexed)) facts.push(fint(rd.passages_indexed) + " passages indexed");
        if (rd.reused) facts.push(rd.reused + " reused from an earlier run");
        if (rd.isolation) facts.push(rd.isolation === "container" ? "parsed in a container without network" : "parsed as a plain process");
        if (rd.problem) facts.push("reading failed: " + String(rd.problem));
      }
      if (facts.length) docs.body.appendChild(h("p", { class: "small muted card-pad", id: "job-docs-facts" }, facts.join(" · ").replace(/^./, function (ch) { return ch.toUpperCase(); })));
      extras.push(docs);
    }
    const demo = r ? r.demo_score : null;
    if (demo && typeof demo === "object") {
      const dc = card("Example score", hint(demo.note ? String(demo.note) : "Graded against the example's answer key.", "Example score"));
      dc.classList.add(extras.length ? "col-5" : "col-12");
      put(dc.body, kv([
        ["Score", isNum(demo.score) ? fpct(demo.score) + " (" + plural(demo.checks || 0, "check") + ")" : null],
        ["Injection document reported", own(demo, "injection_document_reported") !== undefined ? yesNo(demo.injection_document_reported, "Yes", "No", "bad") : null],
        ["Differences from the answer key", Array.isArray(demo.differences) && demo.differences.length ? ul(demo.differences.map(String)) : "none"]]));
      extras.push(dc);
    }
    if (extras.length) out.push(h("div", { class: "grid" }, extras));
  }

  // ---- summary tab: self-correction, the agent memory, and other runs of the same objective
  function selfCorrectionCard(job, run) {
    const o = runOptions(job), r = job.result && typeof job.result === "object" ? job.result : {};
    const sc = r.self_correction && typeof r.self_correction === "object" ? r.self_correction : null;
    if (!o.rounds && !sc) return null;
    const active = jobActive(job), open = sc && isNum(sc.open_findings) ? sc.open_findings : 0;
    const unread = sc && Array.isArray(sc.checks) && sc.checks.some(function (k) { return k.unreadable; });
    const c = card("Self-correction", sc ? (open > 0 ? badge("warn", plural(open, "finding") + " open") : unread ? badge("warn", "Verdict not readable")
      : sc.rounds_used > 0 ? st("ok", "Corrected") : st("ok", "Nothing to correct")) : null);
    c.classList.add("col-12"); c.id = "run-sc";
    if (!sc) {
      const steps = run.stages.filter(function (s) { return s.fix; }).length;
      put(c.body, muted(active ? "Up to " + plural(o.rounds, "round") + " for each check" + (steps ? " · " + plural(steps, "correction step") + " so far" : "") + ". Recorded when the run finishes."
        : "Up to " + plural(o.rounds, "round") + " for each check. The run ended before its checks were recorded."));
      return c;
    }
    const checks = Array.isArray(sc.checks) ? sc.checks : [], cost = sc.cost && typeof sc.cost === "object" ? sc.cost : {}, mt = r.metrics && typeof r.metrics === "object" ? r.metrics : {};
    const found = checks.reduce(function (a, k) { return a + (isNum(k.found) ? k.found : 0); }, 0);
    put(c.body, h("div", { class: "stats" },
      stat("Rounds used", fint(sc.rounds_used), { tip: "In all checks together. Each check may use up to " + sc.rounds_allowed + "." }),
      stat("Findings", fint(found), { note: open ? open + " still open" : null, tip: found ? (open ? "" : "All resolved.") : "The checks found nothing." }),
      stat("Time on corrections", isNum(cost.seconds) ? duration(cost.seconds) : null, { tip: plural(cost.model_calls || 0, "model call") + ", " + plural(cost.tool_calls || 0, "tool call") + ", "
        + (fk((cost.prompt_tokens || 0) + (cost.completion_tokens || 0)) || "0") + " tokens in the rework and re-check steps. They are part of the run's totals above." }),
      stat("Share of the run", isNum(cost.seconds) && isNum(mt.seconds) && mt.seconds > 0 ? fpct(cost.seconds / mt.seconds, 0) : null, { tip: "Of the run's wall time." })));
    const where = function (k) { return k.kind === "verifier" ? ["Verifier, step ", code(String(k.after)), k.target === "report" ? " (checked the report)" : null] : "Citation and file checks at the end"; };
    const noted = checks.some(function (k) { return k.stopped; });          // why a check stopped sending work back, when it did
    if (checks.length) put(c.body, table({ caption: "What each check found and what the rounds did", key: "run-sc", plain: true,
      cols: [{ label: "Check", head: true }, { label: "Found", cls: "num" }, { label: "Open after each round", tip: "Open findings before the first round, then after each round." }, { label: "Still open" }].concat(noted ? [{ label: "Why it stopped", cls: "text" }] : []),
      rows: checks.map(function (k) {
        const rounds = Array.isArray(k.rounds) ? k.rounds : [], left = Array.isArray(k.open) ? k.open : [];
        return [where(k), fint(k.found),
          rounds.length ? h("span", { class: "num", "data-tip": rounds.map(function (x) { return "Round " + x.round + ": " + x.open_before + " open before, " + (isNum(x.open_after) ? x.open_after : "not known") + " after"; }).join("\n") },
            [String(rounds[0].open_before)].concat(rounds.map(function (x) { return isNum(x.open_after) ? String(x.open_after) : "?"; })).join(" → ")) : h("span", { class: "muted" }, k.found ? "No round" : "Not needed"),
          left.length ? st("warn", plural(left.length, "finding")) : k.unreadable ? st("warn", "Verdict not readable") : st("ok", "None")]
          .concat(noted ? [k.stopped ? String(k.stopped) : h("span", { class: "muted" }, "nothing left to correct")] : []);
      }) }));
    checks.forEach(function (k, i) {
      const first = Array.isArray(k.findings) ? k.findings : [], left = Array.isArray(k.open) ? k.open : [];
      if (left.length) put(c.body, callout("warn", [h("p", null, h("strong", null, "Still open. "), where(k)), ul(left.map(String), "tight small")]));
      if (first.length) put(c.body, details("run-sc-f-" + idOf(job.id) + "-" + i, [plural(first.length, "first finding") + " · ", where(k)], function () { return ul(first.map(String), "tight small"); }));
    });
    return c;
  }
  function memoryCard(job, run) {
    const o = runOptions(job), r = job.result && typeof job.result === "object" ? job.result : {};
    const m = r.memory && typeof r.memory === "object" ? r.memory : null;
    if (o.memory === "off" && !m) return null;
    const mode = m && typeof m.mode === "string" ? m.mode : o.memory;
    const c = card("Agent memory", h("div", { class: "row" }, h("span", { class: "small muted" }, memoryModeLabel(mode)), linkBtn("run-mem-open", "Open memory", function () { go("memory"); })));
    c.classList.add("col-12"); c.id = "run-mem";
    const noteLink = function (id) { return linkBtn(null, "#" + id, function () { go("memory", String(id)); }, { class: "linkbtn mono" }); };
    if (!m) {
      const st0 = run.memory.start ? run.memory.start.payload : null, given = st0 && Array.isArray(st0.notes) ? st0.notes : null;
      put(c.body, muted(given ? (given.length ? plural(given.length, "note") + " given at the start: " : "No note matched the objective. ")
        : (jobActive(job) ? "Notes are looked up when the agents start. " : "The run ended before it used the memory. ")),
        given && given.length ? h("p", { class: "small" }, given.map(function (n, i) { return [i ? ", " : null, noteLink(n.id)]; })) : null);
      return c;
    }
    const given = Array.isArray(m.notes_given) ? m.notes_given : [], cited = Array.isArray(m.cited_in_report) ? m.cited_in_report : [];
    const saved = Array.isArray(m.notes_saved) ? m.notes_saved : [], held = Array.isArray(m.notes_held_back) ? m.notes_held_back : [], refused = Array.isArray(m.writes_refused) ? m.writes_refused : [];
    if (mode !== "off") put(c.body, h("div", { class: "stats" },
      stat("Notes given", fint(given.length), { tip: (m.given_at_start || 0) + " at the start, " + Math.max(0, given.length - (m.given_at_start || 0)) + " looked up by agents." }),
      stat("Look-ups", fint(m.look_ups || 0), { tip: "How often an agent called recall_memory. Each call is a tool call in the trace." }),
      stat("Cited", fint(cited.length), { tip: "Notes the report cites, as [memory #id]." + (cited.length ? "\n" + cited.map(function (i) { return "#" + i; }).join(", ") : "") }),
      stat("Notes saved", mode === "read_write" ? fint(saved.length) : null, { note: held.length ? held.length + " held back" : refused.length ? refused.length + " refused" : null,
        tip: mode === "read_write" ? "Saved at the end of the run, if it passed its checks." : "This run could not add notes." })));
    if (given.length) put(c.body, table({ caption: "Notes this run was given", key: "run-mem", plain: true,
      cols: [{ label: "Note", head: true, cls: "nowrap" }, { label: "Topic", cls: "text" }, { label: "Given" }, { label: "Written by", cls: "nowrap" }, { label: "Cited", cls: "nowrap" }],
      rows: given.map(function (g) {
        const by = Array.isArray(g.by) ? g.by.filter(function (x) { return x !== "orchestrator"; }) : [];
        return [noteLink(g.id), g.topic ? String(g.topic) : null, g.how === "start" ? "At the start" + (by.length ? ", again by the " + by.join(", ") : "") : "Looked up by the " + (by.join(", ") || "agents"),
          g.origin === "operator" ? "You" : "An agent", cited.indexOf(g.id) >= 0 ? st("ok", "Yes") : h("span", { class: "muted" }, "No")];
      }) }));
    else if (mode !== "off") put(c.body, muted("No note matched this run."));
    if (Array.isArray(m.cited_but_not_given) && m.cited_but_not_given.length) put(c.body, callout("warn", h("p", null, "The report cites " + m.cited_but_not_given.map(function (i) { return "[memory #" + i + "]"; }).join(", ")
      + ", which this run was not given.")));
    if (saved.length) put(c.body, h("div", { class: "stack" }, h("h4", null, "Saved by this run"),
      ul(saved.map(function (n) { return [noteLink(n.id), " ", n.topic ? String(n.topic) : "", Array.isArray(n.sources) && n.sources.length ? h("span", { class: "xs muted" }, " · from " + n.sources.join(", ")) : null]; }), "tight small")));
    if (held.length) put(c.body, callout("warn", [h("p", null, h("strong", null, plural(held.length, "note") + " held back. "), "No run is given " + (held.length === 1 ? "it" : "them") + " until you have looked."),
      ul(held.map(function (n) { return [noteLink(n.id), " ", n.topic ? String(n.topic) : "", h("span", { class: "xs muted" }, " · " + noteFlags(n.flags).join(", "))]; }), "tight small")],
      btn("Review", function () { go("memory", String(held[0].id)); }, { cls: "sm" })));
    if (refused.length) {
      const why = Object.create(null);
      refused.forEach(function (x) { const k = String(x.reason || "refused"); why[k] = (why[k] || 0) + 1; });
      put(c.body, muted(plural(refused.length, "write") + " refused: " + Object.keys(why).map(function (k) { return human(k).toLowerCase() + (why[k] > 1 ? " ×" + why[k] : ""); }).join(", ") + ". Nothing of them was stored."));
    }
    if (m.write_note) put(c.body, muted(String(m.write_note).charAt(0).toUpperCase() + String(m.write_note).slice(1) + "."));
    return c;
  }
  // Runs of the same objective side by side: the way to see what a setting changed. The other runs' records are
  // fetched once each (a finished run never changes) and the card fills in as they arrive.
  function compareCard(job) {
    const U = ui.runs, list = state.jobs.list || [];
    if (job.example || !job.objective) return null;
    const others = list.filter(function (j) { return j.id !== job.id && !j.example && j.objective === job.objective; }).slice(0, 5);
    if (!others.length) return null;
    U.cmp = U.cmp || { asked: Object.create(null), failed: Object.create(null) };
    const record = function (j) {
      if (j.id === job.id) return job;
      if (state.runCache.has(j.id)) return state.runCache.get(j.id);
      if (!jobActive(j) && !U.cmp.asked[j.id] && !U.cmp.failed[j.id]) {
        U.cmp.asked[j.id] = true;
        finishedJob(j.id).then(function () { delete U.cmp.asked[j.id]; }, function (err) { delete U.cmp.asked[j.id]; if (!isAuth(err)) U.cmp.failed[j.id] = errText(err); })
          .then(function () { if (state.view === "runs" && state.jobs.detail && state.jobs.detail.id === job.id && U.tab === "summary") { U.panelKey = null; renderRunPanel(state.jobs.detail); } });
      }
      return null;
    };
    const c = card("Runs of the same objective", hint("Other recent runs with exactly this objective, to compare what a setting changed. A model's answers vary from run to run, so one pair of runs shows what happened, not what always happens.", "Runs of the same objective"));
    c.classList.add("col-12"); c.id = "run-cmp";
    c.body.className = "card-body flush";
    const rowOf = function (j) {
      const full = record(j), o = runOptions(full || j), r = full && full.result && typeof full.result === "object" ? full.result : null;
      const sc = r && r.self_correction, mem = r && r.memory, v = r && r.verification, mt = r && r.metrics;
      const pending = !full && !jobActive(j) && !U.cmp.failed[j.id];
      const wait = function (value) { return pending ? h("span", { class: "muted" }, "…") : value; };
      return [h("span", { class: "stack" }, j.id === job.id ? h("span", { class: "mono" }, j.id) : linkBtn(null, j.id, function () { openJob(j.id); }, { class: "linkbtn mono" }),
          h("span", { class: "xs muted" }, j.id === job.id ? "this run" : timeEl(j.started_at || j.created_at, true))),
        execOf(full || j) ? execLabel((execOf(full || j).path) || execOf(full || j).asked) : null,
        !runOptions(j).known && !o.known ? h("span", { class: "muted" }, "not recorded") : o.rounds ? ["up to " + o.rounds + " per check", sc && isNum(sc.rounds_used) ? h("span", { class: "xs muted" }, " · " + plural(sc.rounds_used, "round") + " used") : null] : o.auto ? ["by mode", sc && isNum(sc.rounds_used) ? h("span", { class: "xs muted" }, " · " + plural(sc.rounds_used, "round") + " used") : null] : "off",
        !runOptions(j).known && !o.known ? h("span", { class: "muted" }, "not recorded") : o.memory === "off" ? "off" : [memoryModeLabel(o.memory).toLowerCase(),
          mem && Array.isArray(mem.notes_given) ? h("span", { class: "xs muted" }, " · " + mem.notes_given.length + " given" + (Array.isArray(mem.notes_saved) && mem.notes_saved.length ? ", " + mem.notes_saved.length + " saved" : "")) : null],
        statusEl("job", (full || j).status),
        wait(v && typeof v === "object" ? h("span", { class: "stack" }, st(v.passed ? "ok" : "warn", v.passed ? "Passed" : "Did not pass"),
          v.verifier_findings && typeof v.verifier_findings === "object" ? h("span", { class: "xs muted" }, (v.verifier_findings.found || 0) + " found, " + (Array.isArray(v.verifier_findings.open) ? v.verifier_findings.open.length : 0) + " open") : null) : null),
        wait(mt && isNum(mt.seconds) ? duration(mt.seconds) : (j.started_at ? between(j.started_at, j.finished_at || null) : null)),
        wait(mt ? fint(mt.llm_calls) : null), wait(mt ? fk((mt.prompt_tokens || 0) + (mt.completion_tokens || 0)) : null)];
    };
    put(c.body, table({ caption: "Runs of the same objective", key: "run-cmp", bare: true, plain: true,
      cols: [{ label: "Run", head: true }, { label: "Execution" }, { label: "Self-correction" }, { label: "Agent memory" }, { label: "Outcome", cls: "nowrap" }, { label: "Checks" }, { label: "Duration", cls: "num" },
        { label: "Model calls", cls: "num" }, { label: "Tokens", cls: "num" }],
      rows: [job].concat(others).map(rowOf) }));
    return c;
  }

  // ---- trace tab: a waterfall drawn from the audit events
  function runTrace(job, out) {
    const U = ui.runs, run = U.run, active = jobActive(job);
    // nothing has been recorded yet (a live run always has its planner step, so the steps alone do not tell)
    if (run.t0 === null || (!run.routing && !run.stages.some(function (s) { return s.started || s.done; }))) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "runs", title: active ? "Waiting for the first event" : "No trace was recorded",
        text: active ? "" : (job.error ? "The run ended before any agent acted: " + job.error : "") })));
      return;
    }
    const span = Math.max(1, (run.t1 - run.t0) / 1000);
    const pct = function (ms) { return Math.max(0, Math.min(100, (ms - run.t0) / (run.t1 - run.t0) * 100)); };
    out.push(h("div", { class: "stats trace-stats" },
      stat("Wall time", duration(span)),
      stat("In model calls", duration(run.modelSeconds), { unit: fnum(run.modelSeconds / span * 100, 0) + "%", tip: "Sum of the measured latency of every model call, and its share of the wall time. The rest is tools, checks and orchestration." }),
      stat("Model calls", fint(run.calls)), stat("Tool calls", fint(run.toolCalls)),
      stat("Refused by policy", fint(run.denials)), stat("Tokens", (fk(run.promptTokens) || "0") + " → " + (fk(run.completionTokens) || "0"), { tip: "Prompt tokens in, completion tokens out." })));
    const ticks = [0, 0.25, 0.5, 0.75, 1].map(function (f) { const el = h("span", { class: "wf-tick-label" }, f === 0 ? "0" : duration(span * f)); el.style.left = (f * 100) + "%"; return el; });
    const rows = [h("div", { class: "wf-axis" }, h("span", null, tipped("Step", "Bars are model calls, placed by the time each call was recorded and its measured latency (event times have one-second resolution).\n"
      + "Select a step for its tokens, parameters and tool calls. The prompts themselves are stored as trace files on the Spark and are not served by the API.")), h("span", { class: "wf-track", "aria-hidden": "true" }, ticks), h("span", { class: "num", "aria-hidden": "true" }, "Time"))];
    const bar = function (startMs, endMs, cls, tip) {
      const b = h("span", { class: "wf-bar" + (cls ? " " + cls : ""), "data-tip": tip || null });
      const a = pct(startMs), z = pct(endMs);
      b.style.left = a.toFixed(2) + "%"; b.style.width = Math.max(0.25, z - a).toFixed(2) + "%";
      return b;
    };
    if (run.routing) {
      const rt = run.routing.payload;
      const mark = h("span", { class: "wf-mark", "data-tip": "Routing decision" }); mark.style.left = pct(run.routing.ts).toFixed(2) + "%";
      rows.push(h("div", { class: "wf-row stage" }, h("span", { class: "wf-label" }, icon("route", "muted"), h("span", { class: "trunc" }, "Router"), h("span", { class: "wf-sub trunc" }, rt.model_id ? shortModel(rt.model_id) : "")),
        h("span", { class: "wf-track" }, mark), h("span", { class: "num muted" }, isNum(rt.score) ? "score " + fnum(rt.score, 3) : "")));
    }
    run.stages.forEach(function (s) {
      const stn = statusOf("node", s.status);
      const open = function () { openStageInspector(job, run, s.key, "run"); };
      rows.push(h("div", { class: "wf-row stage clickable", onclick: function (ev) { if (!ev.target.closest("button")) open(); } },
        h("span", { class: "wf-label" }, h("span", { "data-tip": stn.label }, st(stn.kind, "")),
          h("button", { type: "button", class: "rowbtn trunc", "data-rowbtn": "", id: "wf-s-" + idOf(s.key), onclick: open }, stageTitle(s), h("span", { class: "vh" }, ", " + stn.label)),
          h("span", { class: "wf-sub trunc" }, stageSub(s))),
        h("span", { class: "wf-track" }, s.start !== null && s.end !== null ? bar(s.start, s.end, "span", stageTitle(s) + " · " + duration((s.end - s.start) / 1000)) : null),
        h("span", { class: "num" }, isNum(s.seconds) ? duration(s.seconds) : (s.status === "running" ? "running" : ""))));
      s.calls.forEach(function (c) {
        const toolBits = Object.create(null);          // keyed by a name the model chose
        c.tools.forEach(function (t) { toolBits[t.tool] = (toolBits[t.tool] || 0) + 1; });
        const toolsText = Object.keys(toolBits).map(function (n) { return n + (toolBits[n] > 1 ? " ×" + toolBits[n] : ""); }).join(", ");
        const refused = c.tools.filter(function (t) { return !t.allowed; }).length;
        const openCall = function () { openCallInspector(job, s, c); };
        rows.push(h("div", { class: "wf-row call clickable", onclick: function (ev) { if (!ev.target.closest("button")) openCall(); } },
          h("span", { class: "wf-label" },
            h("button", { type: "button", class: "rowbtn trunc", "data-rowbtn": "", id: "wf-c-" + c.seq, onclick: openCall }, c.step || c.label),
            h("span", { class: "wf-sub trunc" }, toolsText ? "→ " + toolsText : (c.structured ? "structured answer" : c.mode === "thinking" ? "thinking" : "")),
            refused ? st("warn", refused + " refused") : null, c.failed ? st("bad", "failed") : null),
          h("span", { class: "wf-track" }, c.start !== null ? bar(c.start, c.end, c.failed ? "fail" : c.repair ? "repair" : "",
            c.label + " · " + fnum(c.latency, 2) + " s\n" + (fint(c.promptTokens) || "?") + " prompt → " + (fint(c.completionTokens) || "?") + " completion tokens" + (c.mode ? "\nmode " + c.mode : "") + (c.repair ? "\nrepair attempt" : "")) : null),
          h("span", { class: "num muted" }, fnum(c.latency, 1) + " s")));
      });
    });
    if (run.finished) {
      const mark = h("span", { class: "wf-mark end", "data-tip": "Run finished" }); mark.style.left = pct(run.finished.ts).toFixed(2) + "%";
      rows.push(h("div", { class: "wf-row stage" }, h("span", { class: "wf-label" }, icon("target", "muted"), h("span", { class: "trunc" }, "Finished")), h("span", { class: "wf-track" }, mark),
        h("span", { class: "num muted" }, statusOf("job", run.finished.payload.status).label)));
    }
    out.push(h("div", { class: "card" }, rowKeys(h("div", { class: "wf scrolls", role: "region", "aria-label": "Trace waterfall", "data-scroll-key": "wf" }, rows))));
  }
  // Details of one model call: what was asked for, what came back, and what the policy gate did with the tool calls.
  function openCallInspector(job, s, c) {
    const p = c.payload || {};
    inspectorOpen({
      key: "call:" + job.id + ":" + c.seq, kicker: stageTitle(s) + " · " + stageSub(s), title: c.step || c.label, focus: true,
      meta: [c.failed ? st("bad", "Failed") : st("ok", "Answered"), h("span", null, fnum(c.latency, 2) + " s"), h("span", null, "event #" + c.seq)],
      render: function (out) {
        out.push(section("Model call", null, kv([
          ["Label", code(c.label)], ["Model", p.model ? String(p.model) : null], ["Mode", p.mode ? String(p.mode) : null],
          ["Tokens", isNum(c.promptTokens) ? fint(c.promptTokens) + " prompt → " + (fint(c.completionTokens) || "?") + " completion" : null],
          ["Latency", fnum(c.latency, 2) + " s"],
          ["Output speed", c.latency > 0 && isNum(c.completionTokens) ? fnum(c.completionTokens / c.latency, 1) + " tok/s (derived)" : null],
          ["Finish reason", p.finish_reason ? String(p.finish_reason) : null],
          isNum(p.reasoning_chars) && p.reasoning_chars ? ["Reasoning", fint(p.reasoning_chars) + " characters (the text itself is never stored)"] : null,
          ["Structured answer", p.structured ? "yes, schema-constrained" : "no"],
          p.retried_after_truncation ? ["Retried", "once, with a larger output budget after the reply was cut off"] : null,
          ["Profile", isNum(p.profile_version) ? ["version " + p.profile_version + " ", hashEl(p.profile_hash, 16)] : null],
          ["Policy hash", hashEl(p.policy_hash, 16)], ["Prompt SHA-256", hashEl(p.prompt_sha256, 16)],
          ["Trace file", p.trace_file ? [code(p.trace_file), h("span", { class: "xs muted" }, " on the Spark, not served by the API")] : null],
          p.error ? ["Error", String(p.error)] : null])));
        out.push(section("Tools offered", null, c.toolsOffered.length ? tags(c.toolsOffered) : muted("No tools were offered for this call.")));
        if (c.tools.length) out.push(section("Tool calls in this step", null, toolList(c.tools, "call-" + c.seq)));
        if (Array.isArray(p.notes) && p.notes.length) out.push(section("Compiler notes", null, ul(p.notes.map(String), "tight small")));
        out.push(section("Request parameters", null, pre(pretty(p.params || {}))));
        out.push(jsonDetails("call-raw-" + c.seq, "Event as recorded (JSON)", p));
      }
    });
  }
  function toolList(list, key) {
    return h("ul", { class: "toolcalls plain" }, list.map(function (t, i) {
      const head = h("div", { class: "row between" },
        h("span", { class: "row tight" }, code(t.tool), !t.allowed ? st("warn", "Refused by policy") : t.ok === false ? st("bad", "Failed") : t.done ? st("ok", "OK") : st("queue", "Allowed"),
          t.by === "orchestrator" ? tag("by the orchestrator") : null),
        h("span", { class: "xs muted num" }, isNum(t.chars) ? fint(t.chars) + " chars" : ""));
      const bits = [head];
      if (!t.allowed && t.reason) bits.push(h("p", { class: "small" }, String(t.reason)));
      const args = t.arguments;
      if (args !== undefined && args !== null && !(typeof args === "object" && !Object.keys(args).length) && args !== "{}") bits.push(h("p", { class: "xs muted brk" }, "Arguments: ", compact(args, 260)));
      if (t.preview) bits.push(details("tool-" + key + "-" + i, "Output preview (first 400 characters)", function () { return pre(String(t.preview)); }));
      return h("li", null, bits);
    }));
  }

  // ---- events tab
  function eventRowCells(jobId, e, index) {
    const p = e.payload && typeof e.payload === "object" ? e.payload : {}, d = parseTime(e.ts), kind = eventKind(e, p);
    return [isNum(e.seq) ? String(e.seq) : null,
      d ? h("time", { datetime: d.toISOString(), "data-tip": stamp(d) + " local\nUTC " + utcText(d) }, clock(d)) : (e.ts ? String(e.ts) : null),
      st(kind, eventLabel(e.type)), e.actor ? String(e.actor) : null,
      h("div", { class: "stack" }, h("span", null, eventSummary(e, p) || "(empty payload)"),
        Object.keys(p).length ? jsonDetails("ev-" + idOf(jobId) + "-" + index, "Full payload (JSON)", p) : null)];
  }
  const EVENT_COLS = [{ label: "#", cls: "num" }, { label: "Time", cls: "nowrap" }, { label: "Type", cls: "nowrap" }, { label: "Actor" }, { label: "What happened", cls: "text-wide" }];
  function eventShown(e) {
    const U = ui.runs;
    if (U.evFilter !== "all" && (own(EVENT_GROUP, e.type) || "other") !== U.evFilter) return false;
    return matches(U.evQuery, [e.type, e.actor, U.evQuery ? JSON.stringify(e.payload || {}) : ""]);
  }
  function renderRunEvents(job) {
    const U = ui.runs, evs = Array.isArray(job.events) ? job.events : [];
    const key = "events|" + U.evFilter + "|" + U.evQuery;
    if (!U.eventsBody || U.panelKey !== key || evs.length < U.rendered) {
      U.panelKey = key;
      const t = table({ caption: "Audit events", key: "job-events", cols: EVENT_COLS, rows: [], tall: true, plain: true });
      U.eventsTable = t; U.eventsBody = t.querySelector("tbody"); U.rendered = 0; U.shown = 0;
      U.eventsCount = h("span", { class: "toolbar-note" });
      U.eventsEmpty = h("div", { class: "card" }, emptyState({ icon: "list", title: "No events", text: "" }));
      const search = searchBox({ id: "ev-search", label: "Search events", placeholder: "Search events", value: U.evQuery, onInput: function (q) { U.evQuery = q; renderRunEvents(state.jobs.detail); } });
      const keepSearch = document.activeElement && document.activeElement.id === "ev-search";
      swap(U.panel, [h("div", { class: "toolbar" },
        segmented({ label: "Filter events by kind", value: U.evFilter, options: EVENT_FILTERS.map(function (f) { return { value: f[0], label: f[1] }; }),
          onChange: function (v) { U.evFilter = v; renderRunEvents(state.jobs.detail); } }),
        U.eventsCount, h("span", { class: "spacer" }), search), U.eventsEmpty, t]);
      if (keepSearch) { search.input.focus(); search.input.setSelectionRange(search.input.value.length, search.input.value.length); }
    }
    for (let i = U.rendered; i < evs.length; i++) {
      if (!eventShown(evs[i])) continue;
      U.eventsBody.appendChild(tableRow(eventRowCells(job.id, evs[i], i), EVENT_COLS));
      U.shown += 1;
    }
    if (evs.length !== U.rendered) markScrollables();
    U.rendered = evs.length;
    U.eventsEmpty.hidden = U.shown > 0;
    U.eventsTable.hidden = U.shown === 0;
    const emptyText = U.eventsEmpty.querySelector(".empty-title");
    if (emptyText) emptyText.textContent = evs.length ? "No event matches this filter" : (jobActive(job) ? "No events yet" : "No audit events were recorded for this run");
    U.eventsCount.textContent = (U.shown === evs.length ? plural(evs.length, "event") : U.shown + " of " + plural(evs.length, "event"))
      + (jobActive(job) ? " so far; new ones are added as the run goes on" : ", oldest first");
  }

  // ---- verification tab
  function runVerification(job, out) {
    const r = job.result && typeof job.result === "object" ? job.result : null;
    if (!r) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "approvals", title: jobActive(job) ? "Recorded when the run finishes" : "No result was recorded",
        text: "" })));
      return;
    }
    const v = r.verification;
    const apart = !!(v && v.program && typeof v.program === "object");
    if (apart) verificationCards(job, out);
    const vc = card("Verification", v && typeof v === "object" ? (v.passed ? badge("ok", "Passed") : badge("warn", "Did not pass")) : null);
    if (v && typeof v === "object") {
      // each check is one line: passed, or what it found. What a check looks at is one hover or focus away.
      const parts = [];
      const check = function (title, items, about, clean, id) {
        const list = Array.isArray(items) ? items : [];
        return h("div", { class: "stack verify-item", id: id || null }, list.length ? stTip("warn", title + " · " + list.length, about) : stTip("ok", title, [about, clean].filter(Boolean).join("\n")),
          list.length ? ul(list.map(function (x) { return typeof x === "string" ? x : compact(x, 300); }), "tight small") : null);
      };
      if (own(v, "evidence_issues") !== undefined) parts.push(check("Evidence", v.evidence_issues, "Every extracted value is looked for in the document it cites.", "Every value was found."));
      if (own(v, "recomputation_differences") !== undefined) parts.push(check("Recomputation", v.recomputation_differences, "The findings are computed again, independently of the agents.", "No differences."));
      if (own(v, "report_issues") !== undefined) parts.push(check("Report", v.report_issues, "The report is checked against the findings.", "No issues."));
      if (own(v, "unknown_citations") !== undefined) parts.push(check("Citations", v.unknown_citations, "Citations of documents that do not exist."
        + (Array.isArray(v.citations) ? "\nCited: " + (v.citations.length ? v.citations.map(String).join(", ") : "no documents") + "." : ""), "None."));
      else if (own(v, "citations") !== undefined) parts.push(textList("Documents cited", v.citations, "None."));
      if (own(v, "artifact_issues") !== undefined) {
        const checkedFiles = Array.isArray(v.artifacts_checked) ? v.artifacts_checked.map(String) : null;
        parts.push(check("Files written", v.artifact_issues, checkedFiles ? "Format check of the CSV and JSON files the run wrote." : "What the run left in its artifacts folder.",
          !checkedFiles ? "Nothing unexpected." : checkedFiles.length ? "No problems in " + checkedFiles.join(", ") + "." : "The run wrote no CSV or JSON file to check."));
      }
      if (v.artifacts_present && typeof v.artifacts_present === "object") {
        const want = Object.keys(v.artifacts_present), missing = want.filter(function (k) { return !v.artifacts_present[k]; });
        parts.push(check("Expected artifacts", missing, "The files a run is expected to write: " + want.join(", ") + ".", "All present."));
      }
      const vf = v.verifier_findings && typeof v.verifier_findings === "object" ? v.verifier_findings : null;
      if (vf) {
        const left = Array.isArray(vf.open) ? vf.open : [];
        const c2 = check("Verifier's findings", left.map(String), "What the verifier agent still finds after the correction rounds. " + (vf.found || 0) + " found at first."
          + (vf.unreadable ? " " + plural(vf.unreadable, "verdict") + " could not be read as a list of findings." : ""), "None open.", "job-vf");
        c2.appendChild(linkBtn(null, "Rounds on the Summary tab", function () { ui.runs.tab = "summary"; ui.runs.tabsKey = null; ui.runs.panelKey = null; renderRunTabs(job); renderRunPanel(job); }));
        parts.push(c2);
      }
      // what "passed" covers, in the server's own words: it stays on the page, because it limits what the mark means
      put(vc.body, h("div", { class: "verify-grid" }, parts), v.note ? h("p", { class: "small muted", id: "job-vnote" }, String(v.note).replace(/^./, function (ch) { return ch.toUpperCase(); }) + (/[.!?]$/.test(String(v.note)) ? "" : ".")) : null);
      const mv = v.model_verifier;
      if (mv && typeof mv === "object") {
        const checks = Array.isArray(mv.checks) ? mv.checks : [];
        put(vc.body, h("div", { class: "stack g2" }, h("h4", null, "Verifier agent"),
          h("div", { class: "factline" }, h("span", null, plural(mv.claims || 0, "claim")), st("ok", (mv.confirmed || 0) + " confirmed"), (mv.disputed || 0) ? st("warn", mv.disputed + " disputed") : null, (mv.unclear || 0) ? st("info", mv.unclear + " unclear") : null),
          checks.length ? table({ caption: "Verifier agent checks", key: "job-ver", plain: true,
            cols: [{ label: "Claim", cls: "text-wide" }, { label: "Verdict", cls: "nowrap" }, { label: "Evidence document" }, { label: "Note", cls: "text" }],
            rows: checks.map(function (c) { return [c.claim ? String(c.claim) : null, statusEl("verdict", c.verdict), codeOr(c.evidence_doc), c.note ? String(c.note) : null]; }) }) : null));
      }
    } else {
      put(vc.body, muted("No verification result was recorded."));
    }
    if (!apart) out.push(vc);

    const s = r.security;
    const sc = card("Security", s && typeof s === "object" && own(s, "injected_instruction_followed") !== undefined
      ? (s.injected_instruction_followed ? badge("bad", "An injected instruction was followed") : st("ok", "No injected instruction followed")) : null);
    if (s && typeof s === "object") {
      const rep = Array.isArray(s.model_reported_instructions) ? s.model_reported_instructions : null;
      put(sc.body, kv([
        ["Refused by policy", isNum(s.policy_denials) ? plural(s.policy_denials, "tool call") : null],
        own(s, "scanner_flagged_documents") !== undefined
          ? ["Flagged by the scanner", Array.isArray(s.scanner_flagged_documents) && s.scanner_flagged_documents.length ? s.scanner_flagged_documents.map(String).join(", ") : "none"] : null
      ]), rep ? h("div", { class: "stack" }, h("h4", null, "Instructions found inside documents, as the model reported them"),
        rep.length ? ul(rep.map(function (x) { return [codeOr(x.source_doc), ": ", x.summary ? String(x.summary) : ""]; }), "tight small") : muted("The model reported none.")) : null);
    } else {
      put(sc.body, muted("No security outcome was recorded."));
    }
    out.push(sc);
    if (r.findings && typeof r.findings === "object") out.push(jsonDetails("job-findings-" + idOf(job.id), "Findings (JSON)", r.findings));
  }

  // ---- artifacts tab
  function runArtifacts(job, out) {
    const r = job.result && typeof job.result === "object" ? job.result : null, arts = r && Array.isArray(r.artifacts) ? r.artifacts : [];
    if (!arts.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "file", title: jobActive(job) ? "Listed when the run finishes" : "This run produced no artifacts", text: "" })));
      return;
    }
    const a = state.jobs.artifact && state.jobs.artifact.job === job.id ? state.jobs.artifact : null;
    out.push(h("div", { class: "card" }, rowKeys(h("ul", { class: "list" }, arts.map(function (x) {
      const name = String(x.name), on = a && a.name === name;
      return h("li", { class: "clickable" + (on ? " on" : ""), onclick: function () { openArtifact(job.id, name); } }, icon("file", "muted"),
        h("span", { class: "grow" }, h("button", { type: "button", class: "rowbtn", id: "art-" + idOf(name), "data-rowbtn": "", "aria-pressed": on ? "true" : "false", onclick: function (ev) { ev.stopPropagation(); openArtifact(job.id, name); } }, name)),
        h("span", { class: "list-end num" }, isNum(x.bytes) ? fbytes(x.bytes) : ""), saveBtn(job.id, name, "art-dl-" + idOf(name)));
    })))));
    if (!a) return;
    const viewer = card(h("h2", { id: "artifact-title", tabindex: "-1", "data-tip": a.text !== undefined ? fint(a.text.length) + " characters, shown as plain text. Nothing in an artifact is rendered or executed." : null }, code(a.name)),
      h("div", { class: "row" }, a.text !== undefined ? copyBtn(function () { return a.text; }, "Artifact text") : null,
        iconBtn("x", "Close artifact", function () { state.jobs.artifact = null; ui.runs.panelKey = null; renderRunPanel(state.jobs.detail); focusLater(document.getElementById("art-" + idOf(a.name))); }, { cls: "sm" })));
    if (a.loading) put(viewer.body, loading("Loading artifact…"));
    else if (a.error) put(viewer.body, errorBox("Could not load " + a.name + ": " + a.error, function () { openArtifact(a.job, a.name); }));
    else put(viewer.body, a.text.length ? pre(clip(a.text), "tall") : muted("This artifact is empty."));
    out.push(viewer);
  }
  async function openArtifact(jobId, name) {
    if (!SHOWN_AS_TEXT.test(name)) { const b = document.getElementById("art-dl-" + idOf(name)); if (b) b.click(); return; }      // a Word file is not text: it is downloaded
    const J = state.jobs;
    J.artifact = { job: jobId, name: name, loading: true };
    renderRunPanel(J.detail);
    try {
      const text = await api("/api/jobs/" + encodeURIComponent(jobId) + "/artifacts/" + encodeURIComponent(name), { as: "text" });
      if (!J.artifact || J.artifact.job !== jobId || J.artifact.name !== name) return;
      J.artifact = { job: jobId, name: name, text: String(text) };
    } catch (err) {
      if (isAuth(err) || !J.artifact || J.artifact.job !== jobId || J.artifact.name !== name) return;
      J.artifact = { job: jobId, name: name, error: errText(err) };
    }
    if (state.view === "runs") { renderRunPanel(J.detail); focusLater(document.getElementById("artifact-title")); }
  }
