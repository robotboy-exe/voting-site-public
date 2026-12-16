# Data Model: Online Student Election

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

This model is the source of truth for the Phase 1 schema design. It intentionally separates identifying data (voters and sessions, plus dormant code/send tables retained in the repository) from ballot data (selections) so no application role can join them. The observer/reporting path is not provisioned; an inert `reporting` database role may remain. The database roles and function contracts are in [contracts/db-functions.md](./contracts/db-functions.md); HTTP contracts are alongside it.

## Design rules

- All identifiers are `uuid` with `gen_random_uuid()` (random UUIDv4). Never `uuidv7()`.
- `selection` rows have no voter reference, no session reference, no voter name and no timestamp.
- `selection.choice_id` has no foreign key to `choice`; this avoids the row-lock metadata that could link a voter to a choice.
- `voter.has_voted` has no timestamp and is one-way (`false → true` only).
- All time is `timestamptz` from `clock_timestamp()`; the app never supplies time for election decisions.
- Expected failures are return values, not exceptions. Functions that write raise only on unexpected failures so the transaction rolls back.
- All `SECURITY DEFINER` functions pin `search_path = pg_catalog, public, pg_temp` (with `pg_temp` last).
- Every function has `EXECUTE` revoked from `PUBLIC`; grants are explicit per role.

## Entity overview

```text
election 1───* position 1───* choice
   │
   ├──* selection            (no voter link, no timestamp, no FK to choice)
   ├──* voter 1───* voting_code         (dormant, not built)
   │        │
   │        ├──* voter_session
   │        └──* send_record *───1 send_batch (dormant, not built)
   ├──* admin_action
   ├──* security_event
   ├──* admin_session
   ├──1 reconciliation_addendum (temporary, identifying, admin-only)
   ├──1 tally_snapshot
   └──1 reconciliation_snapshot    (permanent, redacted)
```

`selection` is deliberately outside the voter branch. There is no path from `selection` to `voter`.

## Tables

### `election`

Single row for v1. Holds lifecycle, published times and hashes.

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `name` | `text` | not null |
| `status` | `text` | not null, check in `('draft','open','closed')`, default `draft`; forward-only trigger |
| `window_minutes` | `integer` | not null, default 480, check > 0 |
| `session_minutes` | `integer` | not null, default 20, check > 0 |
| `grace_minutes` | `integer` | derived/generated as exactly `session_minutes`; not independently configurable |
| `max_wrong_attempts` | `integer` | dormant code setting; retained default 5, check > 0 |
| `cooldown_minutes` | `integer` | dormant code setting; retained default 15, check > 0 |
| `helpdesk_code_minutes` | `integer` | dormant code setting; retained default 15, check > 0 |
| `admin_idle_minutes` | `integer` | not null, default 15, check > 0 |
| `step_up_minutes` | `integer` | not null, default 5, check > 0 |
| `dispute_window_days` | `integer` | not null, default 14, check > 0 |
| `turnout_audience` | `text` | dormant; retained in the design with no active route or effect |
| `results_audience` | `text` | not null, default 'voters', check in ('voters', 'admin_only') |
| `scheduled_opens_at` | `timestamptz` | not null; set by the admin in draft to the announced local opening time |
| `opens_at` | `timestamptz` | null until open; actual opening time |
| `closes_at` | `timestamptz` | null until open; this is T, computed as actual `opens_at + window_minutes` |
| `roster_frozen` | `boolean` | not null default false |
| `ballot_frozen` | `boolean` | not null default false |
| `roster_hash` | `text` | null until roster freeze; lowercase 64-character SHA-256 hex, fixed at freeze |
| `roster_additions_hash` | `text` | null until close; lowercase 64-character SHA-256 hex finalized by `close_election`; immutable once set |
| `ballot_hash` | `text` | null until ballot freeze; lowercase 64-character SHA-256 hex, fixed at freeze |
| `initial_voter_count` | `integer` | null until roster freeze; initial frozen-roster count, immutable once set |
| `voter_count` | `integer` | null until roster freeze; current registered count, initialized from `initial_voter_count` and incremented by committed additions |
| `daily_send_cap` | `integer` | dormant sender setting; retained default 300, check 1..300 |
| `frozen_at` | `timestamptz` | null until roster freeze |
| `frozen_ballot_at` | `timestamptz` | null until ballot freeze |
| `closed_at` | `timestamptz` | null until close |
| `published_at` | `timestamptz` | set by the open transaction when T and the ballot hash become public; roster publication uses `frozen_at` |
| `published_closes_at` | `timestamptz` | null until open; the T the public was told, updated only by open/extend |
| `published_window_minutes` | `integer` | null until open; the window the public was told |

