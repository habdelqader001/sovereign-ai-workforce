  // ============================================================ What a run lacks: the question, the list of tools, what stayed undone
  function abilityFeature() { const f = state.system && state.system.features && state.system.features.abilities; return f || null; }
  function abilityLast(job, types) { const evs = job && Array.isArray(job.events) ? job.events : []; for (let i = evs.length - 1; i >= 0; i--) if (types.indexOf(evs[i].type) >= 0) return evs[i]; return null; }

  // ---- the one question, above the composer: add it, do without it, or stop
  const abAsk = { sig: "", tick: null };
  async function abilityWatch(job, host) {
    const clear = function () { abAsk.sig = ""; if (abAsk.tick) { clearInterval(abAsk.tick); abAsk.tick = null; } if (host.firstChild) swap(host, []); };
    const last = job && jobActive(job) ? abilityLast(job, ["ability_question", "ability_answer", "ability"]) : null, p = last ? last.payload || {} : {};
    if (last && last.type === "ability" && p.action === "adding") {
      const sig = job.id + "|adding|" + last.seq;
      if (sig === abAsk.sig) return;
      clear(); abAsk.sig = sig;
      swap(host, [abilityAdding(p, last.ts)]);
      return;
    }
    if (!last || last.type !== "ability_question") { clear(); return; }
    const sig = job.id + "|" + p.step;
    if (sig === abAsk.sig) return;
    let got;
    try { got = await api("/api/jobs/" + encodeURIComponent(job.id) + "/ability"); } catch (_) { return; }        // the next round asks again
    clear();
    if (!got || !got.waiting) return;
    abAsk.sig = sig;
    swap(host, [abilityQuestion(job, got.waiting, host)]);
  }
  function abilityAdding(p, since) {
    const time = h("span", { class: "muted num" }, between(since));
    abAsk.tick = setInterval(function () { if (!time.isConnected) { clearInterval(abAsk.tick); abAsk.tick = null; return; } time.textContent = between(since); }, 1000);
    return h("div", { class: "sa-ask ab-ask" }, h("p", { class: "sa-ask-title" }, st("run", "Adding " + String(p.tool || "the tool")), " ", time));
  }
  function abilityQuestion(job, q, host) {
    const direct = state.mode !== "gateway", mine = q.kind === "own", msg = h("p", { class: "form-msg", role: "alert" });
    const token = direct ? h("input", { type: "password", id: "ab-tok", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "Approver token", "aria-label": "Approver token" }) : null;
    const send = async function (answer) {
      if (locked(yes)) return;
      const tok = token ? token.value.trim() : null;
      if (answer === "add" && token && !PRINTABLE.test(tok || "")) { msg.textContent = "Enter the approver token."; token.focus(); return; }
      if (token) token.value = "";
      const all = [yes, no, stop];
      all.forEach(function (b) { lock(b, true); });
      try {
        const o = { method: "POST", body: { step: q.step, answer: answer } };
        if (answer === "add") o.approverToken = tok;
        await api("/api/jobs/" + encodeURIComponent(job.id) + "/ability/" + (answer === "add" ? "add" : "refuse"), o);
        swap(host, []);
        if (state.view === "workspace") loadWorkspace();
      } catch (err) {
        if (isAuth(err)) return;
        if (err && err.status === 409) { swap(host, []); return; }
        msg.textContent = direct && err && err.status === 403 ? "That approver token was not accepted." : errText(err);
        all.forEach(function (b) { lock(b, false); });
      }
    };
    const yes = btn(q.error ? "Try again" : mine ? "Allow and continue" : "Add it and continue", function () { send("add"); }, { cls: "sm", icon: q.error ? "refresh" : "plus", id: "ab-yes" });
    const no = btn("Finish without it", function () { send("without"); }, { cls: "sm ghost", id: "ab-no" });
    const stop = btn("Stop", function () { send("stop"); }, { cls: "sm ghost", id: "ab-stop" });
    const what = mine ? [h("p", { class: "sa-ask-title", id: "ab-q" }, "I need a tool that does not exist yet. May I write it?"),
      h("p", { class: "small" }, String(q.why || "")),
      h("p", { class: "small muted" }, "It works only in this run's own container, without network, and is deleted with the run."),
      q.code ? details("ab-code-" + job.id + q.step, "The code (" + plural(q.lines || 0, "line") + ")", function () { return [h("p", { class: "xs muted" }, "It may correct this code while it works."), pre(String(q.code), "tall")]; }) : null]
      : [h("p", { class: "sa-ask-title", id: "ab-q" }, "I can't " + String(q.does || "do this") + " yet. I can add " + String(q.tool || "a tool") + "."),
        q.why ? h("p", { class: "small wrap-any" }, String(q.why)) : null,
        h("p", { class: "small muted" }, "From " + String(q.source || "") + ", about " + fint(q.mb || 0) + " MB on the disk. Later runs can use it too.")];
    return h("div", { class: "sa-ask ab-ask", role: "group", "aria-labelledby": "ab-q" }, q.error ? callout("bad", h("p", null, String(q.error))) : null, what, token, h("div", { class: "row wrap" }, yes, no, stop), msg);
  }

  // ---- with the answer: why the run ended early, and what it could not do
  function abilityNotes(job) {
    const r = job && job.result && typeof job.result === "object" ? job.result : {}, a = r.abilities || {}, e = r.stopped_early, out = [], miss = Array.isArray(a.missing) ? a.missing : [];
    if (e && e.kind === "budget") out.push(callout("warn", h("p", null, h("strong", null, "Time or tokens ran out. "), "This is the best answer so far. It was not checked.")));
    else if (e && e.kind === "stopped") out.push(callout("warn", h("p", null, String(e.why || ""))));
    if (miss.length) {
      out.push(callout("warn", [h("p", null, h("strong", null, "What this run could not do")), ul(miss.map(function (m) { return [String(m.what || "").replace(/[.\s]+$/, ""), h("span", { class: "muted" }, ": " + String(m.why || ""))]; }))],
        copyBtn(function () { return abilityReport(job); }, "Report for a developer")));
    }
    return out;
  }
  // What a developer needs to add an ability to the app. The app never changes itself.
  function abilityReport(job) {
    const a = (job.result || {}).abilities || {}, list = function (title, rows) { return rows && rows.length ? ["", title].concat(rows) : []; };
    return ["Missing in Sovereign AI Workforce", "", "Run: " + job.id, "Asked for: " + String(job.objective || "")]
      .concat(list("Could not be done:", (a.missing || []).map(function (m) { return "- " + m.what + (m.ability ? " [" + m.ability + "]" : "") + ": " + m.why; })),
        list("Files:", runDocs(job).slice(0, 20).map(function (d) { return "- " + [d.type || "file", isNum(d.bytes) ? fsize(d.bytes) : null].filter(Boolean).join(", "); })),
        list("Tools added in this run:", (a.added || []).map(function (x) { return "- " + x.tool; })),
        list("Tools the run wrote for itself:", (a.written || []).map(function (x) { return "- " + x.name + ": " + x.purpose; }))).join("\n") + "\n";
  }
  function abilityFacts(job) {
    const a = ((job.result || {}).abilities) || {}, added = a.added || [], written = a.written || [];
    return [added.length ? ["Tools added", added.map(function (x) { return x.tool; }).join(", ")] : null,
      written.length ? [tipped("Tools it wrote", "They are in this run's own container and go with it when the run is deleted."), written.map(function (x) { return x.name + " (" + x.purpose + ")"; }).join("; ")] : null];
  }

  // ---- a file the run wrote, as it is
  const SHOWN_AS_TEXT = /\.(md|markdown|txt|csv|tsv|json|jsonl|xml|html?|ya?ml|log|py|js|css|sql|ini|toml|srt|vtt)$/i;
  async function saveArtifact(jobId, name, b) {
    lock(b, true);
    try {
      const blob = await api("/api/jobs/" + encodeURIComponent(jobId) + "/artifacts/" + encodeURIComponent(name) + "?download=true", { as: "blob" }), url = URL.createObjectURL(blob);
      const a = h("a", { href: url, download: name, hidden: true });
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(function () { URL.revokeObjectURL(url); }, 60000);
    } catch (err) { if (!isAuth(err)) notify("error", "Could not download " + name + ": " + errText(err)); }
    lock(b, false);
  }
  function saveBtn(jobId, name, id) { return iconBtn("download", "Download " + name, function (b) { saveArtifact(jobId, name, b); }, { cls: "sm", id: id || null, tip: "Download" }); }

  // ---- Spark health: the tools runs can use
  const abList = { got: undefined, at: 0, asking: false };
  function abilityLoad(again) {
    if (abList.asking) return;
    abList.asking = true;
    api("/api/abilities").then(function (r) { abList.got = r; }, function () { if (abList.got === undefined) abList.got = null; }).then(function () {
      abList.asking = false; abList.at = Date.now();
      if (state.view === "health") renderHealth(true);
      if (abList.got && abList.got.busy) setTimeout(abilityLoad, 2500);
    });
  }
  function healthAbilities() {
    if (!abilityFeature() || !abilityFeature().enabled) return null;
    if (Date.now() - abList.at > 30000) abilityLoad();
    const g = abList.got;
    if (g === null) return null;
    const c = card(h("h2", null, tipped("Tools for runs", "What the sandbox of the runs has on board. A run that lacks one asks for it. Tools come only from Debian and PyPI, in fixed or recorded versions, and work without network.")));
    c.id = "h-abilities";
    if (!g) { put(c.body, skeleton(2)); return c; }
    c.body.className = "card-body flush";
    if (g.error) put(c.body, h("div", { class: "card-pad" }, callout("bad", h("p", null, String(g.error.text)))));
    put(c.body, h("ul", { class: "list" }, g.abilities.map(function (a) {
      const busy = g.busy && g.busy.key === a.key;
      return h("li", null, h("span", { class: "grow" }, h("span", { class: "list-title", "data-tip": a.installed && Array.isArray(a.packages) ? a.packages.join("\n") : null, tabindex: a.installed ? "0" : null }, a.title), h("span", { class: "list-sub" }, a.source + " · about " + fint(a.mb) + " MB")),
        busy ? st("run", g.busy.action === "add" ? "Adding" : "Removing") : a.installed ? st("ok", "Added") : null,
        busy ? null : a.installed ? btn("Remove…", function () { abilityChange(a, "remove"); }, { cls: "sm ghost", id: "ab-rm-" + a.key })
          : btn("Add…", function () { abilityChange(a, "add"); }, { cls: "sm", id: "ab-add-" + a.key, tip: g.can_add ? null : "Not possible: " + g.why_not }));
    })));
    return c;
  }
  function abilityChange(a, what) {
    const direct = state.mode !== "gateway", tok = direct ? h("input", { type: "password", id: "ab-chg-tok", autocomplete: "off", spellcheck: "false", "aria-label": "Approver token", placeholder: "Approver token" }) : null;
    confirmDialog({ title: what === "add" ? "Add " + a.tool + "?" : "Remove " + a.tool + "?",
      lines: [what === "add" ? "Downloaded from " + a.source + ", about " + fint(a.mb) + " MB on the disk." : "A run that needs it asks for it again."], extra: tok,
      confirmLabel: what === "add" ? "Add" : "Remove",
      run: async function () {
        const o = { method: "POST", approverToken: tok ? tok.value.trim() : null };
        await api("/api/abilities/" + encodeURIComponent(a.key) + "/" + what, o);
        abList.at = 0; abilityLoad();
      } });
  }
