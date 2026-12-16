# HTTP Contract: Voter Portal

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

Server-rendered HTML. No JSON API, no JavaScript framework, no third-party assets. All
state-changing requests are `POST` with a CSRF token. Choices stay in the browser until
the single final `/vote` POST.

## Common behaviour

- Base URL is the official HTTPS domain served by Caddy.
- Voter cookie: `v_session`, value is the 32-byte token; `HttpOnly`, `Secure`,
  `SameSite=Lax`, `Path=/`, no `Domain`, session cookie (no long expiry). The server
  stores only `sha256(token)`.
- CSRF: every `POST` carries `csrf_token` in the form. The token is signed with
  `SECRET_KEY` and bound to the current session (or to a short-lived signed cookie on the
  login form). Invalid/missing token returns `400` with a generic page and performs no
  database write.
- Pages that contain voter data, ballot choices or authenticated results send:
  `Cache-Control: no-store`, `Pragma: no-cache`, `Expires: 0`.
- Global headers (also set by Caddy):
  `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self';
  img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none';
  object-src 'none'`,
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`, `Permissions-Policy: geolocation=(), camera=(),
  microphone=()`.
- Expected domain rejections render a page with `200` (or `400` for a malformed form);
  they never become a `500`. Unexpected errors render a generic `500` page with no
  parameter values.
- No matric number, dormant code, token, choice or email appears in a URL, query string, page
  title, log line or referrer. A voter name is subject to the same prohibition in those
  locations and may appear in page content only on the authenticated ballot, its review
  section and the confirmation page for the same voting session.

## Routes

### `GET /`

Login page.

- If a valid active voting session cookie exists, redirect `303` to `/ballot`; if a valid results session exists, redirect `303` to `/results`.
- If a valid complete session exists, redirect `303` to `/done`.
- Otherwise render the login form: `matric_number`, `csrf_token`.
- Shows no turnout figures.
- `Cache-Control: no-store`.

### `POST /login`

Form: `matric_number`, `csrf_token`.

The app normalizes the matric number (trim, uppercase), generates a session token, and
calls the existing three-argument `voter_login($1, $2, $3)` with the matric number,
SQL `NULL` bound as the ignored code argument, and the session hash. The HTTP form accepts
no code or password, and no new database overload or grant is needed.

| Function status | Response |
| --- | --- |
| `ok`, `mode=voting` | `303` to `/ballot`; set `v_session` cookie; the response does not contain the name |
| `ok`, `mode=results` | `303` to `/results`; set `v_session` cookie; no name is returned or displayed |
| `invalid_credentials` | `200` login page with one generic message: "Matric number is not valid." No hint whether the matric exists and no name |
| `already_voted` | `200` already-voted page with no name or voting-period counts; no session is created and any stale cookie is cleared |
| `polls_not_open` | `200` "Polls are not open yet" page with the announced opening time and no name |
| `polls_closed` | `200` polls-closed page with no name |

For draft, after-T voting login, or closed `admin_only` results mode, the database returns
the state page before matric lookup, so unknown and eligible matrics receive the same
response. During an available login mode, every unknown/ineligible matric receives the
same `invalid_credentials` response.

The generic message is identical for every unknown, ineligible or malformed matric, so
the response cannot be used to discover whether it exists. A failed login creates no
session.

Only `ok`, `mode=voting` creates the session through which the normalized roster name may
be read. Consequently, anyone who submits an eligible unvoted matric while polls are open
can reach that voter's named ballot; the operator accepted this disclosure on before the election.

**Superseded 2026-11-04: dormant, not built** Reason: the former `code` form field, HMAC,
wrong/void/expired-code handling and cooldown response belong to dormant code authentication.

### `GET /ballot`

Requires an active `v_session`.

- Calls `voter_ballot`.
- Shows a banner `Voting as <name>` using the normalized roster name and a log-out link;
  the link is implemented as a CSRF-protected `POST /logout` control so the token never
  enters a URL.
- Renders every position in one form, one page and one DOM with nominated candidates only.
  Self-hosted `review.js` progressively shows one screen at a time; without JavaScript all
  positions remain visible together on the page.
- An optional positive integer `group` on a position is presentation-only. Positions with the
  same group share one screen, whose sequence position is the lowest `display_order` among
  its positions; positions inside it follow `display_order`. Every ungrouped position gets
  its own screen. Partial grouping is valid, and with no groups every position is its own screen.
- Previous and Next navigate locally. Next is disabled until every contested position on the
  current screen has a selection; a locked pre-selected sole candidate counts as complete.
  A clear message names every missing position on that screen.
- Shows a progress bar with one segment per screen. Completed segments are filled and carry
  a check mark, the current segment is marked, and later segments are empty. Colour is never
  the only state indicator: each segment has an ARIA label or visually hidden state text.
  There is no visible step counter or `Step X of N` text. Completed segments are controls that
  reopen their screens; later segments cannot be used to skip ahead.
- No contested candidate is checked on an initial render. The only server-rendered checked
  controls are locked sole-candidate positions and, after rejection, the voter's own submitted
  selections. The form uses `autocomplete="off"`, and on every load `review.js` resets each
  control to its server-rendered checked state so reload or back navigation cannot revive a
  browser-restored choice. A position with exactly one candidate remains pre-selected and
  locked with an "Unopposed" note, and a successful form value carries it despite the locked
  visible control.
- Each candidate may have one optional vetted same-origin digest-named WebP picture, but its
  `src` is set by `review.js` only when its screen becomes active. There is no inline script,
  no Against or Abstain option, and a missing optional picture does not prevent use.
- After the last screen, `review.js` shows one compact review list without sending anything.
  It repeats `Voting as <name>` and has one row per position with the title, selected candidate
  name, a small picture only for that selected candidate when present, an "Unopposed" mark when
  applicable, and a Change link that opens that position's screen. No image other than those
  already viewed for the selected candidates is loaded for review; nothing is stored on the server.
- If review has an incomplete position, every incomplete row is flagged and every incomplete
  position is also listed as a direct link that opens its screen at that position. The final
  submit remains disabled while anything is missing, so the voter never has to traverse
  Previous and Next to find an omission.
- The form posts once to `/vote` with `choice_<position_id>` fields and `csrf_token`. A
  successful form value carries each locked unopposed selection.
- Does not display turnout or any vote counts.
- `Cache-Control: no-store`.

If the session is invalid/expired, redirect `303` to `/` with a generic "session ended"
notice. If the election is still draft, render the "polls are not open yet" page. If
polls are closed and the session was not issued before T, render the polls-closed page;
an unexpired session issued before T may still load the ballot until T plus the frozen
individual session window, matching `cast_vote`.

### `POST /logout`

Requires an active `v_session` and `csrf_token`. Calls `voter_logout`, clears the cookie
and redirects `303` to `/`. It returns or logs no matric number or name.

### `POST /vote`

Requires an active `v_session`. Form fields: `choice_<position_id>` for every position,
`csrf_token`.

The app builds the ballot array from the form and calls `cast_vote`. The unopposed
selection is not synthesized server-side: it must be present in the submitted fields like
every other position selection.

| `cast_vote` status | Response |
| --- | --- |
| `ok` | `303` to `/done`; session is now `complete`; clear no cookie yet so the confirmation can read it |
| `invalid_ballot` | `200` server-rendered ballot rejection page with a message naming the missing or invalid positions (position titles only, never a choice id). It restores the voter's submitted selections that match rendered candidates and never pre-checks another contested choice. Every incomplete review row is flagged, every incomplete position is listed as a direct link that opens its screen at that position, final submit remains disabled, and the first incomplete screen opens. A missing or altered unopposed selection is rejected under the same rule; re-rendering restores that sole candidate pre-selected and locked. Nothing was stored; the session remains usable |
| `already_voted` | `200` already-voted page with no name or counts |
| `polls_closed` | `200` polls-closed page with no name |
| `invalid_session` | `303` to `/` with "Your session ended. Log in again." |

There is exactly one ballot POST. The review step is client-side; no intermediate
server-side draft exists.

### `GET /done`

Requires a `complete` session cookie.

- Calls `voter_confirmation`.
- Shows the normalized roster name from that complete session as `Voting as <name>`.
- Shows a confirmation that does **not** repeat the choices.
- Shows no registered, voted, turnout, per-position or per-candidate figures.
- `Cache-Control: no-store`.

If the session is not complete, redirect `303` to `/`.

### `GET /closed`

Public polls-closed page when the election is `closed`.

- Shows the official result-release message and the published closing time T.
- Does not show tallies, turnout or any count unless the viewer is on the authenticated
  results page.
- When voter results are allowed, instructs the voter to log in with their matric number.
- `Cache-Control: no-store`.

### `GET /results`

Requires a valid matric-authenticated results session. Available only after committed
close and only when `results_audience = 'voters'`.

- Calls `voter_results`.
- Shows count-only per-position candidate results with optional same-origin digest-named
  WebP pictures; shows no Against or Abstain entry or percentage. For a position with
  exactly one candidate, labels that candidate "Elected unopposed"; the candidate's count
  equals accepted ballots cast without exposing an additional turnout or ballot-count field.
- Shows no reconciliation data, ballot rows or voter identities.
- Shows no voter name.
- `Cache-Control: no-store`.

### `GET /verify`

Public election-information page (FR-002/FR-014).

- Always shows election name, status (`draft`/`open`/`closed`), scheduled opening and
  the individual session window and grace derived as equal to it. From the open commit onward, also shows actual `opens_at`, `closes_at`,
  `published_closes_at` and `published_window_minutes`; those committed T/window values
  are absent while draft. It states that the scheduled opening is a manual not-before gate
  and that the full published window starts at actual opening; no scheduled closing estimate
  is shown.
- From the roster-freeze commit onward, shows `roster_hash`, immutable
  `initial_voter_count`, current `voter_count`, and `post_freeze_additions_count`.
- While draft, does not receive or show `ballot_hash`, even if the ballot was explicitly
  frozen. From the open commit onward, shows `ballot_hash` and `published_at`.
- Until close, does not receive or show `roster_additions_hash`. Once closed, shows the
  finalized hash returned by `public_election_info()`.
- Shows no turnout, no per-position counts, and never lists individual voter identities.
- Never shows a voter name.
- The roster-verification counts above are the sole voter/public count exception while voting is open.
- Before each publication point, shows "not yet published" for that hash.
- Every timestamp is formatted as a readable election-local time; the page names the
  configured election timezone once and never prints a raw database ISO timestamp.
- `Cache-Control: no-store`.

### `GET /healthz`

Unauthenticated health check for the deploy script and systemd.

- Returns `200` with `ok` if the app can run `SELECT 1` through the voter pool.
- Returns `503` otherwise.
- Does not touch election tables, does not reveal versions or connection details.

### `GET /static/<path>`

Self-hosted CSS, the review script and operator-preloaded candidate pictures.

- `Cache-Control: public, max-age=86400` for versioned assets.
- Candidate pictures are vetted WebP files, about 400 px square and at most 100 KB, named
  by their SHA-256 digest and served from the same origin. There is no upload route.
- No source maps in production.
- No third-party URLs, fonts, images or scripts.

## Page inventory

| Page | Template | Turnout shown? | Ballot data shown? |
| --- | --- | --- | --- |
| Login | `voter/login.html` | No | No |
| Ballot + review | `voter/ballot.html` | No | Own normalized name and positions/choices only |
| Confirmation | `voter/done.html` | No | Own normalized name; no choices repeated |
| Already voted | `voter/already_voted.html` | No | No name or ballot data |
| Polls closed | `voter/closed.html` | No | No name or ballot data |
| Results (authenticated, post-close) | `voter/results.html` | Closed candidate counts only | Candidate results only; no name |
| Verify | `voter/verify.html` | Roster-verification counts only | No name or ballot data |
| Generic error | `voter/error.html` | No | No |

## Prohibited responses

- No voter/public page, fragment or header reveals voted, turnout, per-position or
  per-candidate counts while the election is open; `/verify` roster-verification counts
  published at roster freeze are the sole exception.
- No page accepts a voter-entered email address.
- No login failure, already-voted, not-open, closed, results, verify or error page displays
  a voter name.
- No page caches a ballot or confirmation.
- No page loads a third-party script, style, font or image; optional candidate pictures
  are served from the same origin.
- No redirect places a code, token or matric number in the URL.
