# HTTP Contract: Administration Pages

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

The admin console is served on a separate address (for example `admin.<official-domain>`)
and is not linked from the voter portal. It uses the `admin_app` database role, which has
no table privileges. No observer login, credential or page is provisioned. An inert
database role named `reporting` may remain for schema continuity but has no deployed pool.

## Common behaviour

- Admin cookie: `a_session`, value is a 32-byte token; `HttpOnly`, `Secure`,
  `SameSite=Strict`, `Path=/admin`. The server stores only `sha256(token)` in
  `admin_session`.
- Every authenticated admin request except `GET/POST /admin/login` calls `admin_touch` in its own transaction and commits it before
  any lifecycle-function transaction begins. If it returns `stale` or `invalid_session`,
  the app clears the cookie and redirects to `/admin/login` with a generic message.
- Idle timeout: `election.admin_idle_minutes` since `last_seen_at`.
- Step-up: sensitive forms show an "Authenticator code" field (`totp`) beside the action's
  button. When a code is typed, the app verifies the TOTP exactly as `POST /admin/step-up`
  does and calls `admin_step_up` in its own committed transaction. It then starts a new
  transaction for the sensitive function, which locks election before admin session and
  checks that `step_up_at` is no older than `election.step_up_minutes`; the database, not
  the app, decides whether the period is fresh. A wrong code is refused before the action runs.
