# Phase 0 Research: Online Student Election

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

All `NEEDS CLARIFICATION` items from the technical context are resolved below. The active product inputs are a draft-configured total election window and individual session window, grace derived equal to the session window, a 14-day dispute-window default, and the commission's decision that a position with exactly one candidate is elected unopposed. Help-desk/code decisions retained below are dormant.

## R1. Runtime and application stack

**Decision**: Python 3.x using whatever `python3 --version` shows on the VM (the probes are the gate), with Flask 3, psycopg 3 (`psycopg[binary,pool]`), Gunicorn with 2 workers, Jinja2 templates, plain CSS, and one small self-hosted `review.js`.

**Rationale**: `AGENTS.md` selects Python with psycopg 3 and permits Flask. psycopg 3 binds parameters on the server, which closes the log and `pg_stat_activity` leak channels the old shape document found. Flask is small, server-rendered by default and already familiar to the operator. Gunicorn gives a production process model with two workers, matching the memory budget.

**Alternatives considered**:
- FastAPI/async: adds an async server, serialization and a second mental model for no benefit at 1,500 voters.
- Django: more framework, admin surface and migration machinery than needed.
- Raw WSGI/http.server: more hand-written routing and security code, more chance of a mistake.

## R2. Database version and extensions

**Decision**: PostgreSQL 18.x. Local development is 18.6 (already installed). On the VM, confirm the newest major the package manager offers, install that major, and install the same major locally before building. Use built-in `gen_random_uuid()` for random UUIDv4. `pgcrypto` remains only for the dormant `generate_voting_code()` design. Do not use `uuidv7()`.

**Rationale**: The local environment already has 18.6; using the same major on both sides avoids cross-version surprises. `gen_random_uuid()` is built in and v4 is required to avoid leaking vote order. `pgcrypto` is in the standard contrib package.

**Alternatives considered**:
- PostgreSQL 16: available in the old shape document's tests but older than what the local environment and current VM packages offer.
- Application-generated UUIDs: allowed, but `gen_random_uuid()` keeps the default inside the database and is one less thing for the app to pass.
- `uuidv7()`: forbidden by `AGENTS.md` because time-ordered IDs leak submission order.

## R3. Voting-code generation, HMAC storage and resends

**Superseded 2026-11-04: dormant, not built**

**Reason**: Active voter login uses matric number alone. The former code-generation, sender, resend and help-desk research below remains as non-normative repository design.

**Decision**: The database function `generate_voting_code()` returns a 12-character plaintext code from the 32-character unambiguous alphabet using `gen_random_bytes(12)`. The app immediately computes `HMAC-SHA256(code, VOTING_CODE_HMAC_KEY)` and calls `sender_issue_code(...)` or `admin_issue_helpdesk_code(...)` with the HMAC as a bound parameter. Only the HMAC is stored. Plaintext exists only in the request/sender process and in the email or one-time help-desk display. A new code voids the previous active code for that voter.

**Rationale**: This satisfies the spec's "only a keyed hash stored" and `AGENTS.md`'s "database function generates codes" while keeping the HMAC secret in the app environment, never in the database. Resends and help-desk codes always issue a new code, so no plaintext needs to be retained.

**Alternatives considered**:
- Store the code encrypted: violates "only HMAC stored" and leaves a decryptable credential at rest.
- Put the HMAC secret in the database: broadens the secret's exposure and keeps it in backups.
- App-only code generation: workable, but the database already owns issuance, uniqueness and voiding, so generation belongs there too.
- Store plaintext until sent: violates the storage rule.

## R4. Login, cooldown and generic failures

**Superseded 2026-11-04: dormant, not built**

**Reason**: The former code-HMAC lookup, per-code attempt counter and cooldown are not part of matric-only login. Active `voter_login(matric, NULL, session_hash)` retains its existing three-argument database signature, ignores the bound-null code argument, returns one generic failure for an unknown/ineligible matric, creates an individual voting session while open, and may create a results-only session after committed close when `results_audience` permits voters.

