  // ============================================================ Agent memory
  // The notes agents keep between runs, on this Spark only. Everything here is read from and written
  // to the server's own store; a note's text is only ever shown as text. A run uses the notes only
  // when it was started with memory on, so nothing on this page changes a run by itself.
  const NOTE_FILTERS = [["all", "All"], ["active", "In use"], ["flagged", "Held back"], ["disabled", "Disabled"]];
  const NOTE_FLAG = { standing_instruction: "reads like an instruction to an agent", contains_link: "contains a link", contains_address: "contains an e-mail address",
    instruction_override: "tries to override instructions", role_hijack: "tries to change the agent's role", exfiltration: "asks for data to be sent somewhere",
    pipe_to_shell: "contains a download-and-run command", privilege_command: "contains a privileged command", trust_remote_code: "mentions running remote code",
    agent_directive: "tells AI agents what to do", hidden_text: "contains hidden text", mixed_scripts: "has a word spelt with letters of two alphabets",
    awaiting_review: "waits for you, like every note an agent saves on this Spark" };
  const NOTE_ACTION = { added: "Added", edited: "Edited", disabled: "Disabled", enabled: "Enabled", released: "Released", deleted: "Deleted", refused: "Refused" };
  const NOTE_REFUSAL = { duplicate: "already known", credential: "looked like a credential", too_short: "too short", too_long: "too long", full: "the memory was full", off: "the memory was switched off",
    held_already: "a second note of one run that would have been held back" };
  function noteFlags(flags) { return (Array.isArray(flags) ? flags : []).map(function (f) { return own(NOTE_FLAG, f) || human(f).toLowerCase(); }); }
  VIEWS.memory = {
    build: function (root) {
      const U = ui.mem = { tab: "notes", filter: "all", query: "", focusId: null, tabsHost: h("div"), headHost: h("div", { class: "stack g3" }),
        panel: h("div", { class: "tabpanel stack g4", role: "tabpanel", id: "mem-panel", tabindex: "-1" }), seen: null,
        filterHost: h("div"), tryHost: h("div"), listHost: h("div", { class: "stack g4" }) };
      U.search = searchBox({ id: "mem-search", label: "Search notes", placeholder: "Search text, topic or source", onInput: function (q) { U.query = q; renderMemory(); } });
      U.addBtn = btn("Add note", function () { openNoteDialog(null); }, { cls: "primary", icon: "plus", id: "mem-add" });
      // The filter, the search field and the look-up box stay where they are while the list under them is redrawn,
      // so a refresh never takes away what is being typed.
      U.tools = h("div", { class: "stack g4", hidden: true }, h("div", { class: "toolbar" }, U.filterHost, h("span", { class: "spacer" }), U.search), U.tryHost);
      put(U.panel, U.tools, U.listHost);
      put(root,
        pageHead({ title: "Agent memory", info: "Short notes that agents keep between runs: a fact with the document it came from, a pitfall, a method that worked. They are stored on this Spark only. "
          + "A run reads them only when it is started with memory on, and gets them as data to check, never as instructions. Every change is in the change log.\n"
          + "Notes are found by the words they share with a run's objective and documents; the verifier and the planner never see them.", actions: [U.addBtn] }),
        U.headHost, U.tabsHost, U.panel);
    },
    enter: function (arg) {
      const U = ui.mem;
      U.focusId = arg || null;
      if (arg) { U.tab = "notes"; U.filter = "all"; U.query = ""; U.search.input.value = ""; }
      loadMemory();                                          // marks the list as being read, so a note that was asked for is
      renderMemory();                                        // shown (and focused) once, when the fresh list has arrived
    },
    reload: function () { loadMemory(); },
    crumbs: function () { return state.arg ? ["note #" + state.arg] : []; },
    // A run that saves a note, or another browser, changes the counts the status carries: then the list is read again.
    onSystem: function () {
      const U = ui.mem, f = runFeatures(), sig = f.notes ? [f.notes.active, f.notes.flagged, f.notes.disabled].join("|") : null;
      if (sig === null || sig === U.seen) return;
      if (U.seen !== null && document.querySelector("dialog[open]")) return;      // looked at again once the dialog is closed
      if (U.seen !== null) loadMemory();
      U.seen = sig;
    }
  };
  async function loadMemory() {
    const M = state.mem, seq = ++seqs.mem;
    if (!ui.mem) return;
    M.loading = true;
    try {
      const [data, log] = await Promise.all([api("/api/memory"), api("/api/memory/log?limit=300")]);
      if (seq !== seqs.mem) return;
      M.facts = data && typeof data === "object" ? data : {};
      M.list = Array.isArray(M.facts.notes) ? M.facts.notes : [];
      M.log = Array.isArray(log) ? log : [];
      M.error = null; M.missing = false;
    } catch (err) {
      if (isAuth(err) || seq !== seqs.mem) return;
      // A Spark that has not been updated has no such address: said plainly, not as an error to retry.
      if (err.status === 404 || err.status === 405) { M.missing = true; M.error = null; }
      else M.error = errText(err);
    }
    M.loading = false;
    if (state.token && state.view === "memory") renderMemory();
  }
  function noteChanged(message, kind) {
    notify(kind || "ok", message);
    loadMemory();
    refreshSystem();
  }
  // Add a note (note === null) or edit one. The server checks the text and says so when it holds a note back.
  function openNoteDialog(note) {
    const lim = (state.mem.facts && state.mem.facts.limits) || {}, most = isNum(lim.max_note_chars) ? lim.max_note_chars : 600, least = isNum(lim.min_note_chars) ? lim.min_note_chars : 12;
    const topic = h("input", { type: "text", id: "note-topic", maxlength: String(isNum(lim.max_topic_chars) ? lim.max_topic_chars : 80), autocomplete: "off", placeholder: "For example: ledger layout, contract rates" });
    const text = h("textarea", { id: "note-text", rows: "5", maxlength: String(most), required: true, "aria-describedby": "note-help note-count",
      placeholder: "One statement a later run can use. For example: The ledger lists payments by invoice number; an invoice without a line there is unpaid." });
    topic.value = note ? String(note.topic || "") : "";
    text.value = note ? String(note.text || "") : "";
    const count = h("span", { class: "field-hint num", id: "note-count" });
    const tally = function () { count.textContent = text.value.trim().length + " / " + most; };
    text.addEventListener("input", tally); tally();
    const msg = h("p", { class: "form-msg", role: "alert" });
    const save = h("button", { type: "submit", class: "btn primary", form: "note-form" }, note ? "Save changes" : "Add note");
    let d = null;
    const form = h("form", { class: "stack g3", id: "note-form", novalidate: true },
      h("div", { class: "field" }, h("span", { class: "row tight" }, h("label", { for: "note-text" }, "Note"),
          hint("Agents read a note as data and check it against the documents.\nA text that reads like an instruction to an agent, or that carries a link or an e-mail address, is saved but held back until you release it. A text that looks like a password or a key is refused.", "notes")), text,
        h("span", { class: "row between" }, h("span", { class: "field-hint", id: "note-help" }, "A fact, a pitfall or a method, in one statement."), count)),
      h("div", { class: "field" }, h("span", { class: "row tight" }, h("label", { for: "note-topic" }, "Topic ", h("span", { class: "muted" }, "(optional)")),
          hint("A few words on what the note is about. They count double when a run looks for matching notes.", "the topic")), topic),
      msg);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      if (locked(save)) return;
      const body = { text: text.value.trim(), topic: topic.value.trim() };
      if (body.text.length < least) { msg.textContent = "Write the note as one full statement (at least " + least + " characters)."; text.focus(); return; }
      lock(save, true); msg.textContent = "";
      try {
        const saved = (await api(note ? "/api/memory/" + encodeURIComponent(note.id) : "/api/memory", { method: "POST", body: body })) || {};
        d.close();
        ui.mem.focusId = saved.id || null;
        if (saved.status === "flagged") { ui.mem.filter = "all"; noteChanged("Note #" + saved.id + " was saved but is held back: its text " + (noteFlags(saved.flags).join(", ") || "needs a look") + ". Release it if that is what you mean.", "info"); }
        else noteChanged(note ? "Note #" + saved.id + " was changed." : "Note #" + saved.id + " was added.");
      } catch (err) {
        if (!isAuth(err)) msg.textContent = errText(err);
      } finally {
        lock(save, false);
      }
    });
    d = openDialog({ title: note ? "Edit note #" + note.id : "Add a note", sub: note ? "Recorded in the change log." : "Saved on this Spark, as written by you.",
      body: [form], foot: [btn("Cancel", function () { d.close(); }, { cls: "ghost" }), save] });
    focusLater(text);
  }
  async function setNoteStatus(note, status, done) {
    try {
      await api("/api/memory/" + encodeURIComponent(note.id), { method: "POST", body: { status: status } });
      ui.mem.focusId = note.id;
      noteChanged(done);
    } catch (err) {
      if (!isAuth(err)) notify("error", "Note #" + note.id + " was not changed: " + errText(err));
    }
  }
  function releaseNote(note) {
    confirmDialog({ title: "Release note #" + note.id + "?", sub: compact(note.text, 160), confirmLabel: "Release",
      lines: [(note.status === "flagged" ? "It was held back because its text " : "Its text ") + (noteFlags(note.flags).join(", ") || "needs a look") + ".",
        "Released, it is given as data to runs started with memory on, when it matches their work.",
        { warn: true, text: "Release it only if you have read it and it says what you want agents to see." }],
      run: async function () {
        await api("/api/memory/" + encodeURIComponent(note.id), { method: "POST", body: { status: "active" } });
        ui.mem.focusId = note.id;
        noteChanged("Note #" + note.id + " was released.");
      } });
  }
  function deleteNote(note) {
    confirmDialog({ title: "Delete note #" + note.id + "?", sub: compact(note.text, 160), confirmLabel: "Delete note", danger: true,
      lines: ["The note is removed for good. The change log keeps that it existed, not what it said.",
        "To stop it from being saved again, disable it instead: a run can write a deleted note again."],
      run: async function () {
        await api("/api/memory/" + encodeURIComponent(note.id) + "/delete", { method: "POST" });
        noteChanged("Note #" + note.id + " was deleted.");
      } });
  }
  function noteCard(n) {
    const titleId = "note-t-" + idOf(n.id), held = n.status === "flagged";
    const where = n.origin === "operator" ? "By you" : ["By " + (n.role ? "the " + (own(ROLE_LABEL, n.role) || human(n.role)).toLowerCase() : "an agent"), n.job_id ? [" in ", linkBtn(null, String(n.job_id), function () { openJob(n.job_id); }, { class: "linkbtn mono" })] : null];
    const sources = Array.isArray(n.sources) ? n.sources : [];
    // What is due is a button; the rest of what can be done with a note is in its menu.
    const acts = [], items = [{ label: "Edit…", onSelect: function () { openNoteDialog(n); } }];
    if (held) acts.push(btn("Keep out", function () { setNoteStatus(n, "disabled", "Note #" + n.id + " is disabled: no run is given it, and it will not be saved again."); }, { cls: "sm", id: "note-off-" + idOf(n.id), tip: "Disable the note: it stays here, no run is given it, and the same text is not saved again." }),
      btn("Release…", function () { releaseNote(n); }, { cls: "sm", id: "note-release-" + idOf(n.id) }));      // not filled: releasing a held note is never the suggested choice
    else if (n.status === "active") items.push({ label: "Disable", tip: "No run is given a disabled note, and the same text is not saved again.", onSelect: function () { setNoteStatus(n, "disabled", "Note #" + n.id + " is disabled: no run is given it."); } });
    else if (noteFlags(n.flags).length) items.push({ label: "Release…", onSelect: function () { releaseNote(n); } });      // its text is of the kind that is held back: ask first
    else items.push({ label: "Enable", onSelect: function () { setNoteStatus(n, "active", "Note #" + n.id + " is in use again."); } });
    items.push({ sep: true }, { label: "Delete…", danger: true, onSelect: function () { deleteNote(n); } });
    const more = iconBtn("more", "More for note #" + n.id, null, { cls: "sm", id: "note-more-" + idOf(n.id), tip: false });
    menuBtn(more, function () { return items; }, { label: "Note #" + n.id });
    acts.push(more);
    const flagged = noteFlags(n.flags).join(", ");
    return h("article", { class: "card note" + (held ? " held" : n.status === "disabled" ? " off" : ""), id: "note-" + idOf(n.id), "aria-labelledby": titleId },
      h("div", { class: "card-body" },
        h("div", { class: "row between wrap start note-head" },
          h("div", { class: "row g2 wrap" }, h("h2", { id: titleId, tabindex: "-1", class: "note-id" }, h("span", { class: "vh" }, "Note "), h("span", { class: "mono" }, "#" + n.id)), n.topic ? h("span", { class: "note-topic" }, String(n.topic)) : null,
            n.status === "active" && !flagged ? null : statusBadge("note", n.status, held ? ((n.flags.length === 1 && n.flags[0] === "awaiting_review" ? "It " : "Its text ") + (flagged || "needs a look") + ". No run is given it until you release it.")
              : flagged ? (n.status === "active" ? "Released by you although its text " : "Its text ") + flagged + "." : null)),
          h("div", { class: "row tight nowrap" }, acts)),
        h("p", { class: "note-text" }, String(n.text || "")),
        held ? h("p", { class: "xs muted" }, (n.flags.length === 1 && n.flags[0] === "awaiting_review" ? "Held back: it " : "Held back: its text ") + (flagged || "needs a look") + ".") : null,
        h("div", { class: "factline" }, h("span", null, where), h("span", null, timeEl(n.created_at, true)),
          n.updated_at && n.updated_at !== n.created_at ? h("span", null, "changed ", timeEl(n.updated_at, true)) : null,
          sources.length ? h("span", { class: "wraps" }, "from ", sources.map(function (s, i) { return [i ? ", " : null, code(String(s))]; })) : null,
          h("span", null, n.uses ? ["given to " + plural(n.uses, "run"), n.last_used_job ? [", last ", linkBtn(null, String(n.last_used_job), function () { openJob(n.last_used_job); }, { class: "linkbtn mono" })] : null] : "never given to a run"))));
  }
  // What a run would be given for a text: the same search the agents use, shown with the words that matched.
  function tryRecall() {
    const U = ui.mem, M = state.mem;
    const input = h("input", { type: "search", id: "mem-try", autocomplete: "off", spellcheck: "false", "aria-label": "An objective, or a few words", placeholder: "An objective or a few words" });
    const out = h("div", { class: "stack g2", id: "mem-try-out", role: "status" });
    const show = function () {
      const t = M.tried;
      if (!t) { swap(out, []); return; }
      if (t.loading) { swap(out, [loading("Looking…")]); return; }
      if (t.error) { swap(out, [errorBox("The look-up failed: " + t.error)]); return; }
      const notes = Array.isArray(t.notes) ? t.notes : [], words = Array.isArray(t.words) ? t.words : [];
      swap(out, [h("p", { class: "small" }, notes.length ? plural(notes.length, "note") + " would be given, best match first:" : tipped("No note in use matches.", "A note is found when it shares two words with the text, or a file name or an id.")),
        notes.length ? ul(notes.map(function (n) {
          return [linkBtn(null, "#" + n.id, function () { U.focusId = n.id; U.filter = "all"; U.query = ""; U.search.input.value = ""; renderMemory(); }, { class: "linkbtn mono" }), " ", compact(n.text, 140),
            h("span", { class: "xs muted" }, " · matched " + (Array.isArray(n.matched) ? n.matched.join(", ") : "") + " · score " + fnum(n.score, 2))];
        }), "tight small") : null,
        words.length ? h("p", { class: "xs muted" }, tipped("Looked for:", "Filler words are left out; plurals count as the singular."), " " + words.join(", ")) : null]);
    };
    const run = async function () {
      const q = input.value.trim();
      if (!q) { M.tried = null; show(); return; }
      const seq = ++seqs.memtry;
      M.tried = { loading: true }; show();
      try {
        const r = await api("/api/memory/recall?q=" + encodeURIComponent(q.slice(0, 3000)));
        if (seq !== seqs.memtry) return;
        M.tried = r || {};
      } catch (err) {
        if (isAuth(err) || seq !== seqs.memtry) return;
        M.tried = { error: errText(err) };
      }
      if (out.isConnected) show();
    };
    const form = h("form", { class: "row g2", novalidate: true }, h("div", { class: "searchbox grow" }, icon("search", "sm"), input), h("button", { type: "submit", class: "btn sm", id: "mem-try-go" }, "Look up"));
    form.addEventListener("submit", function (ev) { ev.preventDefault(); run(); });
    show();
    const c = card(h("h2", null, tipped("Try a look-up", "Which notes a run would be given for a text. Notes are found by the words they share with it, not by meaning, so a look-up can always be explained. Trying one here does not count as a use.")), null, form, out);
    c.id = "mem-try-card";
    return c;
  }
  function memoryLog() {
    const M = state.mem, rows = M.log || [], have = Object.create(null);
    (M.list || []).forEach(function (n) { have[n.id] = true; });
    if (!rows.length) return h("div", { class: "card" }, emptyState({ icon: "history", title: "Nothing has been written yet", text: "Every change to a note is listed here." }));
    return table({ caption: "Changes to the agent memory", key: "mem-log",
      cols: [{ label: "When", cls: "nowrap" }, { label: "Change", cls: "nowrap", tip: "The log keeps who changed what and when, and a hash of the text, never the text itself. A run's own trace shows what its agents tried to save." },
        { label: "Note", cls: "nowrap" }, { label: "By", cls: "nowrap" }, { label: "Run", cls: "nowrap" }, { label: "Details", cls: "text" }],
      rows: rows.map(function (r) {
        const d = r.detail && typeof r.detail === "object" ? r.detail : {}, bits = [];
        if (r.action === "refused") bits.push(own(NOTE_REFUSAL, d.reason) || human(d.reason || "refused").toLowerCase());
        if (d.status === "flagged") bits.push("held back");
        if (Array.isArray(d.flags) && d.flags.length) bits.push(noteFlags(d.flags).join(", "));
        if (isNum(d.chars)) bits.push(d.chars + " characters");
        if (d.written_by_run) bits.push("was written by run " + d.written_by_run);
        const kind = r.action === "refused" ? "warn" : r.action === "deleted" ? "neutral" : d.status === "flagged" ? "warn" : "ok";
        return [timeEl(r.ts, true), st(kind, own(NOTE_ACTION, r.action) || human(r.action)),
          r.note_id ? (have[r.note_id] ? linkBtn(null, "#" + r.note_id, function () { go("memory", String(r.note_id)); }, { class: "linkbtn mono" }) : h("span", { class: "mono muted", "data-tip": "This note is no longer in the memory." }, "#" + r.note_id)) : null,
          r.actor === "operator" ? "You" : (own(ROLE_LABEL, r.actor) || human(r.actor || "?")),
          r.job_id ? linkBtn(null, String(r.job_id), function () { openJob(r.job_id); }, { class: "linkbtn mono" }) : null,
          h("span", { class: "stack" }, bits.length ? bits.join(" · ") : null, d.sha256 ? h("span", { class: "xs muted" }, ["text hash ", code(String(d.sha256))])
            : d.before && d.after ? h("span", { class: "xs muted" }, ["text hash ", code(String(d.before)), d.before === d.after ? " (the text is unchanged)" : [" → ", code(String(d.after))]]) : null)];
      }) });
  }
  function renderMemory() {
    const M = state.mem, U = ui.mem;
    if (!U) return;
    U.addBtn.hidden = !!M.missing || !M.facts || M.facts.enabled === false;
    if (M.missing) {
      swap(U.headHost, []); U.tabsHost.replaceChildren(); U.bar = null; U.tools.hidden = true;
      swap(U.listHost, [h("div", { class: "card" }, emptyState({ icon: "database", title: "This Spark has no agent memory yet",
        text: "It runs an earlier version of the software. Update the Spark to keep notes.",
        actions: [swButton("mem-update", true)].filter(Boolean) }))]);
      return;
    }
    if (!M.list) {
      swap(U.headHost, []); U.tools.hidden = true;
      swap(U.listHost, [M.error ? errorBox("Could not load the agent memory: " + M.error, loadMemory) : h("div", { class: "card" }, skeleton(5))]);
      return;
    }
    const facts = M.facts || {}, counts = facts.counts && typeof facts.counts === "object" ? facts.counts : {}, lim = facts.limits && typeof facts.limits === "object" ? facts.limits : {};
    const head = [];
    if (M.error) head.push(staleBox("The last refresh failed: " + M.error));
    if (facts.enabled === false) head.push(callout("warn", h("p", { "data-tip": "agent_memory.enabled in the Spark's settings." }, h("strong", null, "Switched off on this Spark. "), "No run reads or adds notes. The notes below can still be changed.")));
    if (counts.flagged > 0) head.push(callout("warn", h("p", { "data-tip": "An agent tried to save text that reads like an instruction, or that carries a link or an address." }, h("strong", null, plural(counts.flagged, "note") + " held back. "), "No run is given " + (counts.flagged === 1 ? "it" : "them") + " until you have looked."),
      U.filter === "flagged" && U.tab === "notes" ? null : btn("Show", function () { U.tab = "notes"; U.filter = "flagged"; renderMemory(); }, { cls: "sm", id: "mem-show-held" })));
    if (lim.review_agent_notes) head.push(callout("info", h("p", { "data-tip": "agent_memory.review_agent_notes in the Spark's settings." }, h("strong", null, "Every note an agent saves waits for you. "), "Release them here.")));
    swapIfChanged(U.headHost, JSON.stringify([M.error, facts.enabled, counts, lim, U.filter === "flagged" && U.tab === "notes"]), function () { return head; });

    const key = [M.list.length, (M.log || []).length].join("|");
    if (key !== U.tabsKey || !U.bar) {
      U.tabsKey = key;
      keepFocus(function () {
        U.bar = tabBar({ id: "mem", label: "Agent memory sections", value: U.tab, panelId: "mem-panel",
          items: [{ id: "notes", label: "Notes", count: M.list.length || undefined }, { id: "log", label: "Change log", count: (M.log || []).length || undefined }],
          onChange: function (id) { U.tab = id; renderMemory(); } });
        U.tabsHost.replaceChildren(U.bar);
      });
    } else U.bar.select(U.tab);
    U.panel.setAttribute("aria-labelledby", U.bar.tabId(U.tab));
    U.tools.hidden = U.tab !== "notes" || !M.list.length;
    if (U.tab === "log") {
      swap(U.listHost, [memoryLog()]);
      return;
    }
    swapIfChanged(U.filterHost, [M.list.length, counts.active, counts.flagged, counts.disabled].join(","), function () {
      return [segmented({ label: "Filter notes by state", value: U.filter,
        options: NOTE_FILTERS.map(function (f) { return { value: f[0], label: f[1], count: f[0] === "all" ? M.list.length : (counts[f[0]] || 0) }; }),
        onChange: function (v) { U.filter = v; renderMemory(); } })];
    });
    if (U.filterHost.firstChild && U.filterHost.firstChild.set) U.filterHost.firstChild.set(U.filter);
    if (!U.tryCard) { U.tryCard = tryRecall(); put(U.tryHost, U.tryCard); }
    const out = [];
    if (!M.list.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "database", title: "No notes yet",
        text: "A run started with “Use and add notes” may save some. You can also write one.",
        actions: facts.enabled === false ? [] : [btn("Add note", function () { openNoteDialog(null); }, { cls: "primary", icon: "plus" })] })));
    } else {
      const rows = M.list.filter(function (n) { return (U.filter === "all" || n.status === U.filter) && matches(U.query, [n.text, n.topic, "#" + n.id, n.job_id, (n.sources || []).join(" ")]); });
      if (!rows.length) out.push(h("div", { class: "card" }, emptyState({ icon: "search", title: "No note matches", text: "",
        actions: [btn("Clear filters", function () { U.filter = "all"; U.query = ""; U.search.input.value = ""; renderMemory(); }, { cls: "sm" })] })));
      rows.forEach(function (n) { out.push(noteCard(n)); });
      if (rows.length) out.push(details("mem-limits", "Limits", function () {
        return kv([
          ["Notes in all", isNum(lim.max_notes) ? "At most " + fint(lim.max_notes) : null],
          ["Given to a run", isNum(lim.recall_at_start) ? "Up to " + lim.recall_at_start + " at its start" + (isNum(lim.recall_limit) ? ", up to " + lim.recall_limit + " for each look-up" : "") : null],
          ["Saved by one run", isNum(lim.max_writes_per_run) ? "Up to " + lim.max_writes_per_run + ", only when its checks passed" : null]]);
      }));
    }
    swap(U.listHost, out);
    if (U.focusId && !M.loading) {                             // a note that was asked for: shown when the fresh list is drawn
      const target = document.getElementById("note-t-" + idOf(U.focusId));
      if (target) { target.focus({ preventScroll: true }); target.closest(".card").scrollIntoView({ block: "center" }); }
      U.focusId = null;
    }
  }
