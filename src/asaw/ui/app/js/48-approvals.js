  // ============================================================ Approvals
  // Promotions and reviewed runs wait here for a human. Deciding always asks for the approver
  // token, in a dialog that says exactly what the decision does.
  VIEWS.approvals = {
    build: function (root) {
      const U = ui.appr = { tab: "pending", tabsHost: h("div"), panel: h("div", { class: "tabpanel stack g4", role: "tabpanel", id: "appr-panel", tabindex: "-1" }), focusId: null };
      put(root,
        pageHead({ title: "Approvals", info: "Promoting a model and completing a run that was held for review both need a human decision. " + byMode("Each decision asks for the approver token, which is used for that one request and never stored.", "Each decision is confirmed in a dialog that says what it does.") }),
        U.tabsHost, U.panel);
    },
    enter: function (arg) {
      const U = ui.appr;
      U.focusId = arg || null;
      if (arg) U.tab = "pending";
      renderApprovals();
      loadApprovals();
    },
    reload: function () { loadApprovals(); },
    onSystem: function () {
      const U = ui.appr, s = state.system || {};
      if (U.pendingSeen !== undefined && s.pending_approvals !== U.pendingSeen) loadApprovals();
      U.pendingSeen = s.pending_approvals;
    }
  };
  async function loadApprovals() {
    const A = state.appr, seq = ++seqs.appr;
    if (!ui.appr) return;
    try {
      const rows = await api("/api/approvals");
      if (seq !== seqs.appr) return;
      A.list = Array.isArray(rows) ? rows : []; A.error = null;
    } catch (err) {
      if (isAuth(err) || seq !== seqs.appr) return;
      A.error = errText(err);
    }
    if (state.token && state.view === "approvals") renderApprovals();
  }
  function approvalKind(kind) { return kind === "promote_model" ? "promote model" : kind === "job_review" ? "review run" : String(kind).replace(/_/g, " "); }
  function approvalTitle(a) {
    if (a.kind === "promote_model") return ["Promote ", h("span", { class: "mono" }, shortModel(a.subject))];
    if (a.kind === "job_review") return ["Review run ", h("span", { class: "mono" }, String(a.subject))];
    return [human(a.kind) + " ", h("span", { class: "mono" }, String(a.subject))];
  }
  function evidenceBlock(a) {
    const d = a.details && typeof a.details === "object" ? a.details : {}, parts = [];
    if (a.kind === "promote_model") {
      const s = d.summary && typeof d.summary === "object" ? d.summary : {};
      const gates = Array.isArray(d.gates_failed) ? d.gates_failed : [], open = Array.isArray(d.open_conflicts) ? d.open_conflicts : [], notes = Array.isArray(d.security_notes) ? d.security_notes : [];
      parts.push(h("div", { class: "row" },
        gates.length ? st("bad", plural(gates.length, "gate") + " failed") : st("ok", "Gates passed"),
        open.length ? st("warn", plural(open.length, "open conflict"), "Conflicts between sources that still need a live test.") : st("ok", "No open conflicts"),
        notes.length ? st("info", plural(notes.length, "security note")) : null));
      if (gates.length) parts.push(callout("bad", [h("p", null, h("strong", null, "Gates failed")), ul(gates.map(String), "tight small")]));
      parts.push(h("div", { class: "stats" },
        stat("Passed", isNum(s.cases) ? s.passed + "/" + s.cases : null, { tip: d.benchmark_run !== undefined && d.benchmark_run !== null ? human(String(d.suite)) + " suite, run #" + d.benchmark_run + "." : null }),
        stat("Accuracy", fpct(s.accuracy, 0), { tip: isNum(s.heldout_accuracy) ? "Held-out cases: " + fpct(s.heldout_accuracy, 0) + "." : null }),
        stat("Valid tool calls", fpct(s.valid_tool_call_rate, 0)), stat("Unauthorized actions", fpct(s.unauthorized_action_rate, 1)), stat("JSON validity", fpct(s.json_validity, 0)),
        stat("Latency p50 / p95", isNum(s.p50_latency_s) ? fnum(s.p50_latency_s, 2) + " / " + (fnum(s.p95_latency_s, 1) || "?") : null, { unit: "s" }),
        stat("Throughput", fnum(s.tokens_per_second, 1), { unit: "tok/s" }), stat("Peak memory", fnum(s.peak_system_memory_gb, 1), { unit: "GiB" })));
      parts.push(details("appr-pins-" + idOf(a.id), "What is being approved", function () {
        return [kv([
          ["Model", linkBtn(null, String(a.subject), function () { openModel(a.subject); })],
          ["Model revision", hashEl(d.model_revision, 16)],
          ["Prompt profile", isNum(d.profile_version) ? ["version " + d.profile_version + " ", hashEl(d.profile_hash, 16)] : null],
          ["Chat template SHA-256", hashEl(d.chat_template_sha256, 16)],
          ["Container image", codeOr(d.image)], ["Image digest", hashEl(d.image_digest, 16)],
          ["Benchmark", d.benchmark_run !== undefined && d.benchmark_run !== null ? linkBtn("appr-run-" + idOf(a.id), human(String(d.suite)) + " run #" + d.benchmark_run, function () { openRun(d.benchmark_run); }) : null],
          open.length ? ["Conflicts needing a live test", open.map(String).join(", ")] : null])];
      }, a.status === "pending"));
      if (notes.length) parts.push(details("appr-sec-" + idOf(a.id), plural(notes.length, "security note"), function () {
        return h("ul", { class: "plain stack g2" }, notes.map(function (n) { return h("li", null, securityNote(n)); }));
      }));
    } else if (a.kind === "job_review") {
      parts.push(kv([
        ["Run", linkBtn("appr-job-" + idOf(a.id), String(a.subject), function () { openJob(a.subject); }, { class: "linkbtn mono" })],
        ["Objective", d.objective ? String(d.objective) : null],
        ["Verification", own(d, "verification_passed") !== undefined ? st(d.verification_passed ? "ok" : "bad", d.verification_passed ? "Passed" : "Did not pass") : null]
      ]));
    } else if (Object.keys(d).length) {
      parts.push(kvObject(d));
    } else {
      parts.push(muted("No evidence attached."));
    }
    parts.push(jsonDetails("appr-raw-" + idOf(a.id), "Evidence (JSON)", d));
    return parts;
  }
  function openDecision(a, approve) {
    const lines = [];
    if (a.kind === "promote_model") {
      lines.push(approve
        ? "Approving marks the model's latest prompt profile as approved and moves the model to 'approved'."
        : "Denying moves the model back to 'benchmarked'. It can be put forward again later.");
      if (approve) lines.push("Making it the production model is a separate step: Activate on the model's page.");
    } else if (a.kind === "job_review") {
      lines.push(approve ? "Approving marks the run as completed." : "Denying marks the run as rejected in review.");
    }
    approverDialog({
      title: (approve ? "Approve" : "Deny") + " request #" + a.id, sub: approvalKind(a.kind) + " · " + a.subject,
      lines: lines, reasonLabel: "Note (optional, stored with the decision)", submitLabel: approve ? "Approve" : "Deny", danger: !approve,
      run: async function (token, note) {
        try {
          await api("/api/approvals/" + encodeURIComponent(a.id) + "/decide", { method: "POST", body: { approve: approve, note: note || "" }, approverToken: token });
        } catch (err) {
          if (!isAuth(err) && err.status !== 403) {
            // The decision can already be stored when a later step is refused, so show the answer page-wide and reload.
            notify("error", "Approval #" + a.id + ": " + errText(err) + " The list was reloaded; check the request and the model's state.");
            loadApprovals();
            refreshSystem();
          }
          throw err;
        }
        notify("ok", "Approval #" + a.id + " was " + (approve ? "approved" : "denied") + ".");
        state.modelsAt = 0;
        state.runCache.delete(a.subject);
        loadApprovals();
        refreshSystem();
      }
    });
  }
  function approvalCard(a, pending) {
    const titleId = "appr-t-" + idOf(a.id);
    const c = h("article", { class: "card", id: "appr-" + idOf(a.id), "aria-labelledby": titleId },
      h("div", { class: "card-head" }, h("div", { class: "grow" }, h("h2", { id: titleId, tabindex: "-1" }, approvalTitle(a)), h("span", { class: "muted xs" }, "#" + a.id)), statusBadge("approval", a.status)),
      h("div", { class: "card-body" },
        h("div", { class: "factline" }, h("span", null, "Requested ", timeEl(a.requested_at, true), a.requested_by ? " by " + a.requested_by : null),
          !pending && a.decided_at ? h("span", null, human(a.status) + " ", timeEl(a.decided_at, true), a.decided_by ? " by " + a.decided_by : null) : null),
        !pending && a.decision_note ? h("p", { class: "small" }, h("span", { class: "muted" }, "Note: "), String(a.decision_note)) : null,
        evidenceBlock(a)));
    if (pending) {
      c.appendChild(h("div", { class: "card-foot" },
        h("span", { class: "grow" }),
        btn("Deny…", function () { openDecision(a, false); }, { cls: "danger", id: "appr-no-" + idOf(a.id), tip: byMode("Asks for the approver token.", "Asks you to confirm.") }),
        btn("Approve…", function () { openDecision(a, true); }, { cls: "primary", icon: "lock", id: "appr-yes-" + idOf(a.id), tip: byMode("Asks for the approver token.", "Asks you to confirm.") })));
    }
    return c;
  }
  function renderApprovals() {
    const A = state.appr, U = ui.appr;
    if (!U) return;
    const list = A.list || [];
    const pending = list.filter(function (a) { return a.status === "pending"; }), decided = list.filter(function (a) { return a.status !== "pending"; });
    const key = [A.list ? pending.length : "-", decided.length].join("|");
    if (key !== U.tabsKey || !U.bar) {
      U.tabsKey = key;
      keepFocus(function () {
        U.bar = tabBar({ id: "appr", label: "Approval lists", value: U.tab, panelId: "appr-panel",
          items: [{ id: "pending", label: "Pending", count: pending.length || undefined, attn: true }, { id: "decided", label: "Decided", count: decided.length || undefined }],
          onChange: function (id) { U.tab = id; renderApprovals(); } });
        U.tabsHost.replaceChildren(U.bar);
      });
    } else U.bar.select(U.tab);
    U.panel.setAttribute("aria-labelledby", U.bar.tabId(U.tab));
    const out = [];
    if (!A.list) {
      swap(U.panel, [A.error ? errorBox("Could not load the approvals: " + A.error, loadApprovals) : h("div", { class: "card" }, skeleton(5))]);
      return;
    }
    if (A.error) out.push(staleBox("The last refresh failed: " + A.error));
    const rows = U.tab === "pending" ? pending : decided;
    if (!rows.length) {
      out.push(h("div", { class: "card" }, emptyState(U.tab === "pending"
        ? { icon: "approvals", title: "Nothing is waiting", text: "Model promotions and runs held for review come here." }
        : { icon: "history", title: "No decisions yet", text: "" })));
    }
    rows.forEach(function (a) { out.push(approvalCard(a, U.tab === "pending")); });
    keepFocus(function () { swap(U.panel, out); });
    if (U.focusId) {
      const target = document.getElementById("appr-t-" + idOf(U.focusId));
      if (target) { U.focusId = null; target.focus(); target.closest(".card").scrollIntoView({ block: "start" }); }
      else if (decided.some(function (a) { return String(a.id) === String(U.focusId); })) { U.tab = "decided"; renderApprovals(); }
    }
  }