**Decision**: `voter_login(matric, code_hmac, session_hash)` looks up the normalized matric number, finds that voter's active or used code row, and compares the submitted HMAC to the stored HMAC. Looking up by the submitted HMAC alone would leave no row to increment on a wrong guess, so the counter lives on the voter's current code. It returns one of `ok`, `invalid_credentials`, `already_voted`, `polls_not_open`, `polls_closed`; active cooldown also returns `invalid_credentials` with no retry detail. Wrong attempts increment `failed_attempts`; at `max_wrong_attempts` (default 5) the code enters a `cooldown_minutes` (default 15) `cooldown_until`; when the cooldown expires attempts reset to zero. A successful login resets the counter. Every failure renders the same generic message; the app never says whether the matric exists.

**Rationale**: Matches FR-005/FR-006 and the old shape decision D2. Keeping counters on the code row prevents a permanent matric lockout and lets a new code reset the counter. `has_voted` is checked before issuing a session so a voter who lost the confirmation gets "already voted" with turnout.

The HMAC comparison is a database equality check. With 60 bits of code entropy and the
`max_wrong_attempts` / `cooldown_minutes` settings, timing leakage is not a practical attack; the code and
HMAC never leave the database/app boundary and are never logged.

**Alternatives considered**:
- Counter per matric: locks the person out if a code is replaced.
- Permanent lockout: forbidden.
- Per-IP limiting only: does not satisfy the per-code rule and is unreliable behind mobile NAT.
- Return the stored HMAC to the app for a constant-time compare: exposes the verifier
  material to the app and the network; rejected.

## R5. Voter sessions

**Decision**: The app generates a 32-byte random token with `secrets.token_urlsafe(32)`, stores only `SHA-256(token)` in `voter_session.token_hash`, and sets it in an HttpOnly, Secure, SameSite=Lax cookie. Voting sessions last the individual `session_minutes` configured by the admin while draft (existing default 20 minutes). A new voting login voids the prior active voting session. `cast_vote` marks the session `complete` when the vote commits. A completed session can render confirmation without voting-period counts but cannot vote or start another ballot. After committed close, matric login may create a results-only session when `results_audience` permits voters.

**Rationale**: FR-007 and US2. Server-side hashed tokens allow immediate voiding and expiry; signed cookies alone cannot be voided. SameSite=Lax works with the top-level login form and blocks cross-site POSTs; CSRF tokens add defence in depth.

**Alternatives considered**:
- Signed stateless cookies: cannot void the old session on a new login without a server-side record.
- Store plaintext tokens: a database or backup leak would expose live sessions.
- Longer sessions: the production value is configured and tested for slow phones; it is not hard-coded.

## R6. Admin authentication and step-up

**Decision**: One shared chairman credential pair. Password hash (scrypt) and TOTP secret live in `/etc/voting/admin.env`, outside the repo, never in the database. The app verifies the password and a 6-digit TOTP (PyOTP, ±1 time step). On success it creates a database `admin_session` row keyed by a hashed random token; the DB allows at most two concurrent active sessions, each with its own idle timeout and `step_up_at`, and a successful third login ends the oldest session. Sensitive active functions (`freeze`, `open`, `extend`, `close` recovery, roster change and settings change) require a fresh step-up valid for `step_up_minutes` (default 5). Every action records actor `chairman` in the append-only `admin_action` log. Former cap reset and help-desk issuance are dormant.

**Rationale**: `AGENTS.md` specifies one shared chairman credential pair with password + authenticator app, up to two independent consoles, and no database role for people. Keeping credentials in environment files follows the secrets rule and avoids an admin table whose hashes and TOTP secrets would enter backups. The DB enforces the two-session cap, session lifetime, step-up presence and action log. The app is trusted for factor verification, consistent with the disclosed trust model.

**Alternatives considered**:
- Admin table with password/TOTP secrets in the DB: more moving parts and secrets in backups.
- TOTP verification in PL/pgSQL: possible but adds crypto code in SQL and makes recovery harder.
- Multiple admin accounts: out of scope for v1.

