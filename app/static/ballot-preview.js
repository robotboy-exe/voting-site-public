// app/static/ballot-preview.js
// Stepper for the admin "Preview of the saved ballot" phone frame. Self-hosted, no inline script.
// The frame works without this script (swipe sideways); the script adds Previous / Next, the
// "Screen N of M" count and the dots, and keeps them in step with swiping. Nothing here is saved.
(function () {
  "use strict";
  var root = document.getElementById("phone-preview");
  if (!root) { return; }
  var screens = document.getElementById("phone-screens");
  var count = document.getElementById("phone-count");
  var dots = Array.prototype.slice.call(root.querySelectorAll(".phone-dot"));
  var prev = root.querySelector('[data-preview-step="-1"]');
  var next = root.querySelector('[data-preview-step="1"]');
  var total = screens.children.length;

  function current() {
    var width = screens.clientWidth || 1;
    return Math.max(0, Math.min(total - 1, Math.round(screens.scrollLeft / width)));
  }

  function show() {
    var at = current();
    if (count) { count.textContent = "Screen " + (at + 1) + " of " + total; }
    dots.forEach(function (dot, i) { dot.classList.toggle("is-on", i === at); });
    if (prev) { prev.disabled = at === 0; }
    if (next) { next.disabled = at >= total - 1; }
  }

  function go(step) {
    var to = Math.max(0, Math.min(total - 1, current() + step));
    var left = to * screens.clientWidth;
    try { screens.scrollTo({ left: left, behavior: "smooth" }); }
    catch (e) { screens.scrollLeft = left; }
  }

  var waiting = false;
  screens.addEventListener("scroll", function () {
    if (waiting) { return; }
    waiting = true;
    var run = window.requestAnimationFrame || function (fn) { return setTimeout(fn, 50); };
    run(function () { waiting = false; show(); });
  });
  window.addEventListener("resize", show);
  root.addEventListener("click", function (event) {
    var button = event.target.closest("[data-preview-step]");
    if (button && !button.disabled) { go(parseInt(button.getAttribute("data-preview-step"), 10)); }
  });
  screens.addEventListener("keydown", function (event) {
    if (event.key === "ArrowRight") { go(1); event.preventDefault(); }
    else if (event.key === "ArrowLeft") { go(-1); event.preventDefault(); }
  });

  show();
  // After a successful save the page is opened on this card (#ballot-preview): make sure it is in view.
  try {
    if (window.location.hash === "#ballot-preview") {
      var card = document.getElementById("ballot-preview");
      if (card && card.scrollIntoView) { card.scrollIntoView(); }
    }
  } catch (e) { /* the browser's own jump to the anchor already did the job */ }
})();
