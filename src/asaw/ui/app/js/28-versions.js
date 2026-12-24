  // ============================================================ Software updates
  // One place for everything about versions. The gateway on this computer asks GitHub which versions
  // exist, accepts only those signed by the app's publisher, and copies the chosen one to the Spark over
  // the connection it already has. The dialog shows the installed version, whether an update is there and
  // one action; what is new, the version history and the technical details are one step away.
  // Installing goes through the same plan, confirmation, backup and undo as every update (27-update.js).
  function gwVersions() { const v = gw.info && gw.info.releases; return v && typeof v === "object" ? v : {}; }
  function gwSparkVersion() { const s = gwVersions().spark; return s && s.version ? String(s.version) : null; }
  // Do Sparks get this computer's own folder? Yes where somebody works on the app in it, or where no published version is known.
  function gwFolderUpdates() { const v = gwVersions(); return !gwHas("releases") || !v.latest || !!(v.dashboard && v.dashboard.working_copy); }
  function versionNewer(a, b) {
    const x = String(a).split(".").map(Number), y = String(b).split(".").map(Number);
    for (let i = 0; i < 3; i++) { if (x[i] !== y[i]) return x[i] > y[i]; }
    return false;
  }
  // The Mac or Windows app replaces itself with newer versions (gateway/appupdate.py); null when the dashboard does not run from one.
  function gwOwnApp() { const a = gw.info && gw.info.app_update; return a && a.app ? a : null; }
  function swAppName() { const a = gwOwnApp(); return a && a.what ? String(a.what) : "Mac app"; }
  function swShown() { return state.mode === "gateway" && (gwHas("releases") || gwHas("update")); }

  // What is installed and what could be: one answer for the dialog, the menu, the Overview and Spark health.
  // state: "checking" | "available" | "current" | "dev" | "unverified" | "offline".
  // A version is only called installed when it is known: either the Spark's files are exactly a published
  // version (verified), or its own version file names one (a build that was never published). An older
  // published version is never offered as an update to a build that names a newer one.
  function swStatus(full) {
    const V = full || gwVersions(), u = gwUpdateHint(), a = (full && full.own_app && full.own_app.app ? full.own_app : null) || gwOwnApp();
    const d = V.dashboard || {}, sp = V.spark || {}, conn = gwConn().state === "connected", latest = V.latest ? String(V.latest) : null;
    const s = { latest: latest, conn: conn, name: gwSparkName(), checking: !!V.checking, error: V.error ? String(V.error) : "", trusted: V.trusted !== false,
      spark: { version: null, verified: false, dev: false, target: null, install: null },
      own: { version: (a ? a.version : d.version) || null, kind: a ? "app" : "dashboard", dev: !!d.working_copy, target: null, busy: null, problem: a && a.error ? String(a.error) : "" },
      sync: null, state: "current" };
    if (conn) {
      if (!u) s.checking = true;
      if (sp.version) { s.spark.version = String(sp.version); s.spark.verified = true; if (latest && versionNewer(latest, sp.version)) s.spark.target = latest; }
      else if (sp.build || sp.declared) {
        s.spark.dev = true;
        s.spark.version = sp.declared ? String(sp.declared) : null;
        if (latest && !d.working_copy) {
          if (s.spark.version && versionNewer(latest, s.spark.version)) s.spark.target = latest;
          else if (!s.spark.version) s.spark.install = latest;          // not known to be older: offered as an install, never as an update
        }
      }
      // this computer's own copy of the app goes to the Spark where no published version is used, or where it is being worked on here
      if (u && u.possible && u.available && gwCanUpdate() && gwFolderUpdates() && (!sp.version || d.working_copy)) s.sync = { changes: u.changes || 0, standard: !d.working_copy };
    }
    if (a) {
      if (a.state === "downloading" || a.state === "installing") s.own.busy = a.state;
      else if (a.can && a.available) s.own.target = String(a.ready || a.available);
    } else if (d.behind && latest) s.own.target = latest;
    s.target = s.spark.target || s.own.target || null;
    s.state = s.target || (s.sync && s.sync.standard) ? "available" : s.checking ? "checking" : !conn ? "offline"
      : !s.spark.version ? "unverified" : s.spark.dev || s.own.dev ? "dev" : "current";
    return s;
  }
  // A few words for the menu and the palette; null when there is nothing to say.
  function swHint() {
    if (!swShown()) return null;
    const s = swStatus();
    return s.state === "available" ? (s.target ? s.target + " available" : "Update available") : null;
  }
  // One row for Spark health: the installed version and its state, opening the dialog.
  function swFact() {
    if (!swShown()) return null;
    const s = swStatus(), v = s.spark.version || s.own.version;
    const word = s.state === "available" ? st("info", s.target ? s.target + " available" : "Update available") : s.state === "checking" ? h("span", { class: "muted" }, "Checking…")
      : s.state === "current" ? st("ok", "Up to date") : s.state === "dev" ? h("span", { class: "muted" }, "Development build") : s.state === "unverified" ? h("span", { class: "muted" }, "Not verified") : null;
    return ["Software", h("span", { class: "row tight wrap" }, linkBtn("health-software", v ? String(v) : "Unknown", function () { swOpen(); }), word)];
  }
  function swButton(id, primary) {
    return swShown() ? btn("Software updates…", function () { swOpen(); }, { cls: "sm" + (primary ? " primary" : ""), icon: "upload", id: id }) : null;
  }

  // ---- the dialog: status → (what's new | version history | advanced) → confirm → progress (27-update.js) → result
  let sw = null;                    // the open dialog: {d, box, data, view, busy, error, plan, from}
  function swOpen(view) {
    if (!swShown()) return null;
    if (sw && sw.d.el.isConnected) { sw.view = view || "status"; swDraw(); return sw.d; }
    const box = h("div", { class: "sw", id: "sw-body" });
    const d = openDialog({ title: "Software updates", cls: "sw-dlg", body: [box], foot: false, onClose: function () { sw = null; } });
    sw = { d: d, box: box, data: null, view: view || "status", busy: null, error: "", plan: null, from: null };
    swDraw();
    swLoad(false);
    return d;
  }
  // Opening the dialog asks GitHub too, at most once a minute, unless automatic checks are off.
  function swDue(data, now) { return data.trusted !== false && data.auto !== false && Math.abs(now / 1000 - (data.checked || 0)) > 60; }
  // Asks the gateway what it knows; with `refresh` GitHub is asked first.
  async function swLoad(refresh) {
    if (!sw || sw.busy) return;
    const mine = sw;
    if (!gwHas("releases")) { mine.data = {}; swDraw(); return; }
    mine.busy = "check"; mine.error = ""; swDraw();
    try {
      mine.data = await gwCall("/gateway/releases", refresh ? { refresh: true } : {}, refresh ? 180000 : 30000);
      // a check was under way already: its answer is the one to show
      for (let i = 0; mine.data.checking && i < 30 && sw === mine; i++) {
        await new Promise(function (done) { setTimeout(done, 1000); });
        mine.data = await gwCall("/gateway/releases", {}, 30000);
      }
      if (refresh) await gwRefresh();
      if (!refresh && sw === mine && swDue(mine.data, Date.now())) { mine.busy = null; return swLoad(true); }
    } catch (err) { mine.error = gwErr(err); }
    mine.busy = null;
    if (sw === mine) swDraw();
  }
  function swTitle(text) { const el = sw.d.el.querySelector(".dlg-head h2"); if (el) el.textContent = text; }
  function swDraw() {
    if (!sw) return;
    const view = sw.view;
    swTitle(view === "history" ? "Version history" : view === "advanced" ? "Advanced details" : "Software updates");
    keepFocus(function () { swap(sw.box, view === "history" ? swHistory() : view === "advanced" ? swAdvanced() : view === "confirm" ? swConfirm() : swStatusView()); });
  }
  function swBack() { return linkBtn("sw-back", [icon("arrow-right", "sm flip"), "Software updates"], function () { sw.view = "status"; swDraw(); }, { class: "linkbtn quiet sw-back" }); }
  function swHero(kind, iconName, title, sub) {
    return h("div", { class: "sw-hero s-" + kind, role: "status" }, h("span", { class: "sw-mark" }, icon(iconName, kind === "run" ? "spin" : null)), h("h3", { id: "sw-title" }, title), sub ? h("p", { id: "sw-sub" }, sub) : null);
  }
  function swNotes(version) {
    const items = sw.data && Array.isArray(sw.data.items) ? sw.data.items : [], it = items.find(function (x) { return x.version === version; });
    return it && Array.isArray(it.notes) && it.notes.length ? it.notes.map(String) : null;
  }
  function swStatusView() {
    const s = swStatus(sw.data || undefined), out = [];
    const failed = sw.error || (s.trusted && s.error);
    const checking = sw.busy === "check" || (s.state === "checking" && !failed);
    const installed = s.spark.version || s.own.version;
    let checkable = false;           // is there a way to check in what is shown? If not, a link below is it
    const check = function (primary) { checkable = true; return btn(failed ? "Try again" : "Check for updates", function () { swLoad(true); }, { cls: primary ? "primary block" : "block", icon: "refresh", id: "sw-check" }); };
    if (sw.busy === "plan") out.push(swHero("run", "st-running", "Preparing the update…"));
    else if (s.own.busy) out.push(swHero("run", "st-running", s.own.busy === "installing" ? "Restarting…" : "Downloading…", "The app restarts by itself when it is ready."));
    else if (checking) out.push(swHero("run", "st-running", "Checking for updates…", installed ? "Version " + installed : null));
    else if (s.state === "available") {
      const what = s.target ? "Version " + s.target : "A newer build";
      out.push(swHero("info", "download", "Update available", [what, installed && s.target ? h("span", { class: "muted" }, " · installed " + installed) : null]));
      out.push(btn("Update now", function (b) { swUpdateNow(s, b); }, { cls: "primary block", id: "sw-update" }));
    } else if (failed) {
      out.push(swHero("warn", "alert", "Couldn't check for updates", installed ? "Version " + installed + " is installed." : null));
      out.push(check(true));
      out.push(details("sw-why", "Details", function () { return h("p", { class: "small" }, String(failed)); }));
    } else if (s.state === "offline") {
      out.push(swHero("neutral", "st-neutral", "No Spark connected", s.own.version ? "This " + (s.own.kind === "app" ? swAppName() : "dashboard") + " is version " + s.own.version + "." : null));
      out.push(check(true));
    } else if (s.state === "unverified") {
      out.push(swHero("warn", "alert", "Version not verified", "The software on " + s.name + " matches no published version."));
      out.push(s.spark.install ? btn("Install " + s.spark.install + "…", function (b) { swPlan(s.spark.install, b); }, { cls: "primary block", id: "sw-install" }) : check(true));
    } else if (s.state === "dev") {
      out.push(swHero("neutral", "st-info", "Development build", installed ? "Version " + installed + ", not a published release." : "Not a published release."));
      out.push(check(false));
    } else {
      out.push(swHero("ok", "st-done", "Up to date", installed ? "Version " + installed : null));
      out.push(check(false));
    }
    if (failed && s.state === "available" && !checking && !sw.busy) out.push(h("p", { class: "sw-note", role: "status" }, tipped("Couldn't check for newer versions.", String(failed))));
    if (s.own.problem && !s.own.busy && !checking) out.push(h("p", { class: "sw-note", role: "status" }, s.own.problem));
    // the parts only when they differ: a summary, never a table of everything
    if (s.conn && s.spark.version && s.own.version && s.spark.version !== s.own.version && !checking) {
      out.push(kv([[s.name, s.spark.version], ["This " + (s.own.kind === "app" ? swAppName() : "dashboard"), s.own.version]], "sw-parts"));
    }
    if (s.sync && !s.sync.standard && !checking) {
      out.push(h("p", { class: "sw-note" }, "This computer's copy differs from " + s.name + ". ", linkBtn("sw-sync-hint", "Advanced", function () { sw.view = "advanced"; swDraw(); })));
    }
    const notes = s.target ? swNotes(s.target) : null;
    if (notes && !checking) out.push(details("sw-new", "What's new", function () { return ul(notes, "tight small"); }));
    out.push(h("div", { class: "sw-links" },
      gwHas("releases") && !checkable && !checking && !sw.busy && !s.own.busy ? linkBtn("sw-check", "Check for updates", function () { swLoad(true); }, { class: "linkbtn quiet" }) : null,
      gwHas("releases") ? linkBtn("sw-history", "Version history", function () { sw.view = "history"; swDraw(); }, { class: "linkbtn quiet" }) : null,
      linkBtn("sw-advanced", "Advanced details", function () { sw.view = "advanced"; swDraw(); }, { class: "linkbtn quiet" })));
    return out;
  }
  // "Update now": the Spark first (with its confirmation); this computer's own app when only that is behind.
  function swUpdateNow(s, button) {
    if (s.spark.target) return swPlan(s.spark.target, button);
    if (s.sync && s.sync.standard) return swPlan(null, button);
    if (s.own.target) return swOwnUpdate(s, button);
  }
  async function swOwnUpdate(s, button) {
    if (locked(button)) return;
    lock(button, true); sw.error = "";
    try {
      if (s.own.kind === "app") {
        const r = await gwCall("/gateway/app-update/now", {}, 30000);
        notify("info", r.next === "installing" ? "Restarting as version " + s.own.target + "…" : "Downloading version " + s.own.target + ". The app restarts when it is ready.");
      } else {
        await gwCall("/gateway/releases/dashboard", { version: s.own.target }, 180000);
        notify("info", "The dashboard is starting again as version " + s.own.target + ".");
      }
      sw.d.close(); setTimeout(gwRefresh, 3000);
    } catch (err) { lock(button, false); notify("error", gwErr(err)); }
  }
  // Reads on the Spark what would change (nothing is changed), then asks before anything starts.
  async function swPlan(version, button) {
    if (!sw || sw.busy || !gwCanUpdate()) return;
    if (button && button.nodeType) lock(button, true);
    const mine = sw;
    mine.busy = "plan"; swDraw();
    const plan = await gwUpdatePlan(version);
    mine.busy = null;
    if (sw !== mine) return;
    if (plan) { mine.plan = plan; mine.view = "confirm"; }
    swDraw();
  }
  // The one confirmation of an update, a rollback or a sync: what happens to the running system, then the button.
  function swConfirm() {
    const plan = sw.plan || {}, sp = plan.spark || {}, name = sp.name || gwSparkName(), rel = plan.release ? String(plan.release) : "";
    const blockers = Array.isArray(plan.blockers) ? plan.blockers : [], busy = Array.isArray(plan.busy) ? plan.busy : [];
    const back = function () { sw.view = sw.from || "status"; sw.from = null; sw.plan = null; swDraw(); };
    if (plan.nothing && !blockers.length) {
      return [swHero("ok", "st-done", rel ? "Already on version " + rel : "Already up to date", name + " has exactly these files."),
        btn("Done", back, { cls: "primary block", id: "sw-done" })];
    }
    const msg = h("p", { class: "form-msg", role: "alert", id: "sw-msg" });
    const force = busy.length ? h("input", { type: "checkbox", id: "sw-force" }) : null;
    const go2 = btn(plan.older ? "Roll back" : rel ? "Update now" : "Sync now", null, { cls: (plan.older ? "danger solid" : "primary") + " block", id: "sw-go" });
    lock(go2, blockers.length > 0);
    go2.addEventListener("click", async function () {
      if (locked(go2)) return;
      if (busy.length && !force.checked) { msg.textContent = "Tick the box to stop what is running, or wait for it to finish."; force.focus(); return; }
      lock(go2, true); msg.textContent = "";
      try { await gwUpdateStart(plan, !!(force && force.checked)); sw.d.close(); await gwRefresh(); }
      catch (err) { msg.textContent = gwErr(err); lock(go2, false); }
    });
    const cancel = btn("Cancel", back, { cls: "block", id: "sw-cancel" });
    focusLater(cancel);                  // the safe choice has the focus
    const total = (plan.put_count || 0) + (plan.remove_count || 0);
    const lines = [plan.api_running === false ? "The app on " + name + " is started." : "The app on " + name + " restarts: about a minute without it.",
      plan.pip ? "Its Python packages are installed again, which takes a few minutes." : null,
      "The loaded model, runs, approvals and data stay as they are.",
      plan.older ? { warn: true, text: "Version " + rel + " is older. It may not show what newer features stored." } : null,
      plan.follows ? "This dashboard moves to version " + rel + " as well." : null].filter(Boolean);
    return [
      swHero(plan.older ? "warn" : "info", plan.older ? "rollback" : "download", plan.older ? "Roll back to " + rel + "?" : rel ? "Update to " + rel + "?" : "Sync this computer's copy?", name),
      blockers.length ? callout("bad", [h("p", null, h("strong", null, "It cannot start yet.")), ul(blockers.map(String), "tight small")]) : null,
      effects(lines),
      busy.length ? callout("warn", [h("p", null, h("strong", null, "Running now: "), busy.join(", ") + ". The restart ends it."),
        h("label", { class: "check", for: "sw-force" }, force, h("span", null, "Stop it and continue"))]) : null,
      plan.api_running && plan.answered === false ? h("p", { class: "sw-note" }, "The app did not say what is running, so a run in progress may be cut off.") : null,
      msg, go2, cancel,
      details("sw-plan", "Advanced details", function () { return gwUpdatePlanDetails(plan, total); })];
  }
  function swHistory() {
    const data = sw.data || {}, items = Array.isArray(data.items) ? data.items : [], s = swStatus(sw.data || undefined), here = s.spark.verified ? s.spark.version : null, base = s.spark.version;
    const out = [swBack()];
    if (sw.busy === "check") { out.push(loading("Loading…")); return out; }
    if (data.trusted === false) out.push(callout("warn", h("p", null, "This copy of the dashboard accepts no published version.")));
    if ((data.refused || []).length) out.push(details("sw-refused", plural(data.refused.length, "version") + " not offered", function () { return ul(data.refused.map(function (r) { return String(r.why); }), "tight small"); }));
    if (!items.length) { out.push(muted(data.checked ? "No version has been published yet." : "Not checked yet.")); return out; }
    out.push(h("ul", { class: "sw-list plain" }, items.map(function (item) {
      const v = String(item.version), on = here === v, older = !!base && versionNewer(base, v), can = gwCanUpdate() && !on;
      const notes = Array.isArray(item.notes) && item.notes.length ? item.notes.map(String) : null;
      return h("li", { class: "sw-item" },
        h("div", { class: "sw-item-head" },
          h("div", { class: "stack" }, h("strong", { class: "num" }, v), h("span", { class: "xs muted" }, on ? "Installed on " + s.name : item.created ? timeEl(item.created, true) : "")),
          on ? st("ok", "Installed") : can ? btn(older ? "Roll back…" : "Install…", function (b) { sw.from = "history"; swPlan(v, b); },
            { cls: "sm", id: "sw-v-" + v.replace(/\./g, "-"), tip: older ? "Asks first, and says what going back means." : null }) : null),
        notes ? details("sw-n-" + v, "Release notes", function () { return ul(notes, "tight small"); }) : null);
    })));
    return out;
  }
  function swAdvanced() {
    const data = sw.data || {}, V = gwVersions(), s = swStatus(sw.data || undefined), sp = V.spark || {}, d = (sw.data && sw.data.dashboard) || V.dashboard || {};
    const a = (sw.data && sw.data.own_app && sw.data.own_app.app ? sw.data.own_app : null) || gwOwnApp();
    const u = gwUpdateHint(), msg = h("p", { class: "form-msg", role: "alert" });
    const toggle = function (id, label, tip, on, disabled, send, back) {
      const box = h("input", { type: "checkbox", id: id });
      box.checked = on; box.disabled = !!disabled;
      box.addEventListener("change", async function () {
        try { back((await send(box.checked)).auto); } catch (err) { box.checked = !box.checked; msg.textContent = gwErr(err); }
      });
      return h("label", { class: "check", for: id, "data-tip": tip }, box, h("span", null, label));
    };
    const sync = s.conn && gwCanUpdate() && gwFolderUpdates() && (!s.spark.verified || d.working_copy);      // a working copy may be newer than the release the Spark has
    return [swBack(),
      kv([
        [s.conn ? s.name : "Spark", !s.conn ? h("span", { class: "muted" }, "Not connected") : [s.spark.version || "Unknown", h("span", { class: "muted" }, s.spark.verified ? " · published release" : s.spark.dev ? " · not a published release" : "")]],
        sp.build ? ["Build", h("span", { class: "mono xs" }, String(sp.build).slice(0, 16))] : null,
        ["This " + (a ? swAppName() : "dashboard"), [s.own.version || "Unknown", h("span", { class: "muted" }, d.working_copy ? " · runs from a working copy" : a && a.can === false && a.why_not ? " · " + String(a.why_not) : "")]],
        ["Latest release", s.latest || h("span", { class: "muted" }, "None known")],
        ["Last checked", data.checked ? timeEl(new Date(data.checked * 1000).toISOString(), true) : h("span", { class: "muted" }, "Never")]]),
      gwHas("releases") ? h("div", { class: "stack g2" },
        toggle("sw-auto", "Check for updates automatically", "This computer asks GitHub every six hours and when this window opens. Nothing is installed without your confirmation.", data.auto !== false, false, function (on) { return gwCall("/gateway/releases/auto", { on: on }); }, function (v) { data.auto = v; }),
        a ? toggle("sw-app-auto", "Update the " + swAppName() + " automatically", "A new version is downloaded and checked (signed by the publisher" + (gwOnWindows() ? "" : ", accepted by Apple") + "), then the app restarts as it once the dashboard has not been used for ten minutes.",
          a.auto !== false, !a.can, function (on) { return gwCall("/gateway/app-update/auto", { on: on }); }, function (v) { a.auto = v; }) : null) : null,
      sync ? h("div", { class: "sw-sync" },
        h("div", { class: "stack" }, h("span", { class: "sw-sync-title" }, "Sync from this computer"),
          h("span", { class: "xs muted" }, !u ? "Comparing…" : u.possible ? (u.available ? plural(u.changes, "file") + (u.changes === 1 ? " differs" : " differ") : "No differences") : "Cannot be compared")),
        btn("Sync…", function (b) { sw.from = "advanced"; swPlan(null, b); }, { cls: "sm", id: "sw-sync", tip: "For development: copies this computer's copy of the app to " + s.name + " and restarts the app there. Asks first." })) : null,
      msg];
  }
  // After an update: say how it ended, once (called from 27-update.js when the app is back).
  function swResult(r) {
    const name = r.name || gwSparkName();
    if (r.ok) {
      const d = openDialog({ title: "Software updates", cls: "sw-dlg", foot: false, body: [h("div", { class: "sw" },
        swHero("ok", "st-done", "Update complete", r.version ? "Now running version " + r.version : name + " runs this computer's copy."),
        btn("Done", function () { d.close(); }, { cls: "primary block", id: "sw-done" }))] });
      focusLater(document.getElementById("sw-done"));
      return d;
    }
    const undone = r.rolled_back || r.changed === false;
    const d = openDialog({ title: "Software updates", cls: "sw-dlg", foot: false, body: [h("div", { class: "sw" },
      swHero(undone ? "warn" : "bad", "alert", "Update failed", undone ? (r.rolled_back ? "It was undone. " : "Nothing was changed. ") + name + " runs what it ran before." : name + " may need attention."),
      r.api_running === false ? callout("bad", h("p", null, "The app on " + name + " is not running.")) : null,
      btn("Try again", function () { d.close(); swOpen(); }, { cls: "primary block", id: "sw-retry" }),
      btn("Close", function () { d.close(); }, { cls: "block" }),
      details("sw-fail", "Details", function () { return gwUpdateFailedParts(r); }))] });
    return d;
  }