## R7. Scheduled close

**Decision**: A systemd timer runs every minute and executes `scripts/close_election.sh`, which calls `close_election('scheduler')` over a local connection as the `close_role`. `close_election` takes `FOR UPDATE` on the election row, checks `clock_timestamp() >= closes_at + session_minutes`, sets status `closed`, writes the action log, and returns. Grace is derived as exactly the frozen individual session window, never configured separately. The voter app has no close or extend function. An admin recovery close after that derived boundary may exist with step-up, but the scheduler is the normal path. After open, only the existing extension path may lengthen T and the total window.

**Rationale**: FR-015 requires a process outside the voter app and `AGENTS.md` requires the scheduler outside the app. systemd is already present, logs to the journal, restarts on failure, and needs no extra service. `FOR UPDATE` makes close wait for `cast_vote`'s `FOR SHARE` lock, so no ballot lands after close.

**Alternatives considered**:
- pg_cron: an extra extension and scheduler inside the database; `AGENTS.md` allows it but systemd is simpler on this host.
- cron: works, but systemd timers give clearer status and journal logs.
- In-app thread: forbidden by the spec and lost on restart.

## R8. Reverse proxy and TLS

**Decision**: Caddy 2 with automatic HTTPS for the official domain, HTTP→HTTPS redirect, HSTS, and a strict security-header set. Caddy access logging is disabled (or configured with no query strings, cookies or request bodies) because URLs and headers can contain tokens. Caddy proxies to `127.0.0.1:8000`.

**Rationale**: Caddy obtains and renews certificates automatically, which reduces election-week operational risk. It is one binary and one Caddyfile. Access logs are a known leak channel, so they are off; application and database logging cover errors without sensitive values.

**Alternatives considered**:
- nginx: well known, but more configuration and manual certificate renewal.
- TLS in Gunicorn: fewer moving parts but weaker TLS defaults and no automatic renewal.
- A CDN/proxy: adds a third party and another log owner.

## R9. Email sending

**Superseded 2026-11-04: dormant, not built**

**Reason**: The active matric-only election does not provision a Gmail account, sender credential, batch service or send reconciliation. The former sender research remains below.

**Decision**: A Python standard-library sender (`smtplib` + `email.message.EmailMessage`) connects to `smtp.gmail.com:587` with STARTTLS using a dedicated Gmail account and an app password from the environment. It sends one message per voter, spacing sends by 2-5 seconds, enforces a configurable 300-per-rolling-24-hours cap, and stops on quota errors such as `550 5.4.5`. Each send is recorded in `send_record`; the Gmail Sent folder remains the independent reconciliation log. The account's inbox is checked for bounces.

**Rationale**: FR-008 and `AGENTS.md`. No third-party email API means no additional data processor and no SDK dependency. The cap and spacing avoid Gmail throttling. The Sent folder is outside the app's control and supports reconciliation.

**Alternatives considered**:
- Transactional email API: better deliverability but a third party sees addresses and content, and adds an account/dependency.
- Local sendmail: poor deliverability to Gmail/Yahoo/Outlook and more host configuration.
- Sending all 1,500 at once: violates the cap and risks suspension.

## R10. Frontend, grouped screens and review step

