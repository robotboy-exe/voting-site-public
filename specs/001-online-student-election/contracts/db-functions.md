# Database Function Contract

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

All functions are `SECURITY DEFINER`, owned by the schema owner, with
`SET search_path = pg_catalog, public, pg_temp`. All expected failures are returned as
status values, not raised. Unexpected failures raise so the transaction rolls back.
Connections are fixed at `READ COMMITTED`. Every function has `EXECUTE` revoked from
`PUBLIC`; the role column names the only roles granted EXECUTE.

The application never sends SQL text built from values. Every argument is a server-bound
parameter (`$1`, `$2`, ...).

## Common conventions

- `p_session_hash` is `sha256(token)` as `bytea`, never the plaintext token.
- `p_code_hmac` remains the second compatibility parameter of active `voter_login(text, bytea, bytea)`. Active callers bind SQL `NULL`, and the function ignores it unconditionally. Semantic use of code HMACs is retained only by **Superseded 2026-11-04: dormant, not built** code behavior and functions.
- `p_admin_session_hash` is `sha256(admin_token)` as `bytea`.
- JSON results always include `status`. A status of `ok` means the operation succeeded.
- All times are `clock_timestamp()` inside the function. The app never supplies the
  current time for a decision.
- Active election settings live on the `election` row: total `window_minutes`, individual
  `session_minutes`, `admin_idle_minutes`, `step_up_minutes`, `dispute_window_days` and
  `results_audience`. Functions read these values and never hardcode them. The admin sets
  the total and individual windows while the election is `draft`; they are frozen when it
  opens. Effective grace is derived as exactly `session_minutes` and is not independently
  configurable. After open, only `admin_extend_election` may lengthen `closes_at`,
  `window_minutes`, `published_closes_at` and `published_window_minutes`. Dormant
  code/cooldown/help-desk/send-cap and `turnout_audience` settings may remain in the design
  but have no active route or mutation path.
- `public_election_info` is the only function safe to call with no session.
- `admin_touch` and `admin_step_up` each run in their own transaction and commit before
  the app begins a lifecycle-function transaction. The lifecycle function independently
  validates the committed session and step-up after locking election first and admin
  session second; a route never carries an admin-session row lock into that call.
- Every election lifecycle mutation locks the singleton election row `FOR UPDATE` before
  any other mutable row. The fixed order is election, admin session, position, choice,
  voter, voting code, voter session, send batch, send record, admin action, temporary
  reconciliation addendum, tally snapshot, reconciliation snapshot. No lifecycle
  function may acquire a later lock and then an earlier lock. `cast_vote` remains the
  deliberate exception: election `FOR SHARE` first, then voter/session rows. Dormant
  code/send rows retain their places in the ordering for the repository design.
- Canonical hashes and text normalization follow `data-model.md` exactly. Every stored
  SHA-256 value is lowercase `[0-9a-f]{64}`; the ballot hash includes each optional
  candidate-image digest.
- Voter names are identifying data. They never enter ballot rows, permanent snapshots,
  `admin_action`, `security_event` or logs; function output confines them to the valid
  voter's ballot/confirmation and roster or restricted-addendum administration.

## Public and shared functions

### `public_election_info() returns jsonb`

**Roles**: `voter_app`, `admin_app`.

Returns the publishable state only: `name`, `status`, `scheduled_opens_at`, `opens_at`,
state-dependent `closes_at`, `published_closes_at`, `published_window_minutes` and `automatic_close_at`,
the derived grace equal to `session_minutes`, `roster_frozen`,
`ballot_frozen`, state-dependent hashes and counts, `published_at`, and `server_time`.
Before roster freeze, `roster_hash`, `initial_voter_count`, `voter_count` and
`post_freeze_additions_count` are omitted. From the roster-freeze commit onward those
four values are present. `closes_at`, `published_closes_at`, `published_window_minutes`,
`automatic_close_at`, `published_at` and `ballot_hash` are omitted while draft even
if the ballot was explicitly frozen, and become present only when open commits. `roster_additions_hash`
is omitted until close commits, then the finalized hash is present. The function never
returns turnout, per-position counts, voter identities, authorization references or the
identifying addendum.

### `get_turnout_for_session(p_session_hash bytea) returns jsonb`

**Superseded 2026-11-04: dormant, not built**

**Reason**: Voters receive no voted or turnout counts during voting. The former contract is retained below without an active grant.

**Former role**: `voter_app`; no active grant.

**Statuses**: `ok`, `invalid_session`.

Allows turnout for any valid active or complete session. Returns `registered`, `voted`, `turnout_percent`. No per-position
figures. Used by the ballot page, confirmation page, and already-voted page. This function,
`public_turnout`, `admin_turnout` and `reporting_turnout` all read the same internal turnout calculation,
so voters and the chairman always see identical figures.

### `public_turnout() returns jsonb`

**Superseded 2026-11-04: dormant, not built**

**Reason**: No public voting-period turnout page is built; `turnout_audience` remains dormant.

