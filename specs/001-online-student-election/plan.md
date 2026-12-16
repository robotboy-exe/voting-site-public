# Implementation Plan: Online Student Election

**Branch**: `001-online-student-election` | **Date**: 2026-10-29 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `/specs/001-online-student-election/spec.md`

## Summary

Build a single small server-rendered web application backed by PostgreSQL for a one-off student election of about 1,500 voters on election day. The app is deliberately thin: Flask renders pages and calls named database functions; all election rules (one vote, closing time, ballot validation, tally release) live in `SECURITY DEFINER` PL/pgSQL functions owned by a schema owner. The voter and admin database roles have EXECUTE on named functions only and no privilege on any voting table.

Core mechanics: normalized matric-only voter login; configurable individual voter sessions stored as hashes; one `cast_vote` transaction per candidate-only ballot with whole-ballot validation before any write; optional vetted same-origin hash-named WebP candidate pictures whose digest enters the ballot hash; selection rows carrying a random UUIDv4, no voter reference and no timestamp; automatic close by a systemd timer outside the app at T plus the frozen session window; admin-only turnout and live count tallies during voting; and count-only post-close results available to eligible matric-authenticated voters only when `results_audience` permits. Voting-code issuance, sending and help-desk support remain dormant, not built.

Deployment target is one Oracle Always Free VM (about 954 MB RAM, 1 OCPU, 2 GB swap) running PostgreSQL, two Gunicorn workers and Caddy. Local development uses Ubuntu 26.04 with PostgreSQL 18.6, matching the database major version installed on the VM.

## Technical Context

**Language/Version**: Python 3.x. Check `python3 --version` on the VM and use what it has; the probes are the gate.

**Primary Dependencies**: Flask 3.x; psycopg 3.2+ (`psycopg[binary,pool]`); Gunicorn 23.x; PyOTP 2.9+; Python standard library `secrets`, `hashlib`, `csv`, `itsdangerous` (Flask dependency). Dormant code/sender modules retain `smtplib`, `email` and `hmac` but are not built or deployed. Jinja2 comes with Flask. No JavaScript framework, no CSS framework, no third-party runtime assets.

**Storage**: PostgreSQL 18.x (local 18.6; install the newest major the VM package manager offers and the same major locally). `pgcrypto` is retained only by dormant code-generation design. Optional candidate pictures are vetted WebP files preloaded under SHA-256 filenames in the app's static folder; there is no upload path or external object store. No external cache, queue, object store or search service. Admin live counts are calculated directly and never stored as a live snapshot.

**Testing**: `pytest` for app unit and integration tests; `probes/run_probes.py` (plain psycopg 3) for the security probes required by the constitution, run against a separate test database and re-run on the VM after every schema or function change; `scripts/load_test.py` (standard library threads) for the 200-concurrent-voter run; shell checks for deployment, TLS, headers and logging.

**Target Platform**: Ubuntu Linux server (dev: 26.04; VM: check `/etc/os-release` before sizing), one OCPU, about 954 MB RAM, 2 GB swap. systemd for the app and scheduled jobs. Caddy 2 for HTTPS.

**Project Type**: Web application: server-rendered frontend plus a database-function backend. Single project, not a SPA/API split.

**Performance Goals**: 200 concurrent voters complete matric-only login, ballot and submit with zero failed requests and no server errors on the 1 GB VM; admin turnout/live-tally queries and dashboard refresh under 100 ms; p95 page response under 2 s on a slow mobile connection; memory stays inside the budget in `free -m` before and after the load run.

**Constraints**: 1 GB-class VM; 2 app workers; 1,500 voters; a draft-configured total election window (`window_minutes`, existing default 480) and individual session window (`session_minutes`, existing default 20); manual Open refused before `scheduled_opens_at`, with nothing opening automatically; T fixed only when Open succeeds as actual `opens_at + window_minutes`; automatic close at T + the frozen `session_minutes`, with no separate grace setting; configurable admin idle timeout (default 15 minutes); no ballot timestamps; no voter-to-ballot link; no ballot data, dormant codes, tokens or matric numbers in any log; no third-party assets; optional candidate pictures are same-origin; strict CSP; all time from the database clock; expected rejections returned as statuses, not raised errors. The shared admin credentials permit at most two concurrent sessions. Active pools are sized for `voter_app` and `admin_app`; an inert `reporting` database role may remain but has no deployed credential or pool. Dormant sender defaults remain documented but are not active settings.