**Decision**: Jinja2 server-rendered pages, mobile-first CSS, no external fonts or assets. The ballot remains one form on one page and in one DOM, while a small self-hosted `review.js` presents one screen at a time. A position's optional positive integer `group` is presentation-only and excluded from the ballot hash: equal groups share a screen placed at their lowest `display_order`, positions within it retain `display_order`, and each ungrouped position is its own screen; partial or absent grouping is valid. Previous and Next navigate locally, with Next blocked and a named message until each contested position on the current screen is selected. A segmented, accessible progress bar marks completed, current and later screens without a visible step count; completed screens can be reopened and later screens cannot be skipped to. No contested choice is initially checked. The form asks browsers not to restore state and the script resets controls to the server-rendered state on load; after rejection only the voter's submitted contested selections are restored. For a position with exactly one candidate, the ballot shows that candidate pre-selected and locked with an unopposed note, and a successful form value such as a hidden field ensures the final POST still carries it. Candidate image sources are set only when their screen becomes active. After the last screen, the script shows one compact row per position with title, selected candidate name, only the selected candidate's already-viewed small picture when present, an unopposed mark and a Change link. Incomplete review or rejection rows are all flagged and directly linked to their screens, final submit stays disabled, and rejection opens the first incomplete screen. Without JavaScript all positions remain visible together. The only ballot POST is the final `/vote`; no server-side draft, `cast_vote`, selection schema or voter-session timing changes. Optional candidate pictures are operator-preloaded vetted WebP files, about 400 px square and at most 100 KB, named by SHA-256 in the app's static folder and served from the same origin; each choice stores an optional path/digest and the digest enters the ballot hash. There is no upload feature. Pages that contain voter data, choices or results send `Cache-Control: no-store`. CSP is `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'`.

**Rationale**: Many positions and candidate pictures make progressive screens easier and lighter on slow phones. Choices still stay in the browser until the single POST submit, and a client-side review avoids an intermediate server round trip that would carry choices early. Self-hosting and a strict CSP satisfy FR-013 and the no-third-party rule.

**Alternatives considered**:
- Server-side review POST: two POSTs and choices leave the browser before final submit.
- SPA: more JavaScript, larger CSP surface and no benefit.
- No JavaScript enhancement for the primary interaction: rejected because it cannot provide the decided screen navigation and progress feedback.

## R11. CSRF protection

**Decision**: Every state-changing form carries a hidden CSRF token. The token is a signed value (`itsdangerous`, already a Flask dependency) bound to the current session or, on the login form, to a short-lived signed cookie. The app validates the signature and equality on POST before calling any database function. SameSite=Lax remains as a second layer.

**Rationale**: Server-rendered forms need CSRF protection. A signed double-submit token needs no server-side storage and works with both voter and admin sessions. The cookie is HttpOnly; the hidden field is rendered by the server, so a cross-site attacker cannot read it.

**Alternatives considered**:
- Flask-WTF: pulls in WTForms for one feature.
- Origin/Referer checks only: weaker and can break behind proxies.
- No CSRF tokens: SameSite alone is not sufficient for all browsers and flows.

## R12. Testing and probes

**Decision**: `pytest` for route/unit/integration tests against a disposable test database. `probes/run_probes.py` is a standalone script using psycopg 3 and the real roles; it builds or connects to a separate test election database, runs every probe in `AGENTS.md`, prints pass/fail and exits non-zero on failure. `scripts/load_test.py` uses standard-library threads and `http.client` to simulate 200 voters. Probes run after every schema or function change and on the real VM with the real driver.

**Rationale**: Constitution Principle VI makes probes a delivery gate. A standalone probe script can run as different roles and inspect `EXPLAIN`, logs and `pg_stat_activity`, which a normal unit test cannot do cleanly. Standard-library load testing avoids a new dependency on the VM.

**Alternatives considered**:
- pytest-only: role-switching and log checks are awkward and easy to skip.
- Manual checks: not repeatable and fails the constitution.
- Locust/k6: extra tooling for one run; can be added if already on the VM.

## R13. Backups, retention and destruction

**Decision**: Nightly `pg_dump` plus a dump before and after election day, encrypted with `gpg --symmetric` using a passphrase in a root-only environment file, stored on the VM with mode 0600. Keep dumps for `dispute_window_days` after close (default 14), then delete. After `dispute_window_days`, `scripts/retention.sh` purges voter voted flags, sessions, logs and dumps while preserving certified tally and reconciliation snapshots and published hashes. Dormant-feature test codes/send records retain their former cleanup rules but are not active election data. A restore test proves tallies and referenced image digests match while those images are deployed.

