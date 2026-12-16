# What can be edited in each election state (T257)

Read-only analysis from the spec, the migrations and the code on `origin/master` `11ed890`
(chain-d19). Nothing here changes behaviour. Function bodies were read from the migrated
`voting_dev` with `pg_get_functiondef`, the same definitions the migrations create.

## The states

`election.status` is `draft`, `open` or `closed` (CHECK, forward-only trigger
`trg_election_state_guard`). "Roster frozen" and "ballot frozen" are two independent one-way flags
(`roster_frozen`, `ballot_frozen`), both set while the status is still `draft`; neither freeze requires
the other (`admin_freeze_roster` and `admin_freeze_ballot` each check only `status = 'draft'`, not
already frozen, and their own content). So the columns below are: draft with neither flag; draft with
only the roster frozen; draft with only the ballot frozen; open; closed. Draft with both flags set is the
"ready to open" state and combines the two middle columns.

## Table

`yes` = allowed, `no` = refused. "Status word" is what the database function returns.

| Item | Draft (nothing frozen) | Roster frozen (draft) | Ballot frozen (draft) | Open | Closed |
| --- | --- | --- | --- | --- | --- |
| **Roster rows, bulk import** (`matric_number,name` CSV) | **yes, appends** (a second import adds rows; a matric already present, or repeated in the file, returns `conflicts` and writes nothing). No edit and no delete function exists. [1] | **no** `roster_frozen` [1] | yes, same as draft (ballot freeze does not touch voters) [1] | **no** `roster_frozen` (status is not draft) [1] | **no** [1] |
| **Roster rows, one at a time** (`admin_add_voter`, needs an authorization reference) | **no** `roster_not_frozen` [2] | **yes, append only** (name and matric then immutable; `voter_count` rises by exactly one) [2][3] | no, `roster_not_frozen` unless the roster is also frozen [2] | **yes, append only** [2] | **no** `election_closed` [2] |
| **Roster rows, edit or delete** | no app function. Owner-level SQL could, nothing in the app does [3] | **no**: triggers refuse update of name/matric and delete (delete only via the post-dispute retention path) [3] | as draft | no | no, until retention after the dispute window [3] |
| **Ballot positions** (title, order, optional `group`) | **yes, but only by replacing the whole ballot**: `admin_upsert_ballot` deletes all positions and choices and re-inserts the submitted list. There is no append or single-edit call. [4] | yes, same (roster freeze does not touch the ballot) [4] | **no** `ballot_frozen`; position trigger raises [4][5] | **no** [4][5] | **no** [4][5] |
| **Candidates (choices)** (label, order) | **yes, same whole-ballot replace** [4] | yes, same [4] | **no**; choice trigger: "forbidden after ballot freeze or after leaving draft" [4][6] | **no** [6] | **no** [6] |
| **Candidate picture metadata** (`image_path`, `image_sha256` on a choice) | **yes**, part of the same JSON; shape checked in the database, files checked by the app [4][7] | yes, same [4] | **no**, immutable with the choice [6] | **no** [6] | **no** [6] |
| **Candidate picture files** (WebP in `app/static/candidates/`) | Not gated by the database: files arrive by the admin upload (T277, draft only) or the operator copying them onto the server. The app checks them when the ballot is saved, at ballot freeze and at open [7][8] | same | same. After freeze, the ballot hash binds each digest, so a changed file fails the digest check and the voter page then shows no picture for that candidate (it is not an error) [7][9] | same: nothing re-verifies at open except the route check, and voters get no picture if the file is missing or altered [7][9] | not applicable |
| **Window: opening time `scheduled_opens_at`, total `window_minutes`** | **yes** (`admin_set_schedule`; opening time must be in the future, window above 0) [10] | yes, same (status is still draft) [10] | yes, same [10] | **no**: changing the opening time is refused by the election trigger [11] | **no** [11] |
| **Window: closing time T / total window after open** | not set yet (no closing estimate; set only when manual Open succeeds as actual opening + window) [12] | same | same | **only lengthened**, only through `admin_extend_election`, only before T and only to a later time, with a reason [11][13] | **no** `not_open` [13] |
| **Other settings** (`session_minutes`, results audience and so on) | **yes** (`admin_set_settings`, draft only) [14] | yes [14] | yes [14] | **no**: trigger "Election settings cannot be modified after leaving draft" [11] | **no** [11] |