**Invariants**:
- Exactly one row. Enforced by a unique constant column or a singleton check.
- `draft → open → closed` only. A trigger rejects any other transition.
- `roster_frozen` and `ballot_frozen` are one-way. Once roster freeze commits, `roster_hash`, `initial_voter_count`, `frozen_at`, existing voter matric/name values and any dormant email value are immutable. Once ballot freeze commits, `ballot_hash`, `frozen_ballot_at`, choices and candidate-image metadata are immutable. Once close commits, `roster_additions_hash` is immutable. The owner-only retention path may delete identifying rows after the dispute window but cannot rewrite frozen values.
- `initial_voter_count` never changes after roster freeze. `voter_count` may change after freeze only through a successful `admin_add_voter` transaction, and each such change must increase it by exactly one; no function or role may decrease or directly replace it.
- Every lifecycle mutation takes the singleton election row `FOR UPDATE` before any other mutable row. The fixed lock order is: election, admin session, position, choice, voter, voting code, voter session, send batch, send record, admin action, reconciliation addendum, tally snapshot, reconciliation snapshot. Dormant code/send rows remain in this order so retained design cannot introduce a conflicting lock order. A function never locks a later item and then an earlier item. `cast_vote` deliberately takes the election row `FOR SHARE` first and then voter/session rows; close therefore waits for in-flight votes.
- The admin sets `window_minutes` through `admin_set_schedule` and `session_minutes`, `admin_idle_minutes`, `step_up_minutes`, `dispute_window_days` and `results_audience` through draft settings. `grace_minutes` is derived as exactly `session_minutes`, not set independently. A trigger rejects setting changes after open. After open, only `admin_extend_election` may lengthen `closes_at`, `window_minutes`, `published_closes_at` and `published_window_minutes`; it cannot shorten the total window or change `session_minutes`. Functions read these values and never hardcode them. Existing defaults are proposals to be set and verified before production opening. Dormant code/cooldown/help-desk/send-cap settings remain with dormant features and have no active mutation path.
- Roster freeze publishes `roster_hash`, `initial_voter_count`, current `voter_count`, and `post_freeze_additions_count` when that transaction commits. Before roster freeze they are absent from public output. These remain the only voter/public counts visible during voting. A draft `ballot_hash` is administrative-only even when the ballot is explicitly frozen.
- Open requires `roster_frozen = true`, a canonical `roster_hash` matching lowercase `[0-9a-f]{64}`, at least one structurally valid position with one or more real candidate choices, and a canonical ballot hash. A position with exactly one choice is valid and denotes a candidate elected unopposed; this is derived from the existing choices and needs no schema, stored flag or special function path. If `ballot_frozen = false`, `admin_open_election` validates the candidate-only ballot and any optional image metadata, computes and records `ballot_hash` including image digests, sets `ballot_frozen = true` and `frozen_ballot_at`, and changes status to open atomically under the same election-row lock. If already frozen, it recomputes and matches the recorded hash. The same transaction sets `published_at = clock_timestamp()` and publishes the ballot hash, T and window when open commits. Direct transition from draft to open is strictly gated in the database. Application roles cannot clear either freeze or alter a frozen hash.
- Post-freeze roster additions via `admin_add_voter` are permitted while the election is not closed (`status IN ('draft', 'open')`). Each addition requires a normalized name and a normalized, non-empty registry or chairman authorization reference stored immutably in the corresponding `admin_action.details` next to the action ID. During voting, only the additions count is visible via `public_election_info()`. At close, `close_election` computes `roster_additions_hash`, stores the temporary identifying addendum with matric number and name, and changes status to closed in one transaction. The permanent snapshot later copies the already-finalized hash and redacted counts, never a name.
- `admin_open_election()` refuses before `scheduled_opens_at`, and nothing opens automatically. After enforcing the freeze and canonical-hash requirements it captures actual `opens_at = clock_timestamp()`, sets `closes_at = opens_at + window_minutes`, and sets `status = 'open'`. A late manual opening therefore moves the published close and still grants the full configured duration.
- `closes_at` may change only through `admin_extend_election()`, only while status is `open` and `clock_timestamp() < closes_at`, and only to a later time. The new T updates `published_closes_at` and is logged with its action timestamp; opening `published_at` is not overwritten. No other function may touch `closes_at`.
- `closed_at` is set by `close_election()` when `clock_timestamp() >= closes_at + session_minutes`; this is the derived grace boundary.
- Reconciliation asserts `closes_at = published_closes_at`, `window_minutes = published_window_minutes`, the integer total window equals the whole-minute ceiling of the duration from actual `opens_at` to `closes_at`, and effective grace equals frozen `session_minutes`, so an unannounced timing change is caught. `published_closes_at` and `published_window_minutes` are never null once open.

