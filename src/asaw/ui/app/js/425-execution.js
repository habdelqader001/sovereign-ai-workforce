  // ============================================================ Execution mode, composer, answer
  // How much planning, thinking and AI checking a run gets is chosen once, next to the request. The
  // server decides what "Auto" means and why; this page shows its reasons and never guesses them.
  const EXEC_MODES = {
    auto: { label: "Auto", sub: "Adapts to the task", line: "Automatically adapts execution to task complexity and risk." },
    fast: { label: "Fast", sub: "Tools answer directly, a program checks", line: "One agent answers with tools. A program checks the answer." },
    standard: { label: "Standard", sub: "Thinks where it helps, AI check by risk", line: "Plans and thinks where it helps. A second agent checks when the risk calls for it." },
    deep: { label: "Deep", sub: "Several agents, always an independent check", line: "Plans, analyses, checks independently and corrects. Takes minutes." }
  };
  const EXEC_ORDER = ["auto", "fast", "standard", "deep"];
  function execLabel(mode) { return own(EXEC_MODES, mode) ? EXEC_MODES[mode].label : mode === "fixed" ? "Fixed workflow" : human(String(mode)); }
  function execFeature() {
    const f = state.system && state.system.features && state.system.features.execution_modes;
    return f && Array.isArray(f.modes) ? { modes: EXEC_ORDER.filter(function (m) { return f.modes.indexOf(m) >= 0; }), least: own(EXEC_MODES, f.minimum_mode) ? f.minimum_mode : "fast" } : null;
  }
  // {asked, path} of a job record or a row of the job list; null for a run from before there were modes
  function execOf(job) {
    const b = job && job.budgets && typeof job.budgets === "object" ? job.budgets : job || {}, x = job && job.result && job.result.execution;
    if (x && typeof x === "object") return { asked: x.requested, path: x.path };
    return b.execution_mode && !job.example ? { asked: b.execution_mode, path: b.execution_path || null } : null;
  }
  function execBit(job) {
    const e = execOf(job);
    return !e || e.path === "fixed" ? null : e.path ? execLabel(e.path).toLowerCase() : execLabel(e.asked).toLowerCase();
  }
  // The pill that shows the mode and opens its menu. onChange(mode)
  function execPicker(id, mode, onChange, cls) {
    const feat = execFeature();
    if (!feat) return null;
    let now = feat.modes.indexOf(mode) >= 0 ? mode : "auto";
    const text = h("span", null, execLabel(now));
    const b = h("button", { type: "button", class: "btn exec-pill" + (cls ? " " + cls : ""), id: id, "aria-label": "Execution mode: " + execLabel(now) }, text, icon("chev-down", "sm"));
    menuBtn(b, function () {
      return feat.modes.map(function (m) {
        const below = m !== "auto" && EXEC_ORDER.indexOf(m) < EXEC_ORDER.indexOf(feat.least);
        return { label: h("span", { class: "exec-item" }, h("span", null, EXEC_MODES[m].label), h("span", { class: "xs muted" }, EXEC_MODES[m].sub)), checked: m === now, disabled: below,
          tip: below ? "The policy of this Spark allows nothing lighter than " + execLabel(feat.least) + "." : null,
          onSelect: function () { now = m; text.textContent = execLabel(m); b.setAttribute("aria-label", "Execution mode: " + execLabel(m)); onChange(m); } };
      });
    }, { side: "bottom-end", label: "Execution mode" });
    return b;
  }

  // ---- composer: the request, its files and the mode, in reach below the graph of the Agent workspace
  function buildComposer() {
    const C = { mode: "auto", docs: { files: [], support: undefined, seq: 0, busy: false, skipped: Object.create(null), sent: 0 }, alive: true };
    const text = h("textarea", { id: "wsc-text", rows: "3", "aria-label": "What would you like to accomplish?", maxlength: "4000", placeholder: "What would you like to accomplish?", "aria-describedby": "wsc-line" });
    const picker = h("input", { type: "file", class: "vh", multiple: true, tabindex: "-1", "aria-hidden": "true" });
    const attach = iconBtn("clip", "Attach files", function () { picker.click(); }, { id: "wsc-attach" });
    const chips = h("div", { class: "wsc-chips" }), pillHost = h("div"), line = h("p", { class: "wsc-line", id: "wsc-line", role: "status" }), msg = h("p", { class: "form-msg", role: "alert" });
    const send = h("button", { type: "submit", class: "btn primary iconbtn wsc-send", id: "wsc-send", "aria-label": "Start run", "data-tip": "Start run" }, icon("arrow-up"));
    const more = iconBtn("settings", "More options…", function () { openNewRun({ objective: text.value.trim(), mode: C.mode }); }, { id: "ws-new", tip: "More options: agent memory, correction rounds, human review, a folder on the Spark, or the built-in example." });
    const deskHost = h("div"), deskBtn = h("span");
    const box = h("div", { class: "wsc-box" }, chips, deskHost, text, h("div", { class: "wsc-row" }, attach, deskBtn, more, h("span", { class: "spacer" }), pillHost, send));
    const form = h("form", { class: "wsc", id: "wsc", novalidate: true }, msg, box, line, picker);
    const grow = function () { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight, 240) + "px"; };
    text.addEventListener("input", grow);
    const D = C.docs;
    const said = function () { return D.busy && C.progress ? C.progress : own(EXEC_MODES, C.mode) && execFeature() ? EXEC_MODES[C.mode].line : ""; };
    const draw = function () {
      const lim = D.support ? D.support.limits : null, room = D.support && D.support.storage ? D.support.storage.available_bytes : null;
      let total = 0;
      D.files.forEach(function (e) {
        total += e.file.size;
        e.error = e.refused || (lim && lim.max_file_bytes && e.file.size > lim.max_file_bytes ? "larger than " + fsize(lim.max_file_bytes) : isNum(room) && total > room ? "no room on the Spark" : null);
      });
      const shown = D.files.slice(0, 6);
      swap(chips, shown.map(function (e) {
        return h("span", { class: "wsc-chip" + (e.error ? " bad" : ""), "data-tip": e.path + " · " + fsize(e.file.size) + (e.error ? " · " + e.error : "") }, icon("file", "sm"), h("span", { class: "trunc" }, e.path),
          e.error ? h("span", { class: "vh" }, e.error) : null,
          D.busy ? null : h("button", { type: "button", class: "wsc-x", id: "wsc-x-" + e.id, "aria-label": "Remove " + e.path, onclick: function () { D.files = D.files.filter(function (x) { return x !== e; }); msg.textContent = ""; draw(); focusLater(attach); } }, icon("x", "sm")));
      }).concat(D.files.length > shown.length ? [h("span", { class: "xs muted" }, "and " + (D.files.length - shown.length) + " more")] : []));
      line.textContent = said();
      attach.hidden = D.support === null;
    };
    const add = function (list) {
      list.forEach(function (it) {
        const path = String(it.path || it.file.name).replace(/^\/+/, "");
        if (path.indexOf("/") >= 0 && leftOut(path)) return;
        if (!D.files.some(function (e) { return e.path === path && e.file.size === it.file.size; })) D.files.push({ id: ++D.seq, file: it.file, path: path, state: "ready", refused: null, error: null });
      });
      msg.textContent = ""; draw();
    };
    picker.addEventListener("change", function () { add(Array.prototype.map.call(picker.files, function (f) { return { file: f, path: f.name }; })); picker.value = ""; focusLater(text); });
    box.addEventListener("dragover", function (ev) { if (D.support) { ev.preventDefault(); box.classList.add("over"); } });
    box.addEventListener("dragleave", function (ev) { if (!box.contains(ev.relatedTarget)) box.classList.remove("over"); });
    box.addEventListener("drop", function (ev) {
      if (!D.support || D.busy) return;
      ev.preventDefault(); box.classList.remove("over");
      const dt = ev.dataTransfer, found = [], waits = [], tally = { max: (D.support.limits.max_files || 20000) + 1, stop: false, unread: 0, skipped: D.skipped };
      Array.prototype.forEach.call(dt && dt.items ? dt.items : [], function (item, i) {
        const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
        if (entry && entry.isDirectory) waits.push(walkEntry(entry, "", found, tally));
        else if (item.kind === "file") { const f = item.getAsFile() || dt.files[i]; if (f) found.push({ file: f, path: f.name }); }
      });
      Promise.all(waits).then(function () { add(found); });
    });
    text.addEventListener("keydown", function (ev) { if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); form.requestSubmit(); } });
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      if (D.busy || locked(send)) return;
      const ask = text.value.trim();
      if (!ask) { msg.textContent = "Say what you would like to accomplish."; text.focus(); return; }
      if (D.files.some(function (e) { return e.error; })) { msg.textContent = "Remove the files that cannot be sent."; return; }
      const body = { objective: ask };
      if (execFeature()) body.execution_mode = C.mode;
      if (C.desk && C.desk.on) body.desktop = C.desk.body();
      let sent = null;
      msg.textContent = "";
      if (D.files.length) {
        D.busy = true; lock(send, true); draw();
        try { sent = await uploadFiles(D, function () { return true; }, function (t) { C.progress = t; line.textContent = t; }, function () {}); body.documents = sent.documents; }
        catch (err) { if (!isAuth(err)) msg.textContent = (err.fileName ? err.fileName + " was not accepted: " : "The files were not uploaded: ") + errText(err); }
        D.busy = false; C.progress = null; lock(send, false); draw();
        if (!sent) return;
      }
      const ok = await submitJob(body, send, msg, function () { text.value = ""; grow(); D.files = []; if (C.desk) C.desk.clear(); draw(); }, "workspace");
      if (!ok && sent) discardUpload(sent.id);
    });
    C.el = form;
    // the mode menu appears once the server has said that it has modes; what is typed is never touched
    C.refresh = function () {
      const f = execFeature(), sig = f ? f.modes.join() + f.least : "";
      if (sig !== C.sig) { C.sig = sig; swap(pillHost, [execPicker("wsc-mode", C.mode, function (m) { C.mode = m; line.textContent = said(); })]); draw(); }
      const df = deskFeature(), dsig = df ? "on" + (df.internal_sites || []).join() : "";
      if (dsig !== C.deskSig && !(C.desk && C.desk.on)) { C.deskSig = dsig; C.desk = deskChoice(null); swap(deskHost, C.desk ? [C.desk.row] : []); swap(deskBtn, C.desk ? [C.desk.toggle] : []); }
      if (D.support === undefined && state.token && !C.asking) {
        C.asking = true;
        uploadSupport().then(function (s) { D.support = s && s.limits && s.limits.part_bytes ? s : null; draw(); }, function () { D.support = undefined; C.asking = false; });
      }
    };
    draw();
    return C;
  }

  // ---- text a model wrote: headings, lists, tables, bold and code, made element by element (never as HTML)
  // cite: {names, open(name)}: a document or file named in square brackets becomes a link to where it is listed
  function richInline(text, cite) {
    return String(text).split(/(\*\*[^*\n]+\*\*|`[^`\n]+`|(?<![\w*])\*[^*\s][^*\n]*\*(?![\w*])|\[[^\]\n]{1,200}\])/).map(function (s) {
      if (cite && /^\[[^\]\n]+\]$/.test(s)) {
        const parts = s.slice(1, -1).split(/\s*[,;]\s*/);
        if (parts.some(function (n) { return cite.names.indexOf(n) >= 0; })) return h("span", { class: "cites" }, parts.map(function (n) {
          return cite.names.indexOf(n) >= 0 ? h("button", { type: "button", class: "cite", onclick: function () { cite.open(n); } }, n) : h("span", { class: "muted" }, n);
        }));
      }
      if (/^\*[^*]/.test(s) && /[^*]\*$/.test(s) && s.length > 2) return h("em", null, s.slice(1, -1));
      if (/^\*\*[^*\n]+\*\*$/.test(s)) return h("strong", null, s.slice(2, -2));
      if (/^`[^`\n]+`$/.test(s)) return h("code", null, s.slice(1, -1));
      return s;
    });
  }
  function richText(text, cite) {
    const lines = String(text || "").replace(/\r/g, "").split("\n"), out = [];
    const cells = function (l) { return l.trim().replace(/^\||\|$/g, "").split("|").map(function (c) { return c.trim(); }); };
    let i = 0;
    while (i < lines.length) {
      const l = lines[i];
      if (!l.trim()) { i += 1; continue; }
      let m;
      if (/^\s*```/.test(l)) {
        const code2 = []; i += 1;
        while (i < lines.length && !/^\s*```/.test(lines[i])) { code2.push(lines[i]); i += 1; }
        i += 1; out.push(h("pre", { class: "rich-pre" }, code2.join("\n")));
      } else if ((m = /^#{1,6}\s+(.*)$/.exec(l))) { out.push(h("h4", null, richInline(m[1], cite))); i += 1; }
      else if (/^\s*([-*_])\s*(\1\s*){2,}$/.test(l)) i += 1;
      else if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^[\s|:-]+$/.test(lines[i + 1]) && lines[i + 1].indexOf("-") >= 0) {
        const head = cells(l), rows = []; i += 2;
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { rows.push(cells(lines[i])); i += 1; }
        const num = head.map(function (_, c) { return rows.length > 0 && rows.every(function (r) { return !r[c] || /^[-+(]?[^A-Za-z]{0,3}\d[\d,.\s%)]*(\s?[A-Z]{3})?$/.test(r[c].replace(/\*\*/g, "")); }); });
        out.push(h("div", { class: "scrolls" }, h("table", { class: "rich-table" }, h("thead", null, h("tr", null, head.map(function (c, k) { return h("th", { scope: "col", class: num[k] ? "num" : null }, richInline(c, cite)); }))),
          h("tbody", null, rows.map(function (r) { return h("tr", null, head.map(function (_, k) { return h("td", { class: num[k] ? "num" : null }, richInline(r[k] || "", cite)); })); })))));
      } else if ((m = /^\s*(?:[-*•]|(\d+)[.)])\s+/.exec(l))) {
        const ordered = !!m[1], items = [], re = ordered ? /^\s*\d+[.)]\s+/ : /^\s*[-*•]\s+/;
        while (i < lines.length && lines[i].trim() && (re.test(lines[i]) || /^\s{2,}\S/.test(lines[i]))) {
          if (re.test(lines[i])) items.push(lines[i].replace(re, "")); else items[items.length - 1] += " " + lines[i].trim();
          i += 1;
        }
        out.push(h(ordered ? "ol" : "ul", null, items.map(function (t) { return h("li", null, richInline(t, cite)); })));
      } else {
        const para = [];
        while (i < lines.length && lines[i].trim() && !/^\s*(```|#{1,6}\s|\||[-*•]\s|\d+[.)]\s)/.test(lines[i])) { para.push(lines[i].trim()); i += 1; }
        if (!para.length) { para.push(l); i += 1; }
        out.push(h("p", null, richInline(para.join(" "), cite)));
      }
    }
    return h("div", { class: "rich" }, out);
  }
  function runAnswer(job) { const a = job && job.result && job.result.answer; return typeof a === "string" && a.trim() ? a : null; }

  // ---- what was checked, and by whom: a program's checks and a second agent's are never shown as one
  function programChecked(p) { return (Array.isArray(p.checks) ? p.checks : []).some(function (c) { return c.passed !== null; }); }
  function checkMarks(job) {
    const v = job.result && job.result.verification, p = v && v.program, ind = v && v.independent;
    if (!p) return [];
    const open = Array.isArray(p.problems) ? p.problems.length : 0, left = ind && Array.isArray(ind.open) ? ind.open.length : 0;
    return [!programChecked(p) ? stTip("idle", "Not checked", v.note ? String(v.note) : null) : stTip(open ? "warn" : "ok", open ? "Program checks: " + open + " open" : "Checked by program", (p.checks || []).map(function (c) { return c.label + (c.detail ? ": " + c.detail : ""); }).join("\n")),
      !ind || !ind.performed ? stTip("idle", "No AI check", ind && ind.why ? String(ind.why) : null)
        : stTip(left || ind.unreadable ? "warn" : "ok", ind.unreadable ? "AI check not readable" : left ? "AI check: " + left + " open" : "Checked by a second agent", ind.why ? String(ind.why) : null)];
  }
  function answerCard(job) {
    const text = runAnswer(job);
    if (!text) return null;
    const c = card("Answer", h("div", { class: "row tight" }, copyBtn(text, "Answer")));
    c.id = "run-answer"; c.classList.add("answer");
    put(c.body, richText(text, { names: runNames(job), open: function (n) { if (runFiles(job).some(function (f) { return f.name === n; })) { openJobTab(job.id, "artifacts"); openArtifact(job.id, n); } else focusLater(document.getElementById("job-docs-card")); } }));
    return c;
  }

  // ---- the complete result, opened from the Outcome node: answer, checks, sources, files, facts
  function runFiles(job) { return job && job.result && Array.isArray(job.result.artifacts) ? job.result.artifacts.filter(function (a) { return a && a.name; }) : []; }
  function runDocs(job) { return job && job.result && Array.isArray(job.result.documents) ? job.result.documents.filter(function (d) { return d && d.id; }) : []; }
  function runCited(job) { const v = job && job.result && job.result.verification; return v && Array.isArray(v.citations) ? v.citations.map(String) : []; }
  function runNames(job) {
    const out = runFiles(job).map(function (a) { return String(a.name); });
    runDocs(job).forEach(function (d) { out.push(String(d.id)); if (d.original) out.push(String(d.original)); });
    return out;
  }
  // The answer's first sentence as plain text, for the node.
  function answerLine(text) {
    const lines = String(text || "").split("\n").map(function (l) { return l.trim(); });
    const plain = lines.find(function (l) { return l && !/^(#|\||```|[-*_\s]{3,}$)/.test(l); }) || lines.find(Boolean) || "";
    return compact(plain.replace(/\[[^\]]{1,200}\]/g, "").replace(/^(?:[-*•]|\d+[.)])\s+/, "").replace(/\*+|`+|^#+\s*/g, "").replace(/\s+([.,;:])/g, "$1").trim(), 150);
  }
  // What hangs under the Outcome node: each entry opens the result at its place.
  function outcomeParts(job) {
    if (jobActive(job) || !job.result) return [];
    const v = job.result.verification || {}, p = v.program, ind = v.independent, kids = [], files = runFiles(job), docs = runCited(job);
    if (p) {
      const open = (p.problems || []).length, ran = (p.checks || []).filter(function (c) { return c.passed !== null; }).length;
      kids.push({ id: "outcome/program", kind: "check", icon: "approvals", title: "Program checks", tab: "checks", meta: open ? plural(open, "open point") : ran ? ran + " passed" : "nothing to check", status: open ? "warning" : "completed" });
    }
    if (ind) {
      const left = (ind.open || []).length, bad = ind.performed && (left || ind.unreadable);
      kids.push({ id: "outcome/ai", kind: "check", icon: "bot", title: "AI check", tab: "checks", meta: !ind.performed ? "not performed" : ind.unreadable ? "not readable" : left ? left + " open" : "done", status: bad ? "warning" : "completed" });
    }
    if (docs.length) kids.push({ id: "outcome/sources", kind: "source", icon: "layers", title: "Sources", tab: "sources", meta: plural(docs.length, "document") + " cited", status: "completed" });
    files.slice(0, 6).forEach(function (a) { kids.push({ id: "outcome/file/" + a.name, kind: "file", icon: "file", title: String(a.name), tab: "files", file: String(a.name), meta: isNum(a.bytes) ? fbytes(a.bytes) : "file", status: "completed" }); });
    if (files.length > 6) kids.push({ id: "outcome/files", kind: "file", icon: "file", title: "All files", tab: "files", meta: String(files.length), status: "completed" });
    return kids;
  }
  const resultFiles = new Map();          // "job|name" -> {loading} | {text} | {error}: files read for the result panel
  let resultFile = null;                  // the file that is open there, as "job|name"
  function showResultFile(job, name) {
    const key = job.id + "|" + name;
    resultFile = key;
    if (!resultFiles.has(key) || resultFiles.get(key).error) {
      if (resultFiles.size > 40) resultFiles.clear();
      resultFiles.set(key, { loading: true });
      api("/api/jobs/" + encodeURIComponent(job.id) + "/artifacts/" + encodeURIComponent(name), { as: "text" })
        .then(function (t) { resultFiles.set(key, { text: String(t) }); }, function (err) { resultFiles.set(key, { error: isAuth(err) ? "sign in again" : errText(err) }); })
        .then(function () { if (insp.cfg && insp.cfg.key === "stage:" + job.id + ":outcome") inspectorRender(); });
    }
    return resultFiles.get(key);
  }
  function resultFileView(job, name) {
    const f = showResultFile(job, name);
    if (f.loading) return loading("Loading " + name + "…");
    if (f.error) return errorBox("Could not load " + name + ": " + f.error, function () { resultFiles.delete(job.id + "|" + name); inspectorRender(); });
    if (!f.text.length) return muted("This file is empty.");
    return /\.(md|markdown)$/i.test(name) ? richText(clip(f.text)) : pre(clip(f.text), "tall");
  }
  function outcomeTabs(job) {
    const r = job.result || {}, v = r.verification && typeof r.verification === "object" ? r.verification : null, files = runFiles(job), docs = runDocs(job), cited = runCited(job), text = runAnswer(job);
    const toTab = function (id) { insp.tab = id; openStageInspector(job, deriveRun(job), "outcome", ui.ws && state.view === "workspace" ? "ws" : null, id, true); };
    const cite = { names: runNames(job), open: function (n) { if (files.some(function (f) { return f.name === n; })) { if (SHOWN_AS_TEXT.test(n)) showResultFile(job, n); else resultFile = job.id + "|" + n; toTab("files"); } else toTab("sources"); } };
    const report = !text && files.find(function (f) { return f.name === "report.md"; });      // a run from before answers were kept beside the files
    const tabs = [{ id: "answer", label: "Answer", render: function (out) {
      if (job.error) out.push(callout(job.status === "cancelled" ? "info" : "bad", h("p", null, String(job.error))));
      if (job.status === "awaiting_review") out.push(callout("warn", h("p", null, h("strong", null, "Waiting for an approver. "), "It counts as completed only once the review is decided.")));
      if (jobActive(job)) { out.push(muted("The result is written when the run finishes.")); return; }
      abilityNotes(job).forEach(function (n) { out.push(n); });
      if (job.objective) out.push(h("p", { class: "result-ask" }, String(job.objective)));
      if (text) out.push(richText(text, cite)); else if (report) out.push(resultFileView(job, "report.md")); else if (!job.error) out.push(muted(files.length ? "This run left files and no written answer." : "This run left no answer."));
      const marks = checkMarks(job);
      if (marks.length || files.length) out.push(h("div", { class: "factline result-facts" }, marks.map(function (m) { return h("span", null, m); }), files.length && text ? h("span", null, linkBtn(null, plural(files.length, "file"), function () { toTab("files"); })) : null));
    } }];
    if (jobActive(job)) return tabs;
    if (v) tabs.push({ id: "checks", label: "Checks", render: function (out) {
      if (v.program && typeof v.program === "object") { verificationParts(job).forEach(function (c) { out.push(c); }); return; }
      out.push(section("Verification", null, st(v.passed ? "ok" : "warn", v.passed ? "Passed" : "Did not pass"), v.note ? h("p", { class: "small muted" }, String(v.note)) : null,
        h("p", null, linkBtn(null, "Open the checks in the run details", function () { openJobTab(job.id, "verification"); }))));
    } });
    if (docs.length) tabs.push({ id: "sources", label: "Sources", count: docs.length, render: function (out) {
      const shown = docs.slice().sort(function (a, b) { return (cited.indexOf(String(b.id)) >= 0) - (cited.indexOf(String(a.id)) >= 0); }).slice(0, 200);
      out.push(h("ul", { class: "plain result-list" }, shown.map(function (d) {
        return h("li", null, icon("file", "muted"), h("span", { class: "grow stack" }, h("span", { class: "wrap-any" }, String(d.original || d.id)),
          h("span", { class: "xs muted" }, [d.type ? String(d.type) : null, isNum(d.bytes) ? fsize(d.bytes) : null].filter(Boolean).join(" · "), " ", d.sha256 ? hashEl(d.sha256, 12) : null)),
          cited.indexOf(String(d.id)) >= 0 ? st("ok", "Cited") : h("span", { class: "xs muted" }, "not cited"));
      })));
      if (docs.length > shown.length) out.push(muted("… and " + (docs.length - shown.length) + " more"));
    } });
    if (files.length) tabs.push({ id: "files", label: "Files", count: files.length, render: function (out) {
      const open = files.find(function (f) { return job.id + "|" + f.name === resultFile; }) || (files.length === 1 ? files[0] : null);
      out.push(h("ul", { class: "plain result-list" }, files.map(function (f) {
        const on = !!open && open.name === f.name;
        return h("li", { class: on ? "on" : null }, icon("file", "muted"), h("button", { type: "button", class: "rowbtn grow", id: "rf-" + idOf(f.name), "aria-pressed": on ? "true" : "false", onclick: function () { if (SHOWN_AS_TEXT.test(f.name)) showResultFile(job, f.name); else resultFile = job.id + "|" + f.name; inspectorRender(); } }, String(f.name)),
          h("span", { class: "xs muted num" }, isNum(f.bytes) ? fbytes(f.bytes) : ""), saveBtn(job.id, String(f.name), "rf-dl-" + idOf(f.name)));
      })));
      if (open && SHOWN_AS_TEXT.test(open.name)) {
        const have = resultFiles.get(job.id + "|" + open.name);
        out.push(section(open.name, have && have.text ? copyBtn(function () { return have.text; }, "File text") : null, resultFileView(job, open.name)));
      }
    } });
    tabs.push({ id: "facts", label: "Details", render: function (out) {
      const x = r.execution, t = job.timing || {}, mt = r.metrics;
      out.push(kv([
        ["Status", statusEl("job", job.status)],
        x ? ["Execution", execLabel(x.path) + (x.requested === "auto" ? ", chosen by Auto" : "")] : null,
        x && Array.isArray(x.why) && x.why.length ? ["Why", x.why.join(" ")] : null,
        ["Duration", isNum(t.active_s) ? duration(t.active_s) : job.started_at ? between(job.started_at, job.finished_at || null) : null],
        t.approval ? ["Waiting for approval", duration(t.approval.waiting_s)] : null].concat(abilityFacts(job), [
        mt ? ["Work", plural(mt.llm_calls || 0, "model call") + ", " + plural(mt.tool_calls || 0, "tool call") + ", " + (fk((mt.prompt_tokens || 0) + (mt.completion_tokens || 0)) || "0") + " tokens"] : null,
        ["Run", h("span", { class: "copyrow" }, h("span", { class: "grow mono xs" }, job.id), copyBtn(job.id, "Run ID"))]])));
    } });
    return tabs;
  }

  // ---- summary tab: which path, why, and what each step cost
  function executionCard(job, run) {
    const x = (job.result && job.result.execution) || run.execution, t = job.timing || {}, mt = (job.result && job.result.metrics) || {}, ap = t.approval;
    if (!x) return null;
    const c = card("Execution", h("div", { class: "row tight" }, x.raised_by_policy ? h("span", { class: "small muted" }, "raised by policy") : x.requested && x.requested !== "auto" && x.path !== "fixed" ? h("span", { class: "small muted" }, "chosen by you") : x.path !== "fixed" ? h("span", { class: "small muted" }, "chosen by Auto") : null, tag(execLabel(x.path))));
    c.classList.add("col-12"); c.id = "run-exec";
    const why = Array.isArray(x.why) ? x.why.map(String) : [];
    put(c.body, why.length ? h("p", { class: "exec-why" }, why.join(" ")) : null);
    (Array.isArray(x.escalations) ? x.escalations : []).forEach(function (s) {
      put(c.body, h("p", { class: "small exec-up" }, icon("arrow-up", "sm"), h("strong", null, execLabel(s.from) + " → " + execLabel(s.to)), " ", String(s.why)));
    });
    if (x.stayed) put(c.body, h("p", { class: "small muted" }, "Stayed on " + execLabel(x.path) + ". " + String(x.stayed)));
    if (x.suggestion) put(c.body, h("p", { class: "small muted" }, String(x.suggestion)));
    put(c.body, h("div", { class: "stats" },
      stat("Agents working", isNum(t.active_s) ? duration(t.active_s) : null, { tip: "From start to end of the run, without the time in the queue or with a reviewer." }),
      stat("In model calls", duration(isNum(mt.model_seconds) ? mt.model_seconds : run.modelSeconds), { tip: "The rest is reading documents, tools and program checks." }),
      isNum(t.queued_s) && t.queued_s >= 1 ? stat("In the queue", duration(t.queued_s), { tip: "One run at a time uses the GPU." }) : null,
      ap ? stat("Waiting for approval", duration(ap.waiting_s), { note: ap.status === "pending" ? "still waiting" : human(ap.status).toLowerCase(), tip: "A person's time. It is not part of how long the agents took." }) : null,
      isNum(x.reused_results) && x.reused_results ? stat("Results reused", fint(x.reused_results), { tip: "Tool calls answered from what another step had already read or computed." }) : null));
    const ph = Object.create(null), src = job.result && job.result.phases;
    run.stages.forEach(function (s) { if (s.done && s.info) ph[s.key] = s.info; });
    if (src && typeof src === "object") Object.keys(src).forEach(function (k) { ph[k] = src[k] || {}; });
    const keys = Object.keys(ph).filter(function (k) { return isNum(ph[k].seconds); }), total = keys.reduce(function (a, k) { return a + ph[k].seconds; }, 0);
    if (keys.length && total > 0) {
      const twice = function (k) { return !!ph[k].type && !correctionOf(k) && keys.filter(function (o) { return ph[o].type === ph[k].type && !correctionOf(o); }).length > 1; };
      const name = function (k) { const f = correctionOf(k); return k === "plan" ? "Plan" : twice(k) ? human(ph[k].type) + " · " + k : k === "documents" ? "Reading documents" : f ? human(correctionSub(f)) : k === "memory" ? "Memory step" : human(ph[k].type || k); };
      const bar = h("div", { class: "segbar", role: "img", "aria-label": "Share of time per step: " + keys.map(function (k) { return name(k) + " " + fnum(ph[k].seconds / total * 100, 0) + "%"; }).join(", ") });
      keys.forEach(function (k) { const seg = h("span", { "data-tip": name(k) + " · " + duration(ph[k].seconds) }); seg.style.width = (ph[k].seconds / total * 100).toFixed(2) + "%"; bar.appendChild(seg); });
      const role = function (k) { const s = run.byKey[k]; return s && s.role ? own(ROLE_LABEL, s.role) || human(s.role) : null; };
      put(c.body, keys.length > 1 ? bar : null, table({ caption: "What each step took", key: "run-steps", plain: true,
        cols: [{ label: "Step", head: true, cls: "nowrap" }, { label: "Agent", cls: "nowrap opt2" }, { label: "Time", cls: "num" }, { label: "In the model", cls: "num opt2" }, { label: "Model calls", cls: "num opt2" }, { label: "Tokens in", cls: "num" }, { label: "Tokens out", cls: "num" }],
        rows: keys.map(function (k) { const p = ph[k]; return [name(k), role(k), duration(p.seconds)].concat(p.model_calls ? [duration(p.model_seconds), fint(p.model_calls), fk(p.prompt_tokens), fk(p.completion_tokens)] : [null, null, null, null]); }) }));
    }
    return c;
  }

  // ---- verification tab, for runs whose program checks and AI check are recorded apart
  function verificationParts(job) {
    const v = job.result.verification, p = v.program, ind = v.independent || {}, probs = Array.isArray(p.problems) ? p.problems : [];
    const a = card("Checked by a program", probs.length ? badge("warn", plural(probs.length, "open point")) : !programChecked(p) ? st("idle", "Nothing to check") : st("ok", "Passed"));
    a.classList.add("col-7"); a.id = "job-program";
    put(a.body, h("ul", { class: "plain exec-checks" }, (Array.isArray(p.checks) ? p.checks : []).map(function (k) {
      const bad = Array.isArray(k.problems) ? k.problems : [];
      return h("li", null, st(k.passed === null ? "idle" : k.passed ? "ok" : "warn", String(k.label)), k.detail ? h("span", { class: "small muted" }, String(k.detail)) : null, bad.length ? ul(bad.map(String), "tight small") : null);
    })), v.note ? h("p", { class: "small muted", id: "job-vnote" }, String(v.note)) : null);
    const open = Array.isArray(ind.open) ? ind.open : [];
    const b = card("Independent AI check", !ind.performed ? st("idle", "Not performed") : ind.unreadable ? badge("warn", "Not readable") : open.length ? badge("warn", plural(open.length, "finding") + " open") : !isNum(ind.found) ? st("info", "Performed") : st("ok", ind.found ? "Findings resolved" : "Nothing found"));
    b.classList.add("col-5"); b.id = "job-independent";
    put(b.body, ind.why ? h("p", { class: "small" }, String(ind.why)) : null, open.length ? ul(open.map(String), "tight small") : null,
      ind.performed ? h("p", { class: "small muted" }, ind.unreadable ? "A second agent checked, but its verdict could not be read. It counts as not checked." 
        : (isNum(ind.found) ? "" : "Without correction rounds its findings are in the trace, not listed here. ") + "A second agent worked the answer out again from the documents. It can be wrong too.") : null);
    return [a, b];
  }
  function verificationCards(job, out) { out.push(h("div", { class: "grid" }, verificationParts(job))); }
