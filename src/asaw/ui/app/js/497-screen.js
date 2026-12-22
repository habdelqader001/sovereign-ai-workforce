  // ============================================================ The Spark's screen in the AI System Assistant
  // Off in every conversation until it is turned on in the composer. "Ask me" shows each step that changes something, with
  // the picture; "Full control" is an approver's decision for a limited time, and serious steps ask all the same. While the
  // screen is in use a line above the composer says so, shows it and stops it.
  function scIs(item) { return !!item && item.kind === "screen"; }
  function scStatus() { return (saState().status || {}).screen || null; }
  function scLevel(conv) { return conv ? (conv.screen && conv.screen.on ? (conv.permission && conv.permission.level === "full" ? "full" : "ask") : "off") : saState().screen ? "ask" : "off"; }
  function scSig(conv) { const s = scStatus(); return JSON.stringify([scLevel(conv), s, ((saState().status || {}).session || {}).full]); }
  const SC_LEVELS = { off: ["Screen off", "Commands only"], ask: ["Ask me", "Uses the screen; steps that change something ask first"], full: ["Full control", "Works on the screen without asking, for a limited time"] };

  function scPill(conv) {
    const s = scStatus();
    if (!s) return null;
    const level = scLevel(conv), text = s.setting_up ? "Setting up the screen…" : level === "off" ? "Screen" : "Screen: " + SC_LEVELS[level][0];
    const b = h("button", { type: "button", class: "btn exec-pill sc-pill" + (level !== "off" ? " on" : "") + (level === "full" ? " full" : ""), id: "sa-screen", "aria-label": "The Spark's screen: " + SC_LEVELS[level][0], disabled: s.setting_up },
      icon(s.setting_up ? "st-running" : "monitor", "sm" + (s.setting_up ? " spin" : "")), h("span", null, text), icon("chev-down", "sm"));
    if (s.setting_up) return b;
    menuBtn(b, function () {
      const rules = (saState().status || {}).session || {};
      return ["off", "ask", "full"].map(function (m) {
        const no = m !== "off" && !s.ready && !s.needs_setup ? "Not possible on this Spark: " + s.why + "." : m === "full" && !rules.full ? "The policy of this Spark does not allow it." : null;
        return { label: h("span", { class: "exec-item" }, h("span", null, SC_LEVELS[m][0]), h("span", { class: "xs muted" }, SC_LEVELS[m][1])), checked: m === level, disabled: !!no, tip: no, onSelect: function () { if (m !== level) scChoose(m); } };
      });
    }, { side: "top-start", label: "The Spark's screen" });
    return b;
  }
  async function scChoose(level) {
    const S = saState(), s = scStatus();
    if (level !== "off" && s && s.needs_setup) { scSetup(level); return; }
    if (level === "full") { scFull(); return; }
    if (!S.cid) { S.screen = level === "ask"; saRender(); return; }
    try {
      if (level === "ask" && scLevel(S.conv) === "full") await api("/api/assistant/conversations/" + encodeURIComponent(S.cid) + "/revoke", { method: "POST" });
      await api("/api/assistant/conversations/" + encodeURIComponent(S.cid) + "/screen", { method: "POST", body: { on: level !== "off" } });
    } catch (err) { if (!isAuth(err)) notify("error", errText(err)); }
    saLoad(true);
  }
  function scFull() {
    const rules = (saState().status || {}).session || {};
    approverDialog({ title: "Give full control of the screen?", submitLabel: "Give full control",
      lines: ["For " + (rules.minutes || 60) + " minutes the assistant works in the programs of this Spark, and runs commands, without asking. You can stop it at any moment.",
        "Deleting, sending, stopping and giving access still ask. Passwords stay yours to type.",
        { text: "What a click does is judged by the name on the button, so a harmful one can get through. It acts with your account's rights.", warn: true }],
      run: async function (token) {
        const S = saState();
        if (!S.cid) { S.conv = await api("/api/assistant/conversations", { method: "POST" }); S.cid = S.conv.id; S.screen = false; }
        await api("/api/assistant/conversations/" + encodeURIComponent(S.cid) + "/full-control", { method: "POST", approverToken: token });
        saLoad(true);
      } });
  }
  function scSetup(level) {
    approverDialog({ title: "Set up the screen", submitLabel: "Set up",
      lines: ["Builds a small container on this Spark with the part that looks at the screen and clicks. It takes a few minutes and is needed once.", { text: "Downloads about 500 MB from Debian, PyPI and GitHub, and takes 2.7 GB of the disk.", warn: true }],
      run: async function (token) { await api("/api/assistant/screen/setup", { method: "POST", approverToken: token }); scFollow(level); } });
  }
  async function scFollow(level) {
    const S = saState();
    try { S.status = await api("/api/assistant"); } catch (_) { /* asked again below */ }
    const s = scStatus();
    if (state.view === "sysadmin") saRender();
    if (!s || s.setting_up) { setTimeout(function () { scFollow(level); }, 4000); return; }
    if (s.ready) { notify("ok", "The screen is ready."); if (state.view === "sysadmin") scChoose(level); }
    else notify("error", "The screen could not be set up: " + (s.error || s.why || "no reason was given") + ".");
  }

  // ---- the sign that it is in use
  function scSync(host, conv) {
    const c = conv && conv.screen, on = c && c.on && c.open;
    if (!on && insp.cfg && insp.cfg.key === "sa-screen" && !(c && c.last)) inspectorClose(false);
    swapIfChanged(host, on ? c.kind : "", function () {
      if (!on) return [];
      return [h("div", { class: "sa-allow sc-sign", role: "status" }, icon("monitor", "sm"),
        h("span", { class: "grow", tabindex: "0", "data-tip": c.kind === "person" ? "It works in the desktop somebody is logged in to at the Spark, and moves the same pointer." : "Nobody is logged in at the Spark, or their desktop can't be used, so it has a screen of its own. The programs on it are the Spark's own." },
          c.kind === "person" ? "Using the screen of the person at the Spark" : "Using a screen of the Spark's own"),
        btn("Watch", scWatch, { cls: "sm ghost", icon: "eye", id: "sc-watch" }),
        btn("Stop", function (b) { lock(b, true); scChoose("off"); }, { cls: "sm ghost", icon: "stop", id: "sc-stop", tip: "Takes the screen away at once and closes what was opened on its own screen" }))];
    });
    if (insp.cfg && insp.cfg.key === "sa-screen" && conv && scSeen.last !== (c && c.last)) { scSeen.last = c && c.last; if (!scSeen.at) inspectorRender(); }
  }

  // ---- watching: the screen now, or after any step
  const scSeen = { last: null, at: null, timer: null };
  const scPics = new Map();
  function scPicture(cid, n, alt) {
    // while it works, "now" is the picture of its latest step: asking for a new one would only wait for the step to end
    const c = saState().conv, working = c && c.id === cid && (c.status === "thinking" || c.status === "running");
    if (!n && working && c.screen && c.screen.last) n = c.screen.last;
    const key = cid + "|" + n, img = h("img", { class: "desk-pic", draggable: "false" });
    const show = function (url) { if (url) { img.src = url; img.alt = alt || ""; scPics.set(cid + "|shown", url); } else if (scPics.get(cid + "|shown") && working) return; else img.replaceWith(h("div", { class: "desk-pic none" }, muted("No picture."))); };
    const have = n ? scPics.get(key) : null;
    if (have) { setTimeout(function () { show(have); }, 0); return img; }
    if (scPics.get(cid + "|shown")) img.src = scPics.get(cid + "|shown");      // the one before stays until the new one is there
    api("/api/assistant/conversations/" + encodeURIComponent(cid) + "/screen" + (n ? "?step=" + Number(n) : "")).then(function (r) {
      const url = r && /^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(r.picture || "") ? r.picture : "";
      if (n && url) { scPics.set(key, url); if (scPics.size > 30) scPics.delete(scPics.keys().next().value); }
      show(url);
    }, function () { show(""); });
    return img;
  }
  function scWatch(n) {
    const S = saState(), cid = S.cid;
    scSeen.at = isNum(n) ? n : null; scSeen.last = S.conv && S.conv.screen && S.conv.screen.last;
    clearInterval(scSeen.timer);
    scSeen.timer = setInterval(function () {                              // between steps a program can move on by itself
      if (!insp.cfg || insp.cfg.key !== "sa-screen") { clearInterval(scSeen.timer); return; }
      const c = saState().conv;
      if (!scSeen.at && !document.hidden && c && c.id === cid && c.screen && c.screen.open && !busyIn(els.inspector)) inspectorRender();
    }, 4000);
    inspectorOpen({ key: "sa-screen", kicker: "AI System Assistant", title: "The Spark's screen", wide: true, focus: true, render: function (out) {
      const c = saState().conv;
      if (!c || c.id !== cid) { out.push(muted("This conversation is no longer open.")); return; }
      const steps = c.items.filter(function (i) { return scIs(i) && i.picture; }), i = scSeen.at ? steps.findIndex(function (x) { return x.n === scSeen.at; }) : -1, it = steps[i];
      const live = i < 0 && c.screen && c.screen.open, shown = it || (live ? null : steps[steps.length - 1]);
      const to = function (k) { scSeen.at = k < 0 || k >= steps.length ? null : steps[k].n; inspectorRender(); };
      if (!live && !shown) { out.push(muted("Nothing was done on the screen yet.")); return; }
      const at = shown ? steps.indexOf(shown) : steps.length;
      out.push(h("figure", { class: "desk" }, scPicture(cid, shown ? shown.n : 0, shown ? "The screen after: " + shown.command : "The screen now"),
        h("figcaption", { class: "desk-cap" }, iconBtn("chev-right", "Step before", function () { if (at > 0) to(at - 1); }, { cls: "sm flip", id: "sc-prev" }),
          h("span", { class: "grow trunc" }, shown ? [h("span", { class: "muted num" }, (at + 1) + " of " + steps.length + "  "), shown.command] : "Now"),
          iconBtn("chev-right", "Step after", function () { to(at + 1); }, { cls: "sm", id: "sc-next" }))));
      out.push(h("ol", { class: "plain desk-steps" }, steps.slice(-60).map(function (q) {
        return h("li", { class: q === shown ? "on" : null }, h("button", { type: "button", class: "rowbtn", id: "sc-s-" + q.id, onclick: function () { to(steps.indexOf(q)); } },
          icon(q.state === "done" ? "st-done" : "st-warn", "sm " + (q.state === "done" ? "desk-ok" : "desk-no")), h("span", { class: "grow wrap-any" }, q.command), h("span", { class: "xs muted num desk-s" }, isNum(q.seconds) ? q.seconds.toFixed(1) + " s" : "")));
      })));
    } });
  }

  // ---- one step, in the conversation
  function scInside(item) {
    const s = SA_STATES[item.state] || ["", item.state], v = item.verdict || {}, cid = saState().cid;
    const who = item.decided_by === "session" ? "Full control" : item.decided_by === "rules" ? null : item.decided_by && item.decided_by !== "timeout" && item.state !== "declined" ? "You allowed it" : null;
    return [item.picture ? h("button", { type: "button", class: "sc-thumb", "aria-label": "Show the screen after this step", onclick: function () { scWatch(item.n); } }, scPicture(cid, item.n, "")) : null,
      item.state === "refused" ? h("p", { class: "small muted" }, "Never done: " + (v.reason || "not allowed") + ".") : item.output ? h("p", { class: "small muted" }, item.output) : null,
      h("p", { class: "sa-meta" }, [s[1], item.where ? "in " + item.where : null, who, (item.flags || []).length ? "the screen held text that reads like an instruction" : null].filter(Boolean).join(" · "))];
  }
  function scAsk(item) {
    const S = saState(), v = item.verdict || {}, rules = (S.status && S.status.session) || {}, id = "sa-ask-" + item.id, direct = state.mode !== "gateway", full = scLevel(S.conv) === "full";
    const secret = item.secret ? h("input", { type: "password", id: id + "-pw", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "Password for this field", "aria-label": "Password for the field on the screen" }) : null;
    const token = direct ? h("input", { type: "password", id: id + "-tok", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "Approver token", "aria-label": "Approver token" }) : null;
    const msg = h("p", { class: "form-msg", role: "alert" });
    const once = btn(item.secret ? "Enter it" : "Allow once", function () { yes("once"); }, { cls: v.destructive ? "sm danger" : "sm", icon: item.secret ? "lock" : "check", id: id + "-once" });
    const all = rules.full && !full && !item.secret ? btn("Full control", function () { yes("full"); }, { cls: "sm", icon: "shield", id: id + "-full",
      tip: "Does this, and for " + rules.minutes + " minutes works on the screen and with commands in this conversation without asking.\nDeleting, sending, stopping and giving access still ask, as far as a name on the screen tells." }) : null;
    const no = btn("Deny", function () { saDecline(item, "", no); }, { cls: "sm ghost", id: id + "-no" });
    const yes = async function (scope) {
      if (locked(once)) return;
      const pw = secret ? secret.value : null, tok = token ? token.value.trim() : null;
      if (secret) secret.value = "";
      if (token) token.value = "";
      if (secret && !pw) { msg.textContent = "Enter the password."; secret.focus(); return; }
      if (token && !PRINTABLE.test(tok || "")) { msg.textContent = "Enter the approver token."; token.focus(); return; }
      [once, all, no].forEach(function (b) { if (b) lock(b, true); });
      msg.textContent = "";
      try { await api("/api/assistant/commands/" + encodeURIComponent(item.id) + "/run", { method: "POST", body: { password: pw, scope: scope }, approverToken: tok }); ui.sysadmin.free = false; saLoad(false); }
      catch (err) {
        if (isAuth(err)) return;
        msg.textContent = direct && err && err.status === 403 ? "That approver token was not accepted." : errText(err);
        [once, all, no].forEach(function (b) { if (b) lock(b, false); });
        if (err && err.status === 400) saLoad(false);
      }
    };
    [secret, token].forEach(function (f) { if (f) f.addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); yes("once"); } }); });
    return h("div", { class: "sa-ask desk-ask", role: "group", "aria-labelledby": id + "-t" },
      h("div", { class: "desk-now" }, scPicture(S.cid, 0, "The screen now"), deskMark({ arguments: { point: item.point } })),
      h("div", { class: "desk-ask-body" }, h("p", { class: "sa-ask-title", id: id + "-t" }, item.command + "?"),
        h("p", { class: "small muted" }, item.where ? h("strong", null, item.where) : null, item.where && v.reason ? " · " : "", v.reason || ""),
        item.secret ? h("p", { class: "small muted" }, "It goes to the field in front. The model does not see it, and it is not stored.") : null,
        item.asks ? h("p", { class: "small muted" }, item.asks) : null, secret, token, h("div", { class: "row wrap" }, once, all, no), msg));
  }