**Former roles**: `voter_app`, `admin_app`, `reporting`; no active grants.

**Statuses**: `ok`, `not_public`, `no_election`.

Returns `registered`, `voted`, `turnout_percent`, `server_time` only when `election.turnout_audience = 'public'`.
When `turnout_audience = 'logged_in_voters'`, returns status `not_public`.

### `get_tally() returns jsonb`

**Roles**: `admin_app` only.

**Statuses**: `ok`, `not_closed`, `refused_writing_transaction`.

Refuses unless the committed election status is `closed` **and**
`pg_current_xact_id_if_assigned() IS NULL`. It remains the closed-results function and is
never used for the live admin display. Returns per-position candidate counts, optional
candidate-image paths/digests, and registered and voted totals. For a position with exactly
one candidate, that candidate's count equals the accepted ballot count and callers label the
candidate elected unopposed. It returns no Against or Abstain entry, ballot rows or voter data.

### `voter_results(p_session_hash bytea) returns jsonb`

**Roles**: `voter_app` only.

**Statuses**: `ok`, `invalid_session`, `not_closed`, `audience_refused`, `refused_writing_transaction`.

Requires a valid active matric-authenticated `mode = 'results'` session, committed `closed` status,
`results_audience = 'voters'`, and `pg_current_xact_id_if_assigned() IS NULL`. Returns the
closed per-position candidate counts from the same tally as `get_tally`, including optional
same-origin image metadata, but omits registered, voted and turnout totals. For a position
with exactly one candidate, the result identifies the candidate for an "Elected unopposed"
presentation and the count equals accepted ballots cast, without adding a separate ballot-count
field. It returns no reconciliation data, Against or Abstain entry, ballot row or voter identity.

### `admin_live_tally(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app` only.

**Statuses**: `ok`, `invalid_session`, `not_open`, `refused_writing_transaction`.

Validates an active admin session and requires committed `open` status and
`pg_current_xact_id_if_assigned() IS NULL`. It reads and returns per-position candidate
counts with optional image metadata. It returns no ballot rows or voter identities and
writes no row, audit action or tally snapshot.

### `get_reconciliation() returns jsonb`

**Roles**: `admin_app` only.

**Statuses**: `ok`, `not_closed`, `refused_writing_transaction`.

Returns the permanent redacted reconciliation assertions and counts described in FR-021:
ballot rows per position equal voted voters, no invalid choice, published T/window equal
the close values, derived grace equals the frozen session window, duplicates blocked,
administrative-action counts, post-freeze additions count, the finalized
`roster_additions_hash`, review attestation, and non-identifying exception counts. It
never returns matric numbers, names, emails, voter IDs, authorization references, audit action
IDs tied to voters, or the additions list. Access remains restricted to `admin_app`; no
ballot export and no observer/reporting route. Former help-desk and delivery summaries are
dormant.

### `get_reconciliation_addendum(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app` only.

**Statuses**: `ok`, `not_closed`, `invalid_session`.

Returns the temporary identifying close-review addendum only to a valid chairman admin
session after close. It contains the full additions list with normalized matric number,
name, authorization reference, audit action ID and action timestamp. Former voter-level
delivery exceptions are dormant. It never contains ballot choices. It is not callable by
the inert `reporting` role and is deleted by the owner-only retention purge at the
dispute-window boundary.

## Voter functions

### `voter_login(p_matric text, p_code_hmac bytea, p_session_hash bytea) returns jsonb`

**Roles**: `voter_app`.

This is the existing three-argument routine. `p_code_hmac` may be null and is never
inspected. No two-argument overload is created, and the existing `voter_app` EXECUTE
privilege on `voter_login(text, bytea, bytea)` remains in force; no new grant is required.

**Statuses**:

| Status | Meaning |
| --- | --- |
| `ok` | Eligible matric; session created with `mode` equal to `voting` or `results`; no name returned |
| `invalid_credentials` | Unknown, ineligible or malformed matric; one generic result |
| `already_voted` | Eligible voter has already voted while polls remain open; no session, name or counts returned |
| `polls_not_open` | Election is still `draft`; returned before matric lookup |
| `polls_closed` | Voting login is unavailable and voter results are not allowed; returned before matric lookup |

Read election status first. While draft, return `polls_not_open` for every submitted
matric without looking it up. While open at or after T, or after close when voter results
are not allowed, return `polls_closed` for every submitted matric without looking it up.
Otherwise normalize the matric number (trim, uppercase) and resolve an eligible roster
row; an unknown or malformed value returns `invalid_credentials` without response
variation. While the election is open and before T, if `has_voted` return `already_voted`
without creating a session or returning the name, registered, voted, turnout or tally counts.
Otherwise void the voter's prior active voting session and insert a new `voting` session
with `expires_at = clock_timestamp() + election.session_minutes`.
At or after committed close, when `results_audience = 'voters'`, void any prior active
session for the voter and insert a `results` session without returning the name; otherwise return
`polls_closed`. A results session cannot call ballot or vote functions. The compatibility
`p_code_hmac` argument is ignored; no code, password, code lookup, comparison, attempt counter
or cooldown participates in active login.

