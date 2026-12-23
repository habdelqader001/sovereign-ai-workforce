  // ============================================================ local gateway (sign-in without typing keys)
  // When this page is served by the gateway on the operator's own computer, the gateway holds the
  // API keys and adds them on the way to the Spark. The page has a session cookie that scripts
  // cannot read, and nothing else: no key is ever in this page, its storage or its address.
  // This part finds out which mode applies, shows "connect to a Spark" and watches the connection.
  const GATEWAY_SESSION = "gateway-session";       // stands in for "signed in" in state.token; it is never sent anywhere
  const GW_STEPS = [["locate", "Find the Spark on this network"], ["signin", "Sign in to the Spark"], ["keys", "Prepare the access key"],
    ["start", "Start the AI Workforce"], ["open", "Open the dashboard"]];
  const gw = { on: false, info: null, timer: null, kind: null, launchError: "", addOpen: false, addError: "", loginFor: null, busy: false, toldStart: false, wasLost: false, refreshing: false,
    pathFor: null, pathSeen: null, pathValue: "", pathError: "", setupChoice: true, modelChoice: false };
  // Errors of a connection that mean "the app is not (fully) on that Spark": the screen then offers its folder and an installation.
  const GW_INSTALL_CODES = ["no_deployment", "not_set_up", "install_failed", "install_blocked"];
  const GW_MODEL_SIZE = "about 37 GB";

  async function gwCall(path, body, ms) {
    const headers = { "Accept": "application/json", "X-ASAW-Gateway": "1" };
    const opts = { method: body === undefined ? "GET" : "POST", headers: headers, cache: "no-store", credentials: "same-origin", redirect: "error", referrerPolicy: "no-referrer" };
    if (body !== undefined) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    const ctl = new AbortController();
    const timer = setTimeout(function () { ctl.abort(); }, ms || 20000);
    opts.signal = ctl.signal;
    let res;
    try { res = await fetch(path, opts); }          // path is always a literal "/gateway/..." of this page's own origin
    catch (_) { throw ApiError("The gateway on this computer does not answer. " + gwOpenAgain(), 0, "network"); }
    finally { clearTimeout(timer); }
    let data = null;
    try { data = await res.json(); } catch (_) { /* not JSON */ }
    if (!res.ok) throw ApiError(detailText(data) || "The request failed.", res.status, res.status === 401 ? "auth" : "http", data);
    return data;
  }
  // How this person starts the dashboard: with the Mac or Windows app, or with the launcher in a downloaded folder.
  function gwFromApp() { return !!(gw.info && gw.info.gateway && gw.info.gateway.opened_by === "app"); }
  function gwOnWindows() { return !!(gw.info && gw.info.gateway && gw.info.gateway.system === "windows"); }
  function gwOpenAgain() { return gwFromApp() ? "Open the Sovereign AI Workforce app again." : "Open the dashboard from the launcher again."; }
  // The gateway words its own refusals for the reader, so the status code adds nothing.
  function gwErr(err) { return err && err.name === "ApiError" && err.status >= 400 && err.status < 500 ? String(err.message) : errText(err); }
  // The launcher opens  http://localhost:<port>/#launch=<one-time code>. The code is good for one
  // sign-in within two minutes and is taken out of the address bar before anything else happens.
  function gwTakeLaunch() {
    const m = /^#launch=([A-Za-z0-9_-]{20,200})$/.exec(location.hash);
    if (!m) return "";
    try { history.replaceState(null, "", location.pathname + location.search); } catch (_) { /* file: origins */ }
    return m[1];
  }
  // True when the gateway serves this page. It then owns sign-in; the token form is never shown.
  async function gwBoot() {
    let info = null;
    try { info = await gwCall("/gateway/state"); }
    catch (_) { return false; }                     // the Spark's own API has no such address: token sign-in applies
    if (!info || typeof info !== "object" || !info.gateway) return false;
    gw.on = true; state.mode = "gateway"; gw.info = info;
    if (/^#signin=/.test(location.hash)) { try { history.replaceState(null, "", location.pathname + location.search); } catch (_) { /* file: origins */ } }
    await gwUseLaunch();
    gwApply();
    return true;
  }
  async function gwUseLaunch() {
    const code = gwTakeLaunch();
    if (!code) return false;
    try { await gwCall("/gateway/session/launch", { code: code }); gw.launchError = ""; gw.info = await gwCall("/gateway/state"); }
    catch (err) { gw.launchError = gwErr(err); }
    return true;
  }
  function gwConn() { return (gw.info && gw.info.connection) || {}; }
  // What the gateway process on this computer can do. One that was started before an update lacks the newer parts until it is restarted.
  function gwHas(feature) { const f = gw.info && gw.info.gateway ? gw.info.gateway.features : null; return Array.isArray(f) && f.indexOf(feature) >= 0; }
  function gwSparkName() { const s = gwConn().spark; return s && s.name ? String(s.name) : "the Spark"; }
  function gwKeysPlace() {
    const k = gw.info && gw.info.gateway ? gw.info.gateway.keys_kept_in : "";
    return k === "keychain" ? "this computer's keychain" : k === "credential_manager" ? "Windows Credential Manager" : k === "file" ? "a private file on this computer" : "this computer";
  }

  // ---- keeping in step with the gateway
  async function gwRefresh() {
    if (!gw.on || gw.refreshing) return;
    gw.refreshing = true;
    try { gw.info = await gwCall("/gateway/state"); gw.down = false; }
    catch (err) { gw.down = true; gw.downText = errText(err); }
    finally { gw.refreshing = false; }
    const app = !gw.down && gw.info && gw.info.gateway ? gw.info.gateway.app : null;      // the gateway moved to another version: so must this page
    if (app && gw.app && app !== gw.app) { location.reload(); return; }
    if (app) gw.app = app;
    gwApply();
  }
  function gwSchedule() {
    clearTimeout(gw.timer);
    if (!gw.on || document.hidden) return;
    const c = gwConn(), scan = (gw.info && gw.info.scan) || {};
    const moving = c.state === "connecting" || c.state === "reconnecting" || scan.running;
    const comparing = c.state === "connected" && gwHas("update") && !gwUpdateHint();      // the first comparison with this computer's copy is under way
    const delay = state.token ? (c.state === "connected" && !comparing ? 15000 : 3000) : (moving ? 700 : c.state === "updating" ? 1000 : c.state === "installing" || c.state === "restarting" ? 1500 : 2500);
    gw.timer = setTimeout(gwRefresh, delay);
  }
  // One place decides what is on screen: the app, or one of the connect screens.
  function gwApply() {
    const info = gw.info || {}, c = info.connection || {};
    if (gw.down && !state.token) { gwShow("down"); gwSchedule(); return; }
    if (!info.session) { gwLeaveApp(); gwShow("locked"); gwSchedule(); return; }
    if (c.state === "connected") {
      if (!state.token) gwEnterApp();
      else if (gw.wasLost) { gw.wasLost = false; notify("ok", "Reconnected to " + gwSparkName() + "."); refreshSystem(); viewHook("reload"); }
      gwUpdateResult();                                              // an update that has just ended: say how, once
      const hint = gwUpdateHint(), hintSig = hint ? [hint.spark, hint.available, hint.changes, hint.possible, gwSparkVersion(), gwVersions().latest].join("|") : "";
      if (hintSig !== gw.hintSig) { gw.hintSig = hintSig; viewHook("onUpdateHint"); }
      renderChrome();
      gwSchedule();
      return;
    }
    if (state.token && c.state === "reconnecting") {                 // a dropped link: stay where the reader is
      if (!gw.wasLost) { gw.wasLost = true; notify("info", "The connection to " + gwSparkName() + " was lost. Reconnecting…"); }
      renderChrome();
      gwSchedule();
      return;
    }
    gw.wasLost = false;
    gwLeaveApp();
    gwShow(c.state === "connecting" || c.state === "reconnecting" ? "progress" : c.state === "installing" ? "install" : c.state === "restarting" ? "restart"
      : c.state === "updating" ? "update" : c.state === "needs_login" ? "login" : c.state === "error" ? "error" : "picker");
    gwSchedule();
  }
  function gwEnterApp() {
    els.connect.hidden = true;
    gw.kind = null; gw.loginFor = null;
    state.token = GATEWAY_SESSION;
    enterApp(null);
    focusLater(els.main);
    const c0 = gwConn();
    if (c0.started_system && !gw.toldStart && isNum(c0.since) && Date.now() / 1000 - c0.since < 600) {
      gw.toldStart = true;
      notify("info", "The AI Workforce was started on " + gwSparkName() + ". Its model is still loading; Spark health shows when it is ready.", 20000);
    }
  }
  function gwLeaveApp() {
    if (!state.token) return;
    state.token = null;
    stopTimers();
    resetData();
    clearNotices();
    closePopover(false); hideTip(); closeDialogs();
    els.app.hidden = true;
  }
  // The gateway answered that this browser is not signed in (any more).
  function gwSessionLost() { if (gw.info) gw.info.session = false; gwApply(); gwRefresh(); }
  async function gwSignOut() {
    try { await gwCall("/gateway/session/logout", {}); } catch (_) { /* the session is dropped below either way */ }
    if (gw.info) gw.info.session = false;
    gw.launchError = "";
    gwApply();
  }
  async function gwSwitch() {
    try { await gwCall("/gateway/disconnect", {}); } catch (err) { notify("error", errText(err)); return; }
    await gwRefresh();
  }
  // An approver action: the gateway hands out a confirmation that is good for this one request.
  async function gwConfirm(method, path, body) {
    const r = await gwCall("/gateway/confirm", { method: method, path: path.split("?")[0], body: body });
    return r && r.ticket ? String(r.ticket) : "";
  }
  // Wording for the step that needs the approver: a typed token (direct sign-in) or a confirmation (gateway).
  function byMode(withToken, withGateway) { return state.mode === "gateway" ? withGateway : withToken; }

  // ---- the connect screens
  function gwShow(kind) {
    const info = gw.info || {}, c = info.connection || {};
    els.auth.hidden = true;
    els.connect.hidden = false;
    document.title = "Connect · Sovereign AI Workforce";
    let sig = kind, build = null, sub = "Connect to a DGX Spark";
    if (kind === "locked") {
      sub = "Not signed in";
      sig += "|" + gw.launchError;
      build = gwLocked;
    } else if (kind === "down") {
      sub = "Gateway not reachable";
      sig += "|" + gw.downText;
      build = function () {
        return [callout("bad", [h("p", null, h("strong", null, "The gateway on this computer stopped answering. ")), gwFromApp()
          ? h("p", null, "Open the Sovereign AI Workforce app again. This page reconnects by itself.")
          : h("p", null, "Start the dashboard again with its launcher, or with ", code("./open-dashboard.command"), ". This page reconnects by itself.")])];
      };
    } else if (kind === "picker") {
      const scan = info.scan || {};
      sig += "|" + JSON.stringify([(info.sparks || []).map(function (s) { return [s.id, s.found, s.address, s.name, s.product, s.user, s.last_connected, s.known]; }), !!scan.running, scan.note, scan.network, gw.addOpen, gw.addError, gw.busy]);
      build = gwPicker;
    } else if (kind === "progress") {
      sub = (c.state === "reconnecting" ? "Reconnecting to " : "Connecting to ") + gwSparkName();
      sig += "|" + [c.state, c.step, c.message, c.started_system].join("|");
      build = gwProgress;
    } else if (kind === "login") {
      const ask = c.needs_login || {};
      sub = "Sign in to " + (ask.name || "the Spark");
      if (gw.loginFor === ask.id && gw.kind === "login") {           // the form stays as typed; only its message changes
        gwLoginMessage(ask.error || "");
        els.connectSub.textContent = sub;
        return;
      }
      gw.loginFor = ask.id;
      sig += "|" + ask.id;
      build = gwLogin;
    } else if (kind === "restart") {
      sub = "Restarting " + gwSparkName();
      sig += "|" + [c.state, c.step, c.message].join("|");
      build = gwRestarting;
    } else if (kind === "update") {
      const up = c.update || {};
      sub = up.version ? "Updating " + gwSparkName() + " to " + up.version : "Updating " + gwSparkName();
      sig += "|" + JSON.stringify([up.current, up.note, (up.steps || []).length]);
      build = gwUpdating;
    } else if (kind === "install") {
      const ins = c.install || {};
      sub = "Installing on " + gwSparkName();
      sig += "|" + JSON.stringify([ins.current, ins.note, ins.tail, (ins.steps || []).length]);
      build = gwInstalling;
    } else {
      const e = c.error || {}, about = GW_INSTALL_CODES.indexOf(e.code) >= 0;
      sub = e.code === "install_failed" ? "The installation on " + gwSparkName() + " did not finish"
        : e.code === "install_blocked" ? gwSparkName() + " cannot be set up from here yet"
        : e.code === "not_set_up" ? "The installation on " + gwSparkName() + " is not finished"
        : e.code === "no_deployment" ? "Not installed on " + gwSparkName() : "Could not connect to " + gwSparkName();
      sig += "|" + (e.message || "") + "|" + (e.code || "") + "|" + (about ? JSON.stringify([e.install || null, gwHas("install"), gw.pathError]) : "") + "|" + ((info.last_update || {}).id || "");
      build = about ? gwNotInstalled : gwError;
    }
    els.connectSub.textContent = sub;
    const own = kind === "locked" || kind === "down" || !gwHas("releases") ? null : gwVersions().dashboard || {}, foot = own ? [own.version, own.behind, gwKeysPlace()].join("|") : "-" + gwKeysPlace();
    if (els.connectFoot.getAttribute("data-sig") !== foot) {          // a dashboard that cannot connect can still be brought up to date
      els.connectFoot.setAttribute("data-sig", foot);
      swap(els.connectFoot, ["Keys stay in " + gwKeysPlace() + ", never in this page.",
        own ? [" Version " + (own.version || "unknown") + (own.behind ? ", " + gwVersions().latest + " is out" : "") + ". ", linkBtn(null, "Software updates", function () { swOpen(); })] : null]);
    }
    const fresh = gw.kind !== kind;
    gw.kind = kind;
    if (kind !== "login") gw.loginFor = null;
    // Redrawn whenever what it shows changed. swap() gives the focus back to the same control (by id).
    if (fresh || els.connectBody.getAttribute("data-sig") !== sig) {
      els.connectBody.setAttribute("data-sig", sig);
      swap(els.connectBody, build());
    }
    if (fresh) focusLater(els.connectBody.querySelector("[data-first]") || document.getElementById("connect-title"));
    if (fresh && kind === "picker") {
      const scan = info.scan || {};
      if (!scan.running && isNum(scan.finished) && Date.now() / 1000 - scan.finished > 30) gwDiscover(false);
    }
  }
  function gwLocked() {
    const out = [];
    if (gw.launchError) out.push(callout("warn", h("p", null, gw.launchError)));
    out.push(callout("info", [h("p", null, h("strong", null, "This browser is not signed in.")),
      gwFromApp() ? h("p", null, "Choose Open Dashboard from the app's icon " + (gwOnWindows() ? "next to the clock" : "in the menu bar") + ". It signs this browser in; no key is typed.")
        : h("p", null, "Open the dashboard with its launcher, or run ", code("./open-dashboard.command"), " in its folder. It signs this browser in; no key is typed.")]));
    out.push(h("div", { class: "row" }, btn("Check again", function () { gwRefresh(); }, { icon: "refresh" })));
    return out;
  }
  function gwSparkRow(sp, searching) {
    const status = !sp.found ? (searching ? st("run", "Looking…") : st("neutral", "Not on this network")) : sp.known ? st("ok", "Ready") : st("info", "New");
    const bits = [sp.address, sp.known ? (sp.last_connected ? "used " + ago(new Date(sp.last_connected * 1000)) : null) : "sign in once to add it"].filter(Boolean);
    const about = [sp.product, sp.known && sp.user ? "Signs in as " + sp.user + "." : null].filter(Boolean).join("\n");
    const row = h("button", { type: "button", class: "spark-row", id: "sp-" + idOf(sp.id), "data-first": sp.found ? "" : null,
      "aria-label": sp.name + ", " + (sp.found ? (sp.known ? "ready, connect" : "new, sign in") : searching ? "looking for it" : "not on this network"),
      "aria-disabled": sp.found ? null : "true", "data-tip": sp.found || searching ? (about || null) : "It was not found on this network. Check that it is on and joined to the same network, then search again." },
      h("span", { class: "spark-icon" }, icon("spark", "lg")),
      h("span", { class: "spark-text" }, h("span", { class: "spark-name trunc" }, sp.name), h("span", { class: "spark-sub" }, bits.join(" · ") || "no details yet")),
      status, sp.found ? icon("chev-right", "spark-go") : null);
    row.addEventListener("click", function () { if (sp.found && !gw.busy) gwConnect(sp.id); });
    const more = sp.known ? iconBtn("more", "More for " + sp.name, null, { cls: "sm", tip: false }) : null;
    if (more) menuBtn(more, function () {
      return [{ label: "Forget this Spark…", icon: "x", danger: true, tip: "Removes its saved keys and sign-in from this computer.", onSelect: function () { gwForget(sp); } }];
    }, { label: "More for " + sp.name });
    return h("li", { class: "spark-item" }, row, more);
  }
  function gwPicker() {
    const info = gw.info || {}, sparks = info.sparks || [], scan = info.scan || {}, out = [];
    if (sparks.length) out.push(h("ul", { class: "spark-list plain", "aria-label": "DGX Sparks" }, sparks.map(function (sp) { return gwSparkRow(sp, !!scan.running); })));
    else if (!scan.running) out.push(emptyState({ inline: true, title: "No DGX Spark found yet",
      text: scan.note || "A Spark on this network appears here by itself." }));
    if (scan.running) out.push(loading("Looking for Sparks" + (scan.network ? " on " + scan.network : "") + "…"));
    else if (scan.note && sparks.length) out.push(muted(scan.note));
    const add = gw.addOpen ? gwAddForm() : null;
    out.push(h("div", { class: "row wrap connect-actions" },
      btn("Search again", function () { gwDiscover(true); }, { icon: "refresh", cls: "sm", id: "gw-search",
        tip: "Looks where each Spark was last seen and for the names announced on the network, then tries every address on " + (scan.network || "this network") + " and lists devices that answer like a Spark. Takes a few seconds." }),
      btn("Add by address…", function () { gw.addOpen = !gw.addOpen; gw.addFocus = gw.addOpen; gw.addError = ""; gwApply(); }, { icon: "plus", cls: "sm", id: "gw-add-toggle" })));
    if (add) out.push(add);
    return out;
  }
  function gwAddForm() {
    const input = h("input", { type: "text", id: "gw-add-host", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "spark-1a2b.local or 192.168.1.50", "aria-describedby": "gw-add-msg" });
    input.value = gw.addValue || "";
    input.addEventListener("input", function () { gw.addValue = input.value; });
    const msg = h("p", { class: "form-msg", id: "gw-add-msg", role: "alert" }, gw.addError || "");
    const form = h("form", { class: "stack g2", novalidate: true },
      h("div", { class: "field" }, h("label", { for: "gw-add-host" }, "Host name or address of the Spark"), h("div", { class: "row nowrap" }, input, btn("Add", null, { type: "submit", cls: "primary" }))), msg);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const host = input.value.trim();
      if (!host) { msg.textContent = "Enter a host name or an address."; input.focus(); return; }
      msg.textContent = "";
      try {
        const r = await gwCall("/gateway/sparks/add", { host: host });
        gw.addOpen = false; gw.addError = ""; gw.addValue = "";
        if (r && r.id) await gwConnect(r.id); else await gwRefresh();
      } catch (err) { msg.textContent = gwErr(err); input.focus(); }
    });
    if (gw.addFocus) { gw.addFocus = false; setTimeout(function () { focusLater(input); }, 0); }
    return form;
  }
  function gwProgress() {
    const c = gwConn(), cur = c.step, out = [];
    if (c.state === "reconnecting") {
      out.push(loading(c.message || "Reconnecting…"));
    } else {
      const order = GW_STEPS.map(function (s) { return s[0]; }), at = order.indexOf(cur);
      out.push(h("ol", { class: "gw-steps plain" }, GW_STEPS.filter(function (s) { return s[0] !== "start" || cur === "start" || c.started_system; }).map(function (s) {
        const i = order.indexOf(s[0]), done = at > i, now = at === i;
        return h("li", { class: done ? "done" : now ? "current" : null, "aria-current": now ? "step" : null },
          icon(done ? "check" : now ? "st-running" : "dot", now ? "spin" : null),
          h("span", { class: "stack" }, h("span", null, s[1]), now && c.message ? h("span", { class: "xs muted" }, String(c.message)) : null));
      })));
      if (cur === "start") out.push(muted("The API answers within seconds. The model takes 1.5 to 5 minutes more and keeps loading after the dashboard opens."));
    }
    out.push(h("div", { class: "row" }, btn("Cancel", function () { gwSwitch(); }, { cls: "ghost sm", id: "gw-cancel" })));
    return out;
  }
  function gwLoginMessage(text) {
    const el = document.getElementById("gw-login-msg"), go2 = document.getElementById("gw-login-go");
    if (el && el.textContent !== text) el.textContent = text;
    if (go2) lock(go2, false);
    if (text) { const pw = document.getElementById("gw-login-pass"); if (pw) { pw.value = ""; focusLater(pw); } }
  }
  function gwLogin() {
    const ask = gwConn().needs_login || {};
    const user = h("input", { type: "text", id: "gw-login-user", autocomplete: "username", autocapitalize: "off", spellcheck: "false", required: true, "data-first": ask.username ? null : "" });
    user.value = ask.username || "";
    const pass = h("input", { type: "password", id: "gw-login-pass", autocomplete: "current-password", "aria-describedby": "gw-login-help gw-login-msg", "data-first": ask.username ? "" : null });
    const msg = h("p", { class: "form-msg", id: "gw-login-msg", role: "alert" }, ask.error || "");
    const go2 = btn("Sign in", null, { type: "submit", cls: "primary", id: "gw-login-go" });
    const auto = gwHas("auto_setup");                              // a gateway from before this cannot set a Spark up after the sign-in
    const setup = h("input", { type: "checkbox", id: "gw-login-setup", "aria-describedby": "gw-login-setup-help" });
    const model = h("input", { type: "checkbox", id: "gw-login-model" });
    setup.checked = gw.setupChoice; model.checked = gw.modelChoice; model.disabled = !setup.checked;
    setup.addEventListener("change", function () { gw.setupChoice = setup.checked; model.disabled = !setup.checked; });
    model.addEventListener("change", function () { gw.modelChoice = model.checked; });
    const choices = auto ? h("div", { class: "stack g2" },
      h("span", { class: "row tight" }, h("label", { class: "check", for: "gw-login-setup" }, setup, h("span", null, "Set up the AI Workforce if it is not there")),
        hint("Everything it needs is done for you: Docker access and missing system packages (with this password, through sudo, only if needed), then the app and its setup, then the dashboard opens. A Spark that has the app is only connected to.", "the setup"),
        h("span", { class: "vh", id: "gw-login-setup-help" }, "Docker access and missing system packages are set up with this password, through sudo, only if needed.")),
      h("span", { class: "row tight" }, h("label", { class: "check", for: "gw-login-model" }, model, h("span", null, "Also download the AI model (" + GW_MODEL_SIZE + ", can take hours)")),
        hint("Leave it off on a phone hotspot or a metered connection. The model is never approved or activated without you.", "the model download"))) : null;
    const form = h("form", { class: "stack g3", novalidate: true },
      h("p", { class: "small" }, ask.reason === "rejected"
        ? "The saved key for " + ask.name + " was not accepted. Sign in once more; a new key is kept on this computer."
        : "Sign in to " + ask.name + " once. A key is then kept on this computer, so the password is not asked again."),
      kv([["Address", ask.address ? h("span", { class: "mono" }, String(ask.address)) : null],
        [tipped("Identity", (ask.key_type ? ask.key_type + " host key. " : "") + "It is remembered, and nothing is sent to a device that shows another one."), ask.fingerprint ? h("span", { class: "mono xs break" }, String(ask.fingerprint)) : null]]),
      h("div", { class: "field" }, h("label", { for: "gw-login-user" }, "User name on the Spark"), user),
      h("div", { class: "field" }, h("label", { for: "gw-login-pass" }, "Password"), pass,
        h("span", { class: "field-hint", id: "gw-login-help" }, auto ? "Not stored. Used for the access key and, if the Spark is set up, its administrator steps."
          : "Not stored. Used once to install the access key.")),
      choices,
      msg,
      h("div", { class: "row end" }, btn("Back", function () { gwSwitch(); }, { cls: "ghost" }), go2));
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      if (locked(go2)) return;
      const name = user.value.trim();
      if (!name) { msg.textContent = "Enter your user name on the Spark."; user.focus(); return; }
      const secret = pass.value;
      pass.value = "";
      lock(go2, true); msg.textContent = "";
      const body = { id: ask.id, username: name, password: secret };
      if (auto) { body.setup = setup.checked; body.model = setup.checked && model.checked; }
      try { await gwCall("/gateway/login", body); await gwRefresh(); }
      catch (err) { msg.textContent = gwErr(err); lock(go2, false); pass.focus(); }
    });
    return [form];
  }
  function gwError() {
    const c = gwConn(), e = c.error || {}, id = c.spark ? c.spark.id : null;
    const stopped = e.code === "stopped";
    const up = gw.info && gw.info.last_update, failed = up && !up.ok && id && up.spark === id ? up : null;      // an update ended badly just before this
    return [failed ? gwUpdateFailedParts(failed) : null,
      callout(stopped ? "warn" : "bad", h("p", null, String(e.message || "The connection failed."))),
      h("div", { class: "row end" }, btn("Choose another Spark", function () { gwSwitch(); }, { cls: "ghost" }),
        id ? btn(stopped ? "Start it and connect" : "Try again", function () { gwConnect(id); }, { cls: "primary", icon: stopped ? "play" : "refresh" }) : null)];
  }
  // ---- a Spark without the app: where it is looked for, and installing it from this computer
  // The folder field keeps what was typed while the screen is redrawn; it starts from the folder the gateway looked in.
  function gwPathField(ins, id) {
    const looked = String(ins.path || "");                         // the folder the gateway has just looked in: the field starts from it again whenever it changes
    if (gw.pathFor !== id || gw.pathSeen !== looked) { gw.pathFor = id; gw.pathSeen = looked; gw.pathValue = looked; gw.pathError = ""; }
    const input = h("input", { type: "text", id: "gw-path", autocomplete: "off", autocapitalize: "off", spellcheck: "false", "aria-describedby": "gw-path-help gw-path-msg",
      placeholder: String(ins.default_path || "~/adaptive-sovereign-ai-workforce") });
    input.value = gw.pathValue;
    input.addEventListener("input", function () { gw.pathValue = input.value; });
    const home = ins.home ? String(ins.home) : "";
    return h("div", { class: "field" }, h("label", { for: "gw-path" }, "Folder of the app on this Spark"), input,
      h("span", { class: "field-hint", id: "gw-path-help" }, home ? ["~/ is ", code(home), ". "] : null, "A full path such as /opt/ai-workforce works too."),
      h("p", { class: "form-msg", id: "gw-path-msg", role: "alert" }, gw.pathError || ""));
  }
  function gwPathTyped() { const el = document.getElementById("gw-path"); return (el ? el.value : gw.pathValue || "").trim(); }
  function gwNotInstalled() {
    const c = gwConn(), e = c.error || {}, ins = e.install || {}, id = c.spark ? c.spark.id : null, name = gwSparkName();
    const failed = e.code === "install_failed", half = e.code === "not_set_up", blocked = e.code === "install_blocked", can = gwHas("install") && ins.available !== false;
    const auto = can && gwHas("auto_setup");
    const where = ins.resolved ? code(String(ins.resolved)) : "its folder in your home folder there", who = ins.user ? String(ins.user) : "your account";
    const out = [];
    if (blocked) {
      out.push(callout("bad", [h("p", null, h("strong", null, "Nothing was changed on " + name + ". "), "This has to be put right first, and the gateway cannot do it from here:"),
        ul((Array.isArray(ins.blockers) ? ins.blockers : [String(e.message || "")]).map(String), "tight small"),
        h("p", { class: "small" }, "Then choose Set up this Spark again.")]));
    } else if (failed) {
      const f = ins.failed || {};
      const first = f.id === "check" || f.id === "admin";             // nothing of the app was on the Spark yet
      out.push(callout("bad", [h("p", null, h("strong", null, "The installation stopped at: " + (f.title || "a step of the setup") + ". "),
        first ? "The app was not copied to " + name + " yet." : ["Nothing else was changed on " + name + "; what the earlier steps made is still in ", where, "."]),
        ins.help ? h("p", null, String(ins.help)) : null]));
      if (Array.isArray(ins.output) && ins.output.length) out.push(h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "What the Spark printed"), pre(ins.output.join("\n"), "logtail")));
      else out.push(muted(String(e.message || "")));
      if (Array.isArray(ins.commands) && ins.commands.length) out.push(details("gw-byhand", "Run it yourself in a terminal on this computer", function () {
        return [muted("These sign in with your own account on the Spark, so ssh asks for its password. When they have finished, choose Try again."),
          h("div", { class: "stack g2" }, ins.commands.map(function (cmd) { return h("div", { class: "row nowrap cmd-row" }, pre(String(cmd), "cmd"), copyBtn(String(cmd), "Command")); })),
          ins.log ? muted(["The full output of the setup is on the Spark in ", code(String(ins.log)), "."]) : null];
      }, true));
    } else if (half) {
      out.push(callout("warn", [h("p", null, h("strong", null, "The app is on " + name + ", but its setup has not finished. ")),
        h("p", null, "Its files are in ", where, ". Finish the installation here, or run ", code("scripts/bootstrap.sh"), " on the Spark and choose Try again.")]));
    } else {
      out.push(callout("warn", [h("p", null, h("strong", null, "The Sovereign AI Workforce is not on " + name + " yet. ")),
        ins.resolved ? h("p", null, "Signed in as " + who + "; looked in ", where, ". ", auto ? "Set it up from here, or enter the folder it is in."
          : can ? "Install it from here, or enter the folder it is in." : "Enter the folder it is in and try again.")
          : h("p", null, String(e.message || ""))]));
    }
    if (id && gwHas("remote_dir")) out.push(gwPathField(ins, id));   // a gateway from before this could not be told another folder
    if (id && auto) out.push(gwSetupFields(ins, name));
    if (id && !can) out.push(callout("info", h("p", null, !gwHas("install")
      ? gwFromApp() ? ["Installing from here needs a newer gateway than the one running on this computer. Quit the Sovereign AI Workforce app and open it again."]
      : ["Installing from here needs a newer gateway than the one running on this computer. Restart it: run ", code("./open-dashboard.command stop"), " in its folder, then open the dashboard from the launcher again."]
      : ["The app's files are not on this computer next to the gateway, so it cannot be installed from here. Copy the project folder to the Spark and run ", code("scripts/bootstrap.sh"), " there, then try again."])));
    const tryAgain = id ? btn("Try again", function () { gwConnect(id, gwPathTyped()); }, { icon: "refresh", id: "gw-retry", cls: can ? null : "primary", tip: "Looks for the app in this folder again." }) : null;
    const installBtn = id && can ? btn(auto ? "What it will do…" : failed ? "Install again…" : half ? "Finish installing…" : "Install on this Spark…", function (b) { gwInstallOpen(id, gwPathTyped(), b); },
      { cls: auto ? "ghost" : "primary", icon: auto ? "info" : "download", id: "gw-install", tip: "Shows exactly what would be done on " + name + (auto ? ", reading only." : " and asks before anything starts.") }) : null;
    const setupBtn = id && auto ? btn(failed || blocked ? "Set up again" : half ? "Finish setting up" : "Set up this Spark", function (b) { gwSetup(id, b); },
      { cls: "primary", icon: "download", id: "gw-setup", tip: "Looks at " + name + ", makes the changes it needs, installs the app and opens the dashboard." }) : null;
    out.push(h("div", { class: "row end wrap" }, btn("Choose another Spark", function () { gwSwitch(); }, { cls: "ghost", id: "gw-other" }), tryAgain, installBtn, setupBtn));
    return out;
  }
  // The password for the administrator steps and the model choice. The password is read when the button is pressed and sent once; it is not kept in this page.
  function gwSetupFields(ins, name) {
    const who = ins.user ? String(ins.user) : "your account";
    const pass = h("input", { type: "password", id: "gw-setup-pass", autocomplete: "current-password", "aria-describedby": "gw-setup-pass-help gw-setup-msg" });
    pass.addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); const b = document.getElementById("gw-setup"); if (b) b.click(); } });
    const model = h("input", { type: "checkbox", id: "gw-setup-model" });
    model.checked = gw.modelChoice;
    model.addEventListener("change", function () { gw.modelChoice = model.checked; });
    return h("div", { class: "stack g3" },
      h("div", { class: "field" }, h("label", { for: "gw-setup-pass" }, "Password of " + who + " on " + name), pass,
        h("span", { class: "field-hint", id: "gw-setup-pass-help", "data-tip": "Docker access for " + who + ", Docker itself, python3-venv and tmux, where the Spark needs them." }, "Not stored. Used only for the steps that need administrator rights.")),
      h("span", { class: "row tight" }, h("label", { class: "check", for: "gw-setup-model" }, model, h("span", null, "Also download the AI model (" + GW_MODEL_SIZE + ", can take hours)")),
        hint("Leave it off on a phone hotspot or a metered connection. The model is never approved or activated without you.", "the model download")),
      h("p", { class: "form-msg", id: "gw-setup-msg", role: "alert" }));
  }
  function gwSetupTyped() {
    const pass = document.getElementById("gw-setup-pass"), model = document.getElementById("gw-setup-model");
    const secret = pass ? pass.value : "";
    if (pass) pass.value = "";
    return { password: secret, model: !!(model && model.checked) };
  }
  async function gwSetup(id, button) {
    if (gw.busy || locked(button)) return;
    const typed = gwSetupTyped(), msg = document.getElementById("gw-setup-msg");
    gw.busy = true; gw.pathError = "";
    lock(button, true);
    if (msg) msg.textContent = "";
    try { await gwCall("/gateway/install/auto", { id: id, path: gwPathTyped(), password: typed.password, model: typed.model }, 30000); }
    catch (err) {
      gw.busy = false; lock(button, false);
      if (msg) msg.textContent = gwErr(err);
      const f = document.getElementById("gw-setup-pass"); if (f) f.focus();
      return;
    }
    gw.busy = false;
    await gwRefresh();
  }
  // The list of steps comes from the gateway, which has just looked at the Spark (reading only). Nothing starts before "Install" is chosen here.
  async function gwInstallOpen(id, path, opener) {
    if (gw.busy) return;
    gw.busy = true; gw.pathError = "";
    if (opener) lock(opener, true);
    let plan = null;
    const model = document.getElementById("gw-setup-model");
    try { plan = await gwCall("/gateway/install/plan", { id: id, path: path, model: !!(model && model.checked) }, 70000); }
    catch (err) { gw.pathError = gwErr(err); }
    finally { gw.busy = false; if (opener) lock(opener, false); }
    if (!plan) { const m = document.getElementById("gw-path-msg"); if (m) m.textContent = gw.pathError; const f = document.getElementById("gw-path"); if (f) f.focus(); return; }
    gwInstallDialog(id, plan);
  }
  function gwInstallDialog(id, plan) {
    const sp = plan.spark || {}, blocked = Array.isArray(plan.blockers) && plan.blockers.length > 0, admin = Array.isArray(plan.admin) && plan.admin.length > 0;
    const msg = h("p", { class: "form-msg", role: "alert" });
    const go2 = btn(plan.set_up ? "Install again" : "Install", null, { cls: "primary", id: "gw-install-go" });
    const cancel = btn("Cancel", function () { d.close(); }, { cls: "ghost" });
    const again = blocked ? btn("Check again", function () { d.close(); gwInstallOpen(id, plan.path, null); }, { icon: "refresh" }) : null;
    lock(go2, blocked);
    const checks = Array.isArray(plan.checks) ? plan.checks : [];
    const body = [
      blocked ? callout("bad", [h("p", null, h("strong", null, "The installation cannot start yet. "), "This has to be put right on the Spark first:"),
        ul(checks.filter(function (k) { return k.blocks; }).map(function (k) { return [String(k.text), k.fix ? [" ", h("strong", null, String(k.fix))] : null]; }), "tight small")]) : null,
      admin ? callout("info", h("p", null, h("strong", null, "This needs administrator rights once. "), "Enter the password of " + (sp.user || "your account") + " in the field on the screen behind this dialog; it is used for ",
        Array.isArray(plan.admin_commands) ? plan.admin_commands.join("; ") : "those commands", " only.")) : null,
      h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "What will be done, in this order"),
        h("ol", { class: "plan-steps" }, (plan.steps || []).map(function (st2) { return h("li", null, h("strong", null, String(st2.title)), h("span", { class: "small" }, String(st2.detail || ""))); }))),
      h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "What was found on the Spark just now"),
        h("ul", { class: "check-list plain" }, checks.map(function (k) {
          return h("li", null, st(k.ok ? "ok" : k.blocks ? "bad" : "warn", k.ok ? "OK" : k.blocks ? "Stops it" : "Note"),
            h("span", { class: "small" }, String(k.text), k.fix ? [" ", h("strong", null, String(k.fix))] : null)); }))),
      h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "What it does not do"), ul((plan.not_done || []).map(String), "tight small")),
      Array.isArray(plan.commands) && plan.commands.length ? details("gw-plan-byhand", "The same steps as commands, if you would rather run them yourself", function () {
        return h("div", { class: "stack g2" }, plan.commands.map(function (cmd) { return h("div", { class: "row nowrap cmd-row" }, pre(String(cmd), "cmd"), copyBtn(String(cmd), "Command")); }));
      }) : null,
      msg];
    const d = openDialog({ title: "Install on " + (sp.name || "this Spark") + "?", cls: "wide",
      sub: "As " + (sp.user || "your account") + ", into " + (plan.resolved || plan.path) + ". " + plural(plan.files || 0, "file") + (plan.size ? ", " + plan.size : "") + " are copied from this computer.",
      body: body, foot: [cancel, again, go2] });
    focusLater(cancel);                  // the safe choice has the focus; installing takes a deliberate step
    go2.addEventListener("click", async function () {
      if (locked(go2)) return;
      lock(go2, true); msg.textContent = "";
      const typed = gwSetupTyped();
      if (admin && !typed.password) { msg.textContent = "Enter the password of " + (sp.user || "your account") + " in the field behind this dialog first."; lock(go2, false); return; }
      try { await gwCall("/gateway/install/start", { id: id, plan: plan.plan, password: typed.password, model: !!(plan.model && plan.model.chosen) }); d.close(); await gwRefresh(); }
      catch (err) { msg.textContent = gwErr(err); lock(go2, false); }
    });
    return d;
  }
  function gwInstalling() {
    const c = gwConn(), ins = c.install || {}, steps = Array.isArray(ins.steps) ? ins.steps : [], order = steps.map(function (s2) { return s2.id; }), at = order.indexOf(ins.current);
    const out = [h("ol", { class: "gw-steps plain" }, steps.map(function (s2, i) {
      const done = at > i, now = at === i;
      return h("li", { class: done ? "done" : now ? "current" : null, "aria-current": now ? "step" : null },
        icon(done ? "check" : now ? "st-running" : "dot", now ? "spin" : null),
        h("span", { class: "stack" }, h("span", null, String(s2.title)), now && ins.note ? h("span", { class: "xs muted" }, String(ins.note)) : null));
    }))];
    if (Array.isArray(ins.tail) && ins.tail.length) out.push(h("div", { class: "stack g1" }, h("span", { class: "sub-label" }, "Latest output from the Spark"), pre(ins.tail.join("\n"), "logtail")));
    out.push(muted(["Into ", code(String(ins.path || "")), ins.model
      ? ". Often hours: the AI model (" + GW_MODEL_SIZE + ") is downloaded too. " : ". Usually a few minutes. ",
      "It goes on if this page is closed; the dashboard opens when it has finished."]));
    out.push(h("div", { class: "row" }, btn("Stop the installation…", function () { gwInstallStop(); }, { cls: "ghost sm", id: "gw-install-stop" })));
    return out;
  }
  function gwInstallStop() {
    confirmDialog({ title: "Stop the installation on " + gwSparkName() + "?", confirmLabel: "Stop it", danger: true,
      lines: ["The setup that is running on the Spark is ended now.", "What it has made so far stays in the folder. Installing again later goes on from there."],
      run: async function () { await gwCall("/gateway/install/stop", {}); await gwRefresh(); } });
  }
  // ---- restarting the connected Spark
  // The gateway asks the Spark what a restart would cut off (reading only), sudo restarts it with the password typed
  // here, and the gateway waits for it, starts the AI Workforce and its model again and reconnects.
  const GW_RESTART_STEPS = [["request", "Restart asked for"], ["down", "Wait for it to shut down"], ["up", "Wait for it to come back"],
    ["start", "Start the AI Workforce and reconnect"]];
  function gwCanRestart() { return state.mode === "gateway" && gwHas("restart") && gwConn().state === "connected"; }
  async function gwRestartOpen() {
    if (!gwCanRestart() || gw.busy) return;
    gw.busy = true;
    let check = null;
    try { check = await gwCall("/gateway/restart/check", {}, 30000); }
    catch (err) { notify("error", gwErr(err)); }
    finally { gw.busy = false; }
    if (check) gwRestartDialog(check);
  }
  function gwRestartDialog(check) {
    const sp = check.spark || {}, name = sp.name || gwSparkName(), who = sp.user || "your account";
    const busy = Array.isArray(check.busy) && check.busy.length > 0;
    const msg = h("p", { class: "form-msg", role: "alert", id: "gw-restart-msg" });
    const pass = h("input", { type: "password", id: "gw-restart-pass", autocomplete: "current-password", "aria-describedby": "gw-restart-help gw-restart-msg" });
    const force = busy ? h("input", { type: "checkbox", id: "gw-restart-force" }) : null;
    const go2 = btn("Restart " + name, null, { cls: "danger solid", icon: "power", id: "gw-restart-go" });
    const cancel = btn("Cancel", function () { d.close(); }, { cls: "ghost" });
    const body = [
      effects(["Everything on the Spark stops for a few minutes, the model included.",
        "The dashboard waits, starts the AI Workforce again and reconnects.",
        "Approvals, runs, models and documents stay as they are."]),
      busy ? callout("warn", [h("p", null, h("strong", null, "Something is running on " + name + ": "), check.busy.join(", ") + ". A restart stops it."),
        h("label", { class: "check", for: "gw-restart-force" }, force, h("span", null, "Stop it and restart anyway"))]) : null,
      check.answered === false ? callout("info", h("p", null, "The app on " + name + " did not say what is running, so a run in progress may be cut off.")) : null,
      h("div", { class: "field" }, h("label", { for: "gw-restart-pass" }, "Password of " + who + " on " + name), pass,
        h("span", { class: "field-hint", id: "gw-restart-help" }, "Not stored. Used once, for the restart.")),
      msg];
    const d = openDialog({ title: "Restart " + name + "?", sub: (sp.address ? sp.address + " · " : "") + "signed in as " + who, body: body, foot: [cancel, go2] });
    focusLater(pass);
    pass.addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); go2.click(); } });
    go2.addEventListener("click", async function () {
      if (locked(go2)) return;
      if (busy && !force.checked) { msg.textContent = "Tick \"Stop it and restart anyway\", or wait until it has finished."; force.focus(); return; }
      const secret = pass.value;
      pass.value = "";
      lock(go2, true); msg.textContent = "";
      try { await gwCall("/gateway/restart/start", { password: secret, force: !!(force && force.checked) }, 100000); d.close(); await gwRefresh(); }
      catch (err) { msg.textContent = gwErr(err); lock(go2, false); pass.focus(); }
    });
    return d;
  }
  function gwRestarting() {
    const c = gwConn(), cur = c.step, order = GW_RESTART_STEPS.map(function (s2) { return s2[0]; }), at = order.indexOf(cur);
    return [h("ol", { class: "gw-steps plain" }, GW_RESTART_STEPS.map(function (s2, i) {
        const done = at > i, now = at === i;
        return h("li", { class: done ? "done" : now ? "current" : null, "aria-current": now ? "step" : null },
          icon(done ? "check" : now ? "st-running" : "dot", now ? "spin" : null),
          h("span", { class: "stack" }, h("span", null, s2[1]), now && c.message ? h("span", { class: "xs muted" }, String(c.message)) : null));
      })),
      muted("Usually 2 to 4 minutes, then 1.5 to 5 more for the model. This page may be closed meanwhile."),
      h("div", { class: "row" }, btn("Stop waiting", function () { gwSwitch(); }, { cls: "ghost sm", id: "gw-restart-leave",
        tip: "The Spark restarts all the same. Connect to it again later to start the AI Workforce." }))];
  }
  // path: the folder typed on the connect screen for this Spark, when there is one. The gateway remembers it for the Spark.
  async function gwConnect(id, path) {
    if (gw.busy) return;
    gw.busy = true; gw.pathError = "";
    const body = { id: id };
    if (typeof path === "string" && gwHas("remote_dir")) body.path = path;
    let refused = "";
    try { await gwCall("/gateway/connect", body); }
    catch (err) { gw.addError = ""; if (body.path !== undefined && err && err.status === 400) refused = gwErr(err); else notify("error", gwErr(err)); }
    finally { gw.busy = false; }
    if (refused) { gw.pathError = refused; const m = document.getElementById("gw-path-msg"); if (m) m.textContent = refused; const f = document.getElementById("gw-path"); if (f) f.focus(); return; }
    await gwRefresh();
  }
  async function gwDiscover(sweep) {
    try { await gwCall("/gateway/discover", { sweep: !!sweep }); } catch (err) { notify("error", errText(err)); }
    await gwRefresh();
  }
  function gwForget(sp) {
    confirmDialog({ title: "Forget " + sp.name + "?", sub: sp.fingerprint || null, confirmLabel: "Forget", danger: true,
      lines: ["Its saved access keys are removed from " + gwKeysPlace() + ".",
        "Nothing changes on the Spark itself. To use it again, sign in to it once more."],
      run: async function () { await gwCall("/gateway/sparks/forget", { id: sp.id }); await gwRefresh(); } });
  }