## Evidence

Paths are in the repository. `fn` means the definition shown by `pg_get_functiondef` on `voting_dev`.

1. Bulk import: `admin_import_roster` (`db/migrations/0053_voter_names_roster.sql`, around the `status <> 'draft' OR roster_frozen` check) returns `roster_frozen` outside draft-and-unfrozen; its `duplicates`/`existing` CTEs return `conflicts` and insert nothing. Route and CSV rules: `app/admin/routes.py` `roster_import` (exact header `matric_number,name`, 2 MB). Spec: `data-model.md` line 135.
2. `admin_add_voter` (fn; 0053): `roster_frozen IS NOT TRUE` returns `roster_not_frozen`; `status NOT IN ('draft','open')` returns `election_closed`. Spec: `data-model.md` line 87; `AGENTS.md` "authorized individual additions ... remain possible until close".
3. `trg_voter_has_voted_guard` (0053): INSERT after freeze only with `voting.voter_addition`; DELETE after freeze only with `voting.purge_identifying_data` as `schema_owner`; `matric_number` immutable always; `data-model.md` line 81 (name immutable after roster freeze). `trg_election_state_guard`: `voter_count` may rise only by one through `admin_add_voter`. The list of `admin_*` functions has no voter edit or delete.
4. `admin_upsert_ballot` (fn; `0054_ballot_screen_groups.sql`): `status <> 'draft' OR ballot_frozen` returns `ballot_frozen`; it runs `DELETE FROM choice ...; DELETE FROM position ...;` then `INSERT`s from the submitted array; an empty array returns `invalid_ballot`. It is the only function that writes positions or choices.
5. `trg_position_freeze_guard`: position insert, update and delete only while draft and unfrozen. `data-model.md` line 105.
6. `trg_choice_freeze_guard` (fn): `IF v_status <> 'draft' OR v_ballot_frozen = true THEN RAISE ... 'choice changes are forbidden after ballot freeze or after leaving draft'`. `data-model.md` line 121 (image metadata included).
7. `app/candidate_images.py` `validate_image`, `ballot_image_problems`; AGENTS.md hard rule 5 (WebP, about 400 px, at most 100 KB, SHA-256 filename; the admin upload and the draft-only delete were added later by T277 and T288, `app/admin/routes.py` `/admin/ballot/picture` and `/admin/ballot/picture/delete`).
8. `app/admin/routes.py`: `ballot_upsert` calls `ballot_image_problems`; `ballot_freeze` and `election_open` call `_stored_ballot_image_problems`; `scripts/deploy.sh` runs `scripts/verify_candidate_images.py` before install (T232).
9. `app/voter/routes.py` `_with_vetted_images`: adds `choice["image"]` only when `validate_image_cached` passes; otherwise the candidate is shown without a picture.
10. `admin_set_schedule` (fn): `status <> 'draft'` returns `not_draft`; opening time at or before now, or window at or below 0, returns `invalid_schedule`. Route `/admin/election/schedule` (`election_schedule`) in `app/admin/routes.py:1280`.
11. `trg_election_state_guard` (fn), block "Settings protection when not in draft": after draft, any change to `scheduled_opens_at`, `session_minutes`, `results_audience` and the other listed settings raises; `closes_at`, `window_minutes`, `published_closes_at` and `published_window_minutes` change only when `voting.setting_write = 'extend'`.
12. `admin_open_election` (fn): `scheduled_opens_at` is a not-before gate; nothing opens automatically; successful manual opening stores one actual `opens_at` and `closes_at := opens_at + window_minutes`. `data-model.md` line 88.
13. `admin_extend_election` (fn): `status <> 'open'` returns `not_open`; `now >= closes_at` returns `too_late`; a new T not later than the old returns `invalid_new_closes_at`; reason required; total `window_minutes` is recomputed from immutable actual `opens_at`. `data-model.md` line 89.
14. `admin_set_settings` (fn): `status <> 'draft'` returns `not_draft`. `spec.md` FR-014 and FR-027.

