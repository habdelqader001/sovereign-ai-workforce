  // ============================================================ AI System Assistant (System > AI System Assistant)
  // A conversation with the production model, which looks after the Spark it runs on. What it does appears where it
  // happens: checks that only read run by themselves and fold into one line; a change waits in the conversation until a
  // person allows or denies it there, once or for its routine kind for a while. There is no second dialog: the click is
  // the approver's decision (behind the gateway a one-time confirmation for exactly this request; without it the
  // approver token is typed beside the button). A password is emptied from its field as soon as it is read and is kept
  // nowhere. Every command, and every permission given or taken back, is in the command log.
  VIEWS.sysadmin = {
    build: function (root) {
      root.classList.add("fill");
      const U = ui.sysadmin = { head: h("div", { class: "ws-head" }), thread: h("div", { class: "sa-thread", role: "log", "aria-label": "Conversation" }), allow: h("div", { class: "sa-allow-host" }), sig: "" };
      U.composer = saComposer();
      U.scroll = h("div", { class: "sa-scroll", tabindex: "-1" }, U.thread);
      U.screen = h("div", { class: "sa-allow-host" });
      U.dock = h("div", { class: "sa-dock" }, U.screen, U.allow, U.composer.el);
      put(root, U.head, U.scroll, U.dock);
      U.scroll.addEventListener("scroll", function () { U.free = U.scroll.scrollHeight - U.scroll.scrollTop - U.scroll.clientHeight > 80; });      // reading further up: new lines do not pull the page down
    },
    enter: function () { saLoad(true); clearInterval(ui.sysadmin.clock); ui.sysadmin.clock = setInterval(saTick, 1000); },
    leave: function () { saPoll(0); clearInterval(ui.sysadmin.clock); },
    reload: function () { saLoad(true); },
    onSystem: function () { if (!saState().cid) saRender(); }
  };
  function saState() { return state.sa || (state.sa = { status: null, conv: null, cid: null, error: "", timer: null, sending: false }); }
  function saSupported() { const f = state.system && state.system.features; return !f || !!f.system_assistant; }
  function saWorking(conv) { return !!conv && ["thinking", "running", "waiting"].indexOf(conv.status) >= 0; }
  function saPoll(ms) {
    const S = saState();
    clearTimeout(S.timer);
    S.timer = ms ? setTimeout(function () { if (state.view === "sysadmin") saLoad(false); }, ms) : null;
  }
  async function saLoad(full) {
    const S = saState(), cid = S.cid;
    try {
      if (full || !S.status) {
        S.status = await api("/api/assistant");
        if (!S.cid && S.status.busy) S.cid = S.status.busy;                  // it is working on something: show that
      }
      if (S.cid) {
        const conv = await api("/api/assistant/conversations/" + encodeURIComponent(S.cid));
        if (cid && S.cid !== cid) return;                                    // another conversation was opened meanwhile
        const ended = saWorking(S.conv) && !saWorking(conv);
        S.conv = conv; S.at = Date.now();
        if (ended) S.status = await api("/api/assistant");
      }
      S.error = "";
    } catch (err) {
      if (isAuth(err)) return;
      S.error = err && err.status === 404 ? "" : errText(err);
      if (err && err.status === 404) { S.cid = null; S.conv = null; }
    }
    saRender();
    saPoll(saWorking(S.conv) ? (S.conv.status === "waiting" ? 2500 : 900) : S.conv && S.conv.permission ? 20000 : 0);
  }
  function saOpen(cid) { const S = saState(), U = ui.sysadmin; S.cid = cid; S.conv = null; S.error = ""; U.sig = ""; U.free = false; if (cid) { swap(U.thread, [loading()]); saLoad(false); } else { saRender(); U.composer.focus(); } }

  // ---- the page around the conversation
  function saRender() {
    const U = ui.sysadmin, S = saState();
    if (!U) return;
    const st0 = S.status, conv = S.conv;
    swapIfChanged(U.head, JSON.stringify([st0 && st0.model, st0 && st0.available, S.cid, conv && conv.title]), saHead);
    const ready = saSupported() && st0 && st0.available;
    U.composer.el.hidden = !ready && !conv;
    if (!saSupported() || !st0 || (!st0.available && !conv)) {
      const load = st0 && /not loaded/.test(st0.why || "");
      U.sig = "";
      swap(U.thread, [!saSupported() ? emptyState({ icon: "bot", title: "Not on this Spark yet", text: "Install the latest version under Software updates." })
        : !st0 ? (S.error ? errorBox(S.error, function () { saLoad(true); }) : loading())
        : emptyState({ icon: "bot", title: load ? "Load the production model to start" : "The assistant can't work yet", text: st0.why,
          actions: load ? [btn("Load the production model", function (b) { mcLoadOpen(null, b); }, { cls: "primary", icon: "play", id: "sa-load" })] : [] })]);
      swap(U.allow, []); swap(U.screen, []);
      return;
    }
    const p = conv && conv.permission;
    scSync(U.screen, conv);
    swapIfChanged(U.allow, JSON.stringify(p || null), function () { return p ? [saPermission(p)] : []; });
    const sig = JSON.stringify([S.cid, S.error, conv && conv.status, conv && conv.error, (conv && conv.items || []).map(function (i) { return [i.id, i.state, i.state === "running" ? i.output_chars : 0, i.asks]; }), conv && conv.items.length ? 0 : [(st0.conversations || []).length, saIdeas()]]);
    if (sig !== U.sig && !busyIn(U.thread)) {
      const fresh = !U.sig;
      U.sig = sig;
      swap(U.thread, conv && conv.items.length ? saThread(conv) : saStart());
      if (conv && (fresh || !U.free)) U.scroll.scrollTop = U.scroll.scrollHeight;
    }
    U.composer.sync(conv);
    saTick();
  }
  function saHead() {
    const S = saState(), st0 = S.status || {}, list = st0.conversations || [];
    const picker = h("button", { type: "button", class: "btn ws-picker", id: "sa-history", "aria-haspopup": "dialog", "aria-expanded": "false", "aria-label": "Conversations" + (S.conv ? ", showing " + S.conv.title : "") },
      icon("history"), h("span", { class: "trunc" }, S.conv && S.conv.title ? String(S.conv.title) : "Conversations"), icon("chev-down", "sm"));
    picker.addEventListener("click", function () {
      openHistory(picker, { label: "Conversations", placeholder: "Search conversations", empty: "No conversations yet.",
        items: (saState().status.conversations || []).map(function (c) {
          const busy = saWorking(c);
          return { id: c.id, title: String(c.title || "Conversation"), at: c.updated, on: c.id === S.cid, onPick: function () { saOpen(c.id); },
            mark: c.allowed ? h("span", { class: "sa-shield", "data-tip": "Changes are allowed without asking" }, icon("shield", "sm")) : null,
            state: busy ? st(c.status === "waiting" ? "wait" : "run", c.status === "waiting" ? "Waits for you" : "Working") : c.status === "error" ? st("bad", "Stopped") : null,
            keep: busy ? "Stop it first." : null, onDelete: saState().status.session ? function () { saForget(c); } : null };          // a Spark that runs an earlier version keeps its conversations
        }) });
    });
    return [h("div", { class: "page-title" }, h("h1", { tabindex: "-1" }, "AI System Assistant"),
        hint("The production model on this Spark diagnoses and maintains it. Checks that only read run by themselves; anything that changes the Spark asks you first, in the conversation. It can use the Spark's screen too, when you turn that on below. Reading keys or passwords, erasing disks and stopping the model or this app are never run.", "the AI System Assistant")),
      list.length ? picker : null,
      st0.model ? h("span", { class: "sa-local", tabindex: "0", "data-tip": "Answers come from " + st0.model + " on this Spark. No request goes to an outside AI service." }, icon("lock", "sm"), "Local · " + String(st0.model).split("/").pop()) : null,
      h("span", { class: "spacer" }),
      btn("Command log", saLog, { cls: "ghost", icon: "list", id: "sa-log" }),
      S.cid ? btn("New", function () { saOpen(null); }, { icon: "plus", id: "sa-new", tip: "Start a new conversation" }) : null];
  }
  function saForget(c) {
    confirmDialog({ title: "Delete this conversation?", sub: String(c.title || ""), confirmLabel: "Delete", danger: true, lines: ["The command log keeps what was run."],
      run: async function () {
        await api("/api/assistant/conversations/" + encodeURIComponent(c.id) + "/delete", { method: "POST" });
        const S = saState();
        if (S.cid === c.id) { S.cid = null; S.conv = null; ui.sysadmin.sig = ""; }
        saLoad(true);
      } });
  }

  // ---- before the first message: what is worth asking on this Spark now, and where to pick up again
  function saIdeas() {
    const s = state.system || {}, m = s.memory || {}, out = [], given = (saState().status || {}).suggestions || [];
    const used = s.memory_used_gb, total = m.MemTotal;
    if (isNum(used) && isNum(total) && total > 0 && used / total > 0.6) out.push(["gauge", "Why are " + fnum(used, 0) + " of " + fnum(total, 0) + " GiB of memory in use?"]);
    const pick = [[/health/i, "health"], [/memory/i, "gauge"], [/bottleneck|performance/i, "zap"], [/install/i, "download"]];
    given.slice().sort(function (a, b) { return pick.findIndex(function (p) { return p[0].test(a); }) - pick.findIndex(function (p) { return p[0].test(b); }); }).forEach(function (t) {
      const p = pick.find(function (x) { return x[0].test(t); });
      if (!(out.length && /memory/i.test(t) && /memory/i.test(out[0][1]))) out.push([p ? p[1] : "message", t]);
    });
    out.push(["disk", "What takes up the most disk space, and what can go?"]);
    return out.slice(0, 4);
  }
  function saStart() {
    const S = saState(), past = ((S.status || {}).conversations || []).slice(0, 3);
    return [h("div", { class: "sa-start" },
      h("h2", { class: "sa-start-title" }, "What should we look at?"),
      h("div", { class: "sa-ideas" }, saIdeas().map(function (x, i) { return h("button", { type: "button", class: "sa-idea", id: "sa-suggest-" + i, onclick: function () { saSend(x[1]); } }, icon(x[0]), h("span", null, x[1])); })),
      past.length ? h("div", { class: "sa-recent" }, h("h3", null, "Recent"), past.map(function (c) {
        return h("button", { type: "button", class: "hist-open", id: "sa-recent-" + c.id, onclick: function () { saOpen(c.id); } }, icon("message", "sm muted"), h("span", { class: "trunc" }, String(c.title)), h("span", { class: "xs muted nowrap" }, timeEl(c.updated, true)));
      })) : null,
      S.error ? callout("bad", h("p", null, S.error)) : null)];
  }

  // ---- the conversation
  const SA_STATES = { done: ["ok", "Done"], failed: ["bad", "Failed"], timeout: ["bad", "Took too long"], stopped: ["neutral", "Stopped"],
    refused: ["blocked", "Not allowed"], declined: ["neutral", "Denied"], running: ["run", "Running"] };
  const SA_EVENTS = { allowed: ["info", "Allowed for the session"], revoked: ["neutral", "Permission taken back"], ended: ["neutral", "Permission ended"], "screen on": ["info", "Screen turned on"], "screen off": ["neutral", "Screen turned off"] };
  function saThread(conv) {
    const S = saState(), out = [], live = saWorking(conv);
    let steps = [];
    const flush = function () { if (steps.length) { out.push(saSteps(steps)); steps = []; } };
    const last = conv.items.length - 1;
    conv.items.forEach(function (item, i) {
      if (item.type === "action" && item.state !== "waiting" && item.state !== "running") { if (steps.length && scIs(steps[0]) !== scIs(item)) flush(); steps.push(item); return; }
      flush();
      if (item.type === "user") out.push(h("div", { class: "sa-you" }, item.text));
      else if (item.type === "assistant") {
        // what it says between steps is a remark; what it ends with is the answer
        const final = i === last && !live || (conv.items[i + 1] || {}).type === "user";
        out.push(h("div", { class: "sa-said" + (final ? " final" : "") }, richText(item.text), final ? h("div", { class: "sa-tools" }, copyBtn(item.text, "Answer")) : null));
      } else out.push(item.state === "waiting" ? saAsk(item) : saRunning(item));
    });
    flush();
    if (conv.status === "thinking") out.push(h("p", { class: "sa-live", role: "status" }, icon("st-running", "spin"), h("span", null, "Thinking"), h("span", { class: "muted num", "data-tick": "" })));
    if (conv.status === "error") out.push(callout("bad", h("p", null, conv.error || "The assistant stopped."), btn("Try again", saAgain, { cls: "sm", icon: "refresh", id: "sa-again" })));
    if (conv.status === "stopped") out.push(h("p", { class: "sa-live muted" }, "Stopped."));
    if (S.error) out.push(callout("bad", h("p", null, S.error)));
    return out;
  }
  function saAgain() { const c = saState().conv, own2 = c && c.items.filter(function (i) { return i.type === "user"; }).pop(); if (own2) saSend(own2.text); }
  function saTime(s) { return isNum(s) ? (s < 10 ? fnum(s, 1) + " s" : duration(Math.round(s))) : null; }
  // One finished command is a line; several in a row fold into one. What was run, and what came out, is inside.
  function saSteps(list) {
    if (list.length === 1) return h("div", { class: "sa-steps" }, saStep(list[0]));
    const bad = list.filter(function (i) { return i.state === "failed" || i.state === "timeout"; }).length, no = list.filter(function (i) { return i.state === "refused" || i.state === "declined"; }).length;
    const all = list.every(function (i) { return (i.verdict || {}).kind === "read"; }), t = list.reduce(function (a, i) { return a + (i.seconds || 0); }, 0);
    return h("div", { class: "sa-steps" }, details("sa-g-" + list[0].id, h("span", { class: "sa-sum" }, st(bad ? "warn" : "ok", (scIs(list[0]) ? list.length + " steps on the screen" : all ? "Ran " + list.length + " checks" : "Ran " + (list.length - no) + " commands") + (no ? ", " + no + " not run" : "") + (bad ? ", " + bad + " failed" : "")), h("span", { class: "sa-meta" }, saTime(t))),
      function () { return list.map(saStep); }));
  }
  function saStep(item) {
    const s = SA_STATES[item.state] || ["neutral", item.state];
    return details("sa-s-" + item.id, h("span", { class: "sa-sum" }, st(s[0], item.purpose || item.command), item.state === "refused" || item.state === "declined" ? h("span", { class: "sa-meta" }, s[1]) : h("span", { class: "sa-meta" }, saTime(item.seconds))), function () { return saInside(item); });
  }
  function saInside(item) {
    if (scIs(item)) return scInside(item);
    const v = item.verdict || {}, s = SA_STATES[item.state] || ["", item.state];
    const who = item.decided_by === "rules" ? (v.kind === "read" ? "Only reads, so it ran by itself" : null) : item.decided_by === "session" ? "Allowed for this session" : item.decided_by === "timeout" ? null : item.decided_by && item.state !== "declined" ? "You allowed it" : null;
    return [saCode(item.command),
      item.output ? pre(item.output, "sa-out") : item.state === "done" ? muted("No output.") : null,
      item.output && item.output_chars > item.output.length ? muted("Only the end is shown.") : null,
      item.state === "refused" ? h("p", { class: "small muted" }, "Never run: " + (v.reason || "not allowed") + ".") : item.state === "declined" && item.note && item.decided_by === "timeout" ? h("p", { class: "small muted" }, item.note) : null,
      h("p", { class: "sa-meta" }, [s[1], isNum(item.exit_code) && item.exit_code !== 0 ? "exit code " + item.exit_code : null, who].filter(Boolean).join(" · "))];
  }
  function saCode(command) { return h("div", { class: "sa-code" }, h("code", null, command), copyBtn(command, "Command")); }
  // A command at work: what it is for, how long it has been going and the last line it wrote. All of it is one step away.
  function saRunning(item) {
    const lines = String(item.output || "").trimEnd().split("\n"), tail = lines[lines.length - 1].trim();
    return h("div", { class: "sa-steps live" }, details("sa-s-" + item.id, h("span", { class: "sa-sum" }, st("run", item.purpose || item.command), h("span", { class: "sa-meta num", "data-tick": "" })), function () { return [saCode(item.command), item.output ? pre(item.output, "sa-out") : null]; }),
      tail ? h("p", { class: "sa-tail trunc", "aria-hidden": "true" }, tail) : null);
  }
  function saTick() {
    const S = saState(), U = ui.sysadmin;
    if (!U || !S.conv || !isNum(S.conv.elapsed)) return;
    const s = Math.round(S.conv.elapsed + (Date.now() - S.at) / 1000);
    U.thread.querySelectorAll("[data-tick]").forEach(function (el) { el.textContent = s < 2 ? "" : s < 60 ? s + " s" : Math.floor(s / 60) + " min " + (s % 60) + " s"; });
  }

  // ---- the one approval, where the command is
  function saAsk(item) {
    if (scIs(item)) return scAsk(item);
    const S = saState(), v = item.verdict || {}, rules = (S.status && S.status.session) || {}, id = "sa-ask-" + item.id, direct = state.mode !== "gateway";
    const field = function (label, hintText, name, complete) {
      const el = h("input", { type: "password", id: id + name, autocomplete: complete, autocapitalize: "off", spellcheck: "false", placeholder: label, "aria-label": label, "aria-describedby": id + name + "-h" });
      return { el: el, box: h("div", { class: "sa-secret" }, el, h("span", { class: "xs muted", id: id + name + "-h" }, hintText)) };
    };
    const pass = v.root && S.status && S.status.sudo === "password" ? field("Password for sudo on the Spark", "For this command only. Not stored.", "-pw", "current-password") : null;
    const token = direct ? field("Approver token", "For this decision only. Not stored.", "-tok", "off") : null;
    const msg = h("p", { class: "form-msg", role: "alert" });
    const once = btn("Allow once", function () { yes("once"); }, { cls: v.destructive ? "sm danger" : "sm", icon: "check", id: id + "-once" });
    const all = rules.allowed && !(S.conv && S.conv.permission) ? btn("Allow all for this session", function () { yes("session"); }, { cls: "sm", icon: "shield", id: id + "-all",
      tip: "Runs this, and for " + rules.minutes + " minutes further installs, updates, downloads and service starts in this conversation, without asking.\nStill asked every time: deleting, overwriting, stopping, sending data away, and anything unusual." }) : null;
    const no = btn("Deny", function () { saDecline(item, "", no); }, { cls: "sm ghost", id: id + "-no" });
    const yes = async function (scope) {
      if (locked(once)) return;
      const pw = pass ? pass.el.value : null, tok = token ? token.el.value.trim() : null;
      if (pass) pass.el.value = "";
      if (token) token.el.value = "";
      if (pass && !pw) { msg.textContent = "Enter the password."; pass.el.focus(); return; }
      if (token && !PRINTABLE.test(tok || "")) { msg.textContent = "Enter the approver token."; token.el.focus(); return; }
      [once, all, no].forEach(function (b) { if (b) lock(b, true); });
      msg.textContent = "";
      try {
        await api("/api/assistant/commands/" + encodeURIComponent(item.id) + "/run", { method: "POST", body: { password: pw, scope: scope }, approverToken: tok });
        ui.sysadmin.free = false;
        saLoad(false);
      } catch (err) {
        if (isAuth(err)) return;
        msg.textContent = direct && err && err.status === 403 ? "That approver token was not accepted." : errText(err);
        [once, all, no].forEach(function (b) { if (b) lock(b, false); });
        if (err && err.status === 400) saLoad(false);
      }
    };
    [pass, token].forEach(function (f) { if (f) f.el.addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); yes("once"); } }); });
    return h("div", { class: "sa-ask", role: "group", "aria-labelledby": id + "-t" },
      h("p", { class: "sa-ask-title", id: id + "-t" }, item.purpose || "Run this command?"),
      saCode(item.command),
      (v.warnings || []).length || item.asks ? h("ul", { class: "sa-risks plain" }, (v.warnings || []).map(function (w) { return h("li", null, icon("st-warn", "sm"), h("span", null, w)); }), item.asks ? h("li", { class: "quiet" }, icon("info", "sm"), h("span", null, item.asks)) : null) : null,
      pass || token ? h("div", { class: "sa-secrets" }, pass && pass.box, token && token.box) : null,
      h("div", { class: "row wrap" }, once, all, no), msg);
  }
  async function saDecline(item, note, b) {
    if (b && locked(b)) return false;
    if (b) lock(b, true);
    let ok = true;
    try { await api("/api/assistant/commands/" + encodeURIComponent(item.id) + "/decline", { method: "POST", body: { note: note } }); }
    catch (err) { ok = false; if (!isAuth(err)) notify("error", errText(err)); }
    if (b) lock(b, false);
    ui.sysadmin.free = false;
    saLoad(false);
    return ok;
  }
  // The permission stays in sight for as long as it holds, with its end and the way to take it back.
  function saPermission(p) {
    const full = p.level === "full";
    const d = parseTime(p.until);
    return h("div", { class: "sa-allow", role: "status" }, icon("shield", "sm"),
      h("span", { class: "grow", tabindex: "0", "data-tip": full ? "The assistant uses the screen and runs commands in this conversation without asking. Deleting, sending, stopping and giving access still ask, as far as a name on the screen tells. Passwords are always yours to type."
        : "Installs, updates, downloads and service starts in this conversation run without asking. Deleting, overwriting, stopping, sending data away and anything unusual still asks. Commands with sudo ask for its password." },
        (full ? "Full control until " : "Routine changes are allowed until ") + (d ? pad2(d.getHours()) + ":" + pad2(d.getMinutes()) : "the session ends"), p.used ? h("span", { class: "muted" }, " · " + (full ? plural(p.used, "step") : p.used + " run")) : null),
      btn("Revoke", async function (b) {
        lock(b, true);
        try { await api("/api/assistant/conversations/" + encodeURIComponent(saState().cid) + "/revoke", { method: "POST" }); } catch (err) { if (!isAuth(err)) notify("error", errText(err)); }
        saLoad(true);
      }, { cls: "sm ghost", id: "sa-revoke" }));
  }

  // ---- writing
  async function saSend(text) {
    const S = saState(), t = String(text || "").trim(), U = ui.sysadmin;
    if (!t || S.sending) return;
    const wait = S.conv && S.conv.status === "waiting" ? S.conv.items.find(function (i) { return i.state === "waiting"; }) : null;
    S.sending = true;
    U.composer.sync(S.conv);
    try {
      if (wait) { if (await saDecline(wait, t.slice(0, 1000))) U.composer.clear(); return; }      // words instead of a yes: not this, but that
      S.conv = await api("/api/assistant/messages", { method: "POST", body: Object.assign({ text: t, conversation: S.cid }, S.cid || !S.screen ? {} : { screen: true }) });
      S.screen = false;
      S.cid = S.conv.id; S.at = Date.now(); S.error = "";
      U.free = false;
      U.composer.clear();
      saLoad(true);
    } catch (err) {
      if (!isAuth(err)) { S.error = errText(err); saRender(); }
    } finally {
      S.sending = false;
      if (ui.sysadmin) ui.sysadmin.composer.sync(S.conv);
    }
  }
  async function saStop() {
    const S = saState();
    if (!S.cid) return;
    try { await api("/api/assistant/conversations/" + encodeURIComponent(S.cid) + "/stop", { method: "POST" }); }
    catch (err) { if (!isAuth(err)) notify("error", errText(err)); }
    saLoad(false);
  }
  // Built once, so what is typed survives every refresh of the conversation above it. While the assistant works, the
  // send button stops it; what is typed meanwhile waits in the box.
  function saComposer() {
    const box = h("textarea", { id: "sa-input", rows: "2", maxlength: "4000", "aria-label": "Message to the assistant" });
    const send = h("button", { type: "submit", class: "btn primary iconbtn wsc-send", id: "sa-send", "aria-label": "Send", "data-tip": "Send" }, icon("arrow-up"));
    const stop = h("button", { type: "button", class: "btn iconbtn wsc-send sa-stop", id: "sa-stop", "aria-label": "Stop", "data-tip": "Stop", hidden: true, onclick: saStop }, icon("stop"));
    const foot = h("span", { class: "sa-foot xs muted" });
    const pill = h("span", { class: "sc-pill-host" });
    const form = h("form", { class: "wsc", novalidate: true }, h("div", { class: "wsc-box sa-box" }, box, h("div", { class: "wsc-row" }, pill, foot, h("span", { class: "spacer" }), stop, send)));
    const grow = function () { box.style.height = "auto"; box.style.height = Math.min(box.scrollHeight, 240) + "px"; };
    box.addEventListener("input", grow);
    form.addEventListener("submit", function (ev) { ev.preventDefault(); const c = saState().conv; if (!saWorking(c) || c.status === "waiting") saSend(box.value); });
    box.addEventListener("keydown", function (ev) { if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); form.requestSubmit(); } });
    return {
      el: form,
      focus: function () { focusLater(box); },
      clear: function () { box.value = ""; grow(); },
      sync: function (conv) {
        const busy = saWorking(conv), waits = !!conv && conv.status === "waiting";
        box.placeholder = waits ? "Or say what to do instead" : conv ? "Reply, or give it another task" : "Ask about this Spark, or give it a task";
        send.hidden = busy && !waits; stop.hidden = !busy;
        send.disabled = saState().sending;
        swapIfChanged(pill, scSig(conv), function () { const b = scPill(conv); return b ? [b] : []; });
        foot.textContent = conv && conv.permission ? "" : "Checks run by themselves. Changes ask first.";
      }
    };
  }

  // ---- the command log, beside the conversation: every command that ran, was refused or was denied, and every permission
  function saLog() {
    let rows = null, error = "";
    inspectorOpen({ key: "sa-log", kicker: "AI System Assistant", title: "Command log", wide: true, focus: true, render: function (out) {
      if (error) { out.push(errorBox(error)); return; }
      if (!rows) { out.push(loading()); return; }
      if (!rows.length) { out.push(muted("No commands yet.")); return; }
      out.push(h("div", { class: "sa-log" }, rows.map(function (r, i) {
        const s = r.event === "permission" ? SA_EVENTS[r.outcome] || ["info", r.outcome] : SA_STATES[r.outcome] || ["neutral", r.outcome];
        const by = r.decided_by === "rules" ? (r.outcome === "refused" ? "the rules" : "ran by itself") : r.decided_by === "operator" ? "you" : r.decided_by === "session" ? "session permission" : r.decided_by === "time" ? "time limit" : String(r.decided_by || "");
        const line = h("span", { class: "sa-sum" }, st(s[0], r.event === "permission" ? s[1] : r.command), h("span", { class: "sa-meta" }, timeEl(r.at, true)));
        if (r.event === "permission") return h("div", { class: "sa-log-event" }, line, h("span", { class: "sa-meta" }, [by, r.note].filter(Boolean).join(" · ")));
        return details("sa-l-" + (r.action || i), line, function () {
          return [saCode(r.command), r.purpose ? h("p", { class: "small" }, r.purpose) : null, r.output_end ? pre(r.output_end, "sa-out") : null,
            h("p", { class: "sa-meta" }, [s[1], r.screen && r.window ? "in " + r.window : null, isNum(r.exit_code) ? "exit code " + r.exit_code : null, saTime(r.seconds), by].filter(Boolean).join(" · "))];
        });
      })));
    } });
    api("/api/assistant/log?limit=200").then(function (r) { rows = r; }, function (err) { error = isAuth(err) ? "Sign in again." : errText(err); })
      .then(function () { if (insp.cfg && insp.cfg.key === "sa-log") inspectorRender(); });
  }