**Non-leak rule**: the function and route do not disclose whether an invalid matric exists,
and no `voter_login` status returns a voter name. The name becomes available only through
the session-gated ballot and confirmation functions below.

### Dormant former code/HMAC/cooldown behavior of `voter_login(text, bytea, bytea)`

**Superseded 2026-11-04: dormant, not built**

**Reason**: Active login accepts matric number alone while retaining the same physical three-argument signature and ignoring `p_code_hmac`. The former code/cooldown procedure is retained below as non-normative dormant design.

**Historical behavior only**: This is not a separate overload and has no separate grant. The current `voter_app` grant belongs to the active contract above.

**Statuses**:

| Status | Meaning |
| --- | --- |
| `ok` | Code valid, voter has not voted, session created |
| `invalid_credentials` | Unknown matric, wrong code, threshold-causing mismatch, active cooldown, void/expired code or malformed input; one generic result with no retry/attempt detail |
| `already_voted` | Correct used code for a voter whose vote is recorded; returns the three turnout figures |
| `polls_not_open` | Code valid but the election is still `draft` |
| `polls_closed` | Code valid but the election is closed |

**Steps**:

1. Normalize the matric number (trim, uppercase) and look up the voter. If not found,
   return `invalid_credentials` without varying the message.
2. Find the voter's `active` or `used` code row. If none, or the code is `void`, return
   `invalid_credentials`.
3. If `cooldown_until > clock_timestamp()`, record the cooldown event and return
   `invalid_credentials` with no remaining-seconds field.
   If the cooldown has elapsed, reset `failed_attempts = 0` and `cooldown_until = NULL`.
4. If the code has `expires_at` and it has passed, return `invalid_credentials`.
5. Compare the submitted HMAC to the stored `code_hmac`. On mismatch, increment
   `failed_attempts` on that code row. At `election.max_wrong_attempts`, set
   `cooldown_until = clock_timestamp() + election.cooldown_minutes` and record a
   `security_event` (`login_failed`/`cooldown`, voter/code ids only, no matric or code).
   Return `invalid_credentials`.
6. If the code is `used` and `voter.has_voted` is true, return `already_voted` with the
   turnout figures from the turnout function.
7. If the election is `draft`, return `polls_not_open`. If it is `closed`, or the clock
   is at/after `closes_at`, return `polls_closed`.
8. Void any existing active session for the voter (`state = 'void'`).
9. Insert the new session with
   `expires_at = clock_timestamp() + election.session_minutes`.
10. Reset `failed_attempts = 0`, clear `cooldown_until`, return `ok` with
    `session_expires_at`.

A wrong code therefore counts against the voter's current code, not an arbitrary
submitted value. The `code_hmac` unique index still prevents a duplicate code, but the
login path starts from the matric and compares the stored HMAC. Successful logins do not
count as failures and do not consume the code.

**Non-leak rule**: the function does not return whether the matric exists, whether the
code exists for another voter, or how many attempts remain. The app renders one identical
generic message for `invalid_credentials`, including unknown users and active cooldown, so an attacker
cannot lock a matric and then compare responses to learn whether it exists.

### `voter_ballot(p_session_hash bytea) returns jsonb`

**Roles**: `voter_app`.

**Statuses**: `ok`, `invalid_session`, `polls_not_open`, `polls_closed`.

Validates the session is `mode = 'voting'`, `active` and not expired. Allows the ballot while the election
is open and before T, and after T only until the earlier of the session's own expiry and
T + frozen `session_minutes`, when the session was issued before T. Returns
`polls_not_open` in draft and `polls_closed`
otherwise. For a valid voting session, returns the voter's normalized name as `voter_name`,
the election title, positions sorted by `display_order`, each position's optional positive integer
`group` when assigned, and each position's candidate choices sorted by `display_order`, including
optional same-origin image path/digest metadata. A position
with exactly one returned choice is unopposed; callers render that candidate pre-selected
and locked with an unopposed note and retain its value in review and submission. Every
`is_abstain` value is false and no Against or Abstain choice exists. Does not return turnout,
vote counts or any server-side voter draft.

### `cast_vote(p_session_hash bytea, p_ballot jsonb) returns text`

**Roles**: `voter_app`.

**Statuses**: `ok`, `invalid_session`, `polls_closed`, `invalid_ballot`,
`already_voted`.

`p_ballot` is a JSON array of `{"position_id": "...", "choice_id": "..."}`. Choice IDs
are parsed as UUID text inside the function with a safe parse (regex or a local exception
block) so a malformed value returns `invalid_ballot` and never raises. The function runs
one transaction:

1. Verify the session is `mode = 'voting'`, `active`, unexpired and belongs to a voter; otherwise
   `invalid_session`.