## How the ballot, candidates and pictures get into the app today

| What | How it is entered | Evidence |
| --- | --- | --- |
| Roster | Upload a CSV on the admin roster page (`/admin/roster`), exact header `matric_number,name`. A template is at `/admin/roster/template.csv`. Single additions after roster freeze use a small form on the same page. | `roster_import`, `roster_template_csv`, `roster_add_voter` in `app/admin/routes.py` |
| Positions and candidates | **Form editor** on `/admin/ballot` (T276): add, remove and reorder positions and candidates, edit names and the optional shared screen number; the server builds the same list the ballot text holds and saves it through the same `admin_upsert_ballot`. The JSON text box (`ballot_json`) stays under "Advanced: edit the ballot as text". Draft only. | `app/templates/admin/ballot.html`; `app/ballot_form.py`; `ballot_upsert` |
| Candidate pictures | Upload per candidate on `/admin/ballot` (T277, `POST /admin/ballot/picture`, draft only, fresh authenticator code, audited by `admin_record_picture_upload`; an unused file can be deleted while draft, T288, `POST /admin/ballot/picture/delete`, audited by `admin_record_picture_delete`); the file is re-encoded to a 400 px WebP of at most 100 KB under `app/static/candidates/<sha256>.webp`. The operator script `scripts/prepare_candidate_image.py` still works and shares the encoder. The 100 KB limit is checked on save, freeze and open. | `app/candidate_upload.py`; `app/candidate_images.py`; AGENTS.md hard rule 5 |
| Windows | Two fields (opening time, window minutes) and a settings form on the admin election and settings pages | `/admin/election/schedule`, `/admin/settings` |
| Test data only | `db/seed/test_election.sql` and `db/seed/test_ballot.json` seed the test database; production creation (`scripts/create_production_db.sh`, T167) does not insert positions, candidates or voters | `docs/production-cutover.md` lines 5 and 18 |

## Is anything a hard gate before opening?

Yes. All of these are enforced in the database; application roles cannot clear them.

| Gate | Where | Result if missing |
| --- | --- | --- |
| Roster frozen, non-empty, canonical hash recomputed and matching | `admin_open_election`; `trg_election_state_guard` ("cannot open without a frozen roster", "... initial voter count", "... roster hash ... does not match") | `roster_not_frozen`, `invalid_roster_hash`, or trigger error |
| At least one position; every position has at least one real candidate; no empty title or label; no Abstain choice | `internal_ballot_validation` (called by `admin_freeze_ballot` and, when not yet frozen, by `admin_open_election`) | `empty_ballot` or `invalid_ballot` |
| Ballot frozen with a canonical hash that matches the recomputed hash. Freeze may be explicit or happens automatically at open | `admin_open_election`; trigger ("cannot open without a frozen ballot", "... ballot hash that does not match") | `invalid_ballot_hash`, `ballot_hash_mismatch` |
| Current time is not earlier than `scheduled_opens_at` | `admin_open_election` and trigger | `not_open_yet` |
| Zero report: no voter marked as voted and no ballot row | `admin_open_election`; trigger | `invalid_state` |
| Every picture reference matches a vetted file with the right digest | app route `election_open` (not the database); the database checks only the shape of the pair | open is refused on the admin page with the reason |
| Admin step-up (TOTP) and the confirmation checkbox | `require_admin` / `admin_open_election` / `election_open` | `step_up_required` or the checkbox error |

Not a gate: candidate pictures themselves (optional), the `group` field (optional), the results
audience and session length (defaults exist), and any minimum number of voters beyond "not empty".
Nothing requires both freezes to be done by hand before open; the roster freeze is mandatory, the ballot
freeze can be left to the open action.
