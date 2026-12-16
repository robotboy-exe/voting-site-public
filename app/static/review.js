// app/static/review.js
// Grouped ballot screens and the mandatory client-side review step (T171, T241).
// Strictly vanilla JavaScript, self-hosted, no third-party assets, no telemetry, no storage.
// Every position stays in the one server-rendered form and DOM; this script only shows one
// screen at a time, enables navigation, builds the review and never sends anything itself.
// Without JavaScript the same form shows every position and "Review Selections" posts to /review.

document.addEventListener("DOMContentLoaded", function () {
  var ballotForm = document.getElementById("ballot-form");
  var ballotSection = document.getElementById("ballot-section");
  var reviewSection = document.getElementById("review-section");
  var reviewList = document.getElementById("review-list");
  var btnReview = document.getElementById("btn-review");
  var btnEdit = document.getElementById("btn-edit");
  var btnSubmit = document.getElementById("btn-submit");
  var btnPrev = document.getElementById("btn-prev");
  var btnNext = document.getElementById("btn-next");
  var hint = document.getElementById("screen-hint");
  var progress = document.getElementById("screen-progress");
  var errorAlert = document.getElementById("ballot-error");

  if (!ballotForm || !reviewSection || !btnReview || !btnEdit) {
    return;
  }

  var screens = Array.prototype.slice.call(ballotForm.querySelectorAll(".ballot-screen"));
  var current = 0;

  // ---- helpers --------------------------------------------------------------------------

  function cardsOf(screen) {
    return Array.prototype.slice.call(screen.querySelectorAll(".position-card"));
  }

  function isChosen(card) {
    if (card.getAttribute("data-unopposed") === "true") {
      return true; // the locked sole candidate is complete from the start
    }
    var radios = card.querySelectorAll('input[type="radio"]');
    for (var i = 0; i < radios.length; i++) {
      if (radios[i].checked) {
        return true;
      }
    }
    return false;
  }

  function missingTitles(screen) {
    return cardsOf(screen).filter(function (c) { return !isChosen(c); }).map(function (c) {
      return c.getAttribute("data-position-title") || "Position";
    });
  }

  function screenComplete(index) {
    return missingTitles(screens[index]).length === 0;
  }

  // Index of the first incomplete screen, or screens.length when every screen is complete.
  function firstIncomplete() {
    for (var i = 0; i < screens.length; i++) {
      if (!screenComplete(i)) {
        return i;
      }
    }
    return screens.length;
  }

  function hideError() {
    if (errorAlert) {
      errorAlert.classList.add("hidden");
      errorAlert.textContent = "";
    }
  }

  // Candidate pictures: only the active screen has image sources set.
  function loadImages(screen) {
    var imgs = screen.querySelectorAll("img.candidate-img");
    for (var i = 0; i < imgs.length; i++) {
      var pending = imgs[i].getAttribute("data-src");
      if (pending && !imgs[i].getAttribute("src")) {
        imgs[i].setAttribute("src", pending);
      }
    }
  }

  function parkImages(screen) {
    var imgs = screen.querySelectorAll("img.candidate-img");
    for (var i = 0; i < imgs.length; i++) {
      var src = imgs[i].getAttribute("src");
      if (src) {
        imgs[i].setAttribute("data-src", src);
        imgs[i].removeAttribute("src");
      }
    }
  }

  // ---- screen state -----------------------------------------------------------------------

  function render() {
    var reachable = firstIncomplete(); // screens up to and including this one may be opened
    var multi = screens.length > 1;
    var last = current === screens.length - 1;
    var currentMissing = missingTitles(screens[current]);

    for (var i = 0; i < screens.length; i++) {
      var isCurrent = i === current;
      screens[i].classList.toggle("is-current", isCurrent);
      if (isCurrent) {
        loadImages(screens[i]);
      }
    }

    if (progress) {
      progress.classList.remove("hidden");
      var segs = progress.querySelectorAll(".screen-seg");
      for (var s = 0; s < segs.length; s++) {
        var done = s < reachable && s !== current;
        var status = s === current ? "current" : (done ? "completed" : "later");
        var btn = segs[s].querySelector(".screen-seg-btn");
        var text = segs[s].querySelector(".screen-seg-status");
        segs[s].className = "screen-seg screen-seg-" + status;
        if (text) { text.textContent = status; }
        if (s === current) { btn.setAttribute("aria-current", "step"); } else { btn.removeAttribute("aria-current"); }
        btn.disabled = s > reachable; // reopening a completed screen is fine; skipping ahead is not
      }
    }

    if (btnPrev) { btnPrev.classList.toggle("hidden", !multi || current === 0); }
    if (btnNext) {
      btnNext.classList.toggle("hidden", !multi || last);
      btnNext.disabled = currentMissing.length > 0;
    }
    // The Review control exists only on the last screen once JavaScript runs.
    btnReview.classList.toggle("hidden", !last);
    btnReview.disabled = firstIncomplete() < screens.length;

    if (hint) {
      if (currentMissing.length > 0) {
        hint.textContent = "Choose a candidate for: " + currentMissing.join(", ") + ".";
        hint.classList.remove("hidden");
      } else if (last && btnReview.disabled) {
        hint.textContent = "Some earlier positions need a choice.";
        hint.classList.remove("hidden");
      } else {
        hint.textContent = "";
        hint.classList.add("hidden");
      }
    }
  }

  function goTo(index, focus) {
    var limit = Math.min(index, firstIncomplete(), screens.length - 1); // never skip ahead
    current = Math.max(0, limit);
    render();
    if (focus) {
      screens[current].focus();
    }
  }

  function showBallot() {
    reviewSection.classList.add("hidden");
    ballotSection.classList.remove("hidden");
  }

  // ---- review -----------------------------------------------------------------------------

  function buildReview() {
    reviewList.innerHTML = "";
    var anyIncomplete = false;

    screens.forEach(function (screen, screenIndex) {
      cardsOf(screen).forEach(function (card) {
        var title = card.getAttribute("data-position-title") || "Position";
        var radios = card.querySelectorAll('input[type="radio"]');
        var chosen = null;
        for (var j = 0; j < radios.length; j++) {
          if (radios[j].checked) { chosen = radios[j]; break; }
        }

        var item = document.createElement("li");
        item.className = "review-item";
        var heading = document.createElement("strong");
        heading.textContent = title + ": ";

        var link = document.createElement("a");
        link.className = "review-change";
        link.setAttribute("href", "#screen-" + (screenIndex + 1));
        link.setAttribute("data-screen", String(screenIndex + 1));

        if (!chosen) {
          anyIncomplete = true;
          item.className += " review-incomplete";
          var flag = document.createElement("span");
          flag.className = "review-flag";
          flag.textContent = "Not chosen yet";
          item.appendChild(heading);
          item.appendChild(flag);
          link.textContent = " Choose";
          item.appendChild(link);
          reviewList.appendChild(item);
          return;
        }

        var labelElem = chosen.closest(".choice-label");
        var textElem = labelElem ? labelElem.querySelector(".choice-text") : null;
        var image = labelElem ? labelElem.querySelector("img.candidate-img") : null;

        // The chosen candidate's same-origin picture, copied from the ballot form. Its source
        // may be parked in data-src if that screen is not showing.
        var imageSrc = image ? (image.getAttribute("src") || image.getAttribute("data-src")) : null;
        if (imageSrc) {
          var pic = document.createElement("img");
          pic.className = "candidate-img";
          pic.setAttribute("src", imageSrc);
          pic.setAttribute("alt", image.getAttribute("alt") || "");
          pic.setAttribute("width", image.getAttribute("width") || "");
          pic.setAttribute("height", image.getAttribute("height") || "");
          item.appendChild(pic);
        }

        var choiceSpan = document.createElement("span");
        choiceSpan.textContent = textElem ? textElem.textContent.trim() : chosen.value;
        item.appendChild(heading);
        item.appendChild(choiceSpan);

        // Unopposed mark: the locked sole candidate is part of the ballot like any selection.
        if (card.getAttribute("data-unopposed") === "true") {
          var mark = document.createElement("span");
          mark.className = "unopposed-mark";
          mark.textContent = " (Unopposed)";
          item.appendChild(mark);
        }
        link.textContent = " Change";
        item.appendChild(link);
        reviewList.appendChild(item);
      });
    });

    if (btnSubmit) { btnSubmit.disabled = anyIncomplete; }
  }

  btnReview.addEventListener("click", function (event) {
    // The button is a real submit to /review for voters without JavaScript; with it the
    // review is shown on this page and nothing is sent.
    event.preventDefault();
    hideError();
    var open = firstIncomplete();
    if (open < screens.length) {
      goTo(open, true);
      return;
    }
    buildReview();
    ballotSection.classList.add("hidden");
    reviewSection.classList.remove("hidden");
    window.scrollTo(0, 0);
  });

  reviewList.addEventListener("click", function (event) {
    var link = event.target.closest ? event.target.closest("a.review-change") : null;
    if (!link) { return; }
    event.preventDefault();
    showBallot();
    goTo(parseInt(link.getAttribute("data-screen"), 10) - 1, true);
    window.scrollTo(0, 0);
  });

  btnEdit.addEventListener("click", function () {
    showBallot();
    render();
    window.scrollTo(0, 0);
  });

  // ---- navigation -------------------------------------------------------------------------

  if (btnPrev) {
    btnPrev.addEventListener("click", function () { hideError(); goTo(current - 1, true); window.scrollTo(0, 0); });
  }
  if (btnNext) {
    btnNext.addEventListener("click", function () {
      if (btnNext.disabled) { return; }
      hideError();
      goTo(current + 1, true);
      window.scrollTo(0, 0);
    });
  }
  if (progress) {
    progress.addEventListener("click", function (event) {
      var button = event.target.closest ? event.target.closest(".screen-seg-btn") : null;
      if (!button || button.disabled) { return; }
      hideError();
      goTo(parseInt(button.getAttribute("data-seg-button"), 10) - 1, true);
    });
  }
  ballotForm.addEventListener("change", function () { render(); });

  // ---- start and history restoration ------------------------------------------------------

  function startIndex() {
    var fromHash = /^#screen-(\d+)$/.exec(window.location.hash || "");
    if (fromHash) {
      return parseInt(fromHash[1], 10) - 1;
    }
    return parseInt(ballotForm.getAttribute("data-start-screen") || "1", 10) - 1;
  }

  function start(focusFirstIncomplete) {
    // Reset every control to its server-rendered state: a locked sole candidate and the
    // valid selections the server echoed back after a rejection survive, nothing else does.
    ballotForm.reset();
    showBallot();
    screens.forEach(parkImages); // render() sets the sources of the screen being opened
    var wanted = startIndex();
    goTo(isNaN(wanted) ? 0 : wanted, focusFirstIncomplete);
  }

  var hadServerError = !!(errorAlert && !errorAlert.classList.contains("hidden") && errorAlert.textContent.trim());
  start(hadServerError || /^#screen-\d+$/.test(window.location.hash || ""));

  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      start(false);
    }
  });
});
