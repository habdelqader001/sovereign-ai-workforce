  // ============================================================ Cookbooks & prompt profiles
  // What the system knows about how to talk to each model, where it learned it, and whether a live
  // test confirmed it. A draft profile is never presented as correct: it says so on the page.
  VIEWS.cookbook = {
    build: function (root) {
      const U = ui.cook = { tab: "overview", model: null, rail: rowKeys(h("div", { class: "card rail" })), head: h("div", { class: "stack g3" }), tabsHost: h("div"),
        panel: h("div", { class: "tabpanel stack g4", role: "tabpanel", id: "cook-panel", tabindex: "-1" }) };
      put(root,
        pageHead({ title: "Cookbooks & profiles", info: "For each model: the documentation it was read from, the prompt profile built from it, and the live tests that confirmed or corrected it. Prompts are compiled from the profile, never from a generic template." }),
        h("div", { class: "split" }, h("nav", { "aria-label": "Models" }, U.rail), h("div", { class: "stack g4", style: "min-width:0" }, U.head, U.tabsHost, U.panel)));
    },
    enter: function (arg) {
      const U = ui.cook;
      if (arg && arg !== U.model) { U.model = arg; state.cook = null; }
      renderCookRail();
      loadCookbook();
    },
    reload: function () { state.modelsAt = 0; state.cook = null; loadCookbook(); },
    crumbs: function () { const U = ui.cook; return U && U.model ? [shortModel(U.model)] : []; },
    onProfiles: function () { renderCookRail(); }
  };
  function freshCook(model) {
    return { model: model, sources: null, sourcesError: null, report: null,
      profile: null, profileError: null, profileMissing: false, versions: [], contentHash: null, toolsAllowed: null, version: null,
      tests: null, testsError: null, prompt: null, promptRole: null, promptError: null,
      diffA: null, diffB: null, diff: null, diffError: null, diffBusy: false };
  }
  function applyProfileResult(C, r) {
    if (r.status === "fulfilled") {
      const v = r.value || {};
      C.profile = v.profile || null;
      C.versions = Array.isArray(v.versions) ? v.versions : [];
      C.contentHash = v.content_hash || null;
      C.toolsAllowed = v.tools_allowed;
      C.profileError = null; C.profileMissing = !C.profile;
    } else if (r.reason && r.reason.status === 404) {
      C.profile = null; C.profileMissing = true; C.profileError = null;
    } else {
      C.profileError = errText(r.reason);
    }
  }
  async function loadCookbook() {
    const U = ui.cook;
    if (!U) return;
    if (!(await fetchModels(15000))) return;
    if (state.view !== "cookbook") return;
    const list = modelList();
    if (!U.model || !modelById(U.model)) {
      const active = state.models ? state.models.active_model : null;
      const next = active && modelById(active) ? active : (list.length ? list[0].model_id : null);
      if (next !== U.model) { U.model = next; state.cook = null; }
      if (U.model) setArg(U.model);
    }
    renderCookRail();
    list.forEach(function (m) { if (m.profile) ensureProfile(m.model_id, m.profile.version); });
    const model = U.model;
    if (!model) {
      state.cook = null;
      swap(U.head, [state.modelsError && !state.models ? errorBox("Could not load the model registry: " + state.modelsError, loadCookbook)
        : h("div", { class: "card" }, emptyState({ icon: "cookbook", title: "No models yet", text: "A cookbook appears once a model is documented.", actions: [btn("Discovery & evaluation", function () { go("discovery"); }, { cls: "sm" })] }))]);
      swap(U.tabsHost, []); swap(U.panel, []);
      return;
    }
    if (!state.cook || state.cook.model !== model) { state.cook = freshCook(model); U.panelKey = null; renderCookbook(); }
    const C = state.cook, seq = ++seqs.cook;
    const res = await Promise.allSettled([
      api("/api/cookbooks?" + qs(model)),
      api("/api/profiles?" + qs(model) + (C.version !== null ? "&version=" + encodeURIComponent(C.version) : "")),
      api("/api/profiles/tests?" + qs(model))
    ]);
    if (seq !== seqs.cook || state.cook !== C || !state.token) return;
    if (res.some(function (r) { return r.status === "rejected" && isAuth(r.reason); })) return;
    if (res[0].status === "fulfilled") {
      const v = res[0].value || {};
      C.sources = Array.isArray(v.sources) ? v.sources : []; C.report = v.report_markdown || null; C.sourcesError = null;
    } else {
      C.sourcesError = errText(res[0].reason);
    }
    applyProfileResult(C, res[1]);
    if (res[2].status === "fulfilled") { C.tests = Array.isArray(res[2].value) ? res[2].value : []; C.testsError = null; }
    else C.testsError = errText(res[2].reason);
    const nums = C.versions.map(function (v) { return v.profile_version; }).filter(isNum).sort(function (a, b) { return a - b; });
    const firstDiff = C.diffA === null && nums.length >= 2;
    if (firstDiff) { C.diffA = nums[nums.length - 2]; C.diffB = nums[nums.length - 1]; }
    renderCookbook();
    if (C.profile) loadPrompt(C.promptRole || defaultRole(C));
    if (firstDiff) loadDiff();
  }
  async function loadProfileVersion() {
    const C = state.cook;
    if (!C) return;
    const seq = ++seqs.cook;
    const res = await Promise.allSettled([api("/api/profiles?" + qs(C.model) + (C.version !== null ? "&version=" + encodeURIComponent(C.version) : ""))]);
    if (seq !== seqs.cook || state.cook !== C || !state.token || (res[0].status === "rejected" && isAuth(res[0].reason))) return;
    applyProfileResult(C, res[0]);
    renderCookbook();
  }
  function renderCookRail() {
    const U = ui.cook;
    if (!U) return;
    const list = modelList();
    if (!list.length) { swap(U.rail, [state.models ? h("p", { class: "card-pad small muted" }, "No models yet.") : skeleton(4)]); return; }
    swap(U.rail, [h("ul", { class: "list" }, list.map(function (m) {
      const on = m.model_id === U.model, v = profileVerdict(m.profile);
      return h("li", { class: "clickable" + (on ? " on" : ""), onclick: function () { if (!on) go("cookbook", m.model_id); } },
        h("span", { class: "grow" },
          h("button", { type: "button", class: "rowbtn trunc", "data-rowbtn": "", id: "cook-m-" + idOf(m.model_id), "aria-current": on ? "true" : null, onclick: function (ev) { ev.stopPropagation(); if (!on) go("cookbook", m.model_id); } }, shortModel(m.model_id)),
          h("span", { class: "row tight" }, st(v.kind, v.label, v.tip), m.profile ? h("span", { class: "list-sub" }, "v" + m.profile.version) : null)),
        m.is_active ? h("span", { class: "list-end", "data-tip": "Production model" }, icon("st-done", "sm")) : null);
    }))]);
  }
  function roleList(C) {
    const rs = C.profile && C.profile.role_settings && typeof C.profile.role_settings === "object" ? Object.keys(C.profile.role_settings) : [];
    return rs.length ? rs : ["planner", "extractor", "executor", "verifier", "writer", "assistant"];
  }
  function defaultRole(C) { const roles = roleList(C); return roles.indexOf("executor") >= 0 ? "executor" : roles[0]; }

  function renderCookbook() {
    const U = ui.cook, C = state.cook;
    if (!U || !C) return;
    const m = modelById(C.model), p = C.profile;
    const head = [];
    const verdict = profileVerdict(m ? m.profile : null);
    const versions = C.versions.slice().sort(function (a, b) { return b.profile_version - a.profile_version; });
    let vsel = null;
    if (p && versions.length) {
      vsel = h("select", { id: "cook-version", "aria-label": "Profile version" }, versions.map(function (v) { return h("option", { value: String(v.profile_version) }, "Version " + v.profile_version + " · " + v.status); }));
      vsel.value = String(p.profile_version);
      vsel.addEventListener("change", function () { C.version = Number(vsel.value); U.panelKey = null; loadProfileVersion(); });
    }
    head.push(h("div", { class: "row between top" },
      h("div", { class: "stack g2" },
        h("div", { class: "row" }, h("h2", { class: "cook-title" }, shortModel(C.model)), p ? badge(statusOf("profile", p.profile_status).kind, "Profile " + statusOf("profile", p.profile_status).label.toLowerCase()) : badge(verdict.kind, verdict.label),
          m && m.is_active ? st("ok", "Production model") : null),
        h("div", { class: "factline" },
          h("span", { class: "mono" }, C.model),
          p ? h("span", null, "Revision ", hashEl(p.model_revision, 10)) : null,
          p ? h("span", null, "Last verified ", p.last_verified_at ? timeEl(p.last_verified_at, true) : "never") : null,
          p ? (C.toolsAllowed ? st("ok", "Agents may use tools", "The profile is validated or approved and tool calling is verified.")
            : st("warn", "Agents may not use tools", "Tools need a validated or approved profile with verified tool calling.")) : null)),
      h("div", { class: "row" }, vsel, m ? btn("Open model", function () { openModel(C.model); }, { cls: "sm ghost", icon: "models" }) : null)));
    if (C.profileError && p) head.push(staleBox("The last refresh failed: " + C.profileError));
    if (p && p.profile_status === "draft") {
      head.push(callout("warn", [h("p", null, h("strong", null, "Draft. "), "Built from documentation only. Agents get no tools with it until Validate profile has passed against the running model.")],
        m ? btn("Open model", function () { openModel(C.model); }, { cls: "sm" }) : null));
    } else if (p && p.profile_status === "quarantined") {
      head.push(callout("bad", h("p", null, h("strong", null, "Quarantined. "), "It cannot be used. See the security notes under Validation.")));
    }
    if (m && m.profile && m.profile.recheck && m.profile.recheck.confirmed === false) {
      head.push(callout("warn", h("p", null, h("strong", null, "The last re-check did not confirm this profile. "), "It stays approved; review the validation tests.")));
    }
    if (p && m && m.profile && isNum(m.profile.version) && p.profile_version !== m.profile.version) {
      head.push(callout("info", h("p", null, "Version " + p.profile_version + " of " + m.profile.version + ": not the latest.")));
    }
    swap(U.head, head);
    if (!p) {
      swap(U.tabsHost, []);
      U.panelKey = null;
      if (C.profileMissing && C.version !== null) { C.version = null; swap(U.panel, [errorBox("That profile version does not exist any more.", loadProfileVersion)]); }
      else if (C.profileMissing) swap(U.panel, [h("div", { class: "card" }, emptyState({ icon: "cookbook", title: "No prompt profile yet",
        text: "Refresh documentation builds a draft from the model's sources.",
        actions: [m ? btn("Open model", function () { openModel(C.model); }, { cls: "sm" }) : null] }))]);
      else swap(U.panel, [C.profileError ? errorBox("Could not load the profile: " + C.profileError, loadCookbook) : h("div", { class: "card" }, skeleton(6))]);
      return;
    }
    const conflicts = Array.isArray(p.conflicts) ? p.conflicts.length : 0, tests = C.tests || [], failed = tests.filter(function (t) { return !t.passed; }).length;
    const tabsKey = [C.sources ? C.sources.length : "-", failed, C.versions.length].join("|");
    if (tabsKey !== U.tabsKey || !U.bar) {
      U.tabsKey = tabsKey;
      keepFocus(function () {
        U.bar = tabBar({ id: "cook", label: "Cookbook sections", value: U.tab, panelId: "cook-panel",
          items: [{ id: "overview", label: "Overview" }, { id: "sources", label: "Sources", count: C.sources ? C.sources.length : undefined }, { id: "prompt", label: "Prompt" },
            { id: "conventions", label: "Conventions" }, { id: "validation", label: "Validation", count: failed || undefined, attn: true }, { id: "versions", label: "Versions", count: C.versions.length > 1 ? C.versions.length : undefined }, { id: "raw", label: "Raw" }],
          onChange: function (id) { U.tab = id; U.panelKey = null; renderCookPanel(); } });
        U.tabsHost.replaceChildren(U.bar);
      });
    }
    U.panelKey = null;
    renderCookPanel();
  }
  function renderCookPanel() {
    const U = ui.cook, C = state.cook;
    if (!U || !C || !C.profile || !U.bar) return;
    U.panel.setAttribute("aria-labelledby", U.bar.tabId(U.tab));
    const out = [];
    if (U.tab === "overview") cookOverview(C, out);
    else if (U.tab === "sources") cookSources(C, out);
    else if (U.tab === "prompt") cookPrompt(C, out);
    else if (U.tab === "conventions") cookConventions(C, out);
    else if (U.tab === "validation") cookValidation(C, out);
    else if (U.tab === "versions") cookVersions(C, out);
    else out.push(h("div", { class: "row between" }, muted("Version " + C.profile.profile_version + ", as stored."), copyBtn(function () { return pretty(C.profile); }, "Profile JSON")), pre(pretty(C.profile), "tall"));
    swap(U.panel, out);
  }

  // ---- overview
  function cookOverview(C, out) {
    const p = C.profile, tpl = p.native_chat_template || {}, tc = p.tool_calling || {}, rz = p.reasoning || {}, so = p.structured_output || {}, cl = p.context_limit || {}, mm = p.multimodal || {}, rt = p.runtime || {};
    // In a draft, "yes" only means the documentation says so. It is shown as documented, never as confirmed.
    const draft = p.profile_status === "draft";
    const claim = function (value) { return draft && value === true ? st("info", "Documented, not verified") : tri(value); };
    const fact = function (title, status, lines, tip) {
      const c = card(h("h2", null, tipped(title, tip)), status);
      c.classList.add("col-6");
      put(c.body, lines);
      return c;
    };
    out.push(h("div", { class: "grid" },
      fact("Chat template", tpl.identifier ? st("ok", "Retrieved") : st("warn", "None retrieved"), tpl.identifier ? kv([
        ["Source", code(tpl.identifier)], ["Family", tpl.format_family ? String(tpl.format_family) : null], ["SHA-256", hashEl(tpl.sha256, 12)],
        tpl.differs_from_base ? ["Note", "Differs from the developer's base template"] : null,
        ["System role", claim(p.supports_system_role)], ["Developer role", claim(p.supports_developer_role)]]) : null,
        "The model's own template, hashed. Prompts are rendered through it by the server; this system never writes template syntax by hand."),
      fact("Tool calling", claim(tc.supported), tc.supported === true ? kv([
        ["Request schema", tc.request_schema], ["Wire format", tc.wire_format], ["Server parser", tc.parser_name || "none"], ["Results returned as", "role " + (tc.tool_result_role || "user")]])
        : muted(tc.supported === false ? "Not supported by this model." : "Agents get no tools until a live test confirms it."),
        "How tools are offered and how the model's tool calls are parsed, as documented and then tested."),
      fact("Structured output", so.preferred ? (so.validated ? st("ok", "Validated") : st("warn", "Not validated")) : st("neutral", "No verified mode"),
        so.preferred ? kv([["Preferred mode", String(so.preferred)], ["Validated", so.validated ? val(so.validated) : "not yet"]]) : null,
        "The schema-constrained mode the server uses when an agent must return JSON."),
      fact("Reasoning", claim(rz.supported), rz.supported === true ? kv([
        ["Default", rz.default_enabled === true ? "on" : rz.default_enabled === false ? "off" : "unknown"], ["Parser", rz.parser_name || "none"], ["Response field", rz.response_field || "unknown"]])
        : (rz.supported === false ? muted("No separate reasoning mode.") : null)),
      fact("Context limit", cl.validated ? st("ok", "Validated") : st("warn", "Not validated"), kv([
        ["Native", isNum(cl.native) ? fint(cl.native) + " tokens" : null], ["Configured", isNum(cl.configured) ? fint(cl.configured) + " tokens" : "not set"],
        ["Validated", isNum(cl.validated) ? fint(cl.validated) + " tokens" + (cl.validated_by ? " (" + cl.validated_by + ")" : "") : "not yet"]])),
      fact("Modalities", Array.isArray(mm.validated) && mm.validated.length ? st("ok", "Validated: " + mm.validated.join(", ")) : st("neutral", "None validated"), kv([
        ["In the template", Array.isArray(mm.template_modalities) ? mm.template_modalities.join(", ") : null],
        ["Served", mm.served_text_only ? "text only" : null],
        ["Stop sequences", Array.isArray(p.stop_sequences) && p.stop_sequences.length ? p.stop_sequences.map(function (s, i) { return [i ? " " : null, code(s)]; }) : "none"],
        ["EOS token ids", Array.isArray(p.eos_token_ids) && p.eos_token_ids.length ? p.eos_token_ids.join(", ") : null]]))));
    const idc = card("Identity");
    idc.classList.add("col-6");
    put(idc.body, kv([
      ["Model revision", hashEl(p.model_revision, 12)], ["Profile", h("span", { class: "row tight" }, "version " + p.profile_version, statusEl("profile", p.profile_status))],
      ["Content hash", hashEl(C.contentHash, 16)],
      ["Backend", String(p.backend) + (p.backend_version ? " " + p.backend_version : " (version not pinned)")],
      ["Architecture", p.architecture], ["Quantization", p.quantization], ["License", p.license], ["Intended role", p.model_role ? human(p.model_role) : null],
      ["Runtime image", rt.image ? h("span", { class: "row tight" }, code(rt.image), rt.image_trust ? statusEl("trust", rt.image_trust) : null) : null],
      ["Recipe", rt.recipe_id ? [code(rt.recipe_id), rt.recipe_status ? " (" + rt.recipe_status + ")" : null] : "no verified recipe"]]));
    const guidance = Array.isArray(p.system_prompt_guidance) ? p.system_prompt_guidance : [];
    const gc = card(h("h2", null, "Generated guidance ", hint("Written by this system from verified facts. Documentation text is never copied into instructions.", "generated guidance")));
    gc.classList.add("col-6");
    put(gc.body, guidance.length ? ul(guidance.map(String), "tight small") : muted("No guidance was generated."),
      p.recommended_system_instruction ? h("div", { class: "stack" }, h("h4", null, "Recommended system instruction"), pre(String(p.recommended_system_instruction))) : null);
    out.push(h("div", { class: "grid" }, idc, gc));
  }

  // ---- sources and provenance
  function cookSources(C, out) {
    const p = C.profile;
    if (!C.sources) { out.push(C.sourcesError ? errorBox("Could not load the sources: " + C.sourcesError, loadCookbook) : h("div", { class: "card" }, skeleton(5))); return; }
    if (C.sourcesError) out.push(staleBox("The last refresh failed: " + C.sourcesError));
    if (!C.sources.length) {
      out.push(h("div", { class: "card" }, emptyState({ icon: "globe", title: "No sources fetched yet", text: "Refresh documentation on the model's page collects them." })));
    } else {
      const changed = C.sources.filter(function (s) { return !!s.changed; }).length, missing = C.sources.filter(function (s) { return s.status === "unavailable"; }).length;
      const byTrust = Object.create(null);
      C.sources.forEach(function (s) { byTrust[s.trust] = (byTrust[s.trust] || 0) + 1; });
      out.push(h("div", { class: "row between" },
        h("div", { class: "factline" }, h("span", null, plural(C.sources.length, "source")),
          Object.keys(byTrust).map(function (t) { return h("span", null, statusEl("trust", t), " " + byTrust[t]); }),
          changed ? st("warn", changed + " changed since the previous fetch") : h("span", null, "none changed since the previous fetch"),
          missing ? st("bad", missing + " unavailable") : null),
        h("span", { class: "toolbar-note" }, "Addresses are shown as text. This page never contacts them.")));
      out.push(table({ caption: "Documentation sources", key: "cook-src",
        cols: [{ label: "Source", head: true, cls: "key" }, { label: "Address and pinned content", cls: "text-wide", tip: "Where it was read from, with the upstream revision and the SHA-256 of what was fetched, so a later change is noticed." },
          { label: "Trust", cls: "nowrap" }, { label: "Status", cls: "nowrap" }, { label: "Checked", cls: "nowrap" }],
        rows: C.sources.map(function (s) {
          const pins = [];
          if (s.source_revision) pins.push(h("span", { class: "row tight" }, h("span", { class: "cell-sub" }, "revision"), hashEl(s.source_revision, 10)));
          if (s.sha256) pins.push(h("span", { class: "row tight" }, h("span", { class: "cell-sub" }, "SHA-256"), hashEl(s.sha256, 10)));
          if (isNum(s.bytes)) pins.push(h("span", { class: "cell-sub num" }, fbytes(s.bytes)));
          return [h("div", { class: "cell-main" }, h("span", { class: "mono small brk" }, String(s.source_key)), h("span", { class: "cell-sub" }, s.kind ? human(s.kind) : "")),
            h("div", { class: "cell-main" }, s.url ? h("span", { class: "copyrow" }, h("span", { class: "grow mono xs dim" }, s.url), copyBtn(s.url, "Address")) : na(),
              s.note ? h("span", { class: "cell-sub" }, String(s.note)) : null, pins.length ? h("span", { class: "row pinrow" }, pins) : null),
            statusEl("trust", s.trust), h("div", { class: "cell-main" }, statusEl("source", s.status), s.changed ? st("warn", "changed") : null), timeEl(s.fetched_at, true)];
        }) }));
    }
    const prov = p.provenance && typeof p.provenance === "object" ? p.provenance : {}, provRows = [];
    Object.keys(prov).sort().forEach(function (field) {
      const merged = [];
      (Array.isArray(prov[field]) ? prov[field] : []).forEach(function (e) {
        const k = [e.source, e.kind, e.confidence, e.excerpt].join("\u0000");
        const hit = merged.find(function (x) { return x.k === k; });
        if (hit) hit.n += 1; else merged.push({ k: k, e: e, n: 1 });
      });
      merged.forEach(function (x, i) {
        provRows.push([i === 0 ? { content: code(field), rowspan: merged.length } : SKIP, codeOr(x.e.source), x.e.kind ? human(x.e.kind) : null, statusEl("confidence", x.e.confidence),
          [x.e.excerpt ? String(x.e.excerpt) : na(), x.n > 1 ? h("span", { class: "muted" }, " (recorded " + x.n + " times)") : null]]);
      });
    });
    out.push(details("cook-prov-" + idOf(C.model), "Field-level provenance: which source each profile field came from (" + plural(Object.keys(prov).length, "field") + ")", function () {
      return provRows.length ? table({ caption: "Field-level provenance", key: "cook-prov", tall: true, plain: true,
        cols: [{ label: "Field", head: true, cls: "key" }, { label: "Source" }, { label: "Kind" }, { label: "Confidence", cls: "nowrap" }, { label: "Excerpt", cls: "text-wide" }], rows: provRows })
        : muted("None recorded.");
    }));
    if (C.report) out.push(details("cook-report-" + idOf(C.model), "Cookbook report (Markdown source, shown as plain text)", function () { return pre(clip(C.report), "tall"); }));
  }

  // ---- compiled prompt
  async function loadPrompt(role) {
    const C = state.cook;
    if (!C) return;
    const seq = ++seqs.prompt;
    C.promptRole = role; C.promptError = null;
    if (ui.cook && ui.cook.tab === "prompt") renderCookPanel();
    try {
      const r = await api("/api/profiles/prompt?" + qs(C.model) + "&role=" + encodeURIComponent(role));
      if (seq !== seqs.prompt || state.cook !== C) return;
      C.prompt = r;
    } catch (err) {
      if (isAuth(err) || seq !== seqs.prompt || state.cook !== C) return;
      C.promptError = errText(err); C.prompt = null;
    }
    if (ui.cook && ui.cook.tab === "prompt" && state.view === "cookbook") renderCookPanel();
  }
  // The system message is compiled in layers. Each "# Heading" line starts a layer; the text is shown unchanged.
  function promptLayers(text) {
    const layers = [];
    let cur = null;
    String(text).split("\n").forEach(function (line) {
      const m = /^#\s+(.+)$/.exec(line);
      if (m) { cur = { title: m[1], lines: [] }; layers.push(cur); return; }
      if (!cur) { cur = { title: null, lines: [] }; layers.push(cur); }
      cur.lines.push(line);
    });
    return layers.map(function (l) { return { title: l.title, body: l.lines.join("\n").replace(/^\n+|\n+$/g, "") }; }).filter(function (l) { return l.title || l.body; });
  }
  // promptView(r, usedVersion): a compiled request as readable blocks. Shared with the workspace inspector.
  function promptView(r, usedVersion) {
    const out = [];
    out.push(kv([
      ["Role", r.role ? human(r.role) : null],
      ["Compiled from", ["profile version " + r.profile_version, isNum(usedVersion) && usedVersion !== r.profile_version ? " (the run used version " + usedVersion + ")" : " (the version production work uses)"]],
      ["Mode", r.mode ? String(r.mode).replace(/_/g, " ") : null],
      ["Compiler notes", Array.isArray(r.notes) && r.notes.length ? ul(r.notes.map(String), "tight small") : "none"]
    ]));
    (Array.isArray(r.messages) ? r.messages : []).forEach(function (m, i) {
      const text = typeof m.content === "string" ? m.content : pretty(m.content);
      const layers = typeof m.content === "string" && m.role === "system" ? promptLayers(text) : [{ title: null, body: text }];
      out.push(h("div", { class: "prompt-msg" },
        h("div", { class: "prompt-msg-head" }, h("span", { class: "msg-role" }, (i + 1) + " · " + String(m.role)), h("span", { class: "xs muted num" }, fint(text.length) + " characters"), copyBtn(text, "Message text")),
        layers.map(function (l) {
          return h("div", { class: "prompt-layer" }, l.title ? h("div", { class: "prompt-layer-title" }, l.title) : null, h("div", { class: "prompt-text" }, clip(l.body)));
        })));
    });
    out.push(h("div", { class: "stack" }, h("h4", null, "Request parameters"), pre(pretty(r.params || {}))));
    return out;
  }
  function cookPrompt(C, out) {
    const roles = roleList(C), role = C.promptRole || defaultRole(C);
    out.push(h("div", { class: "toolbar" },
      segmented({ label: "Agent role", value: role, options: roles.map(function (r) { return { value: r, label: human(r) }; }), onChange: function (r) { loadPrompt(r); } }),
      h("span", { class: "spacer" }),
      infoPop("How prompts are built", "How prompts are built", function () {
        return [h("p", null, "Every request is compiled in four layers, in this order:"),
          h("ol", { class: "tight small" }, h("li", null, h("strong", null, "Organisation policy. "), "Always first. Cookbooks can never change it."), h("li", null, h("strong", null, "Agent role. "), "What this agent is for and which tools its role permits."),
            h("li", null, h("strong", null, "Model cookbook. "), "Working rules and request settings derived from this model's verified profile."), h("li", null, h("strong", null, "Task. "), "The subtask at hand. Shown here as a placeholder.")),
          h("p", { class: "xs muted" }, "The server renders the result through the model's own chat template. Nothing here is written against a generic template.")];
      })));
    if (C.profile.profile_status === "draft") out.push(callout("warn", h("p", null, h("strong", null, "From a draft. "), "These settings are not yet confirmed by a live test.")));
    if (C.promptError) { out.push(errorBox("Could not compile the prompt: " + C.promptError, function () { loadPrompt(role); })); return; }
    if (!C.prompt || C.prompt.role !== role) { out.push(h("div", { class: "card" }, skeleton(6))); return; }
    const r = C.prompt;
    if (isNum(r.profile_version) && r.profile_version !== C.profile.profile_version) {
      out.push(callout("info", h("p", null, "Prompts are compiled from the version production work uses (version " + r.profile_version + "), not from version " + C.profile.profile_version + " that is displayed here.")));
    }
    const c = card(h("h2", null, "Compiled request · " + human(role)));
    put(c.body, promptView(r, null));
    out.push(c);
  }

  // ---- conventions
  function cookConventions(C, out) {
    const p = C.profile, ms = p.message_schema || {}, tc = p.tool_calling || {}, rz = p.reasoning || {}, sm = p.sampling || {}, rt = p.runtime || {}, key = idOf(C.model);
    const tcCard = card("Tool calling", tri(tc.supported));
    put(tcCard.body, kv([["Request schema", tc.request_schema], ["Wire format", tc.wire_format], ["Server parser", tc.parser_name],
      ["Server flags", Array.isArray(tc.server_flags) && tc.server_flags.length ? code(tc.server_flags.join(" ")) : null], ["Tool result role", tc.tool_result_role]]),
      tc.example_request ? details("cook-tcreq-" + key, "Example request", function () { return pre(pretty(tc.example_request)); }) : null,
      tc.example_response ? details("cook-tcres-" + key, "Example response (measured)", function () { return pre(pretty(tc.example_response)); }) : null);
    out.push(tcCard);

    const msCard = card("Message format rules");
    put(msCard.body, Object.keys(ms).length ? kvObject(ms, "wide") : muted("None recorded."));
    out.push(msCard);

    const toggles = rz.toggle_and_kwargs && typeof rz.toggle_and_kwargs === "object" ? rz.toggle_and_kwargs : {}, tnames = Object.keys(toggles);
    const rzCard = card("Reasoning controls", tri(rz.supported));
    rzCard.body.className = tnames.length ? "card-body flush" : "card-body";
    put(rzCard.body, tnames.length
      ? table({ caption: "Reasoning controls", key: "cook-rz", bare: true, plain: true,
          cols: [{ label: "Control", head: true }, { label: "Type" }, { label: "Values" }, { label: "Sent through" }, { label: "Documented in", cls: "text" }],
          rows: tnames.map(function (n) { const t = toggles[n] || {}; return [code(n), val(t.type), val(t.values), val(t.via), val(t.documented_in)]; }) })
      : muted("None verified."),
      Array.isArray(rz.notes) && rz.notes.length ? h("div", { class: "card-pad" }, ul(rz.notes.map(String), "tight small")) : null);
    out.push(rzCard);

    const modes = sm.modes && typeof sm.modes === "object" ? sm.modes : {}, mnames = Object.keys(modes), params = [];
    mnames.forEach(function (n) { Object.keys(modes[n] || {}).forEach(function (k) { if (params.indexOf(k) < 0) params.push(k); }); });
    const smCard = card("Sampling");
    put(smCard.body, kv([["Defaults", val(sm.defaults && Object.keys(sm.defaults).length ? sm.defaults : null)], ["Ranges", val(sm.ranges && Object.keys(sm.ranges).length ? sm.ranges : null)]]),
      mnames.length
        ? table({ caption: "Sampling modes", key: "cook-sm", plain: true, cols: [{ label: "Mode", head: true }].concat(params.map(function (k) { return { label: k, cls: "num" }; })),
            rows: mnames.map(function (n) { return [human(n)].concat(params.map(function (k) { const v = (modes[n] || {})[k]; return v === undefined || v === null ? null : String(v); })); }) })
        : muted("None found: server defaults apply."));
    out.push(smCard);

    const roles = p.role_settings && typeof p.role_settings === "object" ? p.role_settings : {}, roleNames = Object.keys(roles);
    const taskText = p.recommended_task_instructions && typeof p.recommended_task_instructions === "object" ? p.recommended_task_instructions : {};
    const rc = card("Per-role settings");
    rc.body.className = roleNames.length ? "card-body flush" : "card-body";
    put(rc.body, roleNames.length
      ? table({ caption: "Per-role settings", key: "cook-roles", bare: true, plain: true,
          cols: [{ label: "Role", head: true }, { label: "Thinking" }, { label: "Reasoning effort" }, { label: "Sampling mode" }, { label: "Max tokens", cls: "num" }, { label: "Task instruction", cls: "text" }],
          rows: roleNames.map(function (r) {
            const s = roles[r] || {};
            return [human(r), s.thinking ? st("info", "On") : st("neutral", "Off"), s.reasoning_effort ? String(s.reasoning_effort) : null,
              s.sampling_mode ? String(s.sampling_mode).replace(/_/g, " ") : null, fint(s.max_tokens), own(taskText, r) ? String(taskText[r]) : null];
          }) })
      : muted("None recorded."));
    out.push(rc);

    out.push(details("cook-rt-" + key, "Runtime and recipe the profile was derived for", function () {
      const lim = Array.isArray(rt.limitations) ? rt.limitations : [];
      return [kv([["Source", codeOr(rt.source)], ["Image", codeOr(rt.image)], ["Image digest", rt.image_digest ? hashEl(rt.image_digest, 16) : null], ["Image trust", rt.image_trust ? statusEl("trust", rt.image_trust) : null],
        ["Served model name", codeOr(rt.served_model_name)], ["Recipe", codeOr(rt.recipe_id)], ["Recipe status", rt.recipe_status], ["Recipes commit", rt.recipes_commit ? hashEl(rt.recipes_commit, 12) : null],
        ["Revision validated by the recipe", rt.recipe_validated_model_revision ? hashEl(rt.recipe_validated_model_revision, 12) : null], ["Draft model", codeOr(rt.draft_model)]]),
        h("h4", null, "Recipe limitations"), lim.length ? ul(lim.map(String), "tight small") : muted("None recorded."),
        h("h4", null, "Server flags from the recipe"), pre(pretty(rt.serve_flags || {})),
        h("h4", null, "Server flags in the model card"), pre(pretty(rt.model_card_flags || {}))];
    }));
  }

  // ---- validation
  function securityNote(text) {
    const s = String(text), m = /^\[(high|medium|low)\]\s*/i.exec(s);
    if (m) return [statusEl("severity", m[1].toLowerCase()), " ", h("span", { class: "small brk" }, s.slice(m[0].length))];
    if (/^QUARANTINED:/.test(s)) return [st("serious", "Quarantined"), " ", h("span", { class: "small brk" }, s.slice(12).trim())];
    return [st("info", "Note"), " ", h("span", { class: "small brk" }, s)];
  }
  function cookValidation(C, out) {
    const p = C.profile;
    const tc = card("Validation tests");
    if (!C.tests) put(tc.body, C.testsError ? errorBox("Could not load the validation tests: " + C.testsError, loadCookbook) : skeleton(4));
    else if (!C.tests.length) {
      put(tc.body, emptyState({ inline: true, title: "No validation tests have run", text: "Validate profile, on the model's page, runs them." }));
    } else {
      if (C.testsError) put(tc.body, staleBox("The last refresh failed: " + C.testsError));
      const passed = C.tests.filter(function (t) { return !!t.passed; }).length;
      tc.querySelector(".card-head").appendChild(h("span", { class: "row tight" }, st("ok", passed + " passed"), C.tests.length - passed ? st("bad", (C.tests.length - passed) + " failed") : null));
      tc.body.className = "card-body flush";
      put(tc.body, table({ caption: "Validation tests", key: "cook-tests", tall: true, bare: true, plain: true,
        cols: [{ label: "Test", head: true }, { label: "Result", cls: "nowrap" }, { label: "Score", cls: "num" }, { label: "Profile", cls: "num" }, { label: "Runtime" }, { label: "When", cls: "nowrap" }, { label: "Details" }],
        rows: C.tests.map(function (t) {
          const det = t.details && typeof t.details === "object" ? t.details : null;
          const after = det && isNum(det.resulting_profile_version) && det.resulting_profile_version !== t.profile_version ? " → " + det.resulting_profile_version : "";
          return [code(t.test_name), t.passed ? st("ok", "Pass") : st("bad", "Fail"), fnum(t.score, 3), "v" + String(t.profile_version) + after,
            t.runtime_version ? h("span", { class: "xs mono" }, String(t.runtime_version)) : null, timeEl(t.ts, true),
            details("cook-test-" + idOf(t.id), "Show", function () {
              return [h("h4", null, "Result details"), pre(pretty(t.details)),
                t.request ? [h("h4", null, "Request (stored without reasoning text)"), pre(pretty(t.request))] : null,
                t.response ? [h("h4", null, "Response"), pre(pretty(t.response))] : null];
            })];
        }) }),
        null);
    }
    out.push(tc);

    const conflicts = Array.isArray(p.conflicts) ? p.conflicts : [];
    const cc = card(h("h2", null, "Conflicts between sources ", hint("Where two sources disagree, the system records both values, picks one by its trust rules and marks whether a live test still has to settle it.", "conflicts")),
      conflicts.length ? h("span", { class: "count" }, String(conflicts.length)) : null);
    cc.body.className = conflicts.length ? "card-body flush" : "card-body";
    put(cc.body, conflicts.length
      ? table({ caption: "Conflicts between sources", key: "cook-conf", bare: true, plain: true,
          cols: [{ label: "Field", head: true, cls: "key" }, { label: "Values by source", cls: "text" }, { label: "Resolution", cls: "text-wide" }, { label: "Chosen" }, { label: "Live test" }],
          rows: conflicts.map(function (c) {
            return [code(c.field),
              ul((Array.isArray(c.values) ? c.values : []).map(function (v) { return [code(v.source), ": ", h("span", { class: "mono xs" }, compact(v.value, 120))]; }), "tight small"),
              c.resolution ? String(c.resolution) : null, h("span", { class: "mono xs" }, compact(c.chosen, 120)),
              c.resolved_by_test ? h("div", { class: "stack" }, st("ok", "Confirmed"), h("span", { class: "xs muted" }, String(c.resolved_by_test)))
                : c.needs_live_test ? st("warn", "Needs a live test") : st("neutral", "Not needed")];
          }) })
      : muted("None detected."));
    out.push(cc);

    const notes = Array.isArray(p.security_notes) ? p.security_notes : [];
    const sc = card(h("h2", null, "Security notes ", hint("Findings from scanning the fetched documentation, for example commands that ask for elevated privileges or remote code. They are notes for a reviewer; nothing in the documentation is executed.", "security notes")),
      notes.length ? h("span", { class: "count" }, String(notes.length)) : null);
    put(sc.body, notes.length ? h("ul", { class: "plain stack g2" }, notes.map(function (n) { return h("li", null, securityNote(n)); })) : muted("None recorded."));
    out.push(sc);
  }

  // ---- versions and diff
  function diffVal(v) { return v === null || v === undefined ? h("span", { class: "muted" }, "(not present)") : h("span", { class: "mono xs brk" }, compact(v, 600)); }
  async function loadDiff() {
    const C = state.cook;
    if (!C || C.diffA === null || C.diffB === null) return;
    const redraw = function () { if (ui.cook && ui.cook.tab === "versions" && state.view === "cookbook") renderCookPanel(); };
    if (C.diffA === C.diffB) { C.diff = { from: C.diffA, to: C.diffB, changes: [], same: true }; C.diffError = null; C.diffBusy = false; redraw(); return; }
    const seq = ++seqs.diff;
    C.diffBusy = true; C.diffError = null;
    redraw();
    try {
      const d = (await api("/api/profiles/diff?" + qs(C.model) + "&a=" + encodeURIComponent(C.diffA) + "&b=" + encodeURIComponent(C.diffB))) || {};
      if (seq !== seqs.diff || state.cook !== C) return;
      C.diff = { from: d.from, to: d.to, changes: Array.isArray(d.changes) ? d.changes : [] };
    } catch (err) {
      if (isAuth(err) || seq !== seqs.diff || state.cook !== C) return;
      C.diffError = errText(err); C.diff = null;
    }
    C.diffBusy = false;
    redraw();
  }
  function cookVersions(C, out) {
    const versions = C.versions.slice().sort(function (a, b) { return b.profile_version - a.profile_version; });
    const vc = card("Profile versions");
    vc.body.className = "card-body flush";
    put(vc.body, table({ caption: "Prompt profile versions", key: "cook-pv", bare: true, plain: true,
      cols: [{ label: "Version", head: true, cls: "nowrap" }, { label: "Status", cls: "nowrap" }, { label: "SHA-256" }, { label: "Created", cls: "nowrap" }, { label: "Validated", cls: "nowrap" }, { label: "Approved" }],
      rows: versions.map(function (v) {
        const on = v.profile_version === C.profile.profile_version;
        return { selected: on, cells: [linkBtn("cook-v-" + v.profile_version, "Version " + v.profile_version, function () { C.version = v.profile_version; ui.cook.panelKey = null; loadProfileVersion(); }, { class: "linkbtn quiet", "aria-current": on ? "true" : null }),
          statusEl("profile", v.status), hashEl(v.profile_sha256, 12), timeEl(v.created_at, true), v.validated_at ? timeEl(v.validated_at, true) : null,
          v.approved_by ? h("div", { class: "cell-main" }, h("span", null, String(v.approved_by)), h("span", { class: "cell-sub" }, timeEl(v.approved_at, true))) : null] };
      }) }));
    out.push(vc);
    const nums = C.versions.map(function (v) { return v.profile_version; }).filter(isNum).sort(function (a, b) { return a - b; });
    const dc = card("Compare versions");
    if (nums.length < 2) { put(dc.body, muted("Only one version exists.")); out.push(dc); return; }
    const mk = function (id, value, label) {
      const s = h("select", { id: id, "aria-label": label }, nums.map(function (v) { return h("option", { value: String(v) }, "Version " + v); }));
      s.value = String(value === null ? nums[nums.length - 1] : value);
      return s;
    };
    const a = mk("diff-a", C.diffA, "Compare from version"), b = mk("diff-b", C.diffB, "Compare to version");
    const form = h("form", { class: "row", novalidate: true }, a, icon("arrow-right", "muted"), b, h("button", { type: "submit", class: "btn sm", id: "diff-go" }, "Compare"));
    form.addEventListener("submit", function (ev) { ev.preventDefault(); C.diffA = Number(a.value); C.diffB = Number(b.value); loadDiff(); });
    put(dc.body, form);
    if (C.diffBusy) put(dc.body, loading("Comparing…"));
    else if (C.diffError) put(dc.body, errorBox("Could not compare the versions: " + C.diffError, loadDiff));
    else if (C.diff) {
      const d = C.diff;
      if (d.same) put(dc.body, muted("Choose two different versions."));
      else if (!d.changes.length) put(dc.body, muted("No differences. Sources and provenance are not compared."));
      else {
        put(dc.body, h("p", { class: "small muted" }, tipped(plural(d.changes.length, "field") + (d.changes.length === 1 ? " differs" : " differ"), "Values are shown as JSON. Sources and provenance are not part of the comparison.")),
          table({ caption: "Differences between version " + d.from + " and version " + d.to, key: "cook-diff", plain: true,
            cols: [{ label: "Field", head: true, cls: "key" }, { label: "Version " + d.from, cls: "text" }, { label: "Version " + d.to, cls: "text" }],
            rows: d.changes.map(function (c) { return [code(c.field), h("span", { class: "diff-del" }, diffVal(c.from)), h("span", { class: "diff-add" }, diffVal(c.to))]; }) }));
      }
    }
    out.push(dc);
  }