### `position`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `election_id` | `uuid` | not null, FK `election(id)` |
| `title` | `text` | not null, non-empty |
| `display_order` | `integer` | not null, check >= 0 |
| `screen_group` | `integer` | null; when present check >= 1; exposed as `group` in ballot JSON |
| `created_at` | `timestamptz` | not null default `clock_timestamp()` |

**Constraints**: `unique (election_id, display_order)`, `unique (election_id, title)`. Group assignment is optional per position: any mix of grouped and ungrouped positions is valid, with no all-or-none rule. Positions with the same `screen_group` share one presentation screen; its place is determined by the lowest `display_order` in that group and its positions retain `display_order`. Each ungrouped position is its own screen, so with no groups every position is its own screen. `screen_group` is presentation-only, is excluded from the ballot hash, and becomes immutable under the position freeze guard.
**Freeze guard**: insert, update and delete allowed only while `election.status = 'draft'` and `election.ballot_frozen = false`. After ballot freeze, the trigger raises.

### `choice`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `position_id` | `uuid` | not null, FK `position(id)` |
| `label` | `text` | not null, non-empty |
| `is_abstain` | `boolean` | not null default false, check `is_abstain = false`; retained but always false |
| `image_path` | `text` | null; same-origin relative path to an operator-preloaded vetted WebP in the app static folder |
| `image_sha256` | `text` | null; lowercase 64-character SHA-256 digest of the exact served file |
| `display_order` | `integer` | not null, check >= 0 |
| `created_at` | `timestamptz` | not null default `clock_timestamp()` |

**Constraints**: `unique (position_id, display_order)`, `unique (position_id, label)`. `is_abstain` can never be true. `image_path` and `image_sha256` are either both null or both non-null; a non-null path is relative and same-origin, names a `.webp` file by its digest, and never names a remote URL. The operator vets and preloads files at about 400 px square and at most 100 KB; there is no upload feature.
**Freeze guard**: same as `position`; insert, update and delete, including image metadata changes, are allowed only while `election.status = 'draft'` and `election.ballot_frozen = false`. After ballot freeze, the trigger raises.

### `voter`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `matric_number` | `text` | not null, normalized uppercase/trimmed, unique |
| `name` | `text` | not null; Unicode NFC after surrounding Unicode-whitespace trim; 1..200 characters; no control characters; case preserved |
| `email` | `text` | null; dormant, not imported or required |
| `has_voted` | `boolean` | not null default false |

**Invariants**:
- No timestamp on `has_voted` or the voter row.
- Bulk import via `admin_import_roster` accepts only `matric_number,name` rows and is allowed only while `status = 'draft'` and `roster_frozen = false`.
- After the roster freeze, new voters may be added individually only through `admin_add_voter`. It requires a normalized name and a non-empty normalized authorization reference, rejects duplicate matric numbers, forbids edits or deletes of existing voters, logs the reference immutably in the addition action, and records additions for reconciliation.
- Direct row edits or removals of existing voters are strictly prohibited after freeze.
- Duplicate matric numbers are rejected by the import function with the conflicting values; the whole import rolls back.
- One-way trigger rejects `true → false`.
- The name is displayed exactly as normalized and only to its own voter through a successful open-period voting session on the ballot, review and confirmation pages; it is not returned for other voter-facing states.
- Email is never editable through any voter-facing path. **Superseded 2026-11-04: dormant, not built** Former resend behavior also left it unchanged.

### `voting_code`

**Superseded 2026-11-04: dormant, not built**

**Reason**: Active voter authentication uses matric number alone. The former code schema remains below as dormant repository design and receives no active route or credential.

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `voter_id` | `uuid` | not null, FK `voter(id)` |
| `code_hmac` | `bytea` | not null, unique; 32-byte HMAC-SHA256 |
| `kind` | `text` | not null, check in `('email','help_desk')` |
| `state` | `text` | not null, check in `('active','used','void')`, default `active` |
| `issued_at` | `timestamptz` | not null default `clock_timestamp()` |
| `expires_at` | `timestamptz` | null; help-desk codes get `issued_at + helpdesk_code_minutes`; email codes expire at close |
| `failed_attempts` | `integer` | not null default 0, check >= 0 |
| `cooldown_until` | `timestamptz` | null |
| `issued_by` | `text` | not null, `'sender'` or `'chairman'` |

