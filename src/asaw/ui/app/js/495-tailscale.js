  // ============================================================ Tailscale on the connected Spark (gateway mode)
  // Its own page under System. The gateway looks on the Spark over its SSH link and, when asked, installs
  // Tailscale, starts it and joins the network with an auth key. The key and the password go to the gateway
  // for that one action; the page clears its fields as soon as they are sent and keeps neither.
  VIEWS.tailscale = {
    build: function (root) {
      const U = ui.tailscale = { body: h("div", { class: "stack g4" }) };
      put(root,
        h("header", { class: "page-head" },
          h("div", { class: "page-title" }, h("h1", { tabindex: "-1" }, "Tailscale"),
            hint("Puts the connected Spark in a Tailscale network, so devices in that network can reach it from anywhere. The dashboard runs Tailscale's own commands on the Spark over its SSH link.", "Tailscale"))),
        U.body);
    },
    enter: function () { renderTs(false); },
    reload: function () { if (state.ts) { state.ts.at = 0; state.ts.data = null; } renderTs(false); }
  };
  // Whether the page is offered at all: the gateway on this computer can do it. tsCan(): and a Spark is connected.
  function tsShown() { return state.mode === "gateway" && gwHas("tailscale"); }
  function renderTs(auto) {
    const U = ui.tailscale;
    if (!U || (auto && busyIn(U.body))) return;
    if (!tsShown()) {
      swap(U.body, [emptyState({ icon: "route", title: "Not available here",
        text: "Open the dashboard from the Sovereign AI Workforce app, or with its launcher." })]);
      return;
    }
    if (!tsCan()) { swap(U.body, [emptyState({ icon: "route", title: "No Spark connected", text: "Connect to a Spark, then come back here." })]); return; }
    swap(U.body, [tsCard()]);
  }
  function tsRerender() {
    if (state.view === "tailscale") renderTs(true);
  }
  function tsCan() { return state.mode === "gateway" && gwHas("tailscale") && gwConn().state === "connected"; }
  function tsFor() { const s = gwConn().spark; return s && s.id ? String(s.id) : ""; }
  async function tsLoad() {
    const t = state.ts && state.ts.spark === tsFor() ? state.ts : (state.ts = { spark: tsFor(), data: null, error: "", at: 0, asking: false });
    if (t.asking) return;
    t.asking = true;
    try { t.data = await gwCall("/gateway/tailscale/status", {}, 70000); t.error = ""; }
    catch (err) { t.error = gwErr(err); }
    finally { t.asking = false; t.at = Date.now(); }
    if (state.ts === t) tsRerender();
  }
  function tsWord(f) {
    if (!f.installed) return ["neutral", "Not installed"];
    if (f.service && f.service !== "active") return ["neutral", "Turned off"];
    if (f.state === "Running") return f.online === false ? ["warn", "Connected, offline"] : ["ok", "Connected"];
    if (f.state === "Stopped") return ["neutral", "Disconnected"];
    if (f.state === "NeedsMachineAuth") return ["warn", "Waiting for approval"];
    if (f.state === "Starting") return ["run", "Starting"];
    return ["neutral", "Not connected"];
  }
  function tsCard() {
    const t = state.ts && state.ts.spark === tsFor() ? state.ts : null;
    if (!t || (!t.asking && Date.now() - t.at > 60000)) tsLoad();
    const f = t && t.data, w = f ? tsWord(f) : null;
    const c = card(null);
    c.id = "h-tailscale";
    if (!f) {
      put(c.body, t && t.error ? errorBox(t.error, function () { state.ts.at = 0; tsLoad(); }) : skeleton(3));
      return c;
    }
    const name = gwSparkName(), joined = f.state === "Running" || f.state === "Stopped";
    const ips = Array.isArray(f.ips) ? f.ips : [];
    const facts = [
      f.dns_name ? ["Name", h("span", { class: "copyrow" }, h("span", { class: "grow mono xs" }, String(f.dns_name)), copyBtn(f.dns_name, "Name"))] : null,
      ips.length ? ["Addresses", h("span", { class: "stack" }, ips.map(function (ip) { return h("span", { class: "copyrow" }, h("span", { class: "grow mono xs" }, String(ip)), copyBtn(ip, "Address")); }))] : null,
      f.ssh_access ? ["SSH key access", stTip("warn", "On", "The key " + f.ssh_key_name + " can log in to " + gwSparkName() + " over SSH without a password. Disconnect removes it.")] : null].filter(Boolean);
    put(c.body,
      h("div", { class: "row between start nowrap" },
        h("div", { class: "stack" }, h("span", { class: "big-link" }, name),
          h("span", { class: "small muted" }, f.tailnet ? String(f.tailnet) : !f.installed ? "Not in a Tailscale network" : f.version ? "Tailscale " + String(f.version) : "Tailscale")),
        st(w[0], w[1])),
      facts.length ? kv(facts) : null,
      !f.installed && f.unfinished ? callout("warn", h("p", null, h("strong", null, "A system update was cut off. "),
        plural(f.unfinished.count, "package") + " are not set up yet. Connect offers to finish that first.")) : null,
      f.state === "Stopped" ? muted("Still a member of " + (f.tailnet || "its network") + ". Reconnect needs no key.") : null,
      f.state === "NeedsMachineAuth" ? callout("warn", h("p", null, "Waiting for an administrator to approve this device in Tailscale's admin console.")) : null,
      f.problem && f.installed && f.service === "active" ? muted("Tailscale said: " + String(f.problem)) : null,
      Array.isArray(f.health) && f.health.length ? callout("warn", [h("p", null, h("strong", null, "Tailscale reports: ")), ul(f.health.map(String))]) : null,
      h("div", { class: "row wrap" },
        f.state === "Running" ? null : f.state === "Stopped" && f.service === "active"
          ? btn("Reconnect", function () { tsConnectOpen(f); }, { cls: "sm primary", icon: "play", id: "ts-reconnect" })
          : btn("Connect to Tailscale…", function () { tsConnectOpen(f); }, { cls: "sm primary", icon: "route", id: "ts-connect",
            tip: "Asks for the auth key you were given, then installs Tailscale if needed and joins the network." }),
        joined || (f.installed && f.service === "active") ? btn("Disconnect…", function () { tsDisconnectOpen(f); }, { cls: "sm", icon: "stop", id: "ts-disconnect" }) : null,
        iconBtn("refresh", "Look again", function () { state.ts.at = 0; state.ts.data = null; renderTs(false); }, { cls: "sm", id: "ts-refresh" })),
      details("ts-details", "Details", function () {
        return kv([
          ["Installed", f.installed ? (f.version ? "Version " + String(f.version) : "Yes") : "No"],
          f.installed ? ["Service", f.service ? (f.service === "active" ? "Running" : human(String(f.service))) + (f.enabled ? " · " + (f.enabled === "enabled" ? "starts with the Spark" : String(f.enabled)) : "") : null] : null,
          f.ssh_key_name ? ["SSH key access", f.ssh_access ? "On" : "Off"] : null]);
      }));
    return c;
  }
  function tsPassField(id, f) {
    const who = f.user || "your account", name = gwSparkName();
    const pass = h("input", { type: "password", id: id, autocomplete: "current-password", "aria-describedby": id + "-help" });
    return { input: pass, el: h("div", { class: "field" }, h("label", { for: id }, "Password of " + who + " on " + name), pass,
      h("span", { class: "field-hint", id: id + "-help" }, "Not stored. Needed once, to install and start Tailscale.")) };
  }
  function tsDone(result, text) {
    if (state.ts && result) { state.ts.data = result; state.ts.at = Date.now(); state.ts.error = ""; }
    notify("ok", text);
    renderTs(false);
  }
  function tsConnectOpen(f) {
    const name = gwSparkName(), reconnect = f.state === "Stopped";
    const msg = h("p", { class: "form-msg", role: "alert", id: "ts-up-msg" });
    const note = h("p", { class: "small muted", role: "status", id: "ts-up-note" });
    const key = h("input", { type: "password", id: "ts-key", autocomplete: "off", spellcheck: "false", placeholder: "tskey-auth-…", "aria-describedby": "ts-key-help ts-up-msg" });
    const pw = f.needs_password ? tsPassField("ts-pass", f) : null;
    const access = h("input", { type: "checkbox", id: "ts-ssh-key", "aria-describedby": "ts-ssh-key-help" });
    access.checked = !!f.ssh_access;
    // offered only where somebody set up such a key on this computer (team_ssh_key.pub in the gateway's folder)
    const accessField = !f.ssh_key_name ? null : h("div", { class: "field" }, h("label", { class: "check", for: "ts-ssh-key" }, access,
        h("span", null, "Also let the SSH key " + f.ssh_key_name + " log in to " + name + " without a password")),
      h("span", { class: "field-hint", id: "ts-ssh-key-help" }, "Whoever holds that key can then log in as " + (f.user || "your account") + ". Disconnect removes it."));
    const u = f.unfinished || null;
    const finish = h("input", { type: "checkbox", id: "ts-finish", "aria-describedby": "ts-finish-help" });
    const finishField = h("div", { class: "field" },
      callout("warn", h("p", null, h("strong", null, "A system update on " + name + " was cut off. "),
        (u ? plural(u.count, "package") + (u.some && u.some.length ? " (" + u.some.slice(0, 3).join(", ") + (u.count > 3 ? ", …" : "") + ")" : "") : "Some packages") +
        " are not set up, and nothing new can be installed until they are.")),
      h("label", { class: "check", for: "ts-finish" }, finish, h("span", null, "Finish that update first, then install Tailscale")),
      h("span", { class: "field-hint", id: "ts-finish-help" }, "Runs sudo dpkg --configure -a on " + name + ". It can take several minutes." +
        (!u || u.docker ? " Docker restarts, so a loaded model stops; load it again afterwards." : "") +
        (u && u.kernel ? " The update includes a new kernel or driver: restart " + name + " afterwards to use it." : "")));
    finishField.hidden = !u || !!f.installed;
    const go2 = btn(reconnect ? "Reconnect" : "Connect", null, { cls: "primary", icon: "route", id: "ts-up-go" });
    const cancel = btn("Cancel", function () { d.close(); }, { cls: "ghost" });
    const lines = [];
    if (!f.installed) lines.push("Installs Tailscale from its own package repository.");
    if (!f.installed || f.service !== "active") lines.push("Starts Tailscale, now and with the Spark.");
    lines.push(reconnect ? name + " joins " + (f.tailnet || "its network") + " again." : name + " joins the network the key belongs to.");
    lines.push({ text: "Devices in that network can then reach " + name + ".", warn: true });
    const body = [effects(lines),
      reconnect ? null : h("div", { class: "field" }, h("label", { for: "ts-key" }, "Tailscale auth key"), key,
        h("span", { class: "field-hint", id: "ts-key-help" }, f.installed && f.service !== "active"
          ? "Not stored. Leave it empty if " + name + " was in a network before."
          : "Not stored. Used once, on the Spark.")),
      finishField, accessField, pw ? pw.el : null, note, msg];
    const d = openDialog({ title: (reconnect ? "Reconnect " : "Connect ") + name + " to Tailscale", sub: f.tailnet ? String(f.tailnet) : null, body: body, foot: [cancel, go2] });
    focusLater(reconnect ? (pw ? pw.input : go2) : key);
    [key, pw ? pw.input : null].forEach(function (el) { if (el) el.addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); go2.click(); } }); });
    go2.addEventListener("click", async function () {
      if (locked(go2)) return;
      const k = reconnect ? "" : key.value.trim();
      if (!reconnect && k && !/^tskey-[A-Za-z0-9_-]{8,250}$/.test(k)) { msg.textContent = "That is not a Tailscale auth key. It starts with tskey-."; key.focus(); return; }
      if (!reconnect && !k && !(f.installed && f.service !== "active")) { msg.textContent = "Enter the auth key."; key.focus(); return; }
      if (pw && !pw.input.value) { msg.textContent = "Enter the password."; pw.input.focus(); return; }
      const secret = pw ? pw.input.value : "";
      if (pw) pw.input.value = "";                                  // the key stays for another try; it goes with the dialog
      lock(go2, true); msg.textContent = "";
      const finishing = !finishField.hidden && finish.checked;
      note.textContent = f.installed ? "Connecting…" : finishing ? "Finishing the system update, then installing Tailscale and connecting. This can take ten minutes or more."
        : "Installing Tailscale and connecting. This can take a few minutes.";
      try {
        const r = await gwCall("/gateway/tailscale/up", { key: k, password: secret, ssh_key: access.checked, finish_update: finishing }, finishing ? 3660000 : 1560000);
        key.value = ""; d.close();
        const finished = r && Array.isArray(r.done) && r.done.indexOf("update-finished") >= 0;
        tsDone(r, name + " is connected to Tailscale" + (r && r.tailnet ? " (" + r.tailnet + ")" : "") + "." + (r && r.ssh_access ? " The key " + r.ssh_key_name + " can log in." : "") +
          (finished ? " The cut-off system update was finished first" + (!u || u.docker ? "; if the model stopped, load it again." : ".") : ""));
      } catch (err) {
        note.textContent = ""; msg.textContent = gwErr(err); lock(go2, false);
        if (/was cut off/.test(msg.textContent) && finishField.hidden) { finishField.hidden = false; finish.focus(); return; }
        if (state.ts) { state.ts.at = 0; }
        (pw && /password/i.test(msg.textContent) ? pw.input : reconnect || !k ? (pw ? pw.input : go2) : key).focus();
      }
    });
    return d;
  }
  function tsDisconnectOpen(f) {
    const name = gwSparkName();
    const msg = h("p", { class: "form-msg", role: "alert" });
    const pause = h("input", { type: "radio", name: "ts-how", id: "ts-how-pause" });
    pause.checked = true;
    const leave = h("input", { type: "radio", name: "ts-how", id: "ts-how-leave" });
    const stop = h("input", { type: "checkbox", id: "ts-stop" });
    const pw = tsPassField("ts-down-pass", f);
    const go2 = btn("Disconnect", null, { cls: "danger solid", icon: "stop", id: "ts-down-go" });
    const cancel = btn("Cancel", function () { d.close(); }, { cls: "ghost" });
    const showPass = function () { pw.el.hidden = !(stop.checked || f.needs_password); };
    stop.addEventListener("change", showPass);
    const body = [
      h("div", { class: "stack" },
        h("label", { class: "check", for: "ts-how-pause" }, pause, h("span", null, h("strong", null, "Disconnect for now. "), name + " stays a member of " + (f.tailnet || "the network") + "; Reconnect needs no key.")),
        h("label", { class: "check", for: "ts-how-leave" }, leave, h("span", null, h("strong", null, "Leave the network. "), name + " is removed from it; joining again needs a new auth key.")),
        h("label", { class: "check", for: "ts-stop" }, stop, h("span", null, "Also turn off the Tailscale service, so it does not start with the Spark"))),
      f.ssh_access ? callout("info", h("p", null, "The SSH key " + f.ssh_key_name + " is removed from " + name + " first, whichever you choose.")) : null,
      pw.el, msg];
    const d = openDialog({ title: "Disconnect " + name + " from Tailscale?", sub: f.dns_name ? String(f.dns_name) : null, body: body, foot: [cancel, go2] });
    showPass();
    focusLater(cancel);
    go2.addEventListener("click", async function () {
      if (locked(go2)) return;
      if (!pw.el.hidden && !pw.input.value) { msg.textContent = "Enter the password."; pw.input.focus(); return; }
      const secret = pw.el.hidden ? "" : pw.input.value;
      pw.input.value = "";
      lock(go2, true); msg.textContent = "";
      try {
        const r = await gwCall("/gateway/tailscale/down", { logout: leave.checked, stop: stop.checked, password: secret }, 330000);
        d.close();
        tsDone(r, (leave.checked ? name + " left the Tailscale network." : name + " is disconnected from Tailscale.") + (r && (r.done || []).indexOf("ssh-key-removed") >= 0 ? " The SSH key was removed." : ""));
      } catch (err) { msg.textContent = gwErr(err); lock(go2, false); }
    });
    return d;
  }
