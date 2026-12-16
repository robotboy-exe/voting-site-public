# AGENTS.md: Voting System runbook

Read this file first in every session. Where this file is silent, ask the operator; do not invent.

## What we are building

An online student election for about 1,500 voters, run on one Oracle Always Free VM (about 954 MB RAM, 1 OCPU, 2 GB swap). One Python app plus one PostgreSQL database plus a reverse proxy. Election day is **the election date**. Voters log in with matric number alone, pick one real candidate per position with no Abstain choice, review, and submit once.

Trust model: the administrator (the operator) and the host are trusted and disclosed; the commission chairman accepted this. Everyone else is limited by controls. Secrecy is procedural for operators and enforced for the voter app. The observer role is not used; an inert database role named `reporting` may remain.

## Project files and precedence

- `AGENTS.md` (this file): working rules and the technical inputs for the plan.
- `.specify/memory/constitution.md`: governing principles. Wins over everything else.
- `specs/001-*/spec.md`: what the system must do (user stories, functional requirements, success criteria).
- `docs/Voting_System_Consolidated_Shape.md`: old background only.

Precedence when they conflict: constitution, then spec, then this file, then the shape doc.

**Ignore these parts of the old shape doc** (they were dropped on purpose): the schema owner lockout, superuser-owned guards, event triggers and forced row-level security, the catalog fingerprint, the `xmin` checks, the off-host WAL copy, database-enforced two-person approvals, the readiness test, the 6-digit 10-minute login code, SSO, the "vote recorded" email and the masked-email login message.

## Workflow

Spec Kit order: constitution, specify, clarify, plan, tasks, analyze, implement. For the plan step, use these sections of this file as technical input: Stack, Frontend, Database roles, Data and credentials, `cast_vote`, Close, Admin and Probes. Task order: backend first (schema, roles, functions, probes), then the admin pages needed for roster import, ballot editing/freezing, timing, live tally and results, then deployment of the admin components, then voter pages, then full deployment and rehearsal. **Superseded 2026-11-04: dormant, not built**: former code-sending, help-desk and sender-deployment steps remain in repository history only. Polish comes after the rehearsal.

## Where things run