**Constraints**:
- Partial unique index `unique (voter_id) where state = 'active'` (at most one active code per voter).
- `code_hmac` unique (lookup index).
- New issuance voids any existing active code for the voter in the same transaction.
- A successful login does not consume the code. `cast_vote` sets `state = 'used'` only when the ballot commits. No `used_at` timestamp is kept.
- `used` codes remain lookupable so a repeat login with the same correct code returns `already_voted`.
- Help-desk codes are bound to a matric number by `voter_id`, expire after `helpdesk_code_minutes`, and never change the email.
- Codes are purged 24 hours after close.

**Not stored**: plaintext code, plaintext token, code in any log.

### `voter_session`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `voter_id` | `uuid` | not null, FK `voter(id)` |
| `token_hash` | `bytea` | not null, unique; SHA-256 of the 32-byte token |
| `mode` | `text` | not null, check in `('voting','results')`; results mode is created only after close |
| `state` | `text` | not null, check in `('active','complete','void')`, default `active` |
| `issued_at` | `timestamptz` | not null default `clock_timestamp()` |
| `expires_at` | `timestamptz` | not null; `issued_at + session_minutes` |

**Constraints**:
- Partial unique index `unique (voter_id) where state = 'active'` (one active session per voter).
- Matric-number login creates the session. A new voting login voids the previous active voting session (`state = 'void'`).
- `cast_vote` requires `mode = 'voting'`, `state = 'active'`, `expires_at > clock_timestamp()`, `issued_at < closes_at`, `clock_timestamp() < closes_at + session_minutes`, and the voter has not voted.
- On successful commit: `state = 'complete'`. No `ended_at` timestamp is kept.
- Completed sessions may call confirmation but receive no voting-period counts and cannot vote or reopen a ballot.
- After committed close, eligible matric-number login may void any prior active session and create a `mode = 'results'` session when `results_audience = 'voters'`; it can read the closed snapshot but cannot vote.
- Expired sessions are treated as `void` by the functions; a cleanup job may mark them later.

### `send_batch`

**Superseded 2026-11-04: dormant, not built**

**Reason**: Code sending is not part of matric-only authentication. The former sender tables remain as dormant repository design.

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `started_at` | `timestamptz` | not null default `clock_timestamp()` |
| `finished_at` | `timestamptz` | null |
| `status` | `text` | not null, check in `('running','completed','stopped_quota','failed')`, default `running` |
| `recipient_count` | `integer` | not null default 0 |
| `note` | `text` | null; quota error summary, never a code |

### `send_record`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `batch_id` | `uuid` | not null, FK `send_batch(id)` |
| `voter_id` | `uuid` | not null, FK `voter(id)` |
| `code_id` | `uuid` | not null; historical reference only, **no FK** so codes can be purged after 24 hours while the send log is kept for the dispute window |
| `email` | `text` | not null; snapshot of the roster email |
| `status` | `text` | not null, check in `('pending','sent','failed','bounced')` |
| `sent_at` | `timestamptz` | null |
| `failure_note` | `text` | null; provider status only, never a code |

**Dormant rules**: one record per issued email code; `failure_note` and logs never contain the code, the HMAC or the full email body. The former reconciliation comparison to Gmail is not part of the active election.

### `selection`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `election_id` | `uuid` | not null, FK `election(id)` |
| `position_id` | `uuid` | not null, FK `position(id)` |
| `choice_id` | `uuid` | not null, **no FK** to `choice` |

**Rules**:
- No `voter_id`, no `session_id`, no `created_at`, no timestamp of any kind.
- Append-only trigger rejects `UPDATE`, `DELETE` and `TRUNCATE` for every role. The only
  delete path is the owner-only `purge_identifying_data` function, which temporarily
  disables the guard inside its transaction after snapshots are certified.
- Tally index: `(election_id, position_id, choice_id)`.
- At close, the row count must equal `voted_count × position_count`; every `(position_id, choice_id)` pair must be a valid choice for that position, checked at write time and re-checked in reconciliation. For a position with exactly one valid choice, the unchanged one-selection-per-position rule makes the sole candidate's tally equal `voted_count`.
- Ballot rows are deleted only by the `dispute_window_days` retention job after certified tallies are stored.