**Scale/Scope**: One election, one shared chairman credential pair with up to two concurrent admin sessions, 1,500 voters, roughly 10-20 positions (design for 50), and one ballot per voter. No SSO, observer login/page/credential, public turnout page, referenda UI, turnout chart or ballot export. Only valid admin sessions receive live per-position counts before close; eligible voters may receive results after close through matric login when allowed.

### Visibility and Audience Rules

During voting, voter and public responses expose no voted, turnout or per-position counts. The roster hash and roster-verification counts published at roster freeze remain visible on `/verify`. A valid admin session may receive registered, voted and turnout from the existing calculation and live count-only candidate tallies from the separate admin-only function; neither response identifies voters or writes a tally snapshot.

`turnout_audience` remains in the design as a dormant setting and has no active route or effect. The observer role is not used: no observer login, credential, page or reporting pool is provisioned; observers may witness the chairman's screen in person. An inert database role named `reporting` may remain.

After committed close, per-position results contain candidate counts only, no Against or Abstain entry and no percentages. A position with exactly one candidate identifies that candidate as elected unopposed, with a tally equal to accepted ballots cast. `results_audience` distinguishes voter access (`voters`, default) from admin-only access (`admin_only`). The chairman always sees results; eligible voters see them after matric-number login only under `voters`. Optional candidate pictures are served from the same origin. When close commits, the closed tally is frozen and available to eligible viewers (through get_tally); permanent snapshot rows are written later by certification, with no audience-specific publication action.

The active results-audience setting is mutable only in draft, frozen when opening commits, and enforced by database constraints, guards and audience-aware functions rather than only in Flask. The following are not settings and cannot be relaxed: nobody can learn how a person voted; only a valid admin session can receive the approved live count tally before committed close; `get_tally` remains closed-only; and the chairman cannot learn which matric numbers have voted.

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Gate | How the plan satisfies it |
| --- | --- | --- |
| I. Ballot secrecy except trusted operators | No application/reporting role can link a voter to a choice | Voter and admin roles have no table privilege; `selections` has no voter reference, no timestamp, and no FK from `choice_id` to `choices`; ballot access is through named functions only. |
| II. One voter, one vote | Atomic all-or-nothing ballot | `cast_vote` validates the entire candidate-only ballot first, then flips `has_voted` false→true with a zero-row check, then inserts; any unexpected failure raises and rolls back. Invalid ballots do not mark the voter as voted and leave the active session usable. |
| III. The database enforces the rules | Rules in functions, not app checks | Closing time, extension, ballot validation, session validity, role-aware tally gating and independent freezes are PL/pgSQL functions and triggers. Lifecycle mutations lock the election row first and use one fixed lock order. Frozen flags, hashes (including optional image digests), `initial_voter_count`, voter identity fields and certified snapshots are immutable; current `voter_count` increases only through the additive function. App roles get EXECUTE only. |
| IV. No ballot data leaks | Logs, third parties, timestamps | Server-bound parameters only; PostgreSQL logging settings fixed; Caddy access logging disabled; app logs route/status only; no third-party assets; `selections` has no timestamps. |
| V. Tallies: admins live, voters after close | No voter/public voting-period counts; role-gated tallies | Roster-verification counts remain on `/verify`; the admin-only live function reads candidate counts without writing a snapshot; `get_tally` refuses until committed close; and the closed snapshot reaches eligible matric-authenticated voters only when `results_audience` permits. No observer system view exists. |
| VI. Every claim of security has a probe | Repeatable probes on the VM | `probes/run_probes.py` covers direct table access, matric-only login/relogin, invalid ballot, no Abstain choice, double submit, admin-live/non-admin-closed tally gating, no voter/public live counts, post-close voter results, two-admin-session eviction, derived grace, candidate-image hashing and serving, close waiting, search_path, PUBLIC EXECUTE, log leakage, session snooping, reconciliation, commit-timestamp, restore, independent freezes, canonical additions hashes, immutable frozen state, and lifecycle races. Dormant code/sender probes are not active gates. |
| VII. Small and survivable | One app, one DB, one proxy | Flask + PostgreSQL + Caddy + systemd timers only. Two workers and small PostgreSQL settings; no external cache/queue. The former T156 voter-turnout stored-result experiment is dormant; admin live tallies are direct read-only queries. |
| VIII. Evidence before fixes | Empirical workflow | Probes are run before and after every schema/function change; no speculative fixes. `PROGRESS.md` records evidence. |

**Result**: The evidence-backed `cast_vote` lock-order finding (C-04) is resolved by T136
and Probe 30. The former A-03 sender/close design and Probe 31 are **Superseded 2026-11-04: dormant, not built** because code sending is not part of matric-only login. No implementation may claim constitutional compliance by changing documentation to match unsafe code; active findings require code plus real-driver probes.

