  // ============================================================ start
  function reportBug(e) {
    try {
      if (window.console && console.error) console.error(e);
      notify("error", "Something went wrong in this page: " + errText(e) + " Use Refresh to load the data again.");
    } catch (_) { /* nothing more to do */ }
  }
  function init() {
    loadPrefs();
    applyTheme();
    for (const pair of [["app", "app"], ["auth", "auth"], ["authForm", "auth-form"], ["authToken", "auth-token"], ["authSubmit", "auth-submit"],
      ["authMsg", "auth-msg"], ["authNote", "auth-note"], ["nav", "nav"], ["sideFoot", "side-foot"], ["btnSide", "btn-side"], ["crumbs", "crumbs"],
      ["topRight", "top-right"], ["work", "work"], ["main", "main"], ["views", "views"], ["inspector", "inspector"],
      ["liveStatus", "live-status"], ["liveAlert", "live-alert"], ["connect", "connect"], ["connectBody", "connect-body"], ["connectSub", "connect-sub"],
      ["connectFoot", "connect-foot"]]) {
      els[pair[0]] = document.getElementById(pair[1]);
    }
    initTips();
    buildChrome();
    els.authForm.addEventListener("submit", submitAuth);
    window.addEventListener("hashchange", function () {
      if (state.mode === "gateway") {
        // a launcher link opened in a tab that already shows this page: use its one-time code, then carry on
        if (/^#(launch|signin)=/.test(location.hash)) { gwUseLaunch().then(function (used) { if (used) gwApply(); else { try { history.replaceState(null, "", hashFor(state.view, state.arg)); } catch (_) { /* file: origins */ } } }); return; }
        routeFromHash(false);
        return;
      }
      // A launcher link opened in a tab that already shows this page: the token never stays in the address bar.
      const launch = takeLaunchToken();
      if (launch) {
        if (state.token) { try { history.replaceState(null, "", hashFor(state.view, state.arg)); } catch (_) { /* file: origins */ } return; }
        showAuth("", false);
        els.authToken.value = launch;
        submitAuth({ preventDefault: function () {} });
        return;
      }
      routeFromHash(false);
    });
    document.addEventListener("keydown", onGlobalKey);
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) { clearTimeout(systemTimer); clearTimeout(jobTimer); jobTimer = null; clearTimeout(gw.timer); viewHook("onHidden"); }
      else {
        if (gw.on) gwRefresh();
        if (state.token) { if (prefs.refresh) refreshSystem(); viewHook("onVisible"); }
      }
    });
    window.addEventListener("resize", function () { markScrollables(); syncScrim(); viewHook("onResize"); });
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: light)");
      const onScheme = function () { if (prefs.theme === "system") applyTheme(); };
      if (mq.addEventListener) mq.addEventListener("change", onScheme); else if (mq.addListener) mq.addListener(onScheme);
    }
    window.addEventListener("error", function (ev) { reportBug(ev.error || ev.message); });
    window.addEventListener("unhandledrejection", function (ev) { if (!isAuth(ev.reason)) reportBug(ev.reason); });
    // Served by the local gateway? Then it owns sign-in and no token is ever typed or stored here.
    gwBoot().then(function (viaGateway) { if (!viaGateway) startWithToken(); }, function () { startWithToken(); });
  }
  // Direct sign-in with the API token, for a page served by the Spark's own API (no gateway in between).
  function startWithToken() {
    const launch = takeLaunchToken();
    if (launch) {
      // Opened with a sign-in link: sign in exactly as if the token had been typed.
      showAuth("", false);
      els.authToken.value = launch;
      submitAuth({ preventDefault: function () {} });
      return;
    }
    const saved = storedToken();
    if (saved) { state.token = saved; enterApp(null); }
    else showAuth("", false);
  }
  // A direct link of the form  http://localhost:8700/#signin=<token>  (the older launcher made these).
  // The fragment never reaches the server or its logs; it is removed from the address bar before
  // anything else happens. The gateway does not use it: its links carry a one-time code instead.
  function takeLaunchToken() {
    const m = /^#signin=([^&]*)$/.exec(location.hash);
    if (!m) return "";
    try { history.replaceState(null, "", location.pathname + location.search); } catch (_) { /* file: origins */ }
    try { return decodeURIComponent(m[1]).trim(); } catch (_) { return ""; }
  }
  init();