### `admin_session`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `actor` | `text` | not null, default `'chairman'` |
| `token_hash` | `bytea` | not null, unique |
| `state` | `text` | not null, check in `('active','ended')`, default `active` |
| `created_at` | `timestamptz` | not null default `clock_timestamp()` |
| `last_seen_at` | `timestamptz` | not null default `clock_timestamp()` |
| `step_up_at` | `timestamptz` | null; fresh TOTP confirmation |
| `ended_at` | `timestamptz` | null |

**Rules**: idle timeout `admin_idle_minutes` measured from `last_seen_at`; every admin request calls `admin_touch`, and the dashboard's 45-second refresh counts as activity. `admin_touch` and any `admin_step_up` write run in their own transaction and commit before a lifecycle-function transaction begins. A lifecycle function still validates the committed session/step-up after locking election first and admin session second. Step-up is valid for `step_up_minutes` for the sensitive action being performed. The shared chairman credential pair permits at most two active sessions, each with its own token, idle timeout and `step_up_at`. A successful third login atomically ends the oldest active session by `(created_at, id)` before inserting the new one. Concurrent logins can never commit more than two active sessions. Every session and action retains actor `chairman`.

### `admin_action`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `actor` | `text` | not null, `'chairman'` or `'scheduler'` |
| `action` | `text` | not null (for example active `open`, `extend`, `close`, `freeze`, `settings`; dormant `issue_helpdesk`, `cap_reset`) |
| `subject_id` | `uuid` | null; voter or code id, never a matric number |
| `details` | `jsonb` | not null default `'{}'`; reason, old/new T, counts, and required normalized `authorization_reference` for `add_voter`; never matric numbers, voter names, codes, tokens or choices |
| `created_at` | `timestamptz` | not null default `clock_timestamp()` |

**Rules**: append-only trigger rejects update/delete/truncate for every role; the
owner-only retention purge is the sole delete path after the `dispute_window_days` window. Used for the
reconciliation report's administrative access records.

### `security_event`

| Column | Type | Rules |
| --- | --- | --- |
| `id` | `uuid` PK | `gen_random_uuid()` |
| `event_type` | `text` | not null (for example active `login_failed`, `duplicate_blocked`, `session_snoop_detected`; dormant `cooldown`) |
| `voter_id` | `uuid` | null; historical reference only, no FK |
| `code_id` | `uuid` | dormant code-feature reference only, no FK |
| `details` | `jsonb` | not null default `'{}'`; counts only, never a code or choice |
| `created_at` | `timestamptz` | not null default `clock_timestamp()` |

**Rules**: append-only for every role, with the same owner-only retention exception as
`admin_action`. Used for "duplicates blocked" and security records in reconciliation. No
matric number, voter name, email, code or choice in `details`.

### `reconciliation_addendum`, `tally_snapshot` and `reconciliation_snapshot`

The close transaction produces one temporary identifying addendum. Certification produces permanent non-identifying snapshots.

| Table | Columns | Rules |
| --- | --- | --- |
| `reconciliation_addendum` | `id`, `election_id`, `created_at`, `payload jsonb`, `payload_hash text` | Exactly one append-only chairman-only record per election containing the full additions list with normalized matric number, normalized name, authorization reference, audit action ID and action timestamp. Update and ordinary delete are forbidden; only the owner-only retention path may delete it at the dispute-window boundary. Never granted to the inert `reporting` role. Former external-delivery exceptions are dormant. |
| `tally_snapshot` | `id`, `election_id`, `created_at`, `payload jsonb`, `payload_hash text`, `certified_by text` | One row per certified tally; `payload` holds per-position candidate counts, optional candidate-image paths/digests, and registered and voted totals. No Against or Abstain entry, voter name, voter identifier or ballot identifier. For a one-candidate position, the sole candidate's count equals the accepted ballot count. The live admin tally never creates or updates this row. |
| `reconciliation_snapshot` | `id`, `election_id`, `created_at`, `payload jsonb`, `payload_hash text`, `certified_by text` | Holds redacted reconciliation assertions, counts, hashes (including `roster_hash`, `ballot_hash`, and the already-finalized `roster_additions_hash`), additions count, review attestation and close values. It contains no additions list and no voter, matric, name, email, authorization-reference, session, code or ballot-row identifier. |

The two snapshot tables survive the `dispute_window_days` purge. They are append-only, unique per election and can never be updated or deleted after certification, including by the schema owner or the retention path. The addendum is append-only until the owner-only retention deletion and never survives the dispute window.