**Post-design re-check (after Phase 1, updated for constitution v2.0.1)**: The recorded
`cast_vote` concurrency finding is resolved by T136 and passing Probe 30. The data model keeps `selection` outside
the voter branch with no timestamp and no `choice_id` foreign key; the function contract
keeps all app roles on EXECUTE-only grants; the scheduler is the normal close, with the stepped-up admin recovery close staying as the exceptional path, as the contracts already say, and close remains outside the voter app. The audience
setting and fixed visibility rules above, including admin-live and non-admin-closed tally separation, require database enforcement and real-driver probes before they can claim compliance.

The repository history records the completed order as Batch 4 backend, Batch 5 admin pages,
Batch 6 sender/admin-send integration, Batch 7 deployment of the admin and sender components
against `voting_test`, Batch 8 remaining voter/reporting/retention backend, then Batch 9 voter
pages. The intermediate deployment gate was T062, T063, T066, T109 and T139 and occurred
before Batch 9. Batch 8 landing after that deployment is a historical deviation from the
all-backend-first target and is not a precedent. Only T019-T021 predate constitution v1.1.0;
T027, T028, T057 and T102-T104 were post-amendment Batch 9 work after the Batch 7 deployment.
The still-pending T030 and T051 are residual umbrella verification tasks, not evidence that the
already implemented and tested Batch 5 admin pages were absent at deployment.

The code/sender/help-desk and observer/reporting entries in that history are retained as historical record but are **Superseded 2026-11-04: dormant, not built** for the active election.

## Project Structure

### Documentation (this feature)

```text
specs/001-online-student-election/
├── plan.md              # This file (/speckit.plan command output)
├── research.md          # Phase 0 output
├── data-model.md        # Phase 1 output
├── quickstart.md        # Phase 1 output
├── contracts/           # Phase 1 output
│   ├── db-functions.md
│   ├── http-voter.md
│   ├── http-admin.md
│   └── operations.md
├── checklists/
│   └── requirements.md
├── spec.md
└── tasks.md             # Phase 2 output (/speckit.tasks command)
```

### Source Code (repository root)

```text
app/
├── __init__.py              # Flask app factory, headers, error handling
├── config.py                # Environment loading and validation
├── db.py                    # psycopg 3 pools: voter_app and admin_app; reporting role is inert
├── security.py              # tokens, CSRF, TOTP, password check; dormant code HMAC helpers remain
├── voter/
│   ├── __init__.py
│   └── routes.py            # matric login, ballot, vote, confirmation, closed results, verify
├── admin/
│   ├── __init__.py
│   └── routes.py            # login, roster, ballot, election, live/final results; codes dormant
├── templates/
│   ├── base.html
│   ├── voter/
│   └── admin/
└── static/
    ├── app.css              # minimal CSS, no third-party assets
    ├── review.js            # self-hosted client-side review panel, no inline script
    └── <candidate images>   # optional vetted digest-named WebP files, same-origin

db/
├── bootstrap/
│   └── 0001_roles.sql       # one-time superuser: roles, database, schema, pgcrypto
├── migrations/
│   ├── 0002_schema.sql      # tables, indexes, constraints
│   ├── 0003_functions.sql   # voter/login/ballot functions; sender functions remain dormant
│   ├── 0004_grants.sql      # EXECUTE grants, revoke from PUBLIC
│   ├── 0005_triggers.sql    # append-only, one-way flag, freeze guards
│   ├── 0006_split_freezes.sql             # T123 schema and guards
│   ├── 0007_voter_session_functions.sql   # T026
│   ├── 0008_admin_session_functions.sql   # T031
│   ├── 0009_roster_ballot_functions.sql   # T032
│   ├── 0010_settings_functions.sql        # T076
│   ├── 0011_cap_reset_function.sql        # T034, dormant sender feature
│   ├── 0012_add_voter_function.sql        # T119
│   ├── 0013_lifecycle_functions.sql        # T033
│   ├── 0014_opening_gate.sql               # T120
│   ├── 0015_admin_status_functions.sql     # T035
│   ├── 0016_helpdesk_functions.sql         # T052, dormant code feature
│   ├── 0017_results_functions.sql          # T046
│   ├── 0018_close_reconciliation.sql       # T122
│   ├── 0019_reporting_functions.sql        # T047, dormant observer feature
│   ├── 0020_voter_turnout_functions.sql    # T056, dormant voter-turnout feature
│   ├── 0021_results_archive.sql            # T113
│   ├── 0022_retention_functions.sql        # T059
│   ├── 0023_admin_audit_functions.sql      # T133
│   ├── 0024_function_grants.sql            # T129 baseline grants
│   ├── 0025_visibility_audiences.sql        # T140; turnout audience dormant
│   ├── 0026_admin_participation_redaction.sql # T141
│   ├── 0027_voter_results_access.sql        # T144
│   └── 0028_turnout_stored_result.sql       # T156, dormant voter-turnout experiment
└── seed/
    ├── test_roster.csv
    └── test_ballot.json

probes/
├── run_probes.py            # constitution probes, real driver
└── lib.py

scripts/
├── bootstrap_db.sh          # one-time superuser: roles, database, schema, pgcrypto, PostgreSQL settings
├── migrate.sh               # apply migrations as schema owner
├── check_migration_fingerprints.sh # compare applied and repository SHA-256 values
├── rebuild_probe_db.sh      # rebuild only the explicitly approved probe database
├── send_codes.py            # dormant Gmail batch sender, not built/deployed
├── close_election.sh        # psql wrapper for the systemd timer
├── retention.sh             # active dispute-window retention; dormant code purge remains
├── load_test.py             # 200-concurrent-voter run
└── deploy.sh                # pull, migrate, restart, probe

deploy/
├── Caddyfile
├── sudoers/
│   └── voting-send          # dormant sender authorization, not installed
└── systemd/
    ├── voting.service
    ├── voting-close.service
    ├── voting-close.timer
    ├── voting-send.service  # dormant, not installed
    ├── voting-send.timer    # dormant, not installed
    ├── voting-retention.service
    └── voting-retention.timer

tests/
├── conftest.py
├── test_voter_routes.py
├── test_admin_routes.py
├── test_security.py
└── test_db_functions.py

requirements.txt
.env.example                 # names only, no secrets
PROGRESS.md
```

