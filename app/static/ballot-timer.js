(function () {
  "use strict";

  var timer = document.getElementById("voting-timer");
  if (!timer) {
    return;
  }

  var remainingEl = document.getElementById("voting-timer-remaining");
  var warningEl = document.getElementById("voting-timer-warning");
  var rawExpiry = timer.getAttribute("data-expires-at") || "";
  var expiresAt = Date.parse(rawExpiry);
  if (!Number.isFinite(expiresAt)) {
    expiresAt = Date.parse(rawExpiry.replace(" ", "T"));
  }
  if (!Number.isFinite(expiresAt)) {
    remainingEl.textContent = "Time limit unavailable";
    return;
  }

  // T336: measure the phone clock against the server's time at page render, once, at load. A phone
  // that is minutes fast or slow then still counts down the server's remaining time. Without a usable
  // server time the offset is 0 (the old behaviour).
  var serverNow = Date.parse(timer.getAttribute("data-server-now") || "");
  var clockOffset = Number.isFinite(serverNow) ? serverNow - Date.now() : 0;

  var warningSeconds = 120;
  var redirecting = false;

  function pad(value) {
    return value < 10 ? "0" + value : String(value);
  }

  function render() {
    var remaining = expiresAt - (Date.now() + clockOffset);
    if (remaining <= 0) {
      remainingEl.textContent = "0:00";
      warningEl.classList.remove("hidden");
      if (!redirecting) {
        redirecting = true;
        window.location.replace("/?reason=expired");
      }
      return;
    }

    var totalSeconds = Math.ceil(remaining / 1000);
    var hours = Math.floor(totalSeconds / 3600);
    var minutes = Math.floor((totalSeconds % 3600) / 60);
    var seconds = totalSeconds % 60;
    remainingEl.textContent = hours > 0
      ? hours + ":" + pad(minutes) + ":" + pad(seconds)
      : minutes + ":" + pad(seconds);

    if (totalSeconds <= warningSeconds) {
      warningEl.classList.remove("hidden");
    }
  }

  render();
  window.setInterval(render, 1000);
  window.addEventListener("pageshow", render);
  window.addEventListener("focus", render);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      render();
    }
  });
})();