## State transitions

### Election

```text
draft ──(freeze roster)──> draft(roster frozen) ──(freeze ballot / open)──> open ──(extend, before T)──> open (later T)
                                                                               │
                                                                               └──(close at T+session_minutes)──> closed
```

- `schedule` (draft only): `admin_set_schedule` sets the announced not-before `scheduled_opens_at`
  and total `window_minutes`; `admin_set_settings` sets the individual `session_minutes` and other active draft-only settings. No absolute closing time exists until the manual Open action succeeds. Existing defaults are a 480-minute total window and 20-minute session window, but the admin sets and verifies production values while draft.
- `freeze roster`: `admin_freeze_roster` requires a non-empty roster; computes canonical `roster_hash`, sets both `initial_voter_count` and `voter_count`, sets `roster_frozen = true`, `frozen_at`; logs the action. Its commit publishes the roster hash, both counts and zero additions. It locks bulk import. The former unlock of `generate_voting_code` and `sender_start_batch` is **Superseded 2026-11-04: dormant, not built**. After this, additional voters may only be added via `admin_add_voter` with an authorization reference; only `voter_count` changes on additions.
- `freeze ballot`: `admin_freeze_ballot` requires at least one position and one or more real candidate choices for every position. Exactly one candidate is valid and is elected unopposed; no synthetic Against or Abstain choice and no stored unopposed flag is added. The function validates optional image path/digest pairs and hashes each digest; computes canonical `ballot_hash`; sets `ballot_frozen = true`, `frozen_ballot_at`; logs the action. Positions, choices and image metadata become immutable, but the draft ballot hash remains administrative-only until open. Ballot freeze may be executed explicitly or automatically at `admin_open_election`. The `admin_freeze` convenience wrapper acquires the union of required locks once in the fixed order (election, admin session, position, choice, voter, admin action) and uses internal helpers that do not reacquire locks out of order.
- `open`: locks election first; requires `roster_frozen = true` and a valid canonical roster hash; refuses before `scheduled_opens_at`; validates and atomically freezes/hashes the ballot if needed, or recomputes and matches its frozen hash; then captures one actual `opens_at = clock_timestamp()`, sets `status = 'open'`, `closes_at = opens_at + window_minutes`, `published_closes_at = closes_at`, `published_window_minutes = window_minutes`, and `published_at = opens_at`; publishes T, the ballot hash and the full window; logs. Nothing opens automatically, and direct draft to open without both freezes, valid hashes and the actual-open window equation is impossible in the database.
- `extend`: only while open and before T; requires step-up and a reason; moves `closes_at` later, recomputes integer `window_minutes` from immutable actual `opens_at` (ceiling for a partial minute), and updates `published_closes_at`/`published_window_minutes`; logs old/new T and its timestamp without overwriting opening `published_at`.
- `close`: only when `clock_timestamp() >= closes_at + session_minutes`; takes the election row `FOR UPDATE`; waits for in-flight `cast_vote` locks; computes and writes immutable `roster_additions_hash` (SHA-256 of empty content when there are no additions), inserts the close `admin_action`, writes the temporary identifying addendum, sets `status = 'closed'`, and sets `closed_at` in one transaction. This preserves the fixed order of admin action before addendum. The scheduler is the normal actor.

### Voting code

**Superseded 2026-11-04: dormant, not built** Reason: matric-only login does not issue or consume a code. Former state transition retained below.

```text
issued(active) ──(vote commits)──> used
      │
      ├──(new code issued / help desk / resend)──> void
      └──(helpdesk_code_minutes elapse)─────────> expired (treated as void)
```

### Voter session

```text
login ──> active ──(vote commits)──> complete
              │
              ├──(new login)──────> void
              └──(session_minutes)─> expired (treated as void)
```

After committed close, matric-number login may create a results-only session when `results_audience` permits voters; that session has no transition to `cast_vote`.

### Voter voted flag

```text
false ──(cast_vote commit)──> true     (one-way; trigger rejects true → false)
```

## Validation rules mapped to requirements