**Rationale**: FR-023 and `AGENTS.md`. Dumps contain ballot and voter data, so they are treated as sensitive and destroyed on schedule. Keeping the final tallies and reconciliation summaries satisfies the permanent-retention requirement without keeping identifying data.

**Alternatives considered**:
- Unencrypted dumps: a host or backup leak exposes ballots and codes.
- Off-host WAL copy: explicitly dropped in `AGENTS.md`.
- Keep everything forever: violates FR-023.

## R14. Turnout and tally interfaces

**Decision**: Voters and the public receive no voted, turnout or tally counts during voting; roster-verification counts published at roster freeze remain visible on `/verify`. `admin_turnout(admin_session_hash)` and the separate read-only `admin_live_tally(admin_session_hash)` serve the two admin consoles, with the latter writing no snapshot. `get_tally()` and `get_reconciliation()` refuse unless the committed status is `closed` and `pg_current_xact_id_if_assigned()` is null. Eligible voters reach the closed candidate-count snapshot through a matric-authenticated results session only when `results_audience` permits. In results, a position with one candidate labels that candidate elected unopposed, and the existing one-selection-per-position invariant makes the candidate's tally equal accepted ballots cast without a special snapshot field. No Against or Abstain row is created. No observer route or credential exists; the `reporting` database role may remain inert. The chairman dashboard uses `<meta http-equiv="refresh" content="45">`.

**Rationale**: FR-019/FR-020 and constitution Principle V require admin-only live counts and no voter/public voting-period counts. Separate admin-live and closed-result functions preserve the final-tally guard and prevent a tally from being computed inside a writing transaction.

**Alternatives considered**:
- One turnout/tally function for everyone: too easy to call from the wrong page.
- Materialized turnout counters: extra state to keep correct; 1,500 rows are trivial to count.
- Public or voter turnout page: prohibited during voting.

## R15. Error handling and logging

**Decision**: Expected rejections are return values (`ok`, `invalid_session`, `polls_closed`, `invalid_ballot`, `already_voted`, `invalid_credentials`). Unexpected database errors raise, roll back and become a generic 500 page. The app logs method, route name, status and duration only; it never logs form bodies, cookies, query strings or database parameters. PostgreSQL uses `log_statement = none`, `log_min_error_statement = panic`, `log_parameter_max_length = 0`, `log_parameter_max_length_on_error = 0`, `log_min_duration_statement = -1`, `track_commit_timestamp = off`, `log_connections = on`. Caddy access logs are off.

**Rationale**: `AGENTS.md` hard rules 3 and 6. Returning statuses avoids the PostgreSQL error log entirely for expected failures. Bound parameters mean even an unexpected error shows `$1` rather than a matric number or choice. Disabling `track_commit_timestamp` prevents commit-order metadata from linking ballots.

**Alternatives considered**:
- Raise exceptions for invalid ballots: logs the statement and parameters; forbidden.
- Structured request logging with bodies: leaks codes and choices.
- Keep Caddy access logs for debugging: leaks tokens in URLs and cookies.

## R16. Memory sizing

**Decision**: Gunicorn `gthread` with 2 workers × 8 threads (raised from 4 on 2026-11-08 after a VM trial; see T263) and a small per-worker connection pool. PostgreSQL: `shared_buffers = 128MB`, `max_connections = 20`, `work_mem = 4MB`, `maintenance_work_mem = 64MB`, `effective_cache_size = 256MB`, `wal_buffers = 4MB`, `max_wal_size = 256MB`, `checkpoint_timeout = 15min`. Caddy and systemd are the only other services. Swap is 2 GB and treated as a safety net.

**Rationale**: Principle VII and `AGENTS.md`. 1,500 voters and 200 concurrent users do not need large buffers or many connections. Two workers keep the app and database inside roughly 954 MB with headroom for the OS.

**Alternatives considered**:
- 4+ workers: more memory for no throughput need.
- High `shared_buffers`: competes with the app and OS on a 1 GB host.
- External connection pooler: an extra service contrary to Principle VII.