**Structure Decision**: Single-project web application. The app package is split by audience (`voter/`, `admin/`) but shares one Flask process and one template base. The database is the security boundary; SQL migrations are plain numbered files and are the only place schema and function definitions live. Until the production database is created, migration files are a development baseline and may be edited; local and VM probe databases are then rebuilt from scratch rather than upgraded in place. Immediately before production creation, record the SHA-256 fingerprint of every migration and the deployed commit. From production creation onward, every applied migration is immutable and every change uses a new numbered forward migration. Each pending task group owns exactly one named migration file as listed above; a later task never edits another group's file. Before every VM probe run, compare recorded applied fingerprints with the repository and rebuild the approved probe database when the pre-production baseline changed. Probes, scripts and deployment units are first-class repository directories because the constitution and `AGENTS.md` require them.

## Implementation Strategy

Build order history is retained rather than retroactively rearranged: infrastructure and checkpoint work; Batch 4 backend; Batch 5 required admin pages; Batch 6 sender/admin-send integration; Batch 7 intermediate deployment of those components; Batch 8 remaining backend; and Batch 9 remaining voter pages. Sender, code/help-desk, voter-turnout and observer work in that history is **Superseded 2026-11-04: dormant, not built** for the active election. Only T019-T021 are pre-v1.1.0 exceptions. The Batch 8 placement was a historical deviation from the all-backend-first target and is not a precedent.

1. **Completed infrastructure and checkpoint evidence (Oct 29-31)**: VM sizing, PostgreSQL, roles, base schema, `cast_vote`, login/session, core probes, logging settings, Caddy/HTTPS stub, and the pre-election checkpoint. Former issuance evidence is retained only for the dormant feature.
2. **Historical admin/sender deployment work (Batches 4-7)**: database prerequisites and required admin pages were deployed against `voting_test`; sender controls and service in that history are dormant and are not deployed for the active election.
3. **Historical later work (Batches 8-9)**: remaining voter/reporting/retention backend landed before the remaining voter routes and pages. Observer/reporting and voter-turnout paths are now dormant. T030 and T051 remain verification work before rehearsal; they do not convert Batch 9 into a pre-amendment exception.
4. **Decision backend correction**: implement matric-only login; draft configuration of total and individual windows with grace derived from the latter; candidate-only ballots and image-digest hashing; race-safe two-admin-session enforcement; admin-only live tally with closed-only `get_tally`; no voter/public voting-period counts; and audience-gated post-close voter results. Run the complete active test and probe suites after each schema/function group.
5. **Decision pages and integration**: remove active code/help-desk/observer/turnout routes; add optional same-origin candidate pictures; derive unopposed status from a position having exactly one candidate; show that candidate pre-selected and locked with an unopposed note in the admin preview, voter ballot and review; retain the selection in the final POST; label it elected unopposed in results; expose live tally only in the admin dashboard; and make post-close matric authentication and results reachability work without weakening secrecy. This presentation work adds no Against or Abstain choice and needs no database change.
6. **Remaining operations and verification**: finish scheduled close, retention, backup, the pending umbrella tests/probes, results/reconciliation pages and all target-VM gates. Existing T030 and T051 close their remaining test scope here.
7. **Full deployment and rehearsal (Nov 6-8)**: deploy the active stack, run deployed-log and restore probes, pass the complete target-VM suite before production opening, run the real-phone lifecycle rehearsal and load test with `free -m`, verify candidate-image integrity, freeze application/schema/function code, then publish the frozen deployed commit hash. Production hashes are published separately at their defined lifecycle points; rehearsal hashes remain test-only.
8. **Post-rehearsal polish**: documentation and workspace cleanup only; it does not change the frozen/deployed application, schema or functions. Any emergency code correction returns to the backend gate, reruns all tests and probes, and establishes a new explicitly approved freeze.