- Same-page refusal for a code (T286, T295, T300): an action refused for want of a fresh code
  is never answered with a redirect, because the redirect target is a plain GET and would
  drop what was typed. The app answers `200` with the same page, every typed value still in
  its field, the message "Enter your authenticator code to <do this>." (or "That authenticator
  code was not accepted. Enter the current 6-digit code from your app.") directly above that
  form's code box, and focus on that box. Nothing is written. A chosen file cannot be kept by a
  page, so the roster import message says to choose the file again. A confirmation box is
  never carried over: after a refusal it is shown unticked, and the server still requires it.
  This covers the lifecycle schedule, open, extend and close; settings; roster import, freeze
  and add-voter; ballot save and freeze; picture upload and delete (as JSON, below); and
  results certification. Success messages are read back from the database ("Voting window
  saved: 120 minutes"). `/admin/step-up` still exists but no action redirects to it.
- CSRF: every `POST` carries a signed `csrf_token` bound to the admin session. A missing,
  forged or wrong-context token returns `400` with no database write and no new token (T296).
  The one exception is a token whose signature and context are valid and only too old
  (itsdangerous `SignatureExpired`) on the three ballot-editor calls (`POST /admin/ballot`,
  `POST /admin/ballot/picture`, `POST /admin/ballot/picture/delete`): the app checks the
  session with the read-only `admin_status` (never `admin_touch`, so `last_seen_at` is not
  written), and a live session gets the page (or JSON) renewed with a fresh token so typed
  edits are not lost; a dead session is signed out. Nothing is acted on in either case.
- All admin pages send `Cache-Control: no-store`, the same CSP as the voter pages, and
  the global security headers.
- No code, token, password or TOTP secret is placed in a URL, log line or referrer.
- Voter names appear only in roster administration and the restricted reconciliation
  addendum; they never appear in an admin log line or any other admin list.
- Expected domain rejections render `200` with a clear message; unexpected errors render
  a generic `500` with no values.

## Authentication

### `GET /admin/login`

Renders `username` (fixed to the chairman, or hidden), `password`, `totp`, `csrf_token`.
No hint about whether a username exists (there is only one).

### `POST /admin/login`

1. The app verifies the password against the scrypt hash in `ADMIN_PASSWORD_HASH` and
   the TOTP against `ADMIN_TOTP_SECRET` (PyOTP, ±1 step).
2. On success, generate an admin token, call `admin_start_session(sha256(token))`, set
   `a_session`, redirect `303` to `/admin/`.
3. On failure, render the login page with one generic message; apply a short app-level
   delay/exponential backoff. Never log the password or TOTP.
4. The first two active sessions for the shared credentials coexist, each with its own
   token, idle timeout and step-up state. A successful third login atomically ends the
   oldest active session; that browser is redirected to login on its next request. Every
   audit actor remains `chairman`.

### `POST /admin/logout`

Calls `admin_end_session`, clears the cookie, redirects to `/admin/login`.

### `GET /admin/step-up` and `POST /admin/step-up`

A stand-alone page for entering a fresh TOTP with a `next` value that is validated to be an
internal admin path; the app verifies it, calls `admin_step_up`, and redirects back. `next`
never contains a code, token or voter identity. Since T300 no action redirects here (every
action takes the code beside its own button, see Common behaviour); the page remains
reachable by address.

## Dashboard

### `GET /admin/`

Main dashboard.

- Calls `admin_status`, `admin_turnout` and, while open, `admin_live_tally`.
- Shows status, published T/total window, individual session window and derived grace,
  registered, voted, turnout percentage, roster and ballot hashes, and count-only live
  per-position candidate tallies with optional same-origin pictures.
- Uses `<meta http-equiv="refresh" content="45">`.
- The dashboard refresh calls `admin_touch` and counts as admin activity, so idling on the
  dashboard keeps the session alive; test idle expiry on a page without the meta refresh.
- The live tally reads counts only and writes no snapshot.
- No ballot rows, dormant codes, voter names or voter emails.
- `Cache-Control: no-store`.

### `GET /admin/actions`

Append-only action log, newest first, paginated.

- Calls `admin_list_actions`.
- Shows actor, action, subject id, reason/old-new times and timestamp.
- Never shows voter names, codes, tokens, emails or choices.
- `Cache-Control: no-store`.

## Roster and ballot preparation

### `GET /admin/roster`

Shows immutable initial voter count, current voter count, post-freeze additions count,
import state, freeze state, conflicts from the last import, the public roster hash after
roster freeze, and any administrative-only draft ballot hash. Offers a CSV download template
with header `matric_number,name` and a link to import. This is the only ordinary admin page
that may list voter names, displayed exactly as normalized.

### `POST /admin/roster/import`

Requires step-up.

- Accepts a UTF-8 CSV with header `matric_number,name`; email is neither accepted nor required.
- Rejects files over a small size limit (for example 2 MB) or empty values. Names are
  normalized to Unicode NFC after surrounding Unicode-whitespace trim with case preserved,
  then rejected unless they contain 1 to 200 characters and no control characters.
- Calls `admin_import_roster` with the parsed rows.
- On conflicts, shows the conflicting matric numbers and imports nothing.
- On success, shows imported count and total.
- Never writes the roster to the app log or to disk outside the request.

### `POST /admin/roster/freeze`

Requires step-up. Calls `admin_freeze_roster`, shows the roster hash, immutable
`initial_voter_count` and current `voter_count`, and instructs the chairman to publish them
on `/verify`. After freeze the bulk import
form is disabled. Positions and choices remain editable until ballot freeze.

### `POST /admin/roster/add-voter`

Requires step-up. Callable after roster freeze while the election is not closed.
- Accepts `matric_number`, required `name`, and a required free-text registry or chairman
  `authorization_reference`.
- Applies the same name normalization and validation as roster import; email is neither
  accepted nor required.
- Calls `admin_add_voter`.
- On duplicate matric, displays error that matric already exists.
- Forbids edits or removals of existing voters.
- On success, displays confirmation with updated current voter count. The normalized
  authorization reference is stored immutably in the append-only addition action and the
  full addition appears only in the temporary chairman reconciliation addendum.

### `GET /admin/ballot`

Shows the draft positions and candidate choices: title, display order, optional positive integer
`group`, choice labels, and optional image path/digest metadata for operator-preloaded vetted WebP files. Offers
add/remove position and choice controls, selection of a preloaded image, image preview,
and a freeze button. The preview shows the voter screen sequence: positions with the same group
share a screen placed at that group's lowest display order, positions within it retain display
order, and every ungrouped position has its own screen. Partial grouping and no grouping are valid.
A position with exactly one candidate is valid and the editor previews
it as "Unopposed - sole candidate will be elected unopposed". There is no Against or Abstain
choice; unopposed status is derived from the candidate count rather than stored. Each candidate
row offers a picture control (upload, replace, remove) and the page lists the pictures on the
server with where each is used and a delete for an unused one (below). Screens are runs of
adjacent positions, edited in the Screens list; the saved `group` numbers them.
Editable until ballot freeze even if roster is already frozen.

### `POST /admin/ballot`

Requires step-up. Submits the whole draft ballot as a JSON form payload to
`admin_upsert_ballot`. Validates real candidate choices only, `is_abstain = false`, and
each position's optional `group` as an integer of 1 or greater without an all-or-none rule, plus
paired optional same-origin image path/SHA-256 metadata. Group is presentation-only, is not part
of the ballot hash, and freezes with the position row. The referenced WebP must be
operator-preloaded under its digest filename, operator-vetted at about 400 px square and
at most 100 KB, and verified against its digest before the database call.
The editor accepts and labels a position with exactly one candidate as unopposed without
adding an Against or Abstain choice or a special payload field. On success, redirects `303` to
`/admin/ballot?saved=1#ballot-preview`, where the saved ballot is read back from the database.
Refuses after ballot freeze. A refusal (lapsed code, wrong code, validation) is the same-page answer
described under Common behaviour, with every typed edit kept.

### `POST /admin/ballot/freeze`

Requires step-up. Calls `admin_freeze_ballot` and shows the recorded ballot hash to the
chairman. Freezes positions and choices independently of roster freeze. Once frozen, the
ballot and candidate-image metadata are immutable, and every optional image digest is in
the hash, but the hash is not public on `/verify` until open commits. Answers a lapsed code on the
same page (the freeze form has its own code box); the confirmation box and the irreversibility are unchanged.

### `POST /admin/ballot/picture` and `POST /admin/ballot/picture/delete` (T277, T286, T288, T295)

Script calls from the ballot page (`fetch`, `multipart/form-data`). They answer JSON
`{"ok": bool, "message": text, ...}` and never redirect. Both need the page token (`csrf_token`
from the ballot page, context `admin_ballot_<session>`), a valid admin session, a draft election
with an unfrozen ballot, and a fresh authenticator code, typed in the in-page code field (`totp`
form field, next to Save Ballot or in the row's own code prompt). The code is verified as on
`POST /admin/step-up`; the database function then checks freshness again.

Answers common to both:

| Status | Body | Meaning |
| --- | --- | --- |
| `401` | `{"ok": false, "signed_out": true, "message": ...}`, cookie cleared | No valid admin session (no cookie, ended or idle-expired session). |
| `400` | the plain HTML error page, not JSON, no token | Missing, forged or wrong-context page token (no database write, no new token). |
| `400` | `{"ok": false, "csrf_expired": true, "csrf_token": <fresh>, "message": ...}` | Genuine token, only too old, live session (read-only check): renewed, nothing acted on. |
| `403` | `{"ok": false, "code_needed": true, "message": ...}` | No code, a wrong code, or a lapsed fresh-code period ("Enter your authenticator code to add/delete this picture"). The page opens a code box beside the row and keeps the file or request. |
| `409` | `{"ok": false, "message": ...}` | The ballot is frozen or the election is no longer a draft, or the database refused. |

`POST /admin/ballot/picture` takes one `picture` file (JPEG, PNG or WebP by its bytes, up to 6 MB and
12 million pixels), re-encodes it to a 400 px square WebP of at most 100 KB under its SHA-256 name in
`static/candidates/`, then calls `admin_record_picture_upload` (digest and size only are audited). Also
`400` for an unusable file, `429` while another upload is being processed, `500` when the file could not
be stored or recorded. `200`: `{"ok": true, "image_path", "image_sha256", "width", "height", "size", "message"}`.
The picture is attached to the ballot only when the ballot is saved.

`POST /admin/ballot/picture/delete` takes `sha256` (64 lowercase hex). Order: session, draft check,
digest shape (`400` "not recognised"), file present (`404`), code gate (`403`), a read of the saved ballot
for use (`409` with `in_use: true`), then `admin_record_picture_delete` (the database repeats the session,
fresh-code, draft, digest and in-use checks and writes the digest-only audit row; refusal statuses
`step_up_required`, `ballot_frozen`, `invalid_image`, `picture_in_use` write nothing, proved by Probe 55),
and only then the file is removed (`200` `{"ok": true, "message": "Picture deleted.", "sha256"}`).
The audit row comes first on purpose, so a removed file always has a record; the delete/save race is
accepted and takes no lock: a ballot save that attaches this very picture in the instant between the
database check and the file removal leaves the saved ballot pointing at a file that is gone, which the
next save, freeze or open reports as a missing picture and the preview marks as "Picture not shown" (T301).

## Codes and sending

**Superseded 2026-11-04: dormant, not built**

**Reason**: Active voter authentication uses matric number alone. The former code, sender and help-desk routes below remain as non-normative repository design and are not registered or deployed.

### `GET /admin/codes`

Shows:

- whether the roster is frozen;
- codes issued, sent, pending and failed counts;
- emails sent in the rolling 24-hour window and the configured cap;
- the last batch status and any quota stop notice;
- a "send next batch" control and a help-desk issuance form.

No plaintext codes appear in this list.

### `POST /admin/codes/send`

Requires step-up. Starts only `voting-send.service` out of request through the fixed,
root-owned start authorization defined in the operations contract. The app invokes a
constant `<absolute-sudo> -n <absolute-systemctl> --no-block start voting-send.service`
argv with no user-controlled arguments; it cannot stop/restart services or
name another unit. The POST returns `202` after systemd accepts the start, and the
dashboard refresh shows batch progress/result. The independently scheduled
`voting-send.timer` invokes the same service. The sender:

- is disabled for real recipients until the target-VM pre-batch gate T134 passes;
- first commits `admin_request_send` so the chairman's request is audited, then invokes
  the fixed systemd command in a separate operating-system action;

- calls `sender_start_batch` (cap and spacing rules);
- for each voter, calls `generate_voting_code`, computes the HMAC, calls
  `sender_issue_code`, sends one SMTP message, then `sender_mark_sent`;
- on failure, calls `sender_mark_failed` and continues within the cap;
- on a quota error (`550 5.4.5` and similar), calls `sender_finish_batch` with
  `stopped_quota`, stops immediately and shows the chairman a clear notice.

The accepted response and refreshed dashboard show only counts, status and next reset
time. They never show a code or email body.

### `GET /admin/codes/helpdesk`

Form: normalized matric number, TOTP step-up, CSRF. The database issuance function
resolves the matric number internally; the app role never performs a voter-table lookup.

### `POST /admin/codes/helpdesk`

Requires step-up.

1. The app generates a code, computes the HMAC, calls
   `admin_issue_helpdesk_code`, and displays the plaintext code once, grouped as
   `XXXX-XXXX-XXXX`, with the official URL and the instruction to enter it only on the
   official site.
2. It reminds the desk to record the issuance in the signed paper register (two
   officials plus a candidate agent).
3. A resend/help-desk replacement calls `admin_void_code` first, then issues the new
   code. The email on file is never edited.
4. The page never displays the voter's email address or any ballot data.

### `POST /admin/codes/void`

Requires step-up. Voids a specific code by id for a documented reason; logs the action.

## Election lifecycle

### `GET /admin/election`

Shows status, announced `scheduled_opens_at`, actual `opens_at`, published T, total
election window, individual session window, grace derived as equal to the session window,
hashes, server time, and the schedule/open/extend/close controls. While still draft, the
admin forms (step-up) set the announced opening time, total window and individual window. The
page shows no calculated closing or automatic-close instant before opening. The scheduled
opening is only a not-before gate: nothing opens automatically. The open control refuses before it,
and a successful Open starts the full configured window from actual `opens_at`. Open and extend forms include a TOTP
field and (for extend) a reason.
All displayed timestamps and lifecycle success messages use the readable election-local
format. Machine-format values remain only in the native opening picker and the typed
extension input.

### `POST /admin/election/schedule`

Requires step-up. Takes the announced local opening time and positive total window,
converts the time to `timestamptz`, and calls `admin_set_schedule`; the same page sets the
positive individual `session_minutes` through `admin_set_settings`. Both are draft-only
and log old/new values. Existing 480-minute and 20-minute defaults may remain, but the
production values must be explicitly set and verified before opening; the commission's
current 120-minute total and 10-minute individual values are reference values only.

### `POST /admin/election/open`

Requires step-up. Calls `admin_open_election`. On success, shows the actual published `opens_at`,
the `closes_at` exactly one configured window later, roster hash and ballot hash. Gated in the database: refuses unless roster is
frozen (`roster_frozen = true`) and ballot is frozen (`ballot_frozen = true` or frozen
atomically at open) with valid hashes, and refuses before `scheduled_opens_at`. Nothing invokes
this action automatically.

### `POST /admin/election/extend`

Requires step-up and a reason. Takes a new closing time `p_new_closes_at` (datetime-local
in the official timezone) and calls `admin_extend_election`. Allowed only before T and
only to a later time. Shows the old and new T and reminds the chairman to announce the
change. The database recomputes the integer total window from immutable actual `opens_at`,
rounding a partial minute up, never from the scheduled opening.

### `POST /admin/election/close`

Requires step-up and a reason. Recovery path only; calls `admin_close_election`. Refuses
before `T + session_minutes`, the derived grace boundary. The scheduled systemd close
remains the normal path.

### `POST /admin/election/cap`

**Superseded 2026-11-04: dormant, not built**

**Reason**: The sender and daily-cap reset have no active route.

Requires step-up. Calls `admin_reset_daily_cap` with 1..300 and shows the new cap. Logs
old and new values. This is one of only two settings adjustable while the election is
live.

### `GET /admin/settings`

Shows active draft settings: total `window_minutes`, individual `session_minutes`,
`admin_idle_minutes`, `step_up_minutes`, `dispute_window_days`, and `results_audience`
(`voters` default or `admin_only`), with defaults and current values. Grace is displayed
read-only as exactly `session_minutes`, not as a separate setting. `window_minutes` is
displayed read-only here and edited through the schedule form. Dormant code/cooldown,
help-desk/send-cap and `turnout_audience` fields are not shown on the active page. Active
settings are frozen when opening commits.

### `POST /admin/settings`

Requires step-up. Calls `admin_set_settings` with changed active values other than
`window_minutes`, including the individual `session_minutes` and `results_audience`, logs
old and new values, and reloads the page. It accepts no independent grace value. Allowed
only while the election is `draft`; rejects after open. Extending T through
`/admin/election/extend` is the only path that may lengthen the total window while live.

## Results and reconciliation

### `GET /admin/results`

While `status = 'open'`, this page shows the same read-only count-only candidate tally
as the dashboard by calling `admin_live_tally`; it writes no snapshot. The certified
results and reconciliation controls below are available only when `status = 'closed'`.

- Calls `get_tally` and `get_reconciliation` through `admin_app`.
- Shows per-position candidate counts with optional same-origin digest-named WebP pictures,
  registered, voted and turnout. It shows no Against or Abstain entry. A sole candidate is
  labelled "Elected unopposed", and that candidate's tally equals accepted ballots cast.
- Shows the reconciliation assertions: ballot rows per position equal voted voters, no
  invalid choice, published T equals stored T, the published window equals the duration
  from actual opening to close, and derived grace equals the session window,
  duplicates blocked, administrative-action counts, post-freeze additions count, and the
  finalized `roster_additions_hash`. The permanent payload is redacted.
- Offers a "certify results" button (`POST /admin/results/certify`) with its confirmation box and a
  code box beside it; it calls `certify_results` and stores the permanent snapshots. A lapsed or wrong
  code is answered on the same page (T300): nothing is written, the box is shown unticked, and the
  server still requires it. Certification cannot be undone.
- Does not provide a ballot export or voter-level view.
- Eligible voters see the closed candidate-count snapshot after matric-number login only
  when `results_audience = 'voters'`; they never receive reconciliation.
- `Cache-Control: no-store`.

### `GET /admin/reconciliation`

Same reconciliation payload as a standalone printable report for the chairman. Observers
may witness the chairman's review in person but have no route. No ballot rows, no voter
identities, no names and no email addresses.

### `GET /admin/reconciliation/addendum`

Chairman-only temporary close-review page. Requires a valid admin session and calls
`get_reconciliation_addendum`. It shows the additions list with matric number, name,
authorization reference, audit action ID and action timestamp. It never shows ballot choices, is never available through the
inert `reporting` role, sends `Cache-Control: no-store`, and is deleted with other identifying
data at the dispute-window boundary.

**Superseded 2026-11-04: dormant, not built** Former addendum behavior included voter-level delivery exceptions for sender/help-desk reconciliation; the active page does not render them.

## Observer / reporting view

**Superseded 2026-11-04: dormant, not built**

**Reason**: No observer login, credential, page, reporting pool or shared results passphrase is provisioned. The former route contract below is retained as non-normative history; observers may only witness the chairman's admin display in person.

### `GET /results`

Read-only page using the `reporting` database role, protected by a shared
observer/results passphrase in `REPORTING_PASSWORD` (announced to the chairman and
observers at close) plus CSRF-free GET access. No account is created.

- Before close: shows turnout only (`reporting_turnout`), never per-position counts.
- After close: calls `reporting_results` and shows the same tally and reconciliation
  payload as `/admin/results`, at the same time.
- No ballot export, no voter identities, no admin controls.
- `Cache-Control: no-store`.

The chairman and observers should open the page together at close. `reporting_results`
delegates to the same committed tally/reconciliation calculation or certified snapshot
used by the admin page, so both audiences receive identical payloads even though their
role-specific entry functions differ.

## Admin page inventory

| Page | Template | Step-up? | Sensitive data |
| --- | --- | --- | --- |
| Login | `admin/login.html` | No | Password/TOTP only, never logged |
| Dashboard | `admin/dashboard.html` | No | Admin-only turnout and live candidate counts |
| Roster | `admin/roster.html` | Import/freeze | Matric + normalized name in roster upload/addition and any roster list |
| Ballot | `admin/ballot.html` | Save/freeze | Position/choice labels and preloaded image metadata |
| Codes | `admin/codes.html` | Dormant, not built | Former design only |
| Help desk | `admin/helpdesk.html` | Dormant, not built | Former design only |
| Election | `admin/election.html` | Schedule/open/extend/close | T, windows, hashes, reasons |
| Settings | `admin/settings.html` | Save | Draft settings only |
| Results | `admin/results.html` | Certify | Tallies + reconciliation |
| Reconciliation | `admin/reconciliation.html` | No (closed only) | Redacted reconciliation summary |
| Reconciliation addendum | `admin/reconciliation_addendum.html` | No (admin session, closed only) | Temporary identifying additions review |
| Actions | `admin/actions.html` | No | Admin log |
| Observer results | `reporting/results.html` | Dormant, not built | No route or credential provisioned |

## Prohibited responses

- No dormant-feature plaintext code in a list, log or URL; no help-desk route is active.
- No voter choices, ballot rows or voter-level turnout.
- No non-admin per-position counts before close; valid admin sessions may read the approved
  live count-only tally without writing a snapshot.
- No email address on any active page. No voter name on a help-desk, dashboard, action,
  results or redacted reconciliation page; roster administration and the temporary
  chairman-only addendum are the only admin-page exceptions.
- No third-party script, style, font or image. Optional vetted candidate pictures are
  digest-named WebP files served from the same origin.
- No caching of any admin or results page.
