  // ============================================================ The desktop of a run (computer use)
  // A run may be given a desktop of its own: programs and a browser, thrown away afterwards. Here is what a person has to
  // do with it: give it to a run, watch it, and answer when a step would send or change something on a web site.
  const DESK_TOOLS = ["open_app", "open_page", "see_screen", "click", "type_text", "choose", "press_keys", "scroll", "save_file"];
  function deskFeature() { const f = state.system && state.system.features && state.system.features.desktop; return f && f.enabled ? f : null; }
  function deskSteps(s) { return s ? s.events.filter(function (e) { return e.type === "desktop_step"; }).map(function (e) { return Object.assign({ at: e.ts }, e.payload); }) : []; }
  function deskKeys(a) { return (Array.isArray(a.keys) ? a.keys : []).join(" + "); }
  // One step in the words a person would use.
  function deskSay(p) {
    const a = p.arguments || {}, on = p.on ? "“" + compact(String(p.on), 60) + "”" : a.point ? "a point in the picture" : "";
    switch (p.action) {
      case "open_app": return "Open " + String(a.app || "a program").replace(/_/g, " ") + (a.document ? " with " + a.document : "");
      case "open_page": return "Open " + compact(String(a.url || ""), 90);
      case "see_screen": return a.picture ? "Look at the picture of the screen" : "Look at the screen";
      case "click": return (a.count > 1 ? "Double-click " : a.button === "right" ? "Right-click " : "Click ") + (on || "the screen");
      case "type_text": return "Type “" + compact(String(a.text || ""), 80) + "”" + (on ? " into " + on : "") + (a.enter ? " and press Enter" : "");
      case "choose": return "Choose “" + compact(String(a.entry || ""), 60) + "”" + (on ? " in " + on : "");
      case "press_keys": return "Press " + deskKeys(a);
      case "scroll": return "Scroll " + (a.direction || "down");
      case "save_file": return "Keep the file " + String(a.name || "");
      default: return human(String(p.action || "Step"));
    }
  }

  // ---- giving a run a desktop: one line in the composer
  function deskChoice(onChange) {
    const D = { on: false };
    const f = deskFeature();
    if (!f) return null;
    const known = Array.isArray(f.internal_sites) ? f.internal_sites : [];
    const list = h("datalist", { id: "wsc-desk-known" }, known.map(function (s) { return h("option", { value: s }); }));
    const sites = h("input", { type: "text", id: "wsc-desk-sites", autocomplete: "off", spellcheck: "false", autocapitalize: "off", list: known.length ? "wsc-desk-known" : null, "aria-label": "Web sites the desktop may open", placeholder: "Web sites it may open. Empty: none" });
    D.row = h("div", { class: "wsc-desk", hidden: true }, icon("monitor", "sm"), h("span", null, tipped("Desktop", "The run gets a desktop of its own with a text editor, a spreadsheet, a writer and a browser, thrown away afterwards. It works on copies of your documents and reaches no network, except the sites you name here.\nA step that would send or change something on a site waits for you.")),
      sites, list, iconBtn("x", "Work without a desktop", function () { D.set(false); focusLater(D.toggle); }, { cls: "sm", id: "wsc-desk-off" }));
    D.toggle = iconBtn("monitor", "Give it a desktop", function () { D.set(!D.on); if (D.on) focusLater(sites); }, { id: "wsc-desk", tip: "Give it a desktop: programs and a browser" });
    D.set = function (on) { D.on = on; D.row.hidden = !on; D.toggle.setAttribute("aria-pressed", on ? "true" : "false"); D.toggle.classList.toggle("on", on); if (onChange) onChange(); };
    D.body = function () { return D.on ? { sites: sites.value.split(/[\s,;]+/).filter(Boolean) } : null; };
    D.clear = function () { sites.value = ""; D.set(false); };
    D.set(false);
    return D;
  }

  // ---- pictures of the steps: fetched with the page's own sign-in, kept while the page is open
  const deskPics = new Map();             // "job|n" -> the picture as a data: address, a promise for it, or "" when there is none
  function deskPicture(job, n, alt) {
    const key = job.id + "|" + n, img = h("img", { class: "desk-pic", alt: alt || "", draggable: "false" });
    const show = function (url) { if (url) img.src = url; else img.replaceWith(h("div", { class: "desk-pic none" }, muted("No picture of this step."))); };
    const have = deskPics.get(key);
    if (typeof have === "string") { setTimeout(function () { show(have); }, 0); return img; }
    const get = have || api("/api/jobs/" + encodeURIComponent(job.id) + "/desktop/" + Number(n)).then(function (r) { return /^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(r.picture) ? r.picture : ""; }, function () { return ""; });
    if (!have) {
      deskPics.set(key, get);
      if (deskPics.size > 40) deskPics.delete(deskPics.keys().next().value);
    }
    get.then(function (url) { deskPics.set(key, url); show(url); });
    return img;
  }

  // ---- the Screen tab of a step: the latest picture, and every step behind it
  let deskAt = null;                      // {job, n}: the step a person chose to look at; null follows the run
  function deskScreen(job, s, out) {
    const steps = deskSteps(s);
    if (!steps.length) { out.push(muted(jobActive(job) ? "The desktop starts with the first step that needs it." : "This step did not use its desktop.")); return; }
    const chosen = deskAt && deskAt.job === job.id ? steps.findIndex(function (p) { return p.n === deskAt.n; }) : -1, i = chosen >= 0 ? chosen : steps.length - 1, p = steps[i];
    const to = function (k) { deskAt = k >= steps.length - 1 && jobActive(job) ? null : { job: job.id, n: steps[k].n }; inspectorRender(); };
    out.push(h("figure", { class: "desk" }, deskPicture(job, p.n, "The screen after step " + p.n + ": " + deskSay(p)),
      h("figcaption", { class: "desk-cap" }, iconBtn("chev-right", "Step before", function () { if (i > 0) to(i - 1); }, { cls: "sm flip", id: "desk-prev" }),
        h("span", { class: "grow trunc" }, h("span", { class: "muted num" }, (i + 1) + " of " + steps.length + "  "), deskSay(p)),
        iconBtn("chev-right", "Step after", function () { if (i < steps.length - 1) to(i + 1); }, { cls: "sm", id: "desk-next" }))));
    out.push(h("ol", { class: "plain desk-steps" }, steps.map(function (q, k) {
      return h("li", { class: k === i ? "on" : null }, h("button", { type: "button", class: "rowbtn", id: "desk-s-" + q.n, "aria-current": k === i ? "step" : null, onclick: function () { to(k); } },
        icon(q.ok ? "st-done" : "st-warn", q.ok ? "sm desk-ok" : "sm desk-no"), h("span", { class: "vh" }, q.ok ? "Done: " : "Not done: "), h("span", { class: "grow wrap-any" }, deskSay(q), q.ok ? null : h("span", { class: "xs muted" }, " · " + compact(String(q.why || "not done"), 140))),
        q.decision ? h("span", { class: "xs muted" }, q.decision === "deny" ? "refused" : q.decision === "site" ? "allowed for the site" : "allowed once") : null,
        h("span", { class: "xs muted num desk-s" }, isNum(q.seconds) ? q.seconds.toFixed(1) + " s" : "")));
    })));
    const d = job.result && job.result.desktop;
    if (d && d.used) out.push(details("desk-net", "Connections", function () {
      return [kv([["Reached", d.reached && d.reached.length ? d.reached.join(", ") : "nothing outside the desktop"], ["Refused", d.blocked && d.blocked.length ? d.blocked.join(", ") : "nothing was tried"]])];
    }));
  }

  // ---- the one question: shown where the run is watched, above the composer
  const deskAsk = { job: null, sig: "", q: null };
  async function deskWatch(job, run, host) {
    const works = job && jobActive(job) && job.budgets && job.budgets.desktop;
    if (!works) { deskAsk.sig = ""; deskAsk.q = null; if (host.firstChild) swap(host, []); return; }
    let got;
    try { got = await api("/api/jobs/" + encodeURIComponent(job.id) + "/desktop"); } catch (_) { return; }        // the next round asks again
    const q = got && got.waiting, sig = q ? job.id + "|" + q.step : "";
    if (sig === deskAsk.sig) return;
    deskAsk.sig = sig; deskAsk.q = q;
    swap(host, q ? [deskQuestion(job, q, host)] : []);
  }
  // Where a click by position would land, on the picture.
  function deskMark(q) {
    const p = q.arguments && q.arguments.point;
    if (!Array.isArray(p) || !isNum(p[0]) || !isNum(p[1])) return null;
    const m = h("span", { class: "desk-mark", "aria-hidden": "true" });
    m.style.left = Math.max(0, Math.min(100, p[0] / 10)) + "%"; m.style.top = Math.max(0, Math.min(100, p[1] / 10)) + "%";
    return m;
  }
  function deskQuestion(job, q, host) {
    const direct = state.mode !== "gateway", msg = h("p", { class: "form-msg", role: "alert" });
    const token = direct ? h("input", { type: "password", id: "desk-tok", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: "Approver token", "aria-label": "Approver token" }) : null;
    const send = async function (answer) {
      if (locked(once)) return;
      const tok = token ? token.value.trim() : null;
      if (answer !== "deny" && token && !PRINTABLE.test(tok || "")) { msg.textContent = "Enter the approver token."; token.focus(); return; }
      if (token) token.value = "";
      [once, site, no].forEach(function (b) { lock(b, true); });
      try {
        const path = "/api/jobs/" + encodeURIComponent(job.id) + "/desktop/" + (answer === "deny" ? "refuse" : "allow"), o = { method: "POST", body: { step: q.step, answer: answer } };
        if (answer !== "deny") o.approverToken = tok;
        await api(path, o);
        swap(host, []);
      } catch (err) {
        if (isAuth(err)) return;
        if (err && err.status === 409) { swap(host, []); return; }
        msg.textContent = direct && err && err.status === 403 ? "That approver token was not accepted." : errText(err);
        [once, site, no].forEach(function (b) { lock(b, false); });
      }
    };
    const once = btn("Allow once", function () { send("once"); }, { cls: "sm", icon: "check", id: "desk-once" });
    const site = btn("Allow on this site", function () { send("site"); }, { cls: "sm", icon: "shield", id: "desk-site", tip: "Steps on " + q.site + " are not asked about again in this run.\nPasswords are never filled in." });
    const no = btn("Deny", function () { send("deny"); }, { cls: "sm ghost", id: "desk-no" });
    return h("div", { class: "sa-ask desk-ask", role: "group", "aria-labelledby": "desk-q" },
      q.step > 1 ? h("div", { class: "desk-now" }, deskPicture(job, q.step - 1, "The screen now"), deskMark(q)) : null,
      h("div", { class: "desk-ask-body" }, h("p", { class: "sa-ask-title", id: "desk-q" }, deskSay(q), "?"),
        h("p", { class: "small muted" }, h("strong", null, String(q.site || "")), " · ", String(q.why || "")),
        q.near ? h("p", { class: "small desk-near" }, h("span", { class: "muted" }, "Beside it: "), String(q.near)) : null, token, h("div", { class: "row wrap" }, once, site, no), msg));
  }