| Rule | Requirement | Where enforced |
| --- | --- | --- |
| Required matric/name roster only from registry export; no voter-edited identity; dormant nullable email | FR-001 | `admin_import_roster` function and admin-only CSV route |
| Split freezes, additive roster, canonical hashes, fixed lock order and database opening gate | FR-002 | election guards, `admin_freeze_roster`, `admin_freeze_ballot`, `admin_add_voter`, `admin_open_election`, `close_election`, `public_election_info`, concurrency probes |
| Dormant 12-char code design | FR-003 | **Superseded 2026-11-04: dormant, not built**; retained `generate_voting_code`, HMAC and sender design |
| Dormant code validity/consumption | FR-004 | **Superseded 2026-11-04: dormant, not built** |
| Generic matric-only login failure, own-name display only on ballot/review/confirmation after successful open-period login, and nameless post-close results login | FR-005 | `voter_login`, session-gated voter functions + one generic invalid-matric response |
| Dormant per-code cooldown | FR-006 | **Superseded 2026-11-04: dormant, not built** |
| Draft-configured `session_minutes`, new voting login voids old, result-only session after close | FR-007 | `voter_session` constraints and functions |
| Dormant code-email batches | FR-008 | **Superseded 2026-11-04: dormant, not built** |
| Exactly one valid real-candidate selection per position in each submitted ballot; one-candidate positions are unopposed; no Against or Abstain; optional vetted image metadata/digest | FR-009 | Existing `choice` data, ballot hash and `cast_vote` validation; no data-model change |
| Review then single submit | FR-010 | `review.js`, one `/vote` POST |
| Whole-ballot validation, named statuses | FR-011 | `cast_vote` |
| No timestamps, voter link or voter name on selections | FR-012 | `selection` table |
| No cache, POST only | FR-013 | HTTP headers, routes |
| Admin sets total and individual windows in draft; derived grace; T published; extension lengthens only | FR-014 | `election`, `admin_set_schedule`, `admin_set_settings`, `admin_open_election`, `admin_extend_election` |
| Automatic close at T+`session_minutes` outside app | FR-015 | systemd timer + `close_election` |
| Database clock only | FR-016 | `clock_timestamp()` in every relevant function |
| Shared chairman password + TOTP, at most two sessions, step-up, `admin_idle_minutes` idle | FR-017 | app factor check + `admin_session`/`admin_start_session`/`admin_touch`/`admin_step_up` |
| Append-only admin action log | FR-018 | `admin_action` + trigger |
| Admin-only turnout and live candidate counts; no voter/public live counts except roster verification | FR-019 | `admin_turnout`, `admin_live_tally`, dashboard meta refresh, route guards |
| Admin live tally writes no snapshot; `get_tally` refused until closed; no export | FR-020 | `admin_live_tally`, `get_tally` guard + snapshots |
| Reconciliation assertions with names confined to the temporary addendum and excluded from permanent snapshots | FR-021 | `get_reconciliation`, `get_reconciliation_addendum` |
| Dormant help-desk codes | FR-022 | **Superseded 2026-11-04: dormant, not built** |
| `dispute_window_days` identifying-data purge, permanent tallies; dormant code purge retained | FR-023 | `retention.sh`, purge functions |
| Dormant voter-facing turnout | FR-024 | **Superseded 2026-11-04: dormant, not built** |
| Dormant `turnout_audience` | FR-025 | **Superseded 2026-11-04: dormant, not built** |
| Post-close matric-authenticated voter results when allowed | FR-026 | `results_audience`, voter results session/function |
| Draft-only active results audience | FR-027 | election guard and audience-aware results function |
| Admin-only live tally; every other pre-close tally refused | FR-028 | `admin_live_tally`, `get_tally` |
| Registered/voted/turnout calculation only for admin live view and closed snapshot | FR-029 | shared internal count calculation |

## Privilege matrix

| Object | schema owner | voter_app | admin_app | reporting | close_role |
| --- | --- | --- | --- | --- | --- |
| All tables and sequences | owner | none | none | none | none |
| `public_election_info` | yes | EXECUTE | EXECUTE | no | no |
| `voter_login`, `voter_ballot`, `cast_vote`, `voter_confirmation`, `voter_results`, `voter_logout` | yes | EXECUTE | no | no | no |
| Dormant voter/public turnout functions | yes | no | no | no | no |
| `admin_live_tally` | yes | no | EXECUTE | no | no |
| `get_tally` | yes | no (uses session-gated `voter_results`) | EXECUTE (closed only) | no | no |
| `get_reconciliation` | yes | no | EXECUTE | no | no |
| `get_reconciliation_addendum` | yes | no | EXECUTE (closed only, valid admin session) | no | no |
| Admin functions | yes | no | EXECUTE | no | no |
| `close_election` | yes | no | no (recovery close may be separate) | no | EXECUTE |
| Dormant sender/help-desk functions | yes | no | no | no | no |
| Dormant `generate_voting_code` | yes | no | no | no | no |
| Retention/purge functions | yes | no | no | no | no |

