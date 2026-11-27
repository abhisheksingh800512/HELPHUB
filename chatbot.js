/*
  HelpHub AI - floating chat widget.

  What this file does
    - Adds a round "AI" button to the HelpHub app (only when someone is logged in).
    - Opens a chat window. Your message goes to OUR server (POST /api/chat), the server talks to the AI
      service, and the answer comes back here.
    - There is NO API key in this file. The key lives only in the server's environment variables.

  It reuses the login + server address of index.html through window.HelpHubBridge.
*/
(function () {
  "use strict";

  var FAIL_MSG = "Sorry, abhi AI Assistant available nahi hai. Thodi der baad try karein.";
  var WELCOME = "Namaste! Main HelpHub AI hoon. Aap mujhse kuch bhi pooch sakte hain, ya HelpHub ke baare me jaan sakte hain. " +
                "Hindi, Hinglish ya English - jis me aap chahein.";
  var CHIPS = ["Meri bike kharab ho gayi", "Mujhe nearby help chahiye", "HelpHub kaise use karein?", "Emergency hai"];
  var MAX_SAVED = 30;

  var ui = null;                        // DOM pieces, created on first use
  var state = {open: false, busy: false, messages: [], userId: null};

  function bridge() { return window.HelpHubBridge || null; }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text) { node.textContent = text; }
    return node;
  }

  function icon(path) {
    var wrap = document.createElement("span");
    wrap.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' + path + "</svg>";
    return wrap.firstChild;
  }

  // ---- safe text formatting: escape first, then allow **bold**, bullets and line breaks ----
  function escapeHtml(text) {
    return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function formatReply(text) {
    return escapeHtml(text)
      .replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>")
      .replace(/^\s*[-*\u2022]\s+/gm, "\u2022 ")
      .replace(/\n/g, "<br>");
  }

  // ---- saved chat (this tab only, per account) ----
  function storageKey() { return "helphub.chat." + state.userId; }
  function loadSaved() {
    try { var saved = JSON.parse(sessionStorage.getItem(storageKey()) || "[]"); return Array.isArray(saved) ? saved : []; }
    catch (e) { return []; }
  }
  function save() {
    try { sessionStorage.setItem(storageKey(), JSON.stringify(state.messages.slice(-MAX_SAVED))); } catch (e) { /* storage full or blocked: ignore */ }
  }

  // ---- build the widget once ----
  function build() {
    var host = document.getElementById("app");
    if (!host || ui) { return; }
    ui = {};

    ui.fab = el("button", "ai-fab");
    ui.fab.type = "button";
    ui.fab.setAttribute("aria-label", "Open HelpHub AI chat");
    ui.fab.appendChild(icon('<path d="M4 5h16v11H9l-5 4V5Z"/>'));
    ui.fab.appendChild(el("span", "", "AI"));

    ui.panel = el("section", "ai-panel");
    ui.panel.setAttribute("role", "dialog");
    ui.panel.setAttribute("aria-label", "HelpHub AI chat");

    var head = el("div", "ai-head");
    head.appendChild(el("div", "badge", "AI"));
    var title = el("div", "title");
    title.appendChild(el("strong", "", "HelpHub AI"));
    title.appendChild(el("small", "", "Ask me anything"));
    head.appendChild(title);
    ui.clear = el("button");
    ui.clear.type = "button";
    ui.clear.title = "Clear chat";
    ui.clear.setAttribute("aria-label", "Clear chat");
    ui.clear.appendChild(icon('<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>'));
    ui.close = el("button");
    ui.close.type = "button";
    ui.close.title = "Close";
    ui.close.setAttribute("aria-label", "Close chat");
    ui.close.appendChild(icon('<path d="M6 6l12 12M18 6 6 18"/>'));
    head.appendChild(ui.clear);
    head.appendChild(ui.close);

    ui.body = el("div", "ai-body");
    ui.body.setAttribute("aria-live", "polite");

    var foot = el("div", "ai-foot");
    // A real shortcut: it opens HelpHub's own "Request help" form. (The assistant itself never creates a request.)
    ui.create = el("button", "ai-create", "Create a help request");
    ui.create.type = "button";
    ui.create.addEventListener("click", function () {
      var b = bridge();
      if (b && b.openRequestForm && b.openRequestForm()) { closeChat(); }
    });
    foot.appendChild(ui.create);
    ui.form = el("form", "ai-form");
    ui.form.setAttribute("novalidate", "");
    ui.input = el("input");
    ui.input.type = "text";
    ui.input.maxLength = 1000;
    ui.input.placeholder = "Type your message...";
    ui.input.setAttribute("aria-label", "Your message");
    ui.input.autocomplete = "off";
    ui.send = el("button");
    ui.send.type = "submit";
    ui.send.setAttribute("aria-label", "Send message");
    ui.send.appendChild(icon('<path d="M4 12 20 4l-4 16-4-6-8-2Z"/>'));
    ui.form.appendChild(ui.input);
    ui.form.appendChild(ui.send);
    foot.appendChild(ui.form);
    foot.appendChild(el("p", "ai-note", "Never share OTPs, passwords or card details here. In a real emergency call 112."));

    ui.panel.appendChild(head);
    ui.panel.appendChild(ui.body);
    ui.panel.appendChild(foot);
    host.appendChild(ui.fab);
    host.appendChild(ui.panel);

    ui.fab.addEventListener("click", openChat);
    ui.close.addEventListener("click", closeChat);
    ui.clear.addEventListener("click", clearChat);
    ui.form.addEventListener("submit", function (e) { e.preventDefault(); sendFromInput(); });
    // Escape closes the chat wherever the keyboard focus is (Enter is handled by the form)
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && state.open) { closeChat(); } });
  }

  // ---- drawing messages ----
  function scrollDown() { ui.body.scrollTop = ui.body.scrollHeight; }

  function addBubble(role, text, extraClass) {
    var bubble = el("div", "ai-msg " + (role === "user" ? "me" : "bot") + (extraClass ? " " + extraClass : ""));
    if (role === "user") { bubble.textContent = text; } else { bubble.innerHTML = formatReply(text); }
    ui.body.appendChild(bubble);
    scrollDown();
    return bubble;
  }

  function addEmergencyBanner() {
    var box = el("div", "ai-alert");
    box.appendChild(document.createTextNode("Real emergency? Call 112 now (ambulance 108). Don't wait for the chat."));
    box.appendChild(document.createElement("br"));
    var link = el("a", "", "Call 112");
    link.href = "tel:112";
    box.appendChild(link);
    ui.body.appendChild(box);
    scrollDown();
  }

  function showTyping() {
    var box = el("div", "ai-typing");
    box.setAttribute("aria-label", "HelpHub AI is typing");
    box.appendChild(el("i"));
    box.appendChild(el("i"));
    box.appendChild(el("i"));
    ui.body.appendChild(box);
    scrollDown();
    return box;
  }

  function renderAll() {
    ui.body.innerHTML = "";
    addBubble("assistant", WELCOME);
    if (!state.messages.length) {
      var chips = el("div", "ai-chips");
      CHIPS.forEach(function (label) {
        var chip = el("button", "", label);
        chip.type = "button";
        chip.addEventListener("click", function () { send(label); });
        chips.appendChild(chip);
      });
      ui.body.appendChild(chips);
    }
    state.messages.forEach(function (m) { addBubble(m.role, m.content); });
  }

  // ---- open / close / clear ----
  function openChat() {
    state.open = true;
    ui.panel.classList.add("open");
    ui.fab.classList.add("hide-while-open");
    setTimeout(function () { ui.input.focus(); }, 60);
    scrollDown();
  }
  function closeChat() {
    state.open = false;
    ui.panel.classList.remove("open");
    ui.fab.classList.remove("hide-while-open");
    ui.fab.focus();
  }
  function clearChat() {
    state.messages = [];
    save();
    renderAll();
    ui.input.focus();
  }

  // ---- sending ----
  function sendFromInput() {
    var text = ui.input.value.trim();
    if (text) { ui.input.value = ""; send(text); }
  }

  function send(text) {
    var b = bridge();
    if (!b || state.busy || !text) { return; }
    state.busy = true;
    ui.send.disabled = true;

    var chips = ui.body.querySelector(".ai-chips");
    if (chips) { chips.remove(); }
    state.messages.push({role: "user", content: text});
    addBubble("user", text);
    var typing = showTyping();

    b.api("/api/chat", "POST", {messages: state.messages.slice(-12)}).then(function (res) {
      typing.remove();
      if (res.emergency) { addEmergencyBanner(); }
      state.messages.push({role: "assistant", content: res.reply});
      addBubble("assistant", res.reply);
    }).catch(function (err) {
      typing.remove();
      // The user sees the friendly message. Rate-limit notes from our own server are shown as they are.
      var message = (err && err.code === "chat_rate_limited") ? err.message : FAIL_MSG;
      if (err && err.emergency) { addEmergencyBanner(); }
      addBubble("assistant", message, "err");
      state.messages.pop();                      // a failed question is not kept in the conversation
    }).then(function () {
      state.busy = false;
      ui.send.disabled = false;
      save();
      ui.input.focus();
    });
  }

  // ---- show / hide depending on login (called by index.html) ----
  function refresh() {
    var b = bridge();
    var user = b ? b.user() : null;
    if (!ui) { build(); }
    if (!ui) { return; }
    if (!user) {                                   // logged out: hide everything and forget the chat
      ui.fab.classList.remove("show");
      ui.panel.classList.remove("open");
      state.open = false; state.messages = []; state.userId = null;
      return;
    }
    if (state.userId !== user.id) {                // a different account: load its own saved chat
      state.userId = user.id;
      state.messages = loadSaved();
      renderAll();
    }
    ui.create.style.display = (user.role === "user") ? "" : "none";        // only requester accounts can create requests
    ui.fab.classList.add("show");
  }

  window.HelpHubChat = {refresh: refresh};
  refresh();
})();
