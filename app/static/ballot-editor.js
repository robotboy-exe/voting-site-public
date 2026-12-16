// app/static/ballot-editor.js
// Form editor for the draft ballot (admin Ballot Management). Self-hosted, no inline script.
// It moves fields around, uploads a picture and manages picture files; the server rebuilds and
// checks the ballot from the posted fields when "Save Ballot" is pressed, so nothing here is trusted.
// Screens: the Screens card (built here from ballot-screens-model.js) orders the positions and links
// neighbours into screens. The position cards only show a read-only "Screen N" badge; the saved link of
// each position lives in a hidden box that the server reads as before. The model keeps screens as runs of
// adjacent cards, so no move here can put a position between two members of another screen.
(function () {
  "use strict";
  document.documentElement.classList.add("js");

  var form = document.getElementById("ballot-editor");
  if (!form) { return; }
  var list = document.getElementById("editor-positions");
  var model = window.BallotScreens;
  var MAX_BYTES = 6 * 1024 * 1024;
  var picturesCard = document.getElementById("pictures-card");

  function cardsEls() { return Array.prototype.slice.call(list.querySelectorAll(".editor-position")); }
  function candidatesOf(position) { return position.querySelectorAll(".editor-candidate"); }
  function joinBox(position) { return position.querySelector('input[name="pos_join"]'); }

  // ---- screens model <-> page -------------------------------------------------------------------
  function readCards() {
    return cardsEls().map(function (el, index) {
      return { el: el, join: index > 0 && joinBox(el).checked };
    });
  }

  function apply(cards, focusCard) {
    cards.forEach(function (card) { list.appendChild(card.el); });
    cards.forEach(function (card, index) { joinBox(card.el).checked = index > 0 && card.join; });
    renumber();
    if (focusCard) { showCard(focusCard.el); }
  }

  function showCard(el) {
    if (el && el.scrollIntoView) {
      try { el.scrollIntoView({ block: "nearest", behavior: "smooth" }); }
      catch (e) { el.scrollIntoView(); }
    }
  }

  function renumber() {
    var cards = readCards();
    var numbers = model.screenNumbers(cards);
    cards.forEach(function (card, index) {
      var position = card.el;
      var n = String(index + 1);
      position.querySelector(".pos-num").textContent = n;
      position.querySelector(".pos-head-num").textContent = n;
      position.querySelector(".screen-label").textContent = "Screen " + numbers[index];
      position.querySelector('input[name="pos_count"]').value = String(candidatesOf(position).length);
      var box = joinBox(position);
      box.value = n;
      box.disabled = index === 0;
      if (index === 0) { box.checked = false; }
      var rows = candidatesOf(position);
      Array.prototype.forEach.call(rows, function (row, at) {
        setButton(row, "cand-up", at === 0);
        setButton(row, "cand-down", at === rows.length - 1);
      });
    });
    renderScreens();
    refreshPictures();
  }

  function setButton(scope, act, disabled, hide) {
    var b = scope.querySelector('[data-act="' + act + '"]');
    if (!b) { return; }
    b.disabled = !!disabled;
    b.hidden = !!hide;
  }

  // ---- the Screens card: the one place that orders positions and links them into screens -------------
  // It is drawn from the same model as the badges on the position cards (ballot-screens-model.js), so the
  // two can never disagree. Rows are rebuilt from the cards each time; nothing is stored in the card.
  var screensList = document.getElementById("screens-list");
  var pendingFocus = "";

  function titleOf(card, index) {
    var typed = card.el.querySelector('input[name="pos_title"]').value.trim();
    return typed || "Position " + (index + 1);
  }

  function node(tag, className, text) {
    var made = document.createElement(tag);
    if (className) { made.className = className; }
    if (text) { made.textContent = text; }
    return made;
  }

  // The two arrow icons are drawn by the page (template "tpl-arrows"); the script only copies them.
  function arrow(up) {
    return document.getElementById("tpl-arrows").content.querySelectorAll("svg")[up ? 0 : 1].cloneNode(true);
  }

  function stepButton(index, dir, title, disabled) {
    var b = node("button", "icon-btn");
    b.type = "button";
    b.setAttribute("data-screen-act", dir < 0 ? "up" : "down");
    b.setAttribute("data-index", String(index));
    b.setAttribute("aria-label", "Move " + title + (dir < 0 ? " up" : " down"));
    b.disabled = !!disabled;
    b.appendChild(arrow(dir < 0));
    return b;
  }

  // The link between a position and the one above it: "Join with <above>" or, when joined, "Split from <above>".
  function linkButton(cards, index) {
    var joined = cards[index].join, above = titleOf(cards[index - 1], index - 1), mine = titleOf(cards[index], index);
    var b = node("button", "link-toggle" + (joined ? " is-joined" : ""));
    b.type = "button";
    b.setAttribute("data-screen-act", "toggle");
    b.setAttribute("data-index", String(index));
    b.setAttribute("aria-label", joined ? "Split " + mine + " from " + above : "Join " + mine + " with " + above);
    b.appendChild(node("span", "link-mark"));
    b.lastChild.setAttribute("aria-hidden", "true");
    b.appendChild(node("span", "link-verb", joined ? "Split from " : "Join with "));
    b.appendChild(node("span", "trunc", above));
    return b;
  }

  function renderScreens() {
    if (!screensList) { return; }
    var cards = readCards();
    while (screensList.firstChild) { screensList.removeChild(screensList.firstChild); }
    model.runsOf(cards).forEach(function (run, n) {
      if (n > 0) {
        var gap = node("li", "screen-gap");
        gap.appendChild(linkButton(cards, run[0]));
        screensList.appendChild(gap);
      }
      var box = node("li", "screen-box" + (run.length > 1 ? " is-joined" : ""));
      box.appendChild(node("p", "screen-box-label", "Screen " + (n + 1)));
      var rows = node("ol", "screen-rows");
      run.forEach(function (index, at) {
        if (at > 0) {
          var link = node("li", "screen-link");
          link.appendChild(linkButton(cards, index));
          rows.appendChild(link);
        }
        var opt = model.options(cards, cards[index]);
        var title = titleOf(cards[index], index);
        var row = node("li", "screen-row");
        row.appendChild(node("span", "row-num", String(index + 1)));
        row.appendChild(node("span", "row-title trunc", title));
        row.appendChild(stepButton(index, -1, title, !opt.stepUp));
        row.appendChild(stepButton(index, 1, title, !opt.stepDown));
        rows.appendChild(row);
      });
      box.appendChild(rows);
      screensList.appendChild(box);
    });
    if (pendingFocus) {
      var want = screensList.querySelector('[data-screen-act="' + pendingFocus.act + '"][data-index="' + pendingFocus.index + '"]:not(:disabled)')
        || screensList.querySelector('[data-screen-act="' + (pendingFocus.act === "up" ? "down" : "up") + '"][data-index="' + pendingFocus.index + '"]:not(:disabled)');
      pendingFocus = "";
      if (want) { want.focus(); }
    }
  }

  if (screensList) {
    screensList.addEventListener("click", function (event) {
      var button = event.target.closest("[data-screen-act]");
      if (!button || button.disabled) { return; }
      var act = button.getAttribute("data-screen-act");
      var cards = readCards();
      var card = cards[parseInt(button.getAttribute("data-index"), 10)];
      if (!card) { return; }
      var next = act === "toggle" ? model.toggleJoin(cards, card) : model.step(cards, card, act === "up" ? -1 : 1);
      apply(next, null);                       // no scrolling: the arrows are in the Screens card
      pendingFocus = { act: act, index: cardsEls().indexOf(card.el) };
      renderScreens();
    });
  }

  // ---- menus: one open at a time, closed by a tap elsewhere, Escape or choosing an item ---------------
  function closeMenus(except) {
    Array.prototype.forEach.call(form.querySelectorAll(".menu"), function (menu) {
      if (menu === except) { return; }
      var panel = menu.querySelector(".menu-panel");
      var toggle = menu.querySelector("[data-menu-toggle]");
      if (panel && !panel.hidden) {
        panel.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
        var list = panel.querySelector(".menu-list"), ask = panel.querySelector(".menu-confirm");
        if (list) { list.hidden = false; }
        if (ask) { ask.hidden = true; }
      }
    });
  }

  function toggleMenu(toggle) {
    var menu = toggle.closest(".menu");
    var panel = menu.querySelector(".menu-panel");
    var opening = panel.hidden;
    closeMenus(opening ? menu : null);
    panel.hidden = !opening;
    toggle.setAttribute("aria-expanded", opening ? "true" : "false");
    if (opening) {
      var first = panel.querySelector(".menu-item:not([disabled]):not([hidden])");
      if (first) { first.focus(); }
    }
  }

  document.addEventListener("click", function (event) {
    if (!event.target.closest(".menu")) { closeMenus(null); }
  });
  form.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") { return; }
    var open = form.querySelector(".menu-panel:not([hidden])");
    if (!open) { return; }
    var toggle = open.parentNode.querySelector("[data-menu-toggle]");
    closeMenus(null);
    if (toggle) { toggle.focus(); }
  });

  // ---- small helpers ---------------------------------------------------------------------------------
  function clone(id) {
    return document.getElementById(id).content.firstElementChild.cloneNode(true);
  }

  function note(row, text, link) {
    var el = row.querySelector(".editor-note");
    el.textContent = text || "";
    if (link) {
      var a = document.createElement("a");
      a.href = link.href;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = link.text;
      el.appendChild(document.createTextNode(" "));
      el.appendChild(a);
    }
  }

  function setPicture(row, path, digest, label) {
    row.querySelector('input[name="cand_image_path"]').value = path || "";
    row.querySelector('input[name="cand_image_sha256"]').value = digest || "";
    var holder = row.querySelector(".editor-thumb");
    while (holder.firstChild) { holder.removeChild(holder.firstChild); }
    if (path) {
      var img = document.createElement("img");
      img.className = "candidate-img";
      img.src = "/static/" + path;
      img.width = 48;
      img.height = 48;
      img.alt = "Picture of " + (label || "the candidate");
      holder.appendChild(img);
    }
    var pick = row.querySelector(".pick-text");
    if (pick) { pick.textContent = digest ? "Replace picture" : "Choose picture"; }
    var clear = row.querySelector('[data-act="clear-picture"]');
    if (clear) { clear.hidden = !digest; }
    var again = row.querySelector('[data-act="pick-picture"]');
    if (again) { again.hidden = !digest; }
    row.classList.remove("has-problem");
    refreshPictures();
  }

  function move(node, step) {
    var sibling = step < 0 ? node.previousElementSibling : node.nextElementSibling;
    if (!sibling) { return; }
    if (step < 0) { node.parentNode.insertBefore(node, sibling); }
    else { node.parentNode.insertBefore(sibling, node); }
  }

  function pickPicture(button) {
    var input = button.closest(".editor-candidate").querySelector("input.editor-file");
    if (input) { input.click(); }
  }

  // Reuse: pick a picture already on the server (listed in the pictures card). Nothing is uploaded; the
  // choice only fills this candidate's two hidden fields, and Save checks the file again on the server.
  function chooseExisting(row) {
    var old = row.querySelector(".picture-chooser");
    if (old) { row.removeChild(old); return; }
    var items = picturesCard ? picturesCard.querySelectorAll(".picture-item[data-sha]") : [];
    var panel = node("div", "picture-chooser");
    var count = 0;
    Array.prototype.forEach.call(items, function (item) {
      var sha = item.getAttribute("data-sha");
      var thumb = item.querySelector(".picture-thumb img");
      var fileName = item.querySelector(".picture-file-name");
      if (!sha || !thumb || !fileName || !fileName.textContent) { return; }
      var path = fileName.textContent;
      var choice = node("button", "picture-choice");
      choice.type = "button";
      var img = document.createElement("img");
      img.className = "candidate-img";
      img.src = "/static/" + path;
      img.width = 48;
      img.height = 48;
      img.alt = "Picture " + sha.slice(0, 8);
      choice.appendChild(img);
      choice.addEventListener("click", function () {
        var label = row.querySelector('input[name="cand_label"]').value;
        setPicture(row, path, sha, label);
        row.removeChild(panel);
        note(row, "Picture chosen. Save the ballot to keep it.");
      });
      panel.appendChild(choice);
      count += 1;
    });
    if (!count) { note(row, "There are no pictures on the server yet."); return; }
    var cancel = node("button", "btn btn-secondary btn-sm", "Cancel");
    cancel.type = "button";
    cancel.addEventListener("click", function () { row.removeChild(panel); });
    panel.appendChild(cancel);
    row.appendChild(panel);
  }

  // ---- clicks in the editor --------------------------------------------------------------------------
  form.addEventListener("click", function (event) {
    var toggle = event.target.closest("[data-menu-toggle]");
    if (toggle) { toggleMenu(toggle); return; }
    var button = event.target.closest("[data-act]");
    if (!button) { return; }
    var act = button.getAttribute("data-act");
    var menu = button.closest(".menu");
    if (act === "remove-pos-ask") {
      menu.querySelector(".menu-list").hidden = true;
      var ask = menu.querySelector(".menu-confirm");
      ask.hidden = false;
      ask.querySelector('[data-act="remove-pos"]').focus();
      return;
    }
    if (act === "menu-cancel") {
      var toggler = menu.querySelector("[data-menu-toggle]");
      closeMenus(null);
      toggler.focus();
      return;
    }
    if (act === "choose-existing") {
      closeMenus(null);
      chooseExisting(button.closest(".editor-candidate"));
      return;
    }
    if (act === "pick-picture") {
      closeMenus(null);
      pickPicture(button);
      return;
    }
    if (menu) { closeMenus(null); }
    var position = button.closest(".editor-position");
    var row = button.closest(".editor-candidate");
    var cards = position ? readCards() : null;
    var card = cards && cards.filter(function (c) { return c.el === position; })[0];

    if (act === "add-pos") {
      var fresh = clone("tpl-position");
      list.appendChild(fresh);      // a new position starts as a screen of its own (it is not linked to the one above)
      renumber();
      var nameBox = fresh.querySelector('input[name="pos_title"]');
      if (nameBox) { nameBox.focus(); }
      showCard(fresh);
      return;
    } else if (act === "remove-pos") {
      if (cards.length < 2) {
        note(position.querySelector(".editor-candidate"), "The ballot needs at least one position.");
        return;
      }
      var remaining = model.removeCard(cards, card);
      position.parentNode.removeChild(position);
      apply(remaining, null);
      return;
    } else if (act === "add-cand") {
      position.querySelector(".editor-candidates").appendChild(clone("tpl-candidate"));
    } else if (act === "remove-cand") {
      if (candidatesOf(position).length < 2) {
        note(row, "A position needs at least one candidate.");
        return;
      }
      row.parentNode.removeChild(row);
    } else if (act === "cand-up") { move(row, -1); }
    else if (act === "cand-down") { move(row, 1); }
    else if (act === "clear-picture") {
      setPicture(row, "", "", "");
      note(row, "Picture removed. Save the ballot to keep this change.");
    }
    renumber();
  });

  form.addEventListener("change", function (event) {
    var input = event.target;
    if (!input.classList || !input.classList.contains("editor-file")) { return; }
    var row = input.closest(".editor-candidate");
    var file = input.files && input.files[0];
    input.value = "";
    if (file) { sendPicture(file, [row], row); }
  });

  form.addEventListener("input", function (event) {
    if (event.target.name === "cand_label" || event.target.name === "pos_title") { refreshPictures(); }
    if (event.target.name === "pos_title") { renderScreens(); }
  });

  // ---- talking to the server --------------------------------------------------------------------------
  function codeBox() { return document.getElementById("editor-totp"); }

  function takeCode() {
    var box = codeBox();
    return box ? box.value.trim() : "";
  }

  function clearCode() {
    var box = codeBox();
    if (box) { box.value = ""; }
  }

  function renewToken(token) {
    if (!token) { return; }
    form.setAttribute("data-csrf", token);
    var hidden = form.querySelector('input[name="csrf_token"]');
    if (hidden) { hidden.value = token; }
  }

  // POST to a picture route and return a promise of the parsed JSON answer, or a plain failure.
  function callServer(url, data) {
    return fetch(url, {
      method: "POST", body: data, credentials: "same-origin", headers: { "Accept": "application/json" }
    }).then(function (response) {
      var type = response.headers.get("content-type") || "";
      if (type.indexOf("application/json") === -1) {
        return {
          ok: false,
          message: response.status === 413
            ? "That file is too large. Choose a picture under 6 MB."
            : "The page did not answer properly. What you typed is still here. Reload and try again."
        };
      }
      return response.json();
    }).then(function (result) {
      if (result && result.csrf_token) { renewToken(result.csrf_token); }
      return result;
    }).catch(function () {
      return { ok: false, message: "The request could not be sent. Check your connection and try again." };
    });
  }

  // A code box next to the button that needed it. The file or request is kept, so nothing is chosen twice.
  function askCode(host, message, retry) {
    var old = host.parentNode.querySelector(".code-prompt");
    if (old) { old.parentNode.removeChild(old); }
    var box = document.createElement("div");
    box.className = "code-prompt";
    var label = document.createElement("label");
    label.textContent = message;
    var input = document.createElement("input");
    input.type = "text";
    input.setAttribute("inputmode", "numeric");
    input.setAttribute("autocomplete", "one-time-code");
    input.setAttribute("maxlength", "8");
    input.setAttribute("aria-label", "Authenticator code");
    var go = document.createElement("button");
    go.type = "button";
    go.className = "btn btn-primary btn-sm";
    go.textContent = "Continue";
    function submit() {
      var code = input.value.trim();
      if (!code) { input.focus(); return; }
      box.parentNode.removeChild(box);
      retry(code);
    }
    go.addEventListener("click", submit);
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); submit(); }
    });
    label.appendChild(input);
    box.appendChild(label);
    box.appendChild(go);
    host.parentNode.insertBefore(box, host.nextSibling);
    input.focus();
  }

  // Upload one file and attach the result to every row in `targets` (the note shows on `noteRow`).
  function sendPicture(file, targets, noteRow, typedCode) {
    if (file.size > MAX_BYTES) {
      note(noteRow, "That file is too large. Choose a picture under 6 MB.");
      return;
    }
    note(noteRow, "Uploading the picture...");
    var data = new FormData();
    data.append("csrf_token", form.getAttribute("data-csrf"));
    data.append("picture", file);
    var code = typedCode || takeCode();
    if (code) { data.append("totp", code); }
    callServer(form.getAttribute("data-upload-url"), data).then(function (result) {
      if (result.ok) {
        clearCode();
        targets.forEach(function (row) {
          var label = row.querySelector('input[name="cand_label"]').value;
          setPicture(row, result.image_path, result.image_sha256, label);
        });
        addToPictureList(result);
        note(noteRow, result.message);
      } else if (result.code_needed) {
        note(noteRow, result.message);
        askCode(noteRow.querySelector(".editor-note"), "Authenticator code", function (typed) {
          sendPicture(file, targets, noteRow, typed);
        });
      } else {
        note(noteRow, result.message || "The picture could not be uploaded.");
      }
    });
  }

  // ---- the pictures card -----------------------------------------------------------------------------
  function candidateRows() {
    return Array.prototype.slice.call(form.querySelectorAll(".editor-candidate"));
  }

  function draftUsers() {
    var users = {};
    cardsEls().forEach(function (position) {
      var title = position.querySelector('input[name="pos_title"]').value.trim() || "A position";
      Array.prototype.forEach.call(candidatesOf(position), function (row) {
        var sha = row.querySelector('input[name="cand_image_sha256"]').value;
        if (!sha) { return; }
        var label = row.querySelector('input[name="cand_label"]').value.trim() || "A candidate";
        (users[sha] = users[sha] || []).push({ text: title + ": " + label, row: row });
      });
    });
    return users;
  }

  function refreshPictures() {
    if (!picturesCard) { return; }
    var users = draftUsers();
    Array.prototype.forEach.call(picturesCard.querySelectorAll(".picture-item"), function (item) {
      var sha = item.getAttribute("data-sha");
      var mine = users[sha] || [];
      var line = item.querySelector("[data-draft-use]");
      if (line) {
        line.textContent = "Editor: " + (mine.length ? mine.map(function (u) { return u.text; }).join(", ") : "not used");
      }
      var savedUses = parseInt(item.getAttribute("data-saved-uses") || "0", 10);
      var replace = item.querySelector(".picture-replace");
      var remove = item.querySelector('[data-pic-act="remove"]');
      var del = item.querySelector('[data-pic-act="delete"]');
      if (replace) { replace.hidden = mine.length === 0; }
      if (remove) { remove.hidden = mine.length === 0; }
      if (del) { del.hidden = mine.length > 0 || savedUses > 0; }
    });
  }

  function addToPictureList(result) {
    if (!picturesCard || !result.image_sha256) { return; }
    var ul = picturesCard.querySelector(".picture-list");
    var tpl = document.getElementById("tpl-picture");
    if (!ul || !tpl) { return; }
    var exists = ul.querySelector('[data-sha="' + result.image_sha256 + '"]');
    if (exists) { refreshPictures(); return; }
    var item = tpl.content.firstElementChild.cloneNode(true);
    item.setAttribute("data-sha", result.image_sha256);
    item.setAttribute("data-saved-uses", "0");
    var holder = item.querySelector(".picture-thumb");
    var img = document.createElement("img");
    img.className = "candidate-img";
    img.src = "/static/" + result.image_path;
    img.width = 64;
    img.height = 64;
    img.alt = "";
    holder.appendChild(img);
    item.querySelector(".picture-size-text").textContent =
      (result.width && result.height ? result.width + "×" + result.height + " px" : "") +
      (result.size ? ", " + (Math.round(result.size / 102.4) / 10) + " KB" : "");
    item.querySelector(".picture-saved-use").textContent = "Saved ballot: not used";
    item.querySelector(".picture-file-name").textContent = result.image_path;
    item.querySelector(".picture-file-name").nextElementSibling.nextElementSibling.textContent = result.image_sha256;
    ul.appendChild(item);
    var empty = picturesCard.querySelector(".picture-empty");
    if (empty) { empty.hidden = true; }
    refreshPictures();
  }

  function pictureNote(item, text) {
    var el = item.querySelector(".picture-row-note");
    if (el) { el.textContent = text || ""; }
  }

  if (picturesCard) {
    picturesCard.addEventListener("click", function (event) {
      var button = event.target.closest("[data-pic-act]");
      if (!button) { return; }
      var item = button.closest(".picture-item");
      var sha = item.getAttribute("data-sha");
      var act = button.getAttribute("data-pic-act");
      if (act === "remove") {
        (draftUsers()[sha] || []).forEach(function (u) {
          setPicture(u.row, "", "", "");
          note(u.row, "Picture removed. Save the ballot to keep this change.");
        });
        pictureNote(item, "Removed from the candidate in the editor. Save the ballot to keep this change.");
      } else if (act === "delete") {
        deletePicture(item, sha, "");
      }
    });

    picturesCard.addEventListener("change", function (event) {
      var input = event.target;
      if (!input.classList || !input.classList.contains("picture-file")) { return; }
      var item = input.closest(".picture-item");
      var sha = item.getAttribute("data-sha");
      var file = input.files && input.files[0];
      input.value = "";
      var rows = (draftUsers()[sha] || []).map(function (u) { return u.row; });
      if (!file || !rows.length) { return; }
      // Reuse the editor's own uploader; the note shows in this picture's row.
      var holder = { querySelector: function (sel) { return item.querySelector(sel === ".editor-note" ? ".picture-row-note" : sel); } };
      sendPicture(file, rows, holder);
    });
  }

  function deletePicture(item, sha, typedCode) {
    pictureNote(item, "Deleting...");
    var data = new FormData();
    data.append("csrf_token", form.getAttribute("data-csrf"));
    data.append("sha256", sha);
    var code = typedCode || takeCode();
    if (code) { data.append("totp", code); }
    callServer(form.getAttribute("data-delete-url"), data).then(function (result) {
      if (result.ok) {
        clearCode();
        item.parentNode.removeChild(item);
      } else if (result.code_needed) {
        pictureNote(item, result.message);
        askCode(item.querySelector(".picture-row-note"), "Authenticator code", function (typed) {
          deletePicture(item, sha, typed);
        });
      } else {
        pictureNote(item, result.message || "The picture could not be deleted.");
      }
    });
  }

  form.addEventListener("submit", renumber);
  renumber();
  try {
    if (window.location.search.indexOf("saved=1") !== -1 && window.history && window.history.replaceState) {
      window.history.replaceState(null, "", window.location.pathname + window.location.hash);
    }
  } catch (e) { /* the address bar is cosmetic */ }
})();