2. Lock the election row `FOR SHARE`. Accept only when status is `open` and
    `clock_timestamp() < closes_at`, or when `clock_timestamp() < closes_at +
    session_minutes`, the session was issued before `closes_at`, and the session is still
    unexpired. Otherwise
   `polls_closed`.
3. Validate the whole ballot before writing anything:
   - the array has exactly one entry per position of this election;
   - each position appears exactly once;
   - each `choice_id` exists, belongs to that position, and the position belongs to this
     election;
   - no duplicate choice or position entries.
   Any failure returns `invalid_ballot` with nothing written.
   The same validation applies to an unopposed position: omitting its sole choice is invalid,
   while submitting that valid choice is accepted. No special database branch or schema field
   is required.
4. Flip `voter.has_voted` from false to true with `WHERE id = ... AND has_voted = false`.
    Zero rows changed returns `already_voted` without writing anything.
5. Insert one `selection` row per position with `gen_random_uuid()` and no timestamp.
6. Mark the session `complete` and commit. No vote timestamp is written on the session.
7. Return `ok`.

**Rollback rule**: any unexpected failure after step 4 raises, so the flag flip, the
selections and the session change all roll back. A partial ballot is impossible. An invalid
ballot never sets `has_voted` and leaves the active session usable.

### `voter_confirmation(p_session_hash bytea) returns jsonb`

**Roles**: `voter_app`.

**Statuses**: `ok`, `invalid_session`.

Returns confirmation status and the voter's normalized name as `voter_name` for a `complete`
voting session. It never returns the voter's choices or registered, voted, turnout or tally
counts.

### `voter_logout(p_session_hash bytea) returns void`

**Roles**: `voter_app`.

Marks an active session `void`. A complete session is left complete so the confirmation
can still be shown.

## Code issuance and sender functions

**Superseded 2026-11-04: dormant, not built**

**Reason**: Matric-only login requires no code generation, email sending, resend, void or help-desk issuance. All former function contracts in this section remain as dormant repository design and receive no active application grants.

### `generate_voting_code() returns text`

**Roles**: `admin_app` (used by the sender script and the admin help-desk route).

Returns 12 characters from `ABCDEFGHJKLMNPQRSTUVWXYZ23456789` using `gen_random_bytes`
from `pgcrypto`. The app normalizes to uppercase, computes the HMAC, and immediately
calls one of the issue functions. The plaintext is never stored.

### `sender_start_batch(p_limit integer) returns jsonb`

**Roles**: `admin_app` (sender script).

Creates a `send_batch` row and returns eligible voters: no active code, not voted, and
not already sent an email code in the current rolling 24-hour window, up to `p_limit`
and never over `election.daily_send_cap`. Before selecting, it voids any code whose
`send_record` has been `pending` for more than 2 hours and marks that record `failed`
with a `stale_pending` note, so a crashed run cannot strand a voter. Returns
`{batch_id, voters:[{voter_id, email}], cap, sent_last_24h, remaining}`. Refuses if the
roster is not frozen or the election is closed.

### `sender_issue_code(p_batch_id uuid, p_voter_id uuid, p_code_hmac bytea) returns jsonb`

**Roles**: `admin_app`.

Voids any existing active code for the voter, inserts the new `email` code, inserts a
`pending` `send_record`, and returns `{code_id, send_record_id}`. Must run before the
SMTP send so a code that is later leaked still appears in reconciliation as issued.

### `sender_mark_sent(p_batch_id uuid, p_code_id uuid) returns void`

**Roles**: `admin_app`.

Marks the send record `sent` with `sent_at = clock_timestamp()`. Called only after the
SMTP server accepts the message.

### `sender_mark_failed(p_batch_id uuid, p_code_id uuid, p_note text) returns void`

**Roles**: `admin_app`.

Marks the send record `failed`, voids the code, and stores a provider status in
`failure_note` (never the code or the message body). The next batch can issue a new code.

### `sender_finish_batch(p_batch_id uuid, p_status text, p_note text) returns text`

**Roles**: `admin_app`.

**Statuses**: `ok`, `invalid_status`, `batch_not_running`.

Closes the batch as `completed`, `stopped_quota` or `failed`, records the count and a
short note. Quota errors stop the loop; they do not retry tightly. Returns `invalid_status`
if `p_status` is not in (`completed`, `stopped_quota`, `failed`). Returns `batch_not_running`
if the batch is not currently running.

### `sender_quota_status() returns jsonb`

**Roles**: `admin_app`.

Returns `sent_last_24h`, `cap`, `remaining`, `window_resets_at`. No email content.

### `admin_issue_helpdesk_code(p_admin_session_hash bytea, p_matric text, p_code_hmac bytea) returns jsonb`

**Roles**: `admin_app`.

