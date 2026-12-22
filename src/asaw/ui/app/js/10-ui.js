  // ============================================================ placement of floating layers
  // Positions a fixed element next to an anchor, flips it when there is no room and keeps it on screen.
  function place(el, anchor, prefer) {
    const a = anchor.getBoundingClientRect(), vw = window.innerWidth, vh = window.innerHeight, m = 8, gap = 6;
    const w = el.offsetWidth, ht = el.offsetHeight;
    let side = prefer || "top";
    let top, left;
    if (side === "right") {
      left = a.right + gap; top = a.top + a.height / 2 - ht / 2;
      if (left + w > vw - m) side = "top";
    }
    if (side !== "right") {
      const start = side.indexOf("start") >= 0, end = side.indexOf("end") >= 0;
      let below = side.indexOf("bottom") === 0;
      if (below && a.bottom + gap + ht > vh - m && a.top - gap - ht >= m) below = false;
      else if (!below && a.top - gap - ht < m) below = true;
      top = below ? a.bottom + gap : a.top - gap - ht;
      left = start ? a.left : end ? a.right - w : a.left + a.width / 2 - w / 2;
    }
    left = Math.max(m, Math.min(left, vw - w - m));
    top = Math.max(m, Math.min(top, vh - ht - m));
    el.style.left = Math.round(left) + "px";
    el.style.top = Math.round(top) + "px";
  }

  // A modal dialog is drawn above everything else on the page and makes the rest of the page inert.
  // A tooltip, a menu or a message that belongs to a dialog therefore has to live inside it.
  function layerHost(anchor) {
    return (anchor && anchor.closest ? anchor.closest("dialog[open]") : null) || document.body;
  }
  function topDialog(except) {
    const open = Array.prototype.filter.call(document.querySelectorAll("dialog[open]"), function (d) { return d !== except; });
    return open.length ? open[open.length - 1] : null;
  }
  // Called before a dialog is removed: whatever was moved into it goes back to the page.
  function releaseLayers(dlg) {
    if (openPop && dlg.contains(openPop.el)) closePopover(false);
    if (tips.el && dlg.contains(tips.el)) { hideTip(); document.body.appendChild(tips.el); }
    const toasts = document.getElementById("toasts");
    if (toasts && dlg.contains(toasts)) (topDialog(dlg) || document.body).appendChild(toasts);
  }
  function closeDialogs() {
    document.querySelectorAll("dialog[open]:not(.tour)").forEach(function (d) { d.close(); });      // the guided tour moves between pages itself
  }
  // A click on the backdrop closes a dialog. The press has to start there as well: a text selection
  // dragged out of a field ends on the backdrop, and that must not discard what was typed.
  function closeOnBackdrop(dlg, close) {
    let pressedOutside = false;
    const outside = function (ev) {
      if (ev.target !== dlg) return false;
      const r = dlg.getBoundingClientRect();
      return ev.clientX < r.left || ev.clientX > r.right || ev.clientY < r.top || ev.clientY > r.bottom;
    };
    dlg.addEventListener("pointerdown", function (ev) { pressedOutside = outside(ev); });
    dlg.addEventListener("click", function (ev) { const hit = pressedOutside && outside(ev); pressedOutside = false; if (hit) close(); });
  }

  // ============================================================ tooltips
  // Any element with data-tip gets a tooltip on pointer hover (after a short delay) and on keyboard
  // focus. Escape dismisses it. Tooltips only ever hold supplementary text: warnings, blocked
  // states and action labels are always on the page itself.
  const tips = { el: null, anchor: null, timer: null, pinned: false };
  function tipTarget(node) {
    return node && node.closest ? node.closest("[data-tip]") : null;
  }
  function showTip(anchor, pinned) {
    clearTimeout(tips.timer);
    if (!anchor.isConnected) return;
    const text = anchor.getAttribute("data-tip");
    if (!text) return;
    if (anchor.hasAttribute("data-tip-min") && !els.app.classList.contains("side-min")) return;      // the label is already on screen
    const title = anchor.getAttribute("data-tip-title"), kbd = anchor.getAttribute("data-tip-kbd");
    const tipEl = tips.el;
    tipEl.replaceChildren();
    if (title) tipEl.appendChild(h("strong", null, title));
    tipEl.appendChild(document.createTextNode(text));
    if (kbd) tipEl.appendChild(h("span", { class: "kbd" }, kbd));
    const host = layerHost(anchor);
    if (tipEl.parentNode !== host) host.appendChild(tipEl);
    tipEl.hidden = false;
    place(tipEl, anchor, anchor.getAttribute("data-tip-side") || "top");
    if (tips.anchor && tips.anchor !== anchor) tips.anchor.removeAttribute("aria-describedby");
    tips.anchor = anchor; tips.pinned = !!pinned;
    // the accessible name of an icon button is its label already; describe only when the tip adds something
    if (anchor.getAttribute("aria-label") !== text) anchor.setAttribute("aria-describedby", "tooltip");
  }
  function hideTip() {
    clearTimeout(tips.timer);
    if (tips.anchor) tips.anchor.removeAttribute("aria-describedby");
    tips.anchor = null; tips.pinned = false;
    if (tips.el) tips.el.hidden = true;
  }
  function initTips() {
    tips.el = document.getElementById("tooltip");
    document.addEventListener("pointerover", function (ev) {
      if (ev.pointerType === "touch") return;
      const t = tipTarget(ev.target);
      if (!t || t === tips.anchor) return;
      clearTimeout(tips.timer);
      tips.timer = setTimeout(function () { showTip(t, false); }, 280);
    });
    document.addEventListener("pointerout", function (ev) {
      const t = tipTarget(ev.target);
      if (!t) return;
      if (ev.relatedTarget && t.contains(ev.relatedTarget)) return;
      clearTimeout(tips.timer);
      if (tips.anchor === t && !tips.pinned) hideTip();
    });
    document.addEventListener("focusin", function (ev) {
      const t = tipTarget(ev.target);
      if (!t) return;
      let viaKeyboard = false;
      try { viaKeyboard = ev.target.matches(":focus-visible"); } catch (_) { viaKeyboard = true; }
      if (viaKeyboard) { clearTimeout(tips.timer); tips.timer = setTimeout(function () { showTip(t, false); }, 120); }
    });
    document.addEventListener("focusout", function (ev) {
      const t = tipTarget(ev.target);
      if (t && tips.anchor === t) hideTip();
      clearTimeout(tips.timer);
    });
    document.addEventListener("pointerdown", function (ev) {
      const t = tipTarget(ev.target);
      // touch has no hover: a tap on a plain (non-control) element with a tip shows it until the next tap
      if (ev.pointerType === "touch" && t && !t.closest("button, a, input, select, textarea")) { if (tips.anchor === t) hideTip(); else showTip(t, true); return; }
      if (!(t && t.classList.contains("hintbtn"))) hideTip();
    }, true);
    document.addEventListener("scroll", function () { if (tips.anchor) hideTip(); }, true);
    window.addEventListener("resize", hideTip);
  }
  // hint(text, about): a small "i" control. Hover or focus shows the explanation; click or tap pins it
  // (for touch screens), Escape or a click elsewhere dismisses it.
  function hint(text, about) {
    const b = h("button", { type: "button", class: "hintbtn", "aria-label": "About " + String(about || "this").toLowerCase(), "data-tip": text }, icon("info"));
    b.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (tips.anchor === b && tips.pinned) hideTip(); else showTip(b, true);
    });
    return b;
  }

  // ============================================================ popovers and menus (interactive, opened by a click)
  let openPop = null;
  function closePopover(returnFocus) {
    const p = openPop;
    if (!p) return;
    openPop = null;
    document.removeEventListener("pointerdown", p.onDown, true);
    document.removeEventListener("keydown", p.onKey, true);
    window.removeEventListener("resize", p.onResize);
    p.el.remove();
    p.anchor.setAttribute("aria-expanded", "false");
    if (returnFocus !== false && p.anchor.isConnected) p.anchor.focus({ preventScroll: true });
    if (p.onClose) p.onClose();
  }
  // openPopover(anchor, build, {side, cls, role, label, focus}) -> element
  function openPopover(anchor, build, o) {
    const opt = o || {};
    if (openPop && openPop.anchor === anchor) { closePopover(); return null; }
    closePopover(false);
    hideTip();
    const el = h("div", { class: "pop" + (opt.cls ? " " + opt.cls : ""), role: opt.role || "dialog", "aria-label": opt.label || null, tabindex: "-1" });
    put(el, build(function () { closePopover(); }));
    layerHost(anchor).appendChild(el);
    place(el, anchor, opt.side || "bottom-start");
    anchor.setAttribute("aria-expanded", "true");
    const p = openPop = { el: el, anchor: anchor, onClose: opt.onClose };
    p.onDown = function (ev) { if (!el.contains(ev.target) && !anchor.contains(ev.target)) closePopover(false); };
    p.onKey = function (ev) {
      if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); closePopover(); }
      else if (ev.key === "Tab") {
        // a menu is left with Tab (its items are reached with the arrow keys); focus goes back to its button
        if (opt.role === "menu") { ev.preventDefault(); closePopover(); return; }
        // keep the tab order inside the popover; leaving it closes it
        const items = focusables(el);
        if (!items.length) { ev.preventDefault(); return; }
        const first = items[0], last = items[items.length - 1];
        if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); closePopover(); }
        else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); closePopover(); }
      }
    };
    p.onResize = function () { closePopover(false); };
    document.addEventListener("pointerdown", p.onDown, true);
    document.addEventListener("keydown", p.onKey, true);
    window.addEventListener("resize", p.onResize);
    const first = opt.focus === false ? null : (el.querySelector("[autofocus]") || focusables(el)[0]);
    (first || el).focus({ preventScroll: true });
    return el;
  }
  function focusables(root) {
    return Array.prototype.filter.call(root.querySelectorAll('button, [href], input, select, textarea, summary, [tabindex]:not([tabindex="-1"])'),
      function (el) { return !el.disabled && el.offsetParent !== null; });
  }
  // openMenu(anchor, items, {side, label}); items: {label, icon, onSelect, danger, checked, disabled, hint} | {sep} | {group}
  function openMenu(anchor, items, o) {
    const opt = o || {};
    return openPopover(anchor, function (close) {
      const box = h("div", { class: "menu" });
      items.forEach(function (it) {
        if (!it) return;
        if (it.sep) { box.appendChild(h("div", { class: "menu-sep", role: "separator" })); return; }
        if (it.group) { box.appendChild(h("div", { class: "menu-label" }, it.group)); return; }
        const radio = it.checked !== undefined;
        const b = h("button", { type: "button", class: "menu-item" + (it.danger ? " danger" : ""), role: radio ? "menuitemradio" : "menuitem",
          "aria-checked": radio ? (it.checked ? "true" : "false") : null, "aria-disabled": it.disabled ? "true" : null, tabindex: "-1", "data-tip": it.tip || null, "data-tip-side": "right" },
          it.icon ? icon(it.icon) : null, h("span", null, it.label), it.hint ? h("span", { class: "menu-hint" }, it.hint) : null, radio ? icon("check", "menu-check") : null);
        b.addEventListener("click", function () { if (it.disabled) return; close(); it.onSelect(); });
        box.appendChild(b);
      });
      box.addEventListener("keydown", function (ev) {
        const list = Array.prototype.slice.call(box.querySelectorAll(".menu-item"));
        const cur = list.indexOf(document.activeElement);
        let next = -1;
        if (ev.key === "ArrowDown") next = (cur + 1) % list.length;
        else if (ev.key === "ArrowUp") next = (cur - 1 + list.length) % list.length;
        else if (ev.key === "Home") next = 0;
        else if (ev.key === "End") next = list.length - 1;
        if (next < 0) return;
        ev.preventDefault();
        list[next].focus();
      });
      return box;
    }, { side: opt.side || "bottom-end", role: "menu", label: opt.label || "Menu" });
  }
  // openHistory(anchor, {label, placeholder, top:[{label, icon, checked, tip, onSelect}], items:[{id, title, at, state, on, mark, onPick, onDelete, keep}], empty}):
  // runs or conversations by day, newest first, with a search when there are many. A row opens its item; the bin at its
  // end deletes it (keep: why it cannot be deleted now).
  function openHistory(anchor, o) {
    return openPopover(anchor, function (close) {
      const list = h("div", { class: "hist-list" });
      const dayOf = function (at) {
        const d = parseTime(at), now = new Date(), mid = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
        return !d ? "Earlier" : d.getTime() >= mid ? "Today" : d.getTime() >= mid - 864e5 ? "Yesterday" : d.getTime() >= mid - 6 * 864e5 ? "This week" : "Earlier";
      };
      const draw = function (q) {
        const out = [];
        let day = null;
        if (!q) (o.top || []).forEach(function (t) {
          out.push(h("button", { type: "button", class: "hist-top", "aria-pressed": t.checked === undefined ? null : t.checked ? "true" : "false", "data-tip": t.tip || null, "data-tip-side": "right", onclick: function () { close(); t.onSelect(); } }, icon(t.icon, "sm"), h("span", { class: "grow" }, t.label), t.checked ? icon("check", "sm") : null));
        });
        const hits = o.items.filter(function (it) { return matches(q, [it.title, it.id]); });
        hits.slice(0, 100).forEach(function (it) {
          const d = dayOf(it.at);
          if (d !== day) { day = d; out.push(h("div", { class: "menu-label" }, d)); }
          out.push(h("div", { class: "hist-row" + (it.on ? " on" : "") },
            h("button", { type: "button", class: "hist-open", "aria-current": it.on ? "true" : null, "data-tip": it.tip || null, "data-tip-side": "right", onclick: function () { close(); it.onPick(); } },
              h("span", { class: "trunc" }, it.title), it.mark || null, it.state || null),
            it.onDelete ? iconBtn("trash", "Delete: " + compact(it.title, 60), function () { if (it.keep) return; close(); it.onDelete(); }, { cls: "sm hist-del", tip: it.keep || "Delete…" }) : null));
          if (it.keep) { const b = out[out.length - 1].querySelector(".hist-del"); if (b) b.setAttribute("aria-disabled", "true"); }
        });
        if (!hits.length) out.push(h("p", { class: "small muted hist-none" }, q ? "Nothing matches." : o.empty || "Nothing yet."));
        list.replaceChildren.apply(list, out);
      };
      draw("");
      list.addEventListener("keydown", function (ev) {
        if (ev.key !== "ArrowDown" && ev.key !== "ArrowUp") return;
        const all = Array.prototype.slice.call(list.querySelectorAll(".hist-top, .hist-open")), row = document.activeElement.closest(".hist-row");
        const at = all.indexOf(row ? row.querySelector(".hist-open") : document.activeElement), next = all[at + (ev.key === "ArrowDown" ? 1 : -1)];
        if (next) { ev.preventDefault(); next.focus(); }
      });
      return [o.items.length > 6 ? h("div", { class: "hist-search" }, searchBox({ id: uid("hist"), label: o.placeholder || "Search", onInput: draw })) : null, list];
    }, { side: o.side || "bottom-start", cls: "hist", label: o.label });
  }
  // A button that opens a menu. getItems() is called on every open, so the entries reflect the current state.
  function menuBtn(buttonEl, getItems, o) {
    buttonEl.setAttribute("aria-haspopup", "menu");
    buttonEl.setAttribute("aria-expanded", "false");
    buttonEl.addEventListener("click", function () { openMenu(buttonEl, getItems(), o); });
    return buttonEl;
  }
  // infoPop(label, build): a quiet button that opens a longer explanation with real content in it.
  function infoPop(label, title, build) {
    const b = h("button", { type: "button", class: "btn ghost sm", "aria-haspopup": "dialog", "aria-expanded": "false" }, icon("info"), label);
    b.addEventListener("click", function () {
      openPopover(b, function () { return h("div", { class: "pop-body" }, title ? h("h3", null, title) : null, build()); }, { label: title || label, side: "bottom-end" });
    });
    return b;
  }

  // ============================================================ dialogs (modal; the browser traps focus and handles Escape)
  // openDialog({title, sub, body, foot, cls, onClose, dismissable}) -> {el, body, foot, close}
  function openDialog(o) {
    closePopover(false);
    hideTip();
    const opener = document.activeElement;
    const titleId = uid("dlg");
    const body = h("div", { class: "dlg-body" });
    const foot = h("div", { class: "dlg-foot" });
    const dlg = h("dialog", { class: "dlg" + (o.cls ? " " + o.cls : ""), "aria-labelledby": titleId });
    const api2 = { el: dlg, body: body, foot: foot, close: function () { if (dlg.open) dlg.close(); } };
    put(dlg,
      h("div", { class: "dlg-head" },
        h("div", { class: "grow" }, h("h2", { id: titleId }, o.title), o.sub ? h("p", null, o.sub) : null),
        iconBtn("x", "Close", api2.close, { cls: "sm", tip: false })),
      put(body, o.body), o.foot === false ? null : put(foot, o.foot));
    dlg.addEventListener("close", function () {
      releaseLayers(dlg);
      dlg.remove();
      if (o.onClose) o.onClose();
      const back = opener && opener.isConnected ? opener : (opener && opener.id ? document.getElementById(opener.id) : null);
      if (back) back.focus({ preventScroll: true });
    });
    if (o.dismissable !== false) closeOnBackdrop(dlg, api2.close);
    document.body.appendChild(dlg);
    dlg.showModal();
    return api2;
  }
  // confirmDialog({title, sub, lines, confirmLabel, danger, run}): run() may be async; its error is shown in the dialog.
  function confirmDialog(o) {
    const msg = h("p", { class: "form-msg", role: "alert" });
    const go = btn(o.confirmLabel, null, { cls: o.danger ? "danger solid" : "primary" });
    const cancel = btn(o.cancelLabel || "Cancel", function () { d.close(); }, { cls: "ghost" });
    const d = openDialog({
      title: o.title, sub: o.sub,
      body: [o.lines && o.lines.length ? effects(o.lines) : null, o.extra || null, msg],
      foot: [cancel, go]
    });
    focusLater(cancel);                  // the safe choice has the focus; confirming takes a deliberate step
    go.addEventListener("click", async function () {
      if (locked(go)) return;
      lock(go, true); msg.textContent = "";
      try { await o.run(); d.close(); }
      catch (err) { if (!isAuth(err)) msg.textContent = errText(err); }
      finally { lock(go, false); }
    });
    return d;
  }
  // effects(lines): what an action will do, one line each. A line may be {text, warn:true}.
  function effects(lines) {
    return h("ul", { class: "effects" }, lines.map(function (l) {
      const warn = l && typeof l === "object" && !(l instanceof Node) && l.warn;
      return h("li", { class: warn ? "warn" : null }, icon(warn ? "st-warn" : "arrow-right", "sm"), h("span", null, warn ? l.text : l));
    }));
  }

  // ============================================================ messages (aria-live toasts)
  // action: {label, onClick}, one step that follows from the message
  function notify(kind, message, ms, action) {
    const k = kind === "error" || kind === "ok" ? kind : "info";
    const host = k === "error" ? els.liveAlert : els.liveStatus;
    const text = String(message);
    const last = host.lastElementChild;
    if (last && last.getAttribute("data-text") === text) return;
    setTimeout(syncToastLayer, 200);
    const row = h("div", { class: "toast t-" + k, "data-text": text },
      icon(k === "error" ? "st-failed" : k === "ok" ? "st-done" : "st-info"),
      h("span", { class: "toast-text" }, h("strong", null, k === "error" ? "Error. " : k === "ok" ? "Done. " : ""), text),
      action ? h("button", { type: "button", class: "btn sm", onclick: function () { row.remove(); action.onClick(); } }, action.label) : null,
      h("button", { type: "button", class: "iconbtn sm", "aria-label": "Dismiss message", onclick: function () { row.remove(); } }, icon("x")));
    host.appendChild(row);
    while (host.childElementCount > 3) host.firstElementChild.remove();
    if (k !== "error") setTimeout(function () { row.remove(); }, ms || 12000);
  }
  function clearNotices() { els.liveAlert.replaceChildren(); els.liveStatus.replaceChildren(); }
  // A message that arrives while a dialog stays open is moved into that dialog: behind it, it would
  // be dimmed, out of reach and not announced. Most messages are sent as a dialog closes, so this
  // runs a moment after the message. A dialog that is still animating open is settled first: while
  // it is transformed, the messages would be placed relative to the dialog instead of the window.
  function syncToastLayer() {
    const region = document.getElementById("toasts"), layer = topDialog() || document.body;
    if (!region || region.parentNode === layer) return;
    if (layer !== document.body) {
      if (!els.liveAlert.childElementCount && !els.liveStatus.childElementCount) return;
      if (layer.getAnimations) layer.getAnimations().forEach(function (a) { try { a.finish(); } catch (_) { /* an animation without an end */ } });
    }
    layer.appendChild(region);
  }

  // ============================================================ tabs and segmented controls
  // tabBar({id, label, items:[{id, label, count, attn}], value, onChange, panelId}) -> element with .select(id)
  function tabBar(o) {
    const bar = h("div", { class: "tabs", role: "tablist", "aria-label": o.label });
    const buttons = {};
    let current = o.value;
    const apply = function () {
      for (const it of o.items) {
        const on = it.id === current;
        buttons[it.id].setAttribute("aria-selected", on ? "true" : "false");
        buttons[it.id].tabIndex = on ? 0 : -1;
      }
    };
    for (const it of o.items) {
      const b = buttons[it.id] = h("button", { type: "button", class: "tab", role: "tab", id: o.id + "-tab-" + it.id, "aria-controls": o.panelId || null },
        it.label, isNum(it.count) && it.count > 0 ? h("span", { class: "count" + (it.attn ? " attn" : "") }, String(it.count)) : null);
      b.addEventListener("click", function () { if (current !== it.id) { current = it.id; apply(); o.onChange(it.id); } });
      bar.appendChild(b);
    }
    bar.addEventListener("keydown", function (ev) {
      const ids = o.items.map(function (t) { return t.id; });
      const cur = ids.indexOf(current);
      let next = -1;
      if (ev.key === "ArrowRight") next = (cur + 1) % ids.length;
      else if (ev.key === "ArrowLeft") next = (cur - 1 + ids.length) % ids.length;
      else if (ev.key === "Home") next = 0;
      else if (ev.key === "End") next = ids.length - 1;
      if (next < 0) return;
      ev.preventDefault();
      current = ids[next]; apply(); buttons[current].focus(); o.onChange(current);
    });
    apply();
    bar.select = function (id) { if (own(buttons, id)) { current = id; apply(); } };
    bar.tabId = function (id) { return o.id + "-tab-" + id; };
    return bar;
  }
  // segmented({label, options:[{value, label, count, tip}], value, onChange}) -> radio group
  function segmented(o) {
    const box = h("div", { class: "seg", role: "radiogroup", "aria-label": o.label });
    let current = o.value;
    const buttons = [];
    const apply = function () {
      buttons.forEach(function (b, i) {
        const on = o.options[i].value === current;
        b.setAttribute("aria-checked", on ? "true" : "false");
        b.tabIndex = on ? 0 : -1;
      });
    };
    o.options.forEach(function (op, i) {
      const b = h("button", { type: "button", role: "radio", "data-tip": op.tip || null }, op.icon ? icon(op.icon, "sm") : null, op.label,
        isNum(op.count) ? h("span", { class: "count" }, String(op.count)) : null);
      b.addEventListener("click", function () { if (current !== op.value) { current = op.value; apply(); o.onChange(op.value); } });
      buttons.push(b);
      box.appendChild(b);
    });
    box.addEventListener("keydown", function (ev) {
      const cur = Math.max(0, o.options.findIndex(function (op) { return op.value === current; }));
      let next = -1;
      if (ev.key === "ArrowRight" || ev.key === "ArrowDown") next = (cur + 1) % buttons.length;
      else if (ev.key === "ArrowLeft" || ev.key === "ArrowUp") next = (cur - 1 + buttons.length) % buttons.length;
      if (next < 0) return;
      ev.preventDefault();
      current = o.options[next].value; apply(); buttons[next].focus(); o.onChange(current);
    });
    apply();
    box.set = function (v) { current = v; apply(); };       // reflect a value that was changed from outside
    return box;
  }
  // searchBox({id, label, placeholder, value, onInput}) -> wrapper with .input
  function searchBox(o) {
    const input = h("input", { type: "search", id: o.id, "aria-label": o.label, placeholder: o.placeholder || o.label, autocomplete: "off", spellcheck: "false", "data-search": "" });
    input.value = o.value || "";
    let timer = null;
    input.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(function () { o.onInput(input.value.trim()); }, 120); });
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && input.value) { ev.preventDefault(); ev.stopPropagation(); input.value = ""; o.onInput(""); }
    });
    const box = h("div", { class: "searchbox" }, icon("search", "sm"), input);
    box.input = input;
    return box;
  }
  function matches(query, parts) {
    if (!query) return true;
    const hay = parts.filter(function (p) { return p !== null && p !== undefined; }).join(" \u0000 ").toLowerCase();
    return query.toLowerCase().split(/\s+/).every(function (word) { return hay.indexOf(word) >= 0; });
  }
  // Up / Down move between the row buttons of a list or table (Home / End jump).
  function rowKeys(container) {
    container.addEventListener("keydown", function (ev) {
      if (ev.key !== "ArrowDown" && ev.key !== "ArrowUp" && ev.key !== "Home" && ev.key !== "End") return;
      const cur = ev.target.closest ? ev.target.closest("[data-rowbtn]") : null;
      if (!cur) return;
      const list = Array.prototype.slice.call(container.querySelectorAll("[data-rowbtn]"));
      const i = list.indexOf(cur);
      const next = ev.key === "Home" ? 0 : ev.key === "End" ? list.length - 1 : ev.key === "ArrowDown" ? Math.min(list.length - 1, i + 1) : Math.max(0, i - 1);
      if (next === i) return;
      ev.preventDefault();
      list[next].focus();
    });
    return container;
  }

  // ============================================================ inspector (opens only when something is selected)
  const insp = { cfg: null, tab: null, body: null, opener: null, bar: null };
  // inspector.open({key, kicker, title, meta, actions, tabs:[{id, label, count, render(host)}], tab, render, wide, onClose, onTab, focus})
  function inspectorOpen(cfg) {
    const sameItem = insp.cfg && insp.cfg.key === cfg.key;
    if (!sameItem) insp.opener = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
    const tabsList = cfg.tabs || null;
    const wanted = cfg.tab || (sameItem ? insp.tab : null);
    insp.tab = tabsList ? (tabsList.some(function (t) { return t.id === wanted; }) ? wanted : tabsList[0].id) : null;
    insp.cfg = cfg;
    const host = els.inspector;
    const scrollTop = sameItem && insp.body ? insp.body.scrollTop : 0;
    const titleId = "insp-title";
    insp.body = h("div", { class: "insp-body", id: "insp-body", role: tabsList ? "tabpanel" : null, tabindex: tabsList ? "0" : null, "data-scroll-key": "insp-" + idOf(cfg.key) });
    insp.bar = tabsList ? tabBar({ id: "insp", label: "Detail sections", items: tabsList, value: insp.tab, panelId: "insp-body",
      onChange: function (id) { insp.tab = id; if (cfg.onTab) cfg.onTab(id); inspectorRender(); insp.body.scrollTop = 0; } }) : null;
    if (insp.bar) insp.body.setAttribute("aria-labelledby", insp.bar.tabId(insp.tab));
    const actions = cfg.actions ? cfg.actions.filter(Boolean) : [];
    // The header is rebuilt on every refresh. Focus that was inside the inspector is given back to
    // the same control (by id), or to the title when that control is gone.
    const active = document.activeElement, hadFocus = !!active && host.contains(active), focusId = hadFocus ? active.id : null;
    // replaceChildren would print the word "null" for a missing part, so the list is filtered first
    host.replaceChildren.apply(host, [
      h("div", { class: "insp-head" },
        h("div", { class: "insp-title" },
          cfg.kicker ? h("span", { class: "insp-kicker" }, cfg.kicker) : null,
          h("h2", { id: titleId, tabindex: "-1" }, cfg.title),
          cfg.meta ? h("div", { class: "insp-meta" }, cfg.meta) : null),
        iconBtn("x", "Close details", function () { inspectorClose(); }, { kbd: "Esc", id: "insp-close" })),
      actions.length ? h("div", { class: "insp-actions" }, actions) : null,
      insp.bar, insp.body].filter(Boolean));
    insp.refocus = hadFocus ? (focusId || titleId) : null;
    host.className = "insp" + (cfg.wide ? " wide" : "");
    host.setAttribute("aria-labelledby", titleId);
    const wasHidden = host.hidden;
    host.hidden = false;
    inspectorRender();
    if (sameItem) insp.body.scrollTop = scrollTop;
    syncScrim();
    if (cfg.focus || (wasHidden && cfg.focus !== false && insp.opener)) focusLater(document.getElementById(titleId));
    else if (insp.refocus) focusLater(document.getElementById(insp.refocus) || document.getElementById(titleId));
    insp.refocus = null;
  }
  function inspectorRender() {
    const cfg = insp.cfg;
    if (!cfg || !insp.body) return;
    if (insp.bar) insp.body.setAttribute("aria-labelledby", insp.bar.tabId(insp.tab));
    const tabCfg = cfg.tabs ? cfg.tabs.find(function (t) { return t.id === insp.tab; }) : null;
    const out = [];
    (tabCfg ? tabCfg.render : cfg.render)(out);
    swap(insp.body, out);
  }
  function inspectorClose(restoreFocus) {
    const cfg = insp.cfg;
    if (!cfg) return;
    insp.cfg = null; insp.body = null; insp.bar = null;
    els.inspector.hidden = true;
    els.inspector.replaceChildren();
    syncScrim();
    const back = insp.opener;
    insp.opener = null;
    if (cfg.onClose) cfg.onClose();
    if (restoreFocus !== false && back) focusLater(back.isConnected ? back : (back.id ? document.getElementById(back.id) : null));
  }
  // On narrow screens the inspector floats above the page; a scrim behind it closes it.
  function syncScrim() {
    const overlay = !els.inspector.hidden && window.matchMedia("(max-width: 68rem)").matches;
    if (overlay && !els.scrim) {
      els.scrim = h("div", { class: "scrim", onclick: function () { inspectorClose(); } });
      els.work.appendChild(els.scrim);
    } else if (!overlay && els.scrim) { els.scrim.remove(); els.scrim = null; }
  }

  // ============================================================ page scaffolding
  // pageHead({title, info, sub, actions}) -> header element
  function pageHead(o) {
    return h("header", { class: "page-head" },
      h("div", { class: "stack", style: "gap:0" },
        h("div", { class: "page-title" }, h("h1", { tabindex: "-1" }, o.title), o.info ? hint(o.info, o.title) : null, o.extra || null),
        o.sub ? h("p", { class: "page-sub" }, o.sub) : null),
      o.actions ? h("div", { class: "page-actions" }, o.actions) : null);
  }
