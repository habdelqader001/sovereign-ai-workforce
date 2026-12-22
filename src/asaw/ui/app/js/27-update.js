  // ============================================================ updating the app on the connected Spark
  // The project folder on this computer is the source of truth. The gateway compares it with the Spark
  // (reading only), lists what would change, and after the confirmation here copies the files, restarts
  // the app's API on the Spark and checks that it answers; a failed update puts the previous files back.
  // The model stays loaded. This is only there when the gateway on this computer serves the page.
  function gwCanUpdate() { return state.mode === "gateway" && gwHas("update") && gwConn().state === "connected"; }
  // What the gateway found the last time it compared: {available, changes, build_here, build_spark, possible}, or null.
  function gwUpdateHint() { const u = gw.info && gw.info.update; return u && typeof u === "object" ? u : null; }
  // Asks the gateway what an update would change (it reads on the Spark, nothing more). `version`: a published
  // version; without one it is this computer's own copy of the app. The answer has to come back with gwUpdateStart.
  async function gwUpdatePlan(version) {
    if (!gwCanUpdate() || gw.busy) return null;
    gw.busy = true;
    try { const plan = await gwCall("/gateway/update/check", version ? { version: version } : {}, version ? 180000 : 90000); gwRefresh(); return plan; }
    catch (err) { notify("error", gwErr(err)); return null; }
    finally { gw.busy = false; }
  }
  function gwUpdateStart(plan, force) { return gwCall("/gateway/update/start", { plan: plan.plan, force: !!force }, 90000); }
  function gwUpdateFiles(plan) {
    const rows = [];
    (plan.put || []).forEach(function (f) {
      rows.push(h("li", null, st(f.why === "new" ? "info" : "ok", f.why === "new" ? "New" : "Replaced"),
        h("span", { class: "upd-name" }, h("span", { class: "mono xs break" }, String(f.name)),
          f.edited ? st("warn", "changed on the Spark", "This file is not what the last copy left on the Spark. Its version there is kept in the copy made before the update.") : null),
        h("span", { class: "xs muted num upd-size" }, fsize(f.size))));
    });
    (plan.remove || []).forEach(function (name) {
      rows.push(h("li", null, st("neutral", "Removed"), h("span", { class: "upd-name" }, h("span", { class: "mono xs break" }, String(name))), h("span", { class: "xs muted upd-size" }, plan.release ? "not part of version " + plan.release : "no longer on this computer")));
    });
    const more = (plan.put_count || 0) + (plan.remove_count || 0) - rows.length;
    if (more > 0) rows.push(h("li", null, h("span"), h("span", { class: "xs muted" }, "and " + more + " more")));
    return h("ul", { class: "upd-files plain" }, rows);
  }
  // Everything an engineer may want to see before an update, behind "Advanced details" in the confirmation.
  function gwUpdatePlanDetails(plan, total) {
    const sp = plan.spark || {}, name = sp.name || gwSparkName(), build = plan.build || {}, rel = plan.release ? String(plan.release) : "";
    const lu = plan.last_update, luWhen = lu && isNum(lu.finished) ? timeEl(new Date(lu.finished * 1000).toISOString(), true) : null;
    return [
      kv([["From", rel ? "Version " + rel + ", signature checked on " + (plan.computer || "this computer") : String(plan.source || "this computer")],
        ["To", [h("span", { class: "mono xs break" }, String(plan.resolved || plan.path || "")), " on " + name + (sp.user ? ", as " + sp.user : "")]],
        ["Files", plural(total, "file") + (total === 1 ? " differs" : " differ") + ", " + plural(plan.same || 0, "file") + " the same" + (plan.size ? " · " + plan.size : "")],
        build.here && !rel ? ["Builds", "here " + build.here + (build.spark ? ", on the Spark " + build.spark : "")] : null]),
      lu && lu.done && lu.ok === false ? callout("warn", h("p", null, h("strong", null, "The last update did not go through"), luWhen ? [" (", luWhen, ")"] : null, ": " + String(lu.error || "no reason was written down") + (lu.rolled_back ? " It was undone." : "")))
        : lu && !lu.done && !(plan.blockers || []).length ? callout("warn", h("p", null, h("strong", null, "An earlier update was interrupted. "), "Updating again completes it.")) : null,
      (plan.notes || []).map(function (n) { return callout(n.kind === "warn" ? "warn" : "info", h("p", null, String(n.text))); }),
      total ? details("gw-update-files", "Files (" + total + ")", function () { return gwUpdateFiles(plan); }) : null,
      (plan.steps || []).length ? details("gw-update-steps", "Steps", function () {
        return h("ol", { class: "plan-steps" }, plan.steps.map(function (st2) { return h("li", null, h("strong", null, String(st2.title)), h("span", { class: "small" }, String(st2.detail || ""))); })); }) : null,
      (plan.keeps || []).length ? details("gw-update-keeps", "What stays as it is", function () { return ul(plan.keeps.map(String), "tight small"); }) : null];
  }
  // The screen while an update runs: how far it is, in one line. The steps are one click away.
  function gwUpdating() {
    const c = gwConn(), up = c.update || {}, steps = Array.isArray(up.steps) ? up.steps : [], order = steps.map(function (s2) { return s2.id; }), at = Math.max(0, order.indexOf(up.current));
    const now = steps[at] || {}, share = steps.length ? Math.round((at + 0.5) / steps.length * 100) : 0;
    const bar = h("div", { class: "progress", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(share), "aria-label": "Update progress" }, h("span"));
    bar.firstChild.style.width = share + "%";
    return [h("div", { class: "stack g2", id: "gw-update-progress" }, bar,
        h("div", { class: "row between" }, h("span", { class: "small" }, String(now.title || "Updating…")), h("span", { class: "xs muted num" }, steps.length ? (at + 1) + " of " + steps.length : ""))),
      muted(up.pip ? "A few minutes. The model stays loaded." : "About a minute. The model stays loaded."),
      details("gw-update-steps-live", "Details", function () {
        return [h("ol", { class: "gw-steps plain" }, steps.map(function (s2, i) {
          const done = at > i, cur = at === i;
          return h("li", { class: done ? "done" : cur ? "current" : null, "aria-current": cur ? "step" : null },
            icon(done ? "check" : cur ? "st-running" : "dot", cur ? "spin" : null),
            h("span", { class: "stack" }, h("span", null, String(s2.title)), cur && up.note ? h("span", { class: "xs muted" }, String(up.note)) : null));
        })), muted(plural(up.files || 0, "file") + (up.size ? " (" + up.size + ")" : "") + (up.removed ? ", " + up.removed + " removed" : "") + ". If a step fails, the previous files are put back.")];
      }),
      h("div", { class: "row" }, btn("Stop waiting", function () { gwSwitch(); }, { cls: "ghost sm", id: "gw-update-leave",
        tip: "The update goes on on the Spark all the same. Connect to it again to see how it ended." }))];
  }
  // Once back in the app: say how the update ended, once.
  function gwUpdateResult() {
    const r = gw.info && gw.info.last_update;
    if (!r || !state.token || gw.updateShown === r.id) return;
    gw.updateShown = r.id;
    gwCall("/gateway/update/seen", {}).catch(function () { /* it is forgotten after an hour either way */ });
    if (r.ok) { refreshSystem(); viewHook("reload"); }
    swResult(r);
  }
  function gwUpdateFailedParts(r) {
    const name = r.name || gwSparkName();
    return [callout(r.rolled_back || r.changed === false ? "warn" : "bad", [h("p", null, h("strong", null, r.rolled_back ? "The update was undone. " : r.changed === false ? "Nothing was changed. " : "The update did not finish. "), String(r.message || "")),
        r.rolled_back ? h("p", null, name + " has the files it had before" + (r.api_running === false ? ", but its API is not running." : " and runs that version.")) : null,
        r.unknown ? h("p", null, "The gateway lost sight of the update before it ended. It runs on the Spark by itself and undoes itself if a step fails; Software updates shows where it stands now.") : null]),
      Array.isArray(r.output) && r.output.length ? h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "What the Spark printed"), pre(r.output.join("\n"), "logtail")) : null,
      r.kept_in ? muted(["What this update wrote down, and the copy of the files from before it, are on the Spark in ", code(String(r.kept_in)), "."]) : null];
  }