## R17. Deployment flow

**Decision**: A one-time `scripts/bootstrap_db.sh` run by the PostgreSQL superuser creates the roles, database, schema and `pgcrypto`; it never creates application table privileges. `scripts/deploy.sh` performs `git pull`, applies pending migrations as the schema owner, restarts `voting.service`, reloads Caddy only if its config changed, and runs `probes/run_probes.py` against the explicitly approved `voting_probe` database on the deployed target, never production. Deploy a stub page by Oct 30 to flush out Oracle firewall, VM firewall, DNS and HTTPS. On Nov 6-8, freeze and publish the deployed commit. Production hashes are published only at their lifecycle points: roster freeze, open and close.

**Rationale**: `AGENTS.md` defines deploy as pull, migrate, restart, small script. Early stub deployment catches the infrastructure problems while there is time. Probes after deploy make the security gate real rather than a local-only claim.

**Alternatives considered**:
- Manual SSH steps: error-prone under election-week pressure.
- CI/CD: no CI environment is specified and the VM is the only deploy target.
- Docker: extra memory and complexity on a 1 GB host.

## R18. Product details not to invent

**Decision**: Use the spec's clarifications: the admin configures the total election window and individual session window while draft; grace is derived equal to the session window; the dispute-window default is 14 days; codes/help desk are dormant; and Against and Abstain choices are prohibited. The commission decided that a position with exactly one candidate is elected unopposed. The admin editor marks it unopposed; the voter ballot shows the sole candidate pre-selected and locked with an unopposed note; the review and final POST retain the selection; and results label the candidate elected unopposed. Existing exactly-one-valid-choice-per-position validation remains unchanged, so omission is invalid and the candidate's tally equals accepted ballots cast. This is presentation derived from the existing choices and requires no database change. Do not invent a turnout chart, referenda UI, SSO, observer login/page/credential, ballot export, or a public results page.

**Rationale**: The spec and `AGENTS.md` limit the other listed features. The unopposed rule is no longer an inference: the commission expressly chose it, and the existing ballot model already records one valid selection for each position.

**Alternatives considered**:
- Building deferred features: wastes the limited schedule and can violate secrecy.
- Adding an Against or Abstain choice for an unopposed candidate: rejected by the commission's candidate-only, no-abstention decision.

## Resolved unknowns

| Unknown | Resolution |
| --- | --- |
| Python and Flask versions | Python 3.x from the VM (`python3 --version`); probes are the gate; Flask 3.x, Gunicorn 2 workers |
| PostgreSQL version | 18.x; local 18.6; match VM major |
| Code and session storage | Code HMAC design dormant; active SHA-256 session token; hashes only |
| Admin TOTP implementation | PyOTP in app; shared credentials in env; at most two DB sessions with independent idle/step-up state; oldest evicted on third login |
| Scheduler | systemd timer + close role |
| Reverse proxy | Caddy 2 with automatic TLS, access logs off |
| Email transport | **Superseded 2026-11-04: dormant, not built**; former Gmail SMTP design retained |
| Ballot screens and review | Optional positive position group; accessible segmented progress; explicit contested choices; compact linked review; self-hosted `review.js`; single final POST |
| Unopposed positions | Sole candidate elected unopposed; pre-selected and locked through ballot/review/POST; result tally equals accepted ballots; no database change |
| Testing | pytest + standalone psycopg 3 probes + stdlib load script |
| Retention | Encrypted dumps and `dispute_window_days` identifying-data purge (default 14); 24-hour code purge only for dormant test data |
| Window and grace | Admin sets total/session windows while draft; grace derives exactly from frozen `session_minutes`; extension is the only post-open lengthening path |
| Candidate pictures | Optional vetted same-origin digest-named WebP; path/digest on choice; digest in ballot hash; no upload |
| Memory sizing | 2 workers, 128 MB shared buffers, 20 connections |