## Risks and Mitigations

| Risk | Mitigation |
| --- | --- |
| Dormant Gmail sender is accidentally activated | **Superseded 2026-11-04: dormant, not built.** Do not provision its credential, service, timer or admin route for the active election. |
| Dormant code/help-desk path is accidentally exposed | **Superseded 2026-11-04: dormant, not built.** Active login accepts matric number only; keep dormant functions unreachable. |
| 1 GB VM runs out of memory under load | 2 Gunicorn workers, small PostgreSQL settings, no cache; load test on the real VM with `free -m`; swap is a safety net only. |
| Close races with in-flight votes | `cast_vote` holds `FOR SHARE` on the election row; close takes `FOR UPDATE`, so it waits for in-flight transactions; an unexpired session started before T may continue only until T + frozen `session_minutes`. |
| Import/freeze, ballot/open or addition/close race changes a published hash | Every lifecycle mutation locks the singleton election row `FOR UPDATE` first and follows the fixed table lock order in `data-model.md`; concurrent real-driver probes exercise all three races. |
| Sender races with close | **Superseded 2026-11-04: dormant, not built.** Former A-03 behavior and Probe 31 remain historical documentation only. |
| A mistake links voters to ballots | No voter reference or timestamp on `selections`; no FK on `choice_id`; functions only; probes re-run after every schema/function change. |
| An audience route bypasses visibility policy | Voter/public voting-period counts are blocked except roster-verification counts; `results_audience` is constrained and frozen; the database separates admin live tally from closed-only `get_tally`; real-driver probes exercise every path. |
| Admin credentials or TOTP secret leak | Shared credentials and TOTP secret live in `/etc/voting/*.env`, mode 0600, outside the repo; database credentials are separate per role. At most two active admin sessions exist and a third login evicts the oldest. |
| Wrong database major on VM | Check `/etc/os-release` and the package candidate on the VM first; install the same major locally; do not migrate across majors under time pressure. |
| Code freeze slips | pre-election checkpoint is binary: passing probes or switch to Belenios. |

## Product Decisions

### Sender and close serialization (dormant)

**Superseded 2026-11-04: dormant, not built** Reason: code sending is not part of the active matric-only election. Former resolution (A-03, T137): `sender_start_batch` and `sender_issue_code` take the election row
`FOR SHARE`, recheck non-closed status while holding it, and retain sender advisory locks
for quota serialization. An item issued before close may still be marked sent or failed
after close so in-flight batches record their outcome. Probe 31 exercises the race with the
real driver.

### Unopposed positions (resolved 2026-11-04)

The commission decided that a position with exactly one candidate is elected unopposed. The admin ballot editor identifies the position as unopposed. The voter ballot shows the sole candidate pre-selected and locked with an unopposed note; the review and final POST still contain that selection. The unchanged server rule requires exactly one valid choice for every position, so omission is invalid and the sole candidate's tally equals accepted ballots cast. No Against or Abstain choice, database change or stored unopposed flag is needed.

## Complexity Tracking

No additional projects, services, queues or external caches are introduced. T156's former
short-lived PostgreSQL voter-turnout result is **Superseded 2026-11-04: dormant, not built** because voters and the public receive no voting-period turnout. Admin live tallies are direct read-only queries, not cached snapshots. The `cast_vote` lock-order finding was resolved by T136 and passing Probe 30.

| Violation | Why Needed | Simpler Alternative Rejected Because |
| --- | --- | --- |
| None | — | — |
