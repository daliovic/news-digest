/*
  News Digest page script (vanilla, no build step). Based on the approved mockup script (docs/mockups/mockup.js).
  Loaded in <head> without defer so the saved theme applies before first paint.
  Theme: no data-theme attribute = follow the system. A saved choice ("light" or "dark")
  sets <html data-theme>. "?theme=dark" or "?theme=light" in the URL forces one (for screenshots).
  Writes (T3.2): feedback buttons, "Mute this source", Undo in Recent feedback and the provider "Test"
  buttons send JSON with the page token in X-ND-Token (the browser adds Origin). The settings forms are plain
  HTML forms and work without this script. The job log comes in T4.1. Pages work without this script for reading.
*/
(function () {
  "use strict";
  var KEY = "nd-theme";
  var root = document.documentElement;

  function saved() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }
  function store(value) {
    try {
      if (value) localStorage.setItem(KEY, value); else localStorage.removeItem(KEY);
    } catch (e) { /* storage blocked: the choice lasts for this page only */ }
  }
  function apply(value) {
    if (value === "light" || value === "dark") root.setAttribute("data-theme", value);
    else root.removeAttribute("data-theme");
  }
  function effective() {
    var t = root.getAttribute("data-theme");
    if (t) return t;
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  var forced = new URLSearchParams(location.search).get("theme");
  apply(forced || saved());

  document.addEventListener("click", function (event) {
    var el = event.target.closest("[data-action]");
    if (!el) return;
    var action = el.getAttribute("data-action");
    if (action === "toggle-theme") {
      var next = effective() === "dark" ? "light" : "dark";
      apply(next);
      store(next);
      syncThemeSelect();
    } else if (action === "open-drawer") {
      document.body.classList.add("drawer-open");
      var close = document.querySelector(".sidebar .close-drawer");
      if (close) close.focus();
    } else if (action === "close-drawer") {
      document.body.classList.remove("drawer-open");
      var menu = document.querySelector(".topbar .menu-btn");
      if (menu) menu.focus();
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && document.body.classList.contains("drawer-open")) {
      document.body.classList.remove("drawer-open");
      return;
    }
    // "/" focuses the search field, unless the user is typing somewhere.
    if (event.key === "/" && !event.ctrlKey && !event.metaKey && !event.altKey) {
      var target = event.target;
      var typing = target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName);
      var search = document.querySelector(".search input");
      if (!typing && search) {
        event.preventDefault();
        search.focus();
      }
    }
  });

  // Settings page: <select data-theme-select> with system | light | dark.
  function syncThemeSelect() {
    var sel = document.querySelector("[data-theme-select]");
    if (sel) sel.value = root.getAttribute("data-theme") || "system";
  }
  document.addEventListener("change", function (event) {
    if (!event.target.matches("[data-theme-select]")) return;
    var value = event.target.value === "system" ? null : event.target.value;
    apply(value);
    store(value);
  });
  document.addEventListener("DOMContentLoaded", syncThemeSelect);

  // ---- writes ---------------------------------------------------------------------------------------
  function token() {
    var meta = document.querySelector('meta[name="nd-token"]');
    return meta ? meta.getAttribute("content") : "";
  }
  function post(path, body) {
    return fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-ND-Token": token() },
      body: JSON.stringify(body || {})
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) throw new Error(data.error || "Request failed (" + res.status + ")");
        return data;
      });
    });
  }
  var toastTimer = null;
  function toast(message, bad) {
    var el = document.querySelector("[data-toast]");
    if (!el) return;
    el.textContent = message;
    el.classList.toggle("bad", !!bad);
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.hidden = true; }, bad ? 6000 : 3000);
  }
  function busy(el, on) {
    el.disabled = on;
    if (on) el.setAttribute("aria-busy", "true"); else el.removeAttribute("aria-busy");
  }
  var KIND_TEXT = { up: "More like this", down: "Less like this", done: "Done" };

  function pressFeedback(button) {
    var group = button.closest(".fb");
    var kind = button.getAttribute("data-kind");
    busy(button, true);
    post("/api/feedback", {
      run_id: group.getAttribute("data-run"),
      item_key: group.getAttribute("data-key"),
      kind: kind
    }).then(function (data) {
      var state = data.state || [];
      group.querySelectorAll("button[data-kind]").forEach(function (b) {
        b.setAttribute("aria-pressed", state.indexOf(b.getAttribute("data-kind")) >= 0 ? "true" : "false");
      });
      var item = group.closest("[data-feedback-item]");
      if (item) item.classList.toggle("is-done", state.indexOf("done") >= 0);
      toast(KIND_TEXT[kind] + (state.indexOf(kind) >= 0 ? ": saved" : ": removed"));
    }).catch(function (err) {
      toast(err.message, true);
    }).then(function () { busy(button, false); });
  }

  function muteSource(button) {
    var source = button.getAttribute("data-mute-source");
    if (!source) return;
    busy(button, true);
    post("/api/prefs/mute", { kind: "source", value: source }).then(function () {
      document.querySelectorAll("[data-mute-source]").forEach(function (b) {
        if (b.getAttribute("data-mute-source").toLowerCase() !== source.toLowerCase()) return;
        b.setAttribute("aria-pressed", "true");
        b.setAttribute("aria-label", source + " is muted");
        b.setAttribute("title", source + " is muted (change in Settings)");
        b.disabled = true;
      });
      button.removeAttribute("aria-busy");
      toast(source + " muted. It is skipped from the next run.");
    }).catch(function (err) {
      busy(button, false);
      toast(err.message, true);
    });
  }

  function undoFeedback(button) {
    busy(button, true);
    post("/api/feedback/" + encodeURIComponent(button.getAttribute("data-undo")) + "/undo").then(function () {
      var row = button.closest("li");
      var list = row ? row.parentNode : null;
      if (row) row.remove();
      var count = document.querySelector("#feedback-h + .count");
      if (count && list) count.textContent = String(list.children.length);
      toast("Feedback undone");
    }).catch(function (err) {
      busy(button, false);
      toast(err.message, true);
    });
  }

  function testProvider(button) {
    var kind = button.getAttribute("data-provider-test");
    var result = document.querySelector('[data-test-result="' + kind + '"]');
    busy(button, true);
    if (result) { result.className = "result muted"; result.textContent = "Testing..."; }
    post("/api/providers/test", { kind: kind }).then(function (data) {
      if (!result) return;
      result.className = "result " + (data.ok ? "valid" : "warn");
      result.textContent = data.message + ". Checked " + data.checked_at + ", no quota used.";
    }).catch(function (err) {
      if (result) { result.className = "result warn"; result.textContent = err.message; }
    }).then(function () { busy(button, false); });
  }

  document.addEventListener("click", function (event) {
    var el = event.target.closest(".fb button[data-kind], [data-mute-source], [data-undo], [data-provider-test]");
    if (!el || el.disabled) return;
    if (el.matches(".fb button[data-kind]")) pressFeedback(el);
    else if (el.hasAttribute("data-mute-source")) muteSource(el);
    else if (el.hasAttribute("data-undo")) undoFeedback(el);
    else testProvider(el);
  });
})();