- Develop on the operator's PC (Ubuntu) with a local PostgreSQL of the same major version as the VM. The phone (Termux) is only a remote into the VM, never a development environment.
- The VM (Ubuntu, about 954 MB RAM, 2 GB swap) is the deploy target and stays single-purpose. Deploying means: git pull, apply migrations, restart the service, using a small script. Probes and the load test run on the VM.
- Do a first deploy of a stub page by Oct 30 to flush out firewall (port 443 in Oracle's rules and in the VM firewall), HTTPS and domain problems early.
- Memory budget: small PostgreSQL settings, 1 to 2 app workers, Caddy. Check `free -m` before and after the load test. Swap is a safety net, not a plan.

## Hard rules (never break these)

1. The voter app and admin app database roles have EXECUTE on named functions only and **no privilege on any voting table**. `REVOKE EXECUTE ... FROM PUBLIC` on every function. No views over ballot data.
2. Ballots are one row per position: `selections(id uuid, election_id, position_id, choice_id)`. `id` from `gen_random_uuid()` (random UUIDv4). Never use `uuidv7()`, which is time-ordered and would leak vote order. **No timestamps** on ballot rows or on the voted flag. **No foreign key** from `selections.choice_id` to `choices`. No vote counter row.
3. Never log ballot data, matric numbers with choices, codes, or tokens: not in the app, proxy, database or error tracker. `log_statement = none`, `log_min_error_statement = panic`, `log_parameter_max_length = 0`, `log_parameter_max_length_on_error = 0`, `log_min_duration_statement = -1`, `track_commit_timestamp = off`, `log_connections = on`.
4. The database driver must bind parameters on the server (psycopg 3, no string-built SQL).
5. No third-party scripts on any page. Self-host all assets. Optional candidate pictures are vetted WebP files, about 400 px square and at most 100 KB, stored under SHA-256 filenames in the app static folder and served from the same origin. The operator may preload them with the helper script, or the admin may upload one per candidate from the ballot page while the ballot is a draft (T277: admin session, CSRF and fresh code; type decided from the bytes; re-encoded so metadata is dropped; audited), and may delete a file no saved candidate uses (T288: draft only, same checks, audited by digest). No third-party image hosting. Strict Content-Security-Policy.
6. Expected rejections return a status; they never raise an error (a raised error logs the statement).
7. Every `SECURITY DEFINER` function pins `search_path` with `pg_temp` last.
8. Time comes from the database (`clock_timestamp()`), never the app.

## Stack

PostgreSQL (self-managed on the VM; use the newest major version the VM's package manager offers and install the same major version locally), Python with psycopg 3, a thin app (Flask is fine; the operator knows it), Caddy or nginx for HTTPS, systemd for the app and the scheduled close. Logic lives in SQL/PL/pgSQL functions; migrations are plain SQL files, numbered, in `db/migrations/`. Check the OS with `cat /etc/os-release` and memory with `free -m` before sizing anything. Keep PostgreSQL and app workers small (2 app workers; low `shared_buffers` and `max_connections`).

## Frontend

Server-rendered HTML pages, minimal CSS, no JavaScript framework and no third-party assets (recommended; the constitution forbids third-party scripts). Mobile-first layout for slow phones.

- **Voter pages:** matric-only login, candidate-only ballot with optional same-origin pictures, review, count-free confirmation and already-voted, polls-closed, verification with roster-freeze counts, and audience-gated post-close results after matric login. Choices stay in the browser until the single POST submit. Responses carry `Cache-Control: no-store`.
- **Turnout and tallies:** voters and the public see no voted, turnout or tally counts during voting; roster-verification counts published at freeze remain visible. Each of the two identical admin consoles reloads every 45 seconds with a `<meta http-equiv="refresh">` tag and sees registered, voted, turnout and live count-only per-position tallies. The live tally writes no snapshot. No observer login, credential or page is provisioned; observers may watch the chairman in person.
- **Admin pages:** login with authenticator-app code, roster import and freeze, ballot/image metadata editing and freeze, draft window/session settings, open, extend, close, admin turnout/live tally and results. Code generation/send/help-desk pages are **Superseded 2026-11-04: dormant, not built**.

## Database roles

| Role | Gets | Never gets |
| --- | --- | --- |
| schema owner | owns schema and functions; runs migrations | used by the app |
| voter_app | EXECUTE on ballot, matric login/session, `cast_vote`, confirmation and audience-gated post-close voter results | any table privilege; voting-period turnout/tally, close, extend, roster, dormant help-desk, admin functions |
| admin_app | EXECUTE on admin functions, including read-only live tally and closed results | any table privilege; `cast_vote` |
| reporting | inert role may remain for schema continuity/probes; no deployed credential, pool, route or active function grant | any table access |
| close role (only if the superuser does not run the scheduler) | EXECUTE on the close function | everything else |

Never grant `BYPASSRLS` or `REPLICATION` to a non-superuser role.

## Data and credentials

- **Roster and ballot freezes:** the active registry export is UTF-8 CSV `matric_number,name`. Name is required, Unicode NFC after surrounding Unicode-whitespace trim, 1 to 200 characters, free of control characters, case-preserving and displayed exactly as normalized. Email is no longer imported or required; the voter email column remains dormant and nullable and is not dropped. Voters never supply or edit a name or email. Roster freeze independently locks bulk import and publishes the roster hash, which binds matric number and name, and roster-verification counts; authorized individual additions with the same required name remain possible until close. Positions, choices and optional candidate-image path/digest metadata remain editable until ballot freeze, and the ballot hash, including image digests, becomes public only when open commits. The database enforces both freezes.
- **Voting code — Superseded 2026-11-04: dormant, not built:** Reason: active login uses matric number alone. Former design: 12 characters from an unambiguous 32-character alphabet, shown in groups of four, read case-insensitively, with only HMAC-SHA256 stored in a separate table.
- **Code validity — Superseded 2026-11-04: dormant, not built:** Former design: valid from issue until close and used only when `cast_vote` commits.
- **Login:** matric number alone, with no code or password. Failure shows one generic message without revealing whether the matric exists. During voting, a login after a committed vote shows "Your vote is already recorded" without counts. After committed close, an eligible matric login reaches results only when `results_audience` permits voters.
- **Session:** duration is configured by the admin while draft and frozen at open; the token is stored hashed and one active voting session exists per voter (a new login voids the old). The token travels in an HttpOnly, Secure, SameSite cookie and the voting session ends when the vote commits. Results-only sessions after close cannot vote.
- **Issuance — Superseded 2026-11-04: dormant, not built:** Former design: a database function generated codes after freeze and a batch sender emailed them; resends went through the help desk.
- **Sender — Superseded 2026-11-04: dormant, not built:** Former design: a dedicated Gmail account sent through SMTP with an app password stored outside the repo.
- **Limits — Superseded 2026-11-04: dormant, not built:** Former design: at most 300 sends per rolling 24 hours, paced and stopped on quota errors.
- **Send record — Superseded 2026-11-04: dormant, not built:** Former design: app records plus the Gmail Sent folder supported reconciliation.
- **Early inbox test — Superseded 2026-11-04: dormant, not built:** No sender account or batch is provisioned.
- **Help desk — Superseded 2026-11-04: dormant, not built:** Former design: a 15-minute one-time code issued from an admin session and recorded on paper.

## `cast_vote` (one function, one transaction)

1. Voter comes from the verified, unused, unexpired session argument, never the request body; otherwise return `invalid_session`.
2. Lock the election row `FOR SHARE`. Accept only if status is open and the time is before T, or the time is within T plus the frozen session window and the unexpired session started before T. Otherwise `polls_closed`.
3. Validate the whole ballot before writing anything: every choice exists, belongs to its position, and every position is covered exactly once. Choice IDs arrive as text and are parsed inside the function. Invalid returns `invalid_ballot`, nothing written.
4. Flip `has_voted` false to true only if false. Zero rows changed returns `already_voted`.
5. Insert one row per position.
6. Mark the session complete and commit.

Statuses: `ok`, `invalid_session`, `polls_closed`, `invalid_ballot`, `already_voted`. Every status is returned before the first write; any unexpected failure after a write must raise so the transaction rolls back. Connections are fixed at READ COMMITTED. Simple triggers as bug guards: `has_voted` is one-way, `selections` is append-only.

## Close, tally, results

- T is set and published at the successful manual opening as actual `opens_at` plus the configured total window. The scheduler is the normal close, at T plus the frozen session window; the stepped-up admin recovery close stays as the exceptional path; the close waits for in-flight votes. The voter app never holds close or extend functions. After open, only the authenticated existing extension path may lengthen T and the total window. Run the scheduler outside the app (cron, systemd timer or pg_cron).
- The closed tally runs only once the committed status is `closed` and **refuses inside any transaction that has written anything** (`pg_current_xact_id_if_assigned()` not null). A separate admin-only live tally reads count-only per-position totals during voting and writes no snapshot; `get_tally` keeps refusing before close.
- During voting, only the two admin consoles see registered, voted, turnout and live count-only per-position tallies, refreshed every 30 to 60 seconds. Voters and the public see no voted, turnout or tally counts; roster-freeze verification counts remain visible. When close commits, the closed tally is frozen and available to eligible viewers (through `get_tally`); the permanent snapshot rows are written later by certification, and eligible voters may see candidate counts after matric login when `results_audience` permits. No Abstain row, observer page or ballot export exists.
- At close, in front of observers watching the chairman: ballot rows per position equal voters marked voted; no ballot row names an unknown choice; T, total window and derived grace equal the published/configured values; candidate-image digests match the ballot hash. Former Gmail/paper-register checks are **Superseded 2026-11-04: dormant, not built**.

## Admin

One shared chairman credential pair: password plus authenticator-app TOTP. Up to two concurrent admin sessions are allowed, each with its own token, idle timeout and step-up state; a successful third login ends the oldest active session. Step-up TOTP applies to active sensitive actions including open, close, extend and roster change. Every admin action goes in an append-only action log with actor `chairman`. Separate admin address, not linked from the voter portal. No database role for people.

## Probes: must pass on the real VM with the real driver

Write them as a runnable script (`probes/`) and run after every change to schema or functions.

- Direct table access denied for voter_app, admin_app and reporting, on every voting table.
- Invalid ballot returns `invalid_ballot`, `has_voted` unchanged, valid retry succeeds.
- Double submit and login race: a real first-login `cast_vote` races a real second `voter_login` for the same voter on independent `voter_app` connections and token hashes. Only two correlated outcomes pass: first vote `ok` with second login `already_voted`, or first vote `invalid_session` with second login `ok` and a successful vote through the surviving second token. Same-token duplicate submit stays as a supplemental case. Always `has_voted` plus exactly one selection per position, with no missing, duplicate, partial or extra row.
- Second login voiding the first session races a first-session vote: repeated natural races plus deterministic lock-controlled interleavings in which the real second login performs the void; ordering is proved by observed lock waits, never by sleep, and no probe writes `voter_session` directly.
- `EXPLAIN` on anything voter_app can call shows no per-choice estimate while open; inert reporting has no active function grant.
- `get_tally` refuses until close commits and inside a writing transaction; admin live tally succeeds while open without a write; voter_app cannot call close or extend.
- Close waits for in-flight votes; no ballot lands after close.
- A temp table cannot shadow a table read by any function; PUBLIC can execute no function.
- After a double submit, an invalid ballot and an after-close submit, the server log has no matric number, choice ID or code; no parameter values in the log; a second session sees nothing in `pg_stat_activity`.
- Matric-only login, reload and login again work; the new voting session voids the old, and post-close results login obeys `results_audience`.
- Voter/public pages expose no voting-period voted, turnout or tally counts except roster-verification counts; admin live tally is count-only.
- Two admin sessions coexist; a third successful login evicts the oldest, including under concurrent starts.
- No Abstain choice exists; candidate-image validation, same-origin serving and ballot-hash digest binding pass.
- Former code cooldown and unsent-code reconciliation probes are **Superseded 2026-11-04: dormant, not built**.
- `track_commit_timestamp` is off. One backup restores with identical tallies.

## Build order and dates

Election day. The former pre-election code-send schedule is **Superseded 2026-11-04: dormant, not built**; the buffer day remains the rehearsal buffer day.

1. **Oct 29 to 31:** VM setup (PostgreSQL, reverse proxy, HTTPS), schema, `cast_vote` and active probes. Former Gmail/issuance work is dormant.
2. **pre-election, checkpoint:** if `cast_vote` and the active probes are not passing, tell the operator plainly so he can switch to Belenios on its public platform.
3. **pre-election and 2:** roster import/freeze, ballot/image editing/freeze, timing, live tally and basic admin portal. Roster export needed from the registry by Nov 2.
4. **the pre-election window:** build matric-only voter portal, scheduled close, logging settings, post-close results and reconciliation; no batches are sent.
5. **Nov 6 to 8:** rehearsal on real phones, load run on the 1 GB VM (watch `free -m`), backup restore, code freeze, publish the deployed commit hash.

Deferred: referenda UI, turnout chart, SSO, authenticator recovery tooling.

## Working agreements

- **Debug empirically.** Never guess at causes or fixes. Read the actual code, config or logs, or run a read-only probe, form a hypothesis only from that evidence, then fix.
- Work in small steps; commit after each passing step with a clear message. Keep `PROGRESS.md` current: done, in progress, blocked, next.
- Never touch the production election database destructively without the operator's explicit go-ahead. Test elections run in a separate database; production is created fresh and its zero report at open shows 0 ballots.
- Active secrets (database passwords, app secret and admin credentials) live in environment files outside the repo. Never commit them or print them. Dormant HMAC/Gmail credentials are not provisioned.
- If a rule here conflicts with what you find on the VM, stop and report the evidence; do not work around it silently.
- The settled unopposed-position rule is automatic yes: a one-candidate position shows the sole candidate pre-selected and locked, the ballot still carries that selection, the candidate's tally equals ballots cast, and no schema change is required. Former help-desk issuance is **Superseded 2026-11-04: dormant, not built**; there is no staff console or dev console.
- The total election window and individual voter-session window are settings configured by the admin while draft and fixed when the election opens. The scheduled opening is a not-before gate: nothing opens automatically, and a successful manual opening starts the full total window from actual `opens_at`. Grace is not separate: it always equals the frozen session window. After open, only the existing authenticated extension path may lengthen the total window. Admin idle timeout, step-up validity and dispute window (default 14 days, stored in `election.dispute_window_days`) remain configurable defaults. Dormant code/cooldown/help-desk/send-cap defaults remain only with their dormant features. Do not hardcode active values in functions.