Locks the election row first, then requires a valid admin session and fresh step-up.
Normalizes `p_matric` and resolves the voter internally without exposing a general voter
lookup function or individual participation status. Returns `not_eligible` if the matric is not found
or if the voter has already voted, ensuring the chairman cannot learn whether an individual has voted.
Voids the voter's previous active code atomically, issues a `help_desk` code with `expires_at =
clock_timestamp() + election.helpdesk_code_minutes`, logs an `admin_action` with the voter id and code id
(never the code), and returns `{code_id, expires_at, voter_id}`. The app displays the
plaintext code once. The email on file is unchanged.

### `admin_void_code(p_admin_session_hash bytea, p_code_id uuid, p_reason text) returns void`

**Roles**: `admin_app`.

Requires step-up. Voids a code for resend/help-desk replacement. Logs the action.

## Admin session functions

### `admin_start_session(p_token_hash bytea) returns jsonb`

**Roles**: `admin_app`.

The app has already verified the shared chairman password and TOTP. Expire stale sessions,
then atomically enforce a maximum of two active admin sessions. If two remain, end the
oldest by `(created_at, id)` before inserting the new session. Each session has its own
token, idle deadline and step-up state. Write an `admin_action` row for the login with actor
`chairman`, including an eviction indication when applicable, and return
`{session_id, expires_at}`. Concurrent starts must never commit more than two active
sessions. No password or TOTP secret is stored in the database.

### `admin_touch(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

**Statuses**: `ok`, `stale`, `invalid_session`.

For every authenticated admin route except the login form, if `last_seen_at` is older than `election.admin_idle_minutes`, ends the session and
returns `stale`. Otherwise updates `last_seen_at` and returns `ok`. Every admin route
calls this first in a dedicated transaction that commits before any lifecycle function;
the dashboard's 45-second refresh therefore counts as activity.

### `admin_step_up(p_admin_session_hash bytea) returns text`

**Roles**: `admin_app`.

**Statuses**: `ok`, `invalid_session`.

The app verifies a fresh TOTP code and calls this. Sets `step_up_at =
clock_timestamp()`. Sensitive functions accept a step-up no older than
`election.step_up_minutes`. This write commits in its own transaction before the
sensitive lifecycle function starts.

### `admin_end_session(p_admin_session_hash bytea) returns void`

**Roles**: `admin_app`.

Marks the admin session `ended` and writes an `admin_action` row for the logout.

## Roster and ballot administration

### `admin_import_roster(p_admin_session_hash bytea, p_rows jsonb) returns jsonb`

**Roles**: `admin_app`.

Requires step-up. `p_rows` is an array of `{matric_number, name}`. Allowed only while
`status = 'draft'` and `roster_frozen = false`. Normalizes matric numbers and names exactly
as `data-model.md` specifies, validates both as non-empty and the name as 1 to 200 characters
with no control characters, rejects duplicates in the payload and against existing
voters with a list of conflicting matric numbers, and inserts atomically. Returns
`{status, imported, voter_count, conflicts}`. It locks the election row first and then
voter rows in normalized matric order and writes `admin_action.action = 'import_roster'`
on success. The dormant nullable email is not set; no voter-supplied name or email path exists.

### `admin_upsert_ballot(p_admin_session_hash bytea, p_ballot jsonb) returns jsonb`

**Roles**: `admin_app`.

Requires step-up. Replaces the draft ballot definition atomically. `p_ballot` is an
array of positions `{title, display_order, group?, choices:[{label, image_path?, image_sha256?}]}`.
An optional `group` must be an integer of 1 or greater. Grouping may be partial or absent;
equal values share a presentation screen, while each position without `group` is its own screen.
The value is stored as `position.screen_group`, freezes with the position, and is excluded from
the ballot hash.
Validates at least one position and one or more real candidates per position. Exactly one
candidate is valid and denotes a candidate elected unopposed; the admin preview labels it,
but the payload adds no Against or Abstain choice and no stored unopposed field. It also validates unique
titles/orders, `is_abstain = false` for every stored choice, paired optional image metadata,
a same-origin relative path whose digest-named `.webp` basename matches the supplied
lowercase digest, and no remote URL. Before this call, the operator/app must verify that
the preloaded file is WebP, at most 100 KB, about 400 px square and matches the digest.
There is no upload operation. Rejects changes after ballot freeze (`ballot_frozen = true` or
status != 'draft'). Returns `{status, position_count, choice_count}`. Ballot freeze makes
this function refuse. It locks the election row first, then position and choice rows in
canonical `(display_order,id)` order and writes
`admin_action.action = 'update_ballot'` on success.

### `admin_freeze_roster(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Locks the election row first and requires step-up. Refuses if `roster_frozen = true` or
the roster is empty. Computes the length-prefixed canonical `roster_hash` from each
normalized matric number and name, sets
`roster_frozen = true`, `frozen_at = clock_timestamp()`, records immutable
`initial_voter_count`, sets `voter_count = initial_voter_count`, and logs the action in
`admin_action`. The former unlock of `generate_voting_code` and `sender_start_batch` is
**Superseded 2026-11-04: dormant, not built**. Returns
`{status, roster_hash, initial_voter_count, voter_count}`. Application roles
cannot clear or unset `roster_frozen`. After this, bulk import via `admin_import_roster`
refuses, but individual voters may be added via `admin_add_voter`.

### `admin_add_voter(p_admin_session_hash bytea, p_matric text, p_name text, p_authorization_reference text) returns jsonb`

**Roles**: `admin_app`.

Locks the election row first and requires step-up. Callable only after roster freeze
(`roster_frozen = true`) while the election is not closed (`status IN ('draft', 'open')`).
Post-freeze additions are allowed until election close. Normalizes `p_matric`, `p_name`
and `p_authorization_reference` exactly as `data-model.md` specifies; the authorization
reference must remain non-empty after normalization, and the normalized name must contain
1 to 200 characters and no control characters.
- Rejects if the matric number already exists in `voter` (returns `{status: "duplicate_matric"}`).
- Forbids edits or removals of any existing voters.
- Atomically inserts the new voter with dormant email null (`has_voted = false`).
- Increments `election.voter_count`.
- Logs the addition with actor and target voter ID in append-only `admin_action`
  (`action = 'add_voter'`) and stores the normalized authorization reference immutably in
  `details` next to that action ID.
- The addition is tracked for reconciliation. At close, all post-freeze additions sorted by normalized
  matric number bind matric, name, authorization reference and `admin_action.id` into
  `roster_additions_hash`.
Returns `{status: "ok", voter_id, matric_number, name, voter_count}`.

### `admin_freeze_ballot(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Locks the election row first and requires step-up. Refuses if `ballot_frozen = true`, if status is not `draft`, or if the ballot
has no positions. A position with exactly one real candidate is valid and freezes without a
synthetic choice or special database representation. Validates optional image path/digest pairs and exact preloaded files,
computes canonical `ballot_hash` including every optional image digest, sets `ballot_frozen = true`,
`frozen_ballot_at = clock_timestamp()`, and logs the action in `admin_action`. Returns
`{status, ballot_hash, position_count}`. Application roles cannot clear or unset `ballot_frozen`.
After this, position and choice modifications are rejected by triggers and functions.

### `admin_freeze(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Convenience operation that performs roster-freeze and ballot-freeze semantics in one
transaction and returns `{status, roster_hash, ballot_hash, initial_voter_count, voter_count}`.
It does not call two independently locking public functions. It acquires the union of locks once
in the fixed order (election, admin session, position, choice, voter, admin action) and
uses internal helpers that do not reacquire locks out of order.

### `admin_reset_daily_cap(p_admin_session_hash bytea, p_cap integer) returns jsonb`

**Superseded 2026-11-04: dormant, not built**

**Reason**: The email sender and its live cap reset are not active.

**Roles**: `admin_app`.

Requires step-up. Accepts 1..300, updates `election.daily_send_cap`, logs old and new
values. Returns `{status, cap}`. The cap is one of only two settings adjustable while the
election is live; the other is extending T.

### `admin_set_settings(p_admin_session_hash bytea, p_settings jsonb) returns jsonb`

**Roles**: `admin_app`.

Requires step-up. Allowed only while `status = 'draft'`; refuses after open. Accepts
`session_minutes`, `admin_idle_minutes`, `step_up_minutes`, `dispute_window_days` and
`results_audience`, validates each range/value, logs old and new values in `admin_action`,
and returns `{status, settings}`. Effective grace is derived as exactly
`session_minutes`; `grace_minutes` is not accepted as an independent setting.
`turnout_audience` and code/cooldown/help-desk/send-cap settings remain dormant. Active
settings are frozen when the election opens. Only `admin_extend_election` may lengthen
the total election window while the election is live.

## Election lifecycle

### `admin_set_schedule(p_admin_session_hash bytea, p_scheduled_opens_at timestamptz, p_window_minutes integer) returns jsonb`

**Roles**: `admin_app`.

Requires step-up. Allowed only while `status = 'draft'`. Sets the announced not-before opening time
and total `window_minutes` (default 480), validates a positive window and a future
`scheduled_opens_at`, and logs the old/new values. It does not calculate or return an absolute
closing time because that instant depends on the later successful manual Open action. The admin
separately sets and verifies the individual `session_minutes` on the same election/settings page
before open; derived grace is displayed as equal to it. Returns
`{status, scheduled_opens_at, window_minutes, grace_minutes}`.

### `admin_open_election(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Locks the election row `FOR UPDATE` before the admin session or any ballot row, requires
step-up, and enforces the database opening gate:
- Refuses unless `roster_frozen = true`, `initial_voter_count IS NOT NULL`, and the immutable `roster_hash` matches lowercase `[0-9a-f]{64}`.
- If `ballot_frozen = false`, locks positions then choices in canonical order, validates the complete candidate-only ballot and optional image path/digest pairs, computes and records canonical `ballot_hash` including image digests, and sets `ballot_frozen = true` plus `frozen_ballot_at = clock_timestamp()` atomically before changing status. If already frozen, recomputes and matches the recorded lowercase 64-hex hash.
- Refuses unless status is `draft`. Direct transition from draft to open is impossible without both freezes satisfied.
- Refuses before the draft-configured `election.scheduled_opens_at`.
- Refuses if any voter is marked `has_voted` or any `selection` row exists, and logs a zero report (0 voted, 0 ballot rows) at open.
After all gates pass, captures one fresh database-clock value as actual `opens_at`, then sets
`status = 'open'`, `closes_at = opens_at + window_minutes`, `published_closes_at = closes_at`,
`published_window_minutes = window_minutes`, and `published_at = opens_at`, writes the publishable T/window and ballot hash, and
logs the action. The ballot hash becomes visible through `public_election_info()` only
when the open transaction commits; the roster hash has already been public since roster
freeze. Nothing opens automatically. A late Open action moves T so that every successful
manual opening grants the complete configured window.
Returns `{status, opens_at, closes_at, window_minutes, session_minutes, automatic_close_at, hashes}`.

### `admin_extend_election(p_admin_session_hash bytea, p_new_closes_at timestamptz, p_reason text) returns jsonb`

**Roles**: `admin_app`.

Requires step-up. Allowed only while `status = 'open'` and `clock_timestamp() <
closes_at`; `p_new_closes_at` must be later than the current `closes_at` and the reason
must be non-empty. Updates `closes_at`, recomputes integer `window_minutes` from
immutable actual `opens_at` (ceiling for a partial minute), updates `published_closes_at`/`published_window_minutes`, records
old/new values, reason and action timestamp in `admin_action`, and republishes the new T
without overwriting the opening `published_at`. Returns `{status, closes_at, window_minutes}`.

### `close_election(p_actor text) returns jsonb`

**Roles**: `close_role` only (systemd scheduler).

Locks the election row `FOR UPDATE`, so it waits for any in-flight `cast_vote` holding
`FOR SHARE`. Refuses unless `status = 'open'` and `clock_timestamp() >= closes_at +
session_minutes`. This is the derived grace boundary. While holding that lock, reads additions in canonical order, computes and
writes immutable `roster_additions_hash` over matric number, name, authorization reference
and action ID (SHA-256 of zero bytes for no additions), writes
the close `admin_action` with actor `'scheduler'`, then writes the temporary identifying
`reconciliation_addendum` carrying matric number and name, sets `status = 'closed'` and
`closed_at` in one transaction.
This preserves the fixed lock/write order of admin action before addendum.
Returns `{status, closed_at, roster_additions_hash}`. Idempotent when already closed (returns
`already_closed`).

### `admin_close_election(p_admin_session_hash bytea, p_reason text) returns jsonb`

**Roles**: `admin_app`.

Recovery path only. Requires step-up and the same `clock_timestamp() >= closes_at +
session_minutes` derived-grace gate as `close_election`. The normal path is the scheduler. Logs the
reason and invokes the same locked close path, including atomic additions-hash
finalization and temporary addendum creation.

### `admin_status(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Returns status, published T/window, individual session window and derived grace,
`initial_voter_count`, current registered/voted/turnout, post-freeze additions count, and
roster and ballot hashes. Dormant send/cap fields are omitted. The dashboard obtains
per-position live counts separately from `admin_live_tally`; this function returns no voter names.
While draft, actual `opens_at`, `closes_at` and `automatic_close_at` are null and no
`scheduled_closes_at` estimate is returned. Once open, the close fields come only from the
stored actual-opening values.

### `admin_get_settings(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Returns the current draft settings and lifecycle timing values. The configured
`scheduled_opens_at` and `window_minutes` remain available while draft, but `closes_at` and
`automatic_close_at` are null and no `scheduled_closes_at` estimate is returned until the
manual Open action establishes the actual opening and closing instants.

### `admin_request_send(p_admin_session_hash bytea) returns text`

**Superseded 2026-11-04: dormant, not built**

**Reason**: No sender service is activated for matric-only login.

**Roles**: `admin_app`.

**Statuses**: `ok`, `invalid_session`, `step_up_required`, `election_closed`.

Locks election first, validates the committed admin session and step-up, refuses after
close, and writes `admin_action.action = 'send_requested'`. It does not start a process
or issue a code. `POST /admin/codes/send` commits this function before invoking the fixed
systemd start command.

### `admin_turnout(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Returns only `registered`, `voted`, `turnout_percent`, `server_time` during voting. The
dashboard uses `public_election_info` + `admin_turnout` + `admin_live_tally` and refreshes
every 45 seconds. No voter/public route can call this function.

### `admin_list_actions(p_admin_session_hash bytea, p_limit integer) returns jsonb`

**Roles**: `admin_app`.

Returns recent `admin_action` rows (actor, action, subject id, details, time) newest
first. Never returns voter names, codes or choices.

### `certify_results(p_admin_session_hash bytea) returns jsonb`

**Roles**: `admin_app`.

Requires step-up and a committed `closed` status. Computes the tally and redacted
reconciliation payloads, verifies and copies the immutable `roster_additions_hash` already
written by `close_election`, records the chairman's non-identifying review attestation,
stores `tally_snapshot` and redacted `reconciliation_snapshot` with payload hashes, and
returns the hashes. The tally contains no Abstain entry and carries optional candidate-image
path/digest metadata. Certification never creates or changes `roster_additions_hash` and
never copies a voter name or the identifying addendum into a permanent snapshot.

## Administrative mutation audit matrix

Every successful administrative mutation writes exactly one append-only `admin_action`
in the same transaction as the mutation unless the matrix explicitly identifies a
session event. Expected rejections write no success action. A repeatable real-driver
probe exercises every row.

| Function or route action | Required `admin_action.action` |
| --- | --- |
| `admin_start_session` / `admin_end_session` | `login` / `logout` |
| `admin_import_roster` | `import_roster` |
| `admin_upsert_ballot` | `update_ballot` |
| `admin_freeze_roster` | `freeze_roster` |
| `admin_freeze_ballot` | `freeze_ballot` |
| combined `admin_freeze` | `freeze` |
| `admin_add_voter` | `add_voter` |
| `admin_set_settings` | `settings` |
| `admin_set_schedule` | `schedule` |
| `admin_open_election` | `open` |
| `admin_extend_election` | `extend` |
| `admin_close_election` / `close_election` | `close` |
| Dormant `admin_reset_daily_cap` | `cap_reset` (former design only) |
| Dormant `admin_request_send` before systemd start | `send_requested` (former design only) |
| Dormant `admin_issue_helpdesk_code` / `admin_void_code` | `issue_helpdesk` / `void_code` (former design only) |
| `certify_results` | `certify_results` |

`admin_touch` is session housekeeping and does not create an action on every page load.
`admin_step_up` is represented by the sensitive action that uses its freshness window and
does not create a second action row. A third successful admin login records the new
`chairman` login and the oldest-session eviction. Dormant sender worker functions are operational transitions,
not chairman actions: `send_batch` and `send_record` are their state-transition evidence, while
the chairman's request is captured once by `admin_request_send`.

## Reporting functions

**Superseded 2026-11-04: dormant, not built**

**Reason**: No observer login, credential, page, reporting pool or shared results passphrase is provisioned. The `reporting` database role may remain inert, and the former contracts below receive no active grant.

### `reporting_turnout() returns jsonb`

**Roles**: `reporting`.

Returns `registered`, `voted`, `turnout_percent`, `server_time` during voting. Intended
for the observer/chairman shared screen, not for voters.

### `reporting_results() returns jsonb`

**Roles**: `reporting`.

**Statuses**: `ok`, `not_closed`.

Returns the same tally and redacted reconciliation payloads after close. No table access,
identifying addendum, ballot export, voter identity, authorization reference or voter-bound
audit action ID.

## Retention functions (schema owner only)

### `purge_expired_codes() returns integer`

**Superseded 2026-11-04: dormant, not built** Reason: active login creates no code rows; this former retention function remains for dormant-feature test data.

**Roles**: schema owner (retention script).

Deletes `voting_code` rows 24 hours after `election.closed_at`. Returns the row count.
Runs only when the election is closed.

### `purge_identifying_data(p_election_id uuid) returns jsonb`

**Roles**: schema owner (retention script).

Requires `closed` status, at least `election.dispute_window_days` since `closed_at`, and
certified snapshots. Deletes voter rows/flags, sessions, any dormant-feature codes and send records/batches,
security events, admin actions/sessions, the identifying reconciliation addendum and
selection rows, in an order that respects
foreign keys. Preserves, and has no path to delete or alter,
`tally_snapshot`, `reconciliation_snapshot`, election hashes, published times and the
certified result. Returns counts deleted. This function is never called on production
without the operator's explicit go-ahead.

## Grants summary

```text
PUBLIC:                no EXECUTE on any function
voter_app:             public_election_info, voter_login(text, bytea, bytea), voter_ballot, cast_vote,
                       voter_confirmation, voter_results, voter_logout
admin_app:             public_election_info, admin_start_session, admin_touch,
                       admin_step_up, admin_end_session, admin_import_roster,
                       admin_upsert_ballot, admin_freeze_roster, admin_add_voter,
                       admin_freeze_ballot, admin_freeze,
                       admin_set_settings, admin_set_schedule, admin_open_election,
                       admin_extend_election, admin_close_election, admin_status,
                       admin_turnout, admin_live_tally, admin_list_actions,
                       certify_results, get_tally, get_reconciliation,
                       get_reconciliation_addendum
reporting:             inert; no active application-function grants or deployed credential
close_role:            close_election only
schema owner:          owns and executes everything; runs migrations and retention
```

No role has `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE` or `REFERENCES` on any
table or sequence. No role has `BYPASSRLS` or `REPLICATION`.
