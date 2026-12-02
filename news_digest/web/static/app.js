/*
  News Digest page script (vanilla, no build step). Based on the approved mockup script (docs/mockups/mockup.js).
  Loaded in <head> without defer so the saved theme applies before first paint.
  Theme: no data-theme attribute = follow the system. A saved choice ("light" or "dark")
  sets <html data-theme>. "?theme=dark" or "?theme=light" in the URL forces one (for screenshots).
  The two <meta name="theme-color"> tags (one per prefers-color-scheme) color the phone status bar of the
  installed app. A manual choice sets both to the chosen background; "system" puts back each one's own color.
  Writes (T3.2): feedback buttons, "Mute this source", Undo in Recent feedback and the provider "Test"
  buttons send JSON with the page token in X-ND-Token (the browser adds Origin). The settings forms are plain
  HTML forms and work without this script.
  Radio player (T7.1): play, seek on the waveform, chapter chips (see setupPlayer below).
  Run page (T4.1): a running job ([data-job]) is followed through SSE (/api/jobs/<id>/events): new log lines,
  the stage list and, at the end, the status. Starting and cancelling are plain forms, so they work without
  this script. Pages work without this script for reading.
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
  // Each theme-color meta with its own color, read once from base.html (the --bg of its scheme).
  var themeMetas = Array.prototype.map.call(document.querySelectorAll('meta[name="theme-color"]'), function (m) {
    var scheme = /dark/.test(m.getAttribute("media") || "") ? "dark" : "light";
    return { el: m, scheme: scheme, color: m.getAttribute("content") };
  });
  function themeColor(scheme) {
    for (var i = 0; i < themeMetas.length; i++) if (themeMetas[i].scheme === scheme) return themeMetas[i].color;
    return null;
  }
  function applyThemeColor(value) {
    themeMetas.forEach(function (m) {
      m.el.setAttribute("content", (value && themeColor(value)) || m.color);
    });
  }
  function apply(value) {
    if (value === "light" || value === "dark") root.setAttribute("data-theme", value);
    else { root.removeAttribute("data-theme"); value = null; }
    applyThemeColor(value);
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

  // Old links to a section of the one-page settings (/settings#providers-h) go to its tab (spec section 6).
  var SETTINGS_ANCHORS = {
    "#profile-h": "/settings/profile",
    "#sources-h": "/settings/sources",
    "#proposals": "/settings/sources#proposals",
    "#feedback-h": "/settings/feedback",
    "#providers-h": "/settings/providers",
  };
  if (location.pathname === "/settings" && SETTINGS_ANCHORS[location.hash]) {
    location.replace(SETTINGS_ANCHORS[location.hash]);
  }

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

  // Settings > General: the daily run time shows only while the switch is on (without JS it stays visible; the
  // server checks the time only when the daily run is on).
  function syncSchedule() {
    var box = document.querySelector("[data-schedule-switch]");
    var time = document.querySelector("[data-schedule-time]");
    if (box && time) time.hidden = !box.checked;
  }
  document.addEventListener("change", function (event) {
    if (event.target.matches("[data-schedule-switch]")) syncSchedule();
  });
  document.addEventListener("DOMContentLoaded", syncSchedule);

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

  // "2 of 4 done" next to the "For you" heading: counted again from the cards after a Done press.
  function updateDoneCount() {
    var label = document.querySelector("[data-done-count] [data-done-text]");
    var list = document.querySelector("[data-for-you]");
    if (!label || !list) return;
    var cards = list.querySelectorAll("[data-feedback-item]");
    var done = list.querySelectorAll("[data-feedback-item].is-done");
    label.textContent = done.length + " of " + cards.length + " done";
  }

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
      updateDoneCount();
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

  // "Refresh list": the free model list of a provider block's saved settings fills the model select (or the
  // datalist of the model field when the block has no list yet). Ids come from the server and are set as text and
  // attribute values only. "Other model id" stays allowed. A provider that is not saved yet has no list here.
  function fetchModels(button) {
    var section = button.getAttribute("data-fetch-models");
    var result = document.querySelector('[data-models-result="' + section + '"]');
    var list = document.querySelector('[data-model-choices="' + section + '"]');
    var select = document.querySelector('[data-model-select="' + section + '"]');
    var block = document.querySelector('[data-provider-block-fields="' + section + '"]');
    var chooser = document.querySelector('[data-provider-select="' + section + '"]');
    if (block && chooser && chooser.value !== block.getAttribute("data-file-provider")) {
      if (result) {
        result.className = "help";
        result.textContent = "The list is of the saved provider. Type the model id, or save first and then refresh the list.";
      }
      return;
    }
    busy(button, true);
    if (result) { result.className = "help"; result.textContent = "Fetching the model list..."; }
    post("/api/providers/models", { section: section }).then(function (data) {
      if (!result) return;
      if (!data.ok) { result.className = "warn"; result.textContent = data.message; return; }
      if (select) {
        var current = select.value;
        Array.prototype.slice.call(select.querySelectorAll("option[data-listed]")).forEach(function (o) { o.remove(); });
        data.models.forEach(function (id) {
          if (id === current && select.querySelector('option[value="' + CSS.escape(id) + '"]')) return;
          var option = document.createElement("option");
          option.value = id;
          option.textContent = id;
          option.setAttribute("data-listed", "");
          if (id === current) option.selected = true;
          select.appendChild(option);
        });
      } else if (list) {
        while (list.firstChild) list.removeChild(list.firstChild);
        data.models.forEach(function (id) {
          var option = document.createElement("option");
          option.value = id;
          list.appendChild(option);
        });
      }
      var text = data.listed
        ? data.models.length + " models from " + data.source + " (" + data.fetched_at + "), offered as choices."
        : data.source + " offered as choices: " + data.models.join(", ") + ". The CLI resolves them itself.";
      if (data.note) text += " Note: " + data.note + ".";
      Object.keys(data.resolved || {}).forEach(function (alias) {
        text += " Last run: " + alias + " is " + data.resolved[alias] + ".";
      });
      if (data.unknown && data.unknown.length) {
        text += " Saved but not in this list: " + data.unknown.join(", ") + ". Lists can be incomplete: check the id.";
      }
      result.className = data.unknown && data.unknown.length ? "warn" : "help";
      result.textContent = text;
    }).catch(function (err) {
      if (result) { result.className = "warn"; result.textContent = err.message; }
    }).then(function () { busy(button, false); });
  }

  // Provider select of a settings card (spec section 3, "Providers"): show the fields of the chosen provider at
  // once. Without this script the "Apply" button next to it does the same on the server. Hidden fields are
  // disabled, so the form sends only what the chosen provider uses (the server empties the rest anyway). Another
  // provider than the saved one has no model yet: the model goes back to "Choose a model".
  function showProvider(select, first) {
    var block = document.querySelector('[data-provider-block-fields="' + select.getAttribute("data-provider-select") + '"]');
    if (!block) return;
    var chosen = select.value;
    var other = chosen !== block.getAttribute("data-file-provider");
    block.querySelectorAll("[data-show-for]").forEach(function (el) {
      var on = el.getAttribute("data-show-for").split(" ").indexOf(chosen) >= 0;
      el.hidden = !on;
      el.querySelectorAll("input, select, textarea").forEach(function (c) { c.disabled = !on; });
    });
    block.querySelectorAll("[data-hide-for]").forEach(function (el) {
      el.hidden = el.getAttribute("data-hide-for").split(" ").indexOf(chosen) >= 0;
    });
    block.querySelectorAll("[data-apply], [data-apply-help]").forEach(function (el) { el.hidden = true; });
    // The help under the model: the server's line for a provider that is not saved yet, the saved one's otherwise.
    var help = block.querySelector("[data-models-result]");
    if (help && !help.hasAttribute("data-file-text")) help.setAttribute("data-file-text", help.textContent);
    if (first) return;
    var picked = select.options[select.selectedIndex];
    if (help) {
      help.className = "help";
      // a provider whose models are known without a call (Claude Code) says so, as the server does
      var line = !other ? "data-file-text" : picked && picked.hasAttribute("data-models") ? "data-known-text" : "data-other-text";
      help.textContent = help.getAttribute(line);
    }
    var note = block.querySelector("[data-key-change-note]");
    if (note) note.hidden = !(other && block.hasAttribute("data-file-key"));
    var model = block.querySelector("[data-model-select]");
    if (model) {
      block.querySelectorAll("[data-model-select] option[data-listed]").forEach(function (o) { o.hidden = other; });
      if (other) model.value = "";
      else model.querySelectorAll("option").forEach(function (o) { o.selected = o.defaultSelected; });
    }
    var input = block.querySelector("[data-model-input]");
    if (input) input.value = other ? "" : input.defaultValue;
    // Models known without a call (the Claude Code aliases) are offered at once.
    var option = select.options[select.selectedIndex];
    var known = option && option.getAttribute("data-models");
    var list = block.querySelector("[data-model-choices]");
    if (known && input && list) {
      while (list.firstChild) list.removeChild(list.firstChild);
      known.split(" ").forEach(function (id) {
        var o = document.createElement("option");
        o.value = id;
        list.appendChild(o);
      });
    } else if (known && model) {
      model.querySelectorAll("option[data-known]").forEach(function (o) { o.remove(); });
      known.split(" ").forEach(function (id) {
        var o = document.createElement("option");
        o.value = id;
        o.textContent = id;
        o.setAttribute("data-known", "");
        model.appendChild(o);
      });
    }
    if (model && !known) model.querySelectorAll("option[data-known]").forEach(function (o) { o.remove(); });
  }

  // "Test these settings" in a card's form (spec section 3, "Test before save"): the free check of one block with
  // the values in the form, posted like the form (page token included). A typed key goes in that request only;
  // the answer never holds it. The message is set as text only.
  function testForm(button) {
    var section = button.getAttribute("data-form-test");
    var result = document.querySelector('[data-form-test-result="' + section + '"]');
    var form = button.closest("form");
    if (!form) return;
    var body = new URLSearchParams(new FormData(form));
    body.set("section", section);
    busy(button, true);
    if (result) { result.className = "help"; result.textContent = "Testing..."; }
    fetch(button.getAttribute("data-test-url"), {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    }).then(function (response) {
      return response.json().catch(function () {
        var why = response.status === 403 ? "Not allowed here: see the note at the top of the page" : "The server answered " + response.status;
        return { ok: false, message: why };
      });
    }).then(function (data) {
      if (!result) return;
      result.className = data.ok ? "valid" : "warn";
      result.textContent = data.message + (data.checked_at ? ". Checked " + data.checked_at + ", no quota used." : "");
    }).catch(function (err) {
      if (result) { result.className = "warn"; result.textContent = err.message; }
    }).then(function () { busy(button, false); });
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-form-test]");
    if (button && !button.disabled) testForm(button);
  });

  // The backup voice switch of the Voice card: show its fields when on (without this script, "Apply" does it), and
  // when off the line that asks to confirm that its saved key goes too.
  function showBackup(box) {
    var card = box.closest("[data-backup]");
    if (!card) return;
    var fields = card.querySelector("[data-backup-fields]");
    if (fields) fields.hidden = !box.checked;
    var confirm = card.querySelector("[data-backup-key-confirm]");
    if (confirm) confirm.hidden = box.checked;
    card.querySelectorAll("[data-apply]").forEach(function (el) { el.hidden = true; });
    var select = card.querySelector("[data-provider-select]");
    if (box.checked && select) showProvider(select, false);
  }

  // Prices: typing a price fills an empty "Checked on" with today (the day the user reads the provider's page).
  function fillChecked(input) {
    var block = input.closest("[data-price-block]");
    if (!block || !input.value.trim()) return;
    var checked = block.querySelector('input[type="date"]');
    if (checked && !checked.value) {
      var now = new Date();
      var pad = function (n) { return (n < 10 ? "0" : "") + n; };
      checked.value = now.getFullYear() + "-" + pad(now.getMonth() + 1) + "-" + pad(now.getDate());
    }
  }

  document.addEventListener("input", function (event) {
    var input = event.target.closest('[data-price-block] input[inputmode="decimal"]');
    if (input) fillChecked(input);
  });

  document.addEventListener("change", function (event) {
    var box = event.target.closest("[data-backup-switch]");
    if (box) showBackup(box);
  });
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-backup] [data-apply]").forEach(function (el) { el.hidden = true; });
  });

  document.addEventListener("change", function (event) {
    var select = event.target.closest("[data-provider-select]");
    if (select) showProvider(select, false);
  });
  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-provider-select]").forEach(function (s) { showProvider(s, true); });
  });

  document.addEventListener("click", function (event) {
    var el = event.target.closest(
      ".fb button[data-kind], [data-mute-source], [data-undo], [data-provider-test], [data-fetch-models]"
    );
    if (!el || el.disabled) return;
    if (el.matches(".fb button[data-kind]")) pressFeedback(el);
    else if (el.hasAttribute("data-mute-source")) muteSource(el);
    else if (el.hasAttribute("data-undo")) undoFeedback(el);
    else if (el.hasAttribute("data-fetch-models")) fetchModels(el);
    else testProvider(el);
  });

  // Run page: follow a running job (server-sent events). Log text comes from the server, set as text only.
  var STATUS = {
    ok: ["OK", "pill-ok"], failed: ["Failed", "pill-act"], cancelled: ["Cancelled", ""], running: ["Running", "pill-watch"]
  };

  function followJob(box) {
    if (box.getAttribute("data-status") !== "running" || !window.EventSource) return;
    var log = box.querySelector("[data-log]");
    var url = box.getAttribute("data-events") + "?after=" + encodeURIComponent(box.getAttribute("data-after") || "0");
    var source = new EventSource(url);

    function addLine(ev) {
      var empty = log.querySelector("[data-log-empty]");
      if (empty) empty.remove();
      var li = document.createElement("li");
      li.className = "log-" + ev.type;
      var time = document.createElement("time");
      time.textContent = ev.time || "";
      var text = document.createElement("span");
      text.textContent = ev.text || "";
      li.appendChild(time);
      li.appendChild(text);
      var atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
      log.appendChild(li);
      if (atBottom) log.scrollTop = log.scrollHeight;
    }

    function setStage(id) {
      var stages = box.querySelectorAll("[data-stage]");
      var at = -1;
      for (var i = 0; i < stages.length; i++) if (stages[i].getAttribute("data-stage") === id) at = i;
      if (at < 0) return;
      for (var j = 0; j < stages.length; j++) setState(stages[j], j < at ? "done" : (j === at ? "current" : "pending"));
    }

    function icon(name) {
      var NS = "http://www.w3.org/2000/svg";
      var svg = document.createElementNS(NS, "svg");
      svg.setAttribute("class", "icon icon-sm");
      svg.setAttribute("aria-hidden", "true");
      var use = document.createElementNS(NS, "use");
      use.setAttribute("href", "#i-" + name);
      svg.appendChild(use);
      return svg;
    }

    function setState(li, state) {
      li.className = "stage is-" + state;
      var label = li.querySelector(".stage-state");
      if (label) label.textContent = state;
    }

    function finish(job) {
      source.close();
      box.setAttribute("data-status", job.status);
      var stages = box.querySelectorAll("[data-stage]");
      for (var i = 0; i < stages.length; i++) {
        var cls = stages[i].className;
        if (job.status === "ok") setState(stages[i], "done");
        else if (cls.indexOf("is-current") >= 0) setState(stages[i], "failed");
      }
      var look = STATUS[job.status] || [job.status, ""];
      var pills = document.querySelectorAll('[data-job-pill="' + job.id + '"]');
      for (var p = 0; p < pills.length; p++) {
        pills[p].textContent = look[0];
        pills[p].className = "pill pill-dot" + (look[1] ? " " + look[1] : "");
      }
      var live = box.querySelector("[data-live]");
      if (live) live.hidden = true;
      var cancel = box.querySelector("[data-cancel-form]");
      if (cancel) cancel.remove();
      var err = box.querySelector(".job-error");
      if (err && job.error && job.status !== "ok") { err.textContent = job.error; err.hidden = false; }
      var run = document.querySelector("[data-run-now]");
      if (run) { run.disabled = false; run.removeAttribute("title"); }
      if (job.status === "ok" && job.run_id) {
        var head = box.parentNode.querySelector(".section-head");
        var radio = job.kind === "radio";
        if (head && !head.querySelector("[data-open-digest], [data-open-episode]")) {
          var a = document.createElement("a");
          a.className = "btn btn-secondary btn-sm";
          a.href = "/r/" + encodeURIComponent(job.run_id) + (radio ? "/radio" : "");
          a.setAttribute(radio ? "data-open-episode" : "data-open-digest", "");
          a.textContent = radio ? "Open episode " : "Open digest ";
          a.appendChild(icon("chevron-right"));
          head.appendChild(a);
        }
      }
    }

    source.onmessage = function (msg) {
      var ev;
      try { ev = JSON.parse(msg.data); } catch (e) { return; }
      addLine(ev);
      if (ev.type === "stage" && ev.stage) setStage(ev.stage);
    };
    source.addEventListener("end", function (msg) {
      var job;
      try { job = JSON.parse(msg.data); } catch (e) { source.close(); return; }
      finish(job);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var boxes = document.querySelectorAll("[data-job]");
    for (var i = 0; i < boxes.length; i++) followJob(boxes[i]);
  });

  // Radio player (T7.1): the play button, the waveform (click or arrow keys to seek) and the chapter chips drive
  // the <audio> element. Without JS the native audio controls stay visible instead.
  function clock(seconds) {
    var s = Math.max(0, Math.floor(seconds || 0));
    return Math.floor(s / 60) + ":" + (s % 60 < 10 ? "0" : "") + (s % 60);
  }

  function setupPlayer(card) {
    var audio = card.querySelector("[data-audio]");
    var play = card.querySelector("[data-play]");
    var wave = card.querySelector("[data-wave]");
    var current = card.querySelector("[data-current]");
    var controls = card.querySelector("[data-player-controls]");
    if (!audio || !play || !wave) return;
    var bars = wave.querySelectorAll("i");
    var chips = card.querySelectorAll(".chip[data-start]");
    var max = parseFloat(wave.getAttribute("aria-valuemax")) || 0;
    audio.removeAttribute("controls");
    play.hidden = false;
    if (controls) controls.hidden = false;
    card.classList.add("js-ready");

    function length() { return isFinite(audio.duration) && audio.duration > 0 ? audio.duration : max; }

    function seek(seconds, start) {
      audio.currentTime = Math.max(0, Math.min(seconds, length() || seconds));
      if (start && audio.paused) audio.play();
      update();
    }

    function update() {
      var t = audio.currentTime || 0;
      var share = length() ? t / length() : 0;
      for (var i = 0; i < bars.length; i++) bars[i].classList.toggle("played", (i + 0.5) / bars.length <= share);
      if (current) current.textContent = clock(t);
      wave.setAttribute("aria-valuenow", String(Math.floor(t)));
      wave.setAttribute("aria-valuetext", clock(t));
      var at = -1;
      for (var c = 0; c < chips.length; c++) if (parseFloat(chips[c].getAttribute("data-start")) <= t + 0.25) at = c;
      for (var k = 0; k < chips.length; k++) chips[k].setAttribute("aria-current", k === Math.max(at, 0) ? "true" : "false");
    }

    function showState() {
      var playing = !audio.paused;
      play.setAttribute("aria-label", playing ? "Pause episode" : "Play episode");
      var use = play.querySelector("use");
      if (use) use.setAttribute("href", playing ? "#i-pause" : "#i-play");
    }

    play.addEventListener("click", function () { if (audio.paused) audio.play(); else audio.pause(); });
    audio.addEventListener("play", showState);
    audio.addEventListener("pause", showState);
    audio.addEventListener("ended", showState);
    audio.addEventListener("timeupdate", update);
    audio.addEventListener("loadedmetadata", update);
    wave.addEventListener("click", function (event) {
      var box = wave.getBoundingClientRect();
      var x = event.clientX - box.left;
      var share = box.width ? x / box.width : 0;
      if (document.documentElement.dir === "rtl") share = 1 - share;
      seek(share * length(), false);
    });
    wave.addEventListener("keydown", function (event) {
      var step = { ArrowRight: 5, ArrowLeft: -5, ArrowUp: 5, ArrowDown: -5, PageUp: 30, PageDown: -30 }[event.key];
      if (event.key === "Home") { seek(0, false); event.preventDefault(); }
      else if (event.key === "End") { seek(length(), false); event.preventDefault(); }
      else if (step) { seek((audio.currentTime || 0) + step, false); event.preventDefault(); }
    });
    for (var i = 0; i < chips.length; i++) {
      chips[i].addEventListener("click", function () { seek(parseFloat(this.getAttribute("data-start")) || 0, true); });
    }
    // Links outside the card (the dropped text warning) seek the page's player too.
    document.querySelectorAll(".link-btn[data-start]").forEach(function (b) {
      b.addEventListener("click", function () { seek(parseFloat(b.getAttribute("data-start")) || 0, true); });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var cards = document.querySelectorAll("[data-player]");
    for (var i = 0; i < cards.length; i++) setupPlayer(cards[i]);
  });
})();
