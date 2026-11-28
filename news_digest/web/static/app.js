/*
  News Digest page script (vanilla, no build step). Based on the approved mockup script (docs/mockups/mockup.js).
  Loaded in <head> without defer so the saved theme applies before first paint.
  Theme: no data-theme attribute = follow the system. A saved choice ("light" or "dark")
  sets <html data-theme>. "?theme=dark" or "?theme=light" in the URL forces one (for screenshots).
  Feedback buttons, settings forms and the job log are wired in later tasks (T3.2, T4.1); pages work
  without this script for reading.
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
})();
