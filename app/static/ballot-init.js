// app/static/ballot-init.js
// Loaded synchronously in <head> (self-hosted, no inline script). Marks the page as
// script-capable before the body is parsed so the grouped ballot screens render one at a
// time with no flash and no image requests for screens that are not showing. Without
// JavaScript this never runs and every position stays visible in the single form.
document.documentElement.classList.add("js");
