# Known Issues

Each item below was verified against the current codebase on `master`:

1. **Admin candidate picture upload sometimes fails on the first send and succeeds on retry (cause unknown)**
   - Observed during admin ballot editing (`POST /admin/ballot/picture` in `app/admin/routes.py` and `sendPicture` in `app/static/ballot-editor.js`). An initial upload attempt can intermittently fail and then succeed when sent again; the underlying cause has not been isolated.

2. **Progress-strip check marks appear at the wrong times on unopposed or out-of-order screens**
   - In `app/static/review.js` (`render()`), segment completion is computed as `var done = s < reachable && s !== current;` where `reachable = firstIncomplete()`. Because check marks depend on `firstIncomplete()` and hide on the current screen, an unopposed screen (pre-selected from load) or a screen completed out of order does not display its check mark independently, and revisiting an already-completed screen removes its check mark while focused.

3. **"Reload the page" on a stale form does not recover**
   - While voter ballot/review/logout stale-form responses were updated in `app/voter/routes.py` (`STALE_FORM_ERROR` with a `Start again` link to `/`), Flask's generic 400 handler in `app/__init__.py` (`bad_request_error`) and `app/ballot_form.py` still tell users `"Reload the page and try again."` Reloading a failed `POST` resends the stale submission instead of fetching a fresh page.

4. **Progress numbers are missing in some older Safari and Firefox versions**
   - In `app/static/app.css` (`.screen-seg-check::before`), segment numbers use CSS Generated Content Level 3 alt-text syntax: `content: counter(bal-seg) / "";`. Browsers that do not support the `/ ""` alt-text syntax (older Safari and Firefox releases) drop the declaration and render blank progress segments.

5. **Some text breaks or overflows at very large text sizes on narrow screens**
   - At 200%–300% text scaling on 320 px–360 px viewports, `overflow-wrap: anywhere` in `app/static/app.css` forces mid-word breaks on long strings, and non-voter/admin views or edge-case large-text layouts outside the tested voter checkpoints can still break awkwardly or overflow.