No role receives table `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE` or `REFERENCES` on any voting table. No role receives `BYPASSRLS` or `REPLICATION`. `EXECUTE` is revoked from `PUBLIC` on every function, and `ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC` prevents a later function from being public by default. `CREATE` on the schema is revoked from `PUBLIC`; app roles receive only `USAGE` on the schema. `ALTER DEFAULT PRIVILEGES` must not grant table rights to the app roles. The `reporting` role may remain for schema continuity and probes but is inert: no deployed login credential, pool, route, table privilege or application-function grant.

## Hash definitions

All stored SHA-256 values are lowercase 64-character hexadecimal strings constrained by `[0-9a-f]{64}`. Text is normalized before hashing: matric numbers use Unicode NFKC, trim surrounding Unicode whitespace and uppercase; names use Unicode NFC, trim surrounding Unicode whitespace, preserve case, require 1 to 200 characters and reject control characters; dormant email values use Unicode NFC, trim surrounding whitespace, preserve the local part and lowercase the domain; authorization references use Unicode NFKC, trim surrounding whitespace, collapse internal whitespace runs to one ASCII space and reject control characters; position and choice labels use Unicode NFC, trim surrounding whitespace and reject control characters; image digests are lowercase hex and image paths are normalized safe same-origin relative paths; UUIDs use canonical lowercase hyphenated text.

The roster and additions payloads use unambiguous length-prefixed UTF-8 fields. A field is ASCII decimal UTF-8 byte length with no leading zero, followed by `:`, followed by exactly that many bytes. A record is the concatenation of its fields with no delimiter; the payload is the concatenation of records in the specified order. This makes commas, newlines and Unicode content unambiguous.

- **Roster hash**: each record is `field(matric_number) || field(name)`. Records are sorted by normalized matric-number UTF-8 bytes. The SHA-256 is computed at roster freeze, remains fixed, and is published.
- **Roster additions hash**: each record is `field(matric_number) || field(name) || field(authorization_reference) || field(action_id)`. Records are sorted by normalized matric-number UTF-8 bytes and then canonical action-ID bytes. `close_election` finalizes the hash in the close transaction. With no additions, the payload is zero bytes and the hash is `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`, never null.
- **Ballot hash**: SHA-256 of canonical UTF-8 JSON with lexicographically sorted object keys, no insignificant whitespace, normalized strings as above, positions sorted by `(display_order,id)`, and choices sorted by `(display_order,id)`. Each position is `{id,title,display_order,choices:[...]}` and each choice is `{id,label,is_abstain:false,image_path,image_sha256,display_order}`, with explicit null image fields when absent. A one-candidate position is represented by its existing single choice, with no unopposed field or synthetic choice. The optional image digest enters the hash. Before freeze, every referenced operator-preloaded WebP must be at most 100 KB, about 400 px square, served from the same origin under its SHA-256 filename, and match `image_sha256`. Computed at explicit ballot freeze or atomically by open; an already-frozen hash is recomputed and matched at open.
- **Tally snapshot hash**: SHA-256 of the canonical JSON tally payload, stored with the snapshot.
- **Reconciliation snapshot hash**: SHA-256 of the canonical JSON reconciliation payload, stored with the snapshot.

## Retention

| Data | When deleted | Survives |
| --- | --- | --- |
| Dormant `voting_code` rows, if exercised in a test | 24 hours after close | Nothing |
| `voter_session` rows | `dispute_window_days` after close (default 14) | Nothing |
| `voter` rows, including names and dormant email values, and `has_voted` flags | `dispute_window_days` after close | Nothing |
| Dormant `send_record`, `send_batch`, if exercised in a test | `dispute_window_days` after close | Nothing |
| `security_event`, `admin_action`, `admin_session` | `dispute_window_days` after close | Certified snapshots only |
| `reconciliation_addendum` | `dispute_window_days` after close | Redacted `reconciliation_snapshot` only |
| `selection` rows | `dispute_window_days` after close, after tally snapshot is certified | `tally_snapshot` |
| `tally_snapshot`, `reconciliation_snapshot`, election hashes and published T | Permanent | — |
| Database dumps and backup archives | `dispute_window_days` after close | — |

The retention job runs as the schema owner through `scripts/retention.sh`; it never touches production without the operator's explicit go-ahead.
