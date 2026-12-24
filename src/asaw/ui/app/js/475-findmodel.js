  // ============================================================ "Find a model"
  // One dialog, two ways in: a name that is known already, or a description of the task that the model on the Spark
  // reads (discovery/advisor.py). Both end at "Evaluate…", the way every candidate takes.
  let fm = null;                     // the open dialog: {d, box, view: "choose" | "name" | "need", edit}
  const FM_TASK = { name: "discovery-by-name", need: "discovery-by-need" };
  const FM_STEPS = [["reading", "Reading your description"], ["searching", "Searching for models"], ["researching", "Reading model cards, tests and papers"], ["weighing", "Weighing the evidence"], ["choosing", "Choosing for this Spark"]];
  // How well a model's ability for one requirement is documented (discovery/advisor.py). Never shown stronger than it is.
  const FM_LEVELS = { proven: ["ok", "Proven", "Measured in a published test"], stated: ["info", "Stated", "Published, but no test shows it does better than others"], inferred: ["neutral", "Inferred", "Only something nearby suggests it"],
    weak: ["warn", "Weak", "Published evidence speaks against it"], unknown: ["neutral", "Unknown", "Nothing published was found"] };
  const FM_EXAMPLES = ["Read scanned invoices and list the amounts", "Answer customer questions quickly", "Write and fix Python code"];
  function fmBusy(view) { return taskRunning(FM_TASK[view]) || !!state.disc[view === "name" ? "addBusy" : "needBusy"]; }
  function fmDone(view) { state.disc[view === "name" ? "addBusy" : "needBusy"] = false; }
  function fmOn() { return !!(fm && fm.d.el.isConnected); }
  function fmHasNeed() { return !!(state.system && state.system.features && state.system.features.find_model); }
  function fmOpen(view) {
    if (!view) view = fmBusy("need") ? "need" : fmBusy("name") ? "name" : "choose";
    if (fmOn()) { fm.view = view; fmDraw(true); return; }
    const box = h("div", { class: "fm", id: "fm-body" });
    const d = openDialog({ title: "Find a model", cls: "fm-dlg", body: [box], foot: false, onClose: function () { fm = null; } });
    fm = { d: d, box: box, view: view, edit: false };
    fmDraw(true);
  }
  function fmShow(view) { fm.view = view; fm.edit = false; state.disc.addError = null; state.disc.needError = null; fmDraw(true); }
  // A change on the Spark redraws the dialog only when it is about its search: nobody loses their place while typing.
  function fmFollow() { if (fmOn() && (fm.waited || fmBusy(fm.view === "name" ? "name" : "need"))) fmDraw(false); }
  function fmDraw(enter) {
    if (!fmOn()) return;
    fm.waited = fm.view !== "choose" && fmBusy(fm.view);
    const head = fm.d.el.querySelector(".dlg-head h2");
    if (head) head.textContent = fm.view === "name" ? "Search by model name" : fm.view === "need" ? "Describe your use case" : "Find a model";
    keepFocus(function () { swap(fm.box, fm.view === "name" ? fmName() : fm.view === "need" ? fmNeed() : fmChoose()); });
    if (enter) focusLater(document.getElementById(fm.view === "name" ? "fm-name" : fm.view === "need" ? "fm-need" : "fm-by-name") || document.getElementById("fm-back"));
  }
  function fmBack() { return linkBtn("fm-back", [icon("arrow-right", "sm flip"), "Find a model"], function () { fmShow("choose"); }, { class: "linkbtn quiet sw-back" }); }
  function fmChoose() {
    const way = function (id, view, name, title, text, off) {
      const b = h("button", { type: "button", class: "fm-way", id: id, "aria-disabled": off ? "true" : null }, icon(name), h("span", { class: "stack g1" }, h("strong", null, title), h("span", { class: "small muted" }, text)), icon("chev-right", "sm"));
      b.addEventListener("click", function () { if (!off) fmShow(view); });
      return b;
    };
    const old = !!state.system && !fmHasNeed();
    return [way("fm-by-name", "name", "search", "Search by model name", "You know which model you want."),
      way("fm-by-need", "need", "bot", "Describe your use case", old ? "Update this Spark to use this." : "Get recommendations for your task.", old)];
  }
  // ---- by name
  function fmName() {
    const D = state.disc, busy = fmBusy("name"), out = [fmBack()];
    const input = h("input", { type: "text", id: "fm-name", autocomplete: "off", autocapitalize: "off", spellcheck: "false", maxlength: "120", placeholder: "DeepSeek-V4.1-Flash", "aria-label": "Model name", "aria-describedby": "fm-name-msg" });
    input.value = D.addName || "";
    input.addEventListener("input", function () { D.addName = input.value; });
    const go2 = btn(busy ? "Searching…" : "Search", null, { type: "submit", cls: "primary", id: "fm-name-go" });
    lock(go2, busy);
    const form = h("form", { class: "stack g2", novalidate: true }, h("div", { class: "row nowrap fm-row" }, input, go2), h("p", { class: "form-msg", id: "fm-name-msg", role: "alert" }, D.addError || ""));
    form.addEventListener("submit", function (ev) { ev.preventDefault(); addByName(input.value); });
    out.push(form);
    const r = D.lastAdd, b = r && r.by_name, list = r && Array.isArray(r.shortlist) ? r.shortlist : [];
    if (busy) out.push(loading("Looking up “" + (D.addFor || D.addName || "the name") + "”…"));
    else if (b && b.status !== "found") out.push(fmNoMatch(b));
    else if (b) {
      out.push(h("p", { class: "small muted", role: "status" }, String(b.message || "")), fmClose(b));
      out.push(h("ul", { class: "fm-list plain" }, list.slice(0, 6).map(function (c) {
        return h("li", null, h("div", { class: "cell-main grow" }, h("span", { class: "cell-title break" }, String(c.model_id)),
            h("span", { class: "cell-sub factline" }, fmPublisher(c), h("span", null, funit(c.size_gb, "GB", 1)), h("span", null, c.license ? String(c.license) : "no license stated"))),
          fmStanding(c), fmEval(c, false));
      })));
      if (list.length > 6) out.push(linkBtn("fm-all", "Show all " + list.length, function () { fm.d.close(); ui.disc.tab = "scans"; renderDiscovery(); }));
    }
    return out;
  }
  // Where a model stands on this Spark (discovery/provenance.py); a Spark with an older version only says whether it fits.
  function fmStanding(c) {
    const s = c.standing;
    if (s && s.word) return stTip(s.kind || "neutral", String(s.word), s.note || null);
    return c.fits_128gb ? st("ok", "Fits") : st("bad", "Does not fit", Array.isArray(c.blocking) ? c.blocking.join("\n") : null);
  }
  function fmPublisher(c) {
    const p = (c.assessment || {}).publisher;
    if ((c.assessment || {}).site) return h("span", null, String(c.assessment.site));
    return p ? h("span", { class: "tipped", tabindex: "0", "data-tip": String(p.why || "") }, statusOf("trust", c.publisher_trust).label) : null;
  }
  function fmClose(b) {
    const tries = Array.isArray(b.suggestions) ? b.suggestions.map(String) : [];
    return tries.length ? h("div", { class: "row wrap suggest-row" }, h("span", { class: "small" }, "Close matches:"), tries.map(function (id) { return btn(id, function () { addByName(id); }, { cls: "sm" }); })) : null;
  }
  function fmNoMatch(b) {
    const news = Array.isArray(b.announced) ? b.announced : [];
    return callout(b.status === "unreachable" ? "bad" : b.status === "announced" ? "info" : "warn", [
      h("p", { role: "status" }, h("strong", null, b.status === "unreachable" ? "The search could not be done. " : b.status === "announced" ? "Not available. " : "No match. "), String(b.message || "")),
      news.map(function (a) { return h("p", { class: "small" }, String(a.title), " ", evalAddress(a.url)); }), fmClose(b)]);
  }
  async function addByName(raw) {
    const D = state.disc, name = String(raw || "").replace(/\s+/g, " ").trim();
    if (fmBusy("name")) return;
    D.addName = name;
    if (!name) { D.addError = "Enter the name of a model."; fmDraw(true); return; }
    D.addBusy = true; D.addError = null; D.lastAdd = null; D.addFor = name;
    fmDraw(false);
    await fmStart("name", "/api/discovery/add", { name: name, dry_run: true });
  }
  // ---- by need
  function fmNeed() {
    const D = state.disc, busy = fmBusy("need"), b = D.lastNeed && D.lastNeed.by_need, out = [fmBack()];
    if (busy) {
      const step = (tasks.seen.get(FM_TASK.need) || {}).step, waits = step === "waiting", now = FM_STEPS.findIndex(function (s) { return s[0] === step; });
      const at = now < 0 ? Math.max(0, fm.at || 0) : now;           // "waiting" keeps the step it interrupts
      fm.at = at;
      out.push(D.needFor ? h("p", { class: "fm-said" }, D.needFor) : null);
      out.push(h("ol", { class: "gw-steps plain", role: "status" }, FM_STEPS.map(function (s, i) {
        return h("li", { class: i < at ? "done" : i === at ? "current" : null, "aria-current": i === at ? "step" : null }, icon(i < at ? "check" : i === at ? "st-running" : "dot", i === at ? "spin" : null), h("span", null, s[1] + (waits && i === at ? " (waiting for the source)" : "")));
      })));
      return out;
    }
    const found = b && (b.status === "found" || b.status === "closest");
    if (found && !fm.edit) {
      out.push(h("div", { class: "row nowrap fm-asked" }, h("p", { class: "fm-said grow" }, String(b.query)), linkBtn("fm-edit", "Change", function () { fm.edit = true; D.needText = String(b.query); fmDraw(true); })));
      return out.concat(needResults(D.lastNeed, true));
    }
    const box = h("textarea", { id: "fm-need", rows: "4", maxlength: "1000", placeholder: "What should the model do?", "aria-label": "What should the model do?", "aria-describedby": "fm-need-hint fm-need-msg" });
    box.value = D.needText || "";
    box.addEventListener("input", function () { D.needText = box.value; });
    const form = h("form", { class: "stack g3", novalidate: true }, box,
      box.value ? null : h("div", { class: "row wrap fm-examples" }, FM_EXAMPLES.map(function (t) { return btn(t, function () { D.needText = t; fmDraw(true); }, { cls: "sm ghost" }); })),
      h("p", { class: "form-msg", id: "fm-need-msg", role: "alert" }, D.needError || ""),
      h("div", { class: "row fm-go" }, h("span", { class: "field-hint grow", id: "fm-need-hint" }, h("span", { class: "tipped", tabindex: "0", "data-tip": "Only general words such as \u201carabic\u201d or \u201clegal\u201d are searched for. The result lists them." }, "Your description stays on this Spark.")), btn("Recommend models", null, { type: "submit", cls: "primary", id: "fm-need-go" })));
    form.addEventListener("submit", function (ev) { ev.preventDefault(); findByNeed(box.value); });
    box.addEventListener("keydown", function (ev) { if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); findByNeed(box.value); } });
    if (b && !found && !D.needError) out.push(callout(b.status === "unreachable" ? "bad" : "warn", h("p", { role: "status" }, String(b.message))));
    out.push(form);
    return out;
  }
  async function findByNeed(raw) {
    const D = state.disc, need = String(raw || "").replace(/\s+/g, " ").trim();
    if (fmBusy("need")) return;
    D.needText = need;
    if (need.length < 8) { D.needError = "Describe in a few words what the model should do."; fmDraw(true); return; }
    D.needBusy = true; D.needError = null; D.lastNeed = null; D.needFor = need;
    if (fmOn()) fm.edit = false;
    fmDraw(true);
    await fmStart("need", "/api/discovery/recommend", { need: need });
  }
  async function fmStart(view, path, body) {
    const D = state.disc, by = view === "name";
    let refused = false, following = false;                 // busy lasts until the result is here (settleTask), so the form does not flash in between
    try {
      const r = (await api(path, { method: "POST", body: body })) || {};
      if (!r.started) { D[by ? "addFor" : "needFor"] = null; notify("info", "A search is already running; this page is following it."); }
      if (r.task) { following = true; noteTaskStarted(String(r.task)); }
    } catch (err) {
      if (!isAuth(err)) {
        refused = true;
        D[by ? "addError" : "needError"] = err.status === 404 || err.status === 405 ? "This Spark runs an earlier version. Update it in Software updates." : err.status === 400 ? String(err.message) : "The search could not be started: " + errText(err);
      }
    }
    if (!following) fmDone(view);
    renderFind();
    fmDraw(refused);
  }
  // The recommendations: in the dialog, and again in the list of earlier searches.
  function needResults(r, inDialog) {
    const b = r.by_need || {}, list = Array.isArray(r.shortlist) ? r.shortlist : [], und = Array.isArray(b.understood) ? b.understood.map(String) : [];
    const first = list.findIndex(function (c) { const el = evalCell(c); return !!el && el.classList.contains("btn"); });       // the one filled button
    const n = b.read_up_on || {}, sent = Array.isArray(b.sent) ? b.sent.map(String) : [], also = Array.isArray(b.also) ? b.also : [];
    const basis = isNum(n.models) && n.models ? [n.models.toLocaleString("en-US") + " models searched", plural(n.cards || 0, "model card") + ", " + plural(n.tests || 0, "relevant test") + " and " + plural(n.papers || 0, "paper") + " read",
      sent.length ? "Searched for: " + sent.join(", ") : "", b.read_by ? "Read by " + shortModel(b.read_by) + " on this Spark" : ""].filter(Boolean).join(". ") + "." : null;
    return [b.status === "closest" ? callout("warn", h("p", { role: "status" }, String(b.message || ""))) : null,
      und.length ? h("p", { class: "xs muted" }, h("span", { class: basis ? "tipped" : null, tabindex: basis ? "0" : null, "data-tip": basis }, "Looked for: " + und.join(" · "))) : null,
      b.read_by ? null : h("p", { class: "xs muted" }, "No model is loaded, so keywords were matched instead."),
      h("ul", { class: "fm-picks plain" }, list.map(function (c, i) { return needPick(c, i === first, inDialog, idOf(String(r.id || "now"))); })),
      (Array.isArray(b.unreleased) ? b.unreleased : []).length ? h("p", { class: "small muted" }, "Announced, no weights to download: ", b.unreleased.map(function (a, i) {
        return [i ? ", " : "", h("span", { class: "tipped", tabindex: "0", "data-tip": String(a.fullname) + ", " + String(a.date) + "\n" + String(a.url).replace("https://", "") }, String(a.name))]; })) : null,
      also.length ? details("also-" + idOf(String(r.id || "now")), "Also considered", function () {
        return h("ul", { class: "fm-also plain" }, also.map(function (a) { return h("li", null, h("span", { class: "break" }, String(a.model_id)), h("span", { class: "xs muted" }, Object.keys(a.levels || {}).map(function (k) {
          return k + ": " + (own(FM_LEVELS, a.levels[k]) || ["", "Unknown"])[1].toLowerCase(); }).join(" · "))); }));
      }, false) : null];
  }
  function fmLevel(x) { return own(FM_LEVELS, String(x.level)) || FM_LEVELS.unknown; }
  function fmEvidence(list) {
    return h("ul", { class: "fm-evidence plain" }, list.map(function (x) {
      const l = fmLevel(x);
      return h("li", null, stTip(l[0], String(x.name) + ": " + l[1].toLowerCase() + (x.level === "proven" && x.independent === false ? " by its publisher" : ""), x.level === "unknown" ? l[2] + "." : l[2] + ": " + String(x.text || "") + (x.source && x.source !== "model card" ? " (" + String(x.source) + ")" : "") + "."));
    }));
  }
  function needPick(c, first, inDialog, key) {
    const s = c.speed || {}, d = c.deployment || {}, m = c.memory || {};
    const about = isNum(s.tokens_per_second) ? (s.measured ? "" : "About ") + s.tokens_per_second + " tokens/s, " + String(s.basis || "") + "." : null;
    return h("li", { class: "fm-pick" },
      h("div", { class: "fm-pick-head" }, h("h3", { class: "break" }, shortModel(String(c.model_id))), stTip(d.kind || "neutral", String(d.word || ""), d.note || null)),
      Array.isArray(c.evidence) && c.evidence.length ? fmEvidence(c.evidence) : null,
      h("p", null, String(c.why_this || "")),
      c.watch ? h("p", { class: "small fm-watch" }, icon("st-warn", "sm"), h("span", null, String(c.watch))) : null,
      h("div", { class: "fm-pick-foot" },
        h("div", { class: "factline" }, stTip("ok", "Fits", isNum(m.required_total_gb) ? "Uses up to " + fnum(m.required_total_gb, 0) + " of " + fnum(m.device_gb, 0) + " GiB of memory while it runs." : null),
          h("span", { class: "tipped", tabindex: "0", "data-tip": about }, String(s.word || "?") + " speed"), h("span", null, funit(c.size_gb, "GB", 0)), h("span", null, String(c.license || "no license stated"))),
        inDialog ? fmEval(c, first) : evalCell(c)),
      details("pick-" + key + "-" + idOf(String(c.model_id)), "Details", function () {
        const proof = (Array.isArray(c.evidence) ? c.evidence : []).map(function (x) {
          const from = /^https:\/\/(huggingface\.co|modelscope\.cn)\//.test(String(x.url || "")) ? String(x.url).replace("https://", "") : "";
          return [String(x.name), h("span", { class: "stack g1" }, h("span", null, fmLevel(x)[1] + (x.text ? ": " + String(x.text) : "")),
            x.source || from ? h("span", { class: "xs muted break" }, [x.source ? String(x.source) : null, isNum(x.tests) && x.tests > 1 ? x.tests + " tests in all" : null, from || null].filter(Boolean).join(" · ")) : null)];
        });
        return kv([["Model", String(c.model_id)]].concat(proof, [ ["Publisher", statusEl("trust", c.publisher_trust, ((c.assessment || {}).publisher || {}).why || null)], ["Source", String(c.origin || "?")],
          ["Can do", [c.pictures ? "pictures" : null, c.tools ? "tools" : null, c.thinking ? "reasoning" : null].filter(Boolean).join(", ") || "text"],
          ["Context", isNum(c.context_tokens) ? c.context_tokens.toLocaleString("en-US") + " tokens" : "not stated"],
          ["To review", Array.isArray(c.approvals_needed) && c.approvals_needed.length ? c.approvals_needed.map(String).join(", ") : "nothing"],
          ["Revision", c.revision ? hashEl(c.revision, 10) : "unknown"]]));
      }, false));
  }
  // "Evaluate…" from the dialog: the dialog makes way for the evaluation on the page.
  function fmEval(c, first) {
    const id = String(c.model_id), el = evalCell(c);
    if (!el || el.tagName !== "BUTTON") return el || h("span");
    if (el.classList.contains("linkbtn")) return linkBtn(null, "Open in registry", function () { fm.d.close(); go("models", id); });
    return btn("Evaluate…", function () { fm.d.close(); evalPrepare(id); }, { cls: first ? "primary sm" : "sm", icon: "play", id: "fm-eval-" + idOf(id), aria: "Evaluate " + id });
  }
  // The page's one filled button. While a search runs with the dialog closed, it says so and leads back to it.
  function renderFind() {
    const U = ui.disc;
    if (!U) return;
    const busy = fmBusy("name") || fmBusy("need");
    const b = btn(busy ? "Finding…" : "Find a model", function () { fmOpen(); }, { cls: "primary", icon: busy ? "st-running" : "search", id: "find-model" });
    if (busy) b.querySelector(".ic").classList.add("spin");
    swap(U.findHost, [b]);
  }
