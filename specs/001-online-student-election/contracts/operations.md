# Operations Contract: Scheduling, Sending, Deployment and Probes

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

This file defines how the system is operated on the VM. It is a contract for the scripts
and systemd units, not application code.

## Host layout

| Path | Purpose | Owner / mode |
| --- | --- | --- |
| `/opt/voting` | git checkout, app, migrations, probes; service account has no write permission | `root:voting`, `0750` |
| `/opt/voting/.venv` | Python virtual environment; service account has no write permission | `root:voting`, `0750` |
| `/etc/voting/voting.env` | active app secrets: `SECRET_KEY`, `DATABASE_URL_VOTER`, `DATABASE_URL_ADMIN`, `ELECTION_TIMEZONE`; no reporting, code-HMAC or Gmail credential is provisioned | `root:voting`, `0640` |
| `/etc/voting/admin.env` | chairman credentials: `ADMIN_PASSWORD_HASH`, `ADMIN_TOTP_SECRET` | `root:voting`, `0640` |
| `/etc/voting/bootstrap.env` | one-time role passwords for `bootstrap_db.sh`, removed after bootstrap | `root:root`, `0600` |
| `/etc/voting/migrate.env` | schema-owner database URL, used only by the root-run migration script | `root:root`, `0600` |
| `/etc/voting/close.env` | close-role database URL, used by the timer running as `voting` | `root:voting`, `0640` |
| `/etc/voting/backup.env` | `BACKUP_PASSPHRASE` | `root:root`, `0600` |
| `/etc/voting/prebatch-gate` | **Superseded 2026-11-04: dormant, not built** former sender gate; not installed | `root:voting`, `0640` |
| `/etc/sudoers.d/voting-send` | **Superseded 2026-11-04: dormant, not built** former sender authorization; not installed | `root:root`, `0440` |
| `/etc/caddy/Caddyfile` | reverse proxy and TLS | `root:root`, `0644` |
| `/var/backups/voting` | encrypted dumps | `root:root`, `0700` |
| `/var/log/voting` | app logs, if file logging is used (journal preferred) | `voting:voting`, `0750` |

Secrets are never in the repository, never printed by a script, and never passed on a
command line. The app reads the environment once at start.

## Timezone

The election announcement is in the institution's local time. Set `ELECTION_TIMEZONE`
(for example `Africa/Lagos`) in `voting.env`; the admin form interprets datetime-local
values in that zone and converts them to `timestamptz`; the database stores and compares
`timestamptz` and the app renders published times back in that zone. The database clock
is the only clock used for decisions. The existing draft default has a <election-opens-at>
local not-before opening and a 480-minute total duration; it has no closing instant until
manual Open succeeds. The admin must set and verify the production total and individual
session windows while draft. These values are not hard-coded.

## systemd units

| Unit | What it runs | Schedule |
| --- | --- | --- |
| `voting.service` | Gunicorn `gthread`, 2 workers × 8 threads, `--bind 127.0.0.1:8000`, `--timeout 30`; Gunicorn access log disabled; the app logs route name and status without query strings, cookies, bodies, matric numbers or voter names | always |
| `voting-close.timer` | `scripts/close_election.sh` as `close_role` | every minute |
| `voting-send.service` | **Superseded 2026-11-04: dormant, not built** former `scripts/send_codes.py` unit; not installed or enabled | none |
| `voting-send.timer` | **Superseded 2026-11-04: dormant, not built** former sender timer; not installed or enabled | none |
| `voting-retention.timer` | `scripts/retention.sh` | daily after close |
| `voting-backup.timer` | `pg_dump` + `gpg --symmetric` | nightly and once before election day |

`voting-close.timer` runs outside the voter app, as required by FR-015 and `AGENTS.md`.
The voter app has no close or extend privilege; `admin_app` retains the authenticated
extension and recovery-close functions. The close script is idempotent and exits non-zero
on a real error so systemd records it.

**Superseded 2026-11-04: dormant, not built** Reason: the former sender authorization
design remains in the repository but no route, credential, unit, timer, gate or sudoers
rule is provisioned for the active matric-only election. Former design:

The app may start only `voting-send.service`, using the constant argv
`<absolute-sudo> -n <absolute-systemctl> --no-block start voting-send.service` and the
root-owned `/etc/sudoers.d/voting-send` rule. The rule uses `NOPASSWD` and names the resolved absolute `systemctl` path
and exact `--no-block start voting-send.service` arguments. It grants no shell, stop, restart,
enable, environment override or wildcard unit permission. Deployment tests that the
allowed noninteractive command returns promptly without a password prompt, representative
forbidden commands fail, and `systemctl show voting-send.service` reports `User=voting`
and `Group=voting`. SMTP pacing
then runs outside the Gunicorn request under the unprivileged account.

## `scripts/close_election.sh`

1. Source `/etc/voting/close.env`.
2. Run `psql "$CLOSE_DATABASE_URL" -v ON_ERROR_STOP=1 -c "SELECT close_election('scheduler');"`.
3. Log only the returned status, `closed_at` and public `roster_additions_hash`; never log
   the connection string or identifying addendum.
4. Exit `0` for `ok`/`already_closed`, non-zero for an unexpected error.

`close_election` takes `FOR UPDATE` on the election row, so it waits for in-flight
`cast_vote` transactions. It refuses before `closes_at + session_minutes`, the derived
grace boundary. In the same transaction
it computes the canonical additions hash, writes the close admin action first, writes the
temporary chairman-only identifying addendum next, and commits the closed status.

## `scripts/send_codes.py`

**Superseded 2026-11-04: dormant, not built**

**Reason**: Code issuance and email sending are not part of matric-only login. The numbered former procedure below remains as non-normative dormant design.

Runs with the admin database credentials from `voting.env`.

1. Read the rolling 24-hour sent count and cap (`sender_quota_status`). If the remaining
   count is zero, exit with a clear "quota window not reset" message.
2. `sender_start_batch(limit)` with a conservative limit (default 50-100 per run, never
   above the cap). The function voids stale `pending` codes older than 2 hours first, so
   a crashed run does not strand a voter.
3. For each voter:
   - `generate_voting_code()` → plaintext in process memory;
   - normalize to uppercase, compute HMAC-SHA256 with `VOTING_CODE_HMAC_KEY`;
   - `sender_issue_code(batch_id, voter_id, hmac)`;
   - send one plain-text email over `smtp.gmail.com:587` STARTTLS with the dedicated
     Gmail account and app password;
   - on SMTP acceptance, `sender_mark_sent`; on failure, `sender_mark_failed` and
     continue;
   - sleep 2-5 seconds between messages.
4. On a quota/throttle response (for example `550 5.4.5`), `sender_finish_batch` with
   `stopped_quota`, stop immediately, and exit non-zero so the operator is alerted. Do not
   retry in a tight loop.
5. Otherwise `sender_finish_batch('completed', ...)`.
6. Never write the code, HMAC, email body or address list to a log.

The email body contains the code grouped as `XXXX-XXXX-XXXX`, the official URL, the
announced scheduled closing time (not the open transaction's committed T), the instruction to enter the code only directly on the official site
(never through a link), the help-desk contact arrangement, and the sentence "If you
received more than one email, use the most recent code." It never contains a clickable
login link with a code.

The Gmail Sent folder is the independent send log for reconciliation. The account's inbox
is checked for bounce notices, which feed the help-desk list.

**Open sender/close decision**: the implemented sender uses sender-specific advisory
locks and reads election without a row lock. A proposed, not yet approved, protocol is to
take election `FOR SHARE` and revalidate status in each batch-start and code-issue
transaction while retaining the advisory quota locks. the operator must decide whether an item
issued before close may finish SMTP/send-record transitions after close. No real-batch
activation occurs until this decision is implemented and probed.

## Early inbox test

**Superseded 2026-11-04: dormant, not built** Reason: no sender account or real batch is provisioned. The numbered former test remains below.

As soon as the dedicated Gmail account and app password exist, before any real batch:

1. Send a test message with a dummy code to a Gmail address, a Yahoo address, an Outlook
   address and a school address.
2. Check inbox versus spam for each, and check the Gmail Sent folder contains the four
   messages.
3. Record the result in `PROGRESS.md` and report it to the operator before the first batch.
4. If deliverability is poor, do not start the real batches until the account, SPF/DKIM
   (Gmail handles this for its own domain) and message content are reviewed.

## Daily cap and quota

**Superseded 2026-11-04: dormant, not built** Reason: the email sender and cap reset are inactive.

- Default cap: 300 per rolling 24 hours (`election.daily_send_cap`).
- The sender checks the count before each batch and after each send.
- Spacing: 2-5 seconds, one message per voter.
- On quota error: stop, record `stopped_quota`, alert the operator, resume only after the
  window resets.
- The cap can be lowered at any time by the chairman (step-up) and can be raised only up
  to 300.

## `scripts/retention.sh`

1. Before close: exit without changes.
2. **Superseded 2026-11-04: dormant, not built** Former code-data step: 24 hours after `closed_at`, `purge_expired_codes()` deletes code rows only if dormant-feature test data exists.
3. `election.dispute_window_days` after `closed_at` (default 14): require certified
   `tally_snapshot` and `reconciliation_snapshot`; run
    `purge_identifying_data(election_id)`; delete `voter` rows/flags, sessions, any dormant
    code/send test records, security events, admin actions/sessions, the temporary
   reconciliation addendum and selection rows. This
   owner-only function is the sole delete path through the append-only guards; it
   disables them only inside its own transaction.
4. Delete encrypted dumps older than `election.dispute_window_days` from
   `/var/backups/voting`.
5. Log counts and the retention window only; never voter data or choices.
6. The systemd timer may run the non-destructive stages (1, 2, 4, 5) unattended. Step 3
   must refuse unless the operator creates the explicit go-ahead file
   `/etc/voting/retention-go-ahead` (root-only). Never run step 3 on production without
   that go-ahead.

Voter results access ends at the purge (clarification approved by the operator). Before step 3
runs, from close, a voter can read results when the election's `results_audience` setting
allows it. After `purge_identifying_data` runs, all voters and sessions are gone, so no voter
can read results; admins still read the certified snapshot through `get_tally`.

## Backups and restore

- `pg_dump` a consistent snapshot, pipe directly to `gpg --symmetric --cipher-algo
  AES256` with `BACKUP_PASSPHRASE`, write to `/var/backups/voting/<timestamp>.sql.gpg`,
  mode `0600`.
- Keep the dump before election day and one after close; keep nightly dumps for `dispute_window_days` (default 14).
- Restore test: restore the latest dump into a scratch database, run `get_tally()` and
  compare the per-position counts with the certified snapshot. Also restore or check out
  the candidate-picture static files and verify every stored image digest against the
  digest-named WebP bytes. This is a rehearsal gate.
- Dumps are treated as sensitive because they contain ballots and identifying data.

## PostgreSQL configuration

Set in `postgresql.conf` (or a conf.d file), then restart:

```text
shared_buffers = 128MB
max_connections = 20
work_mem = 4MB
maintenance_work_mem = 64MB
effective_cache_size = 256MB
wal_buffers = 4MB
max_wal_size = 256MB
checkpoint_timeout = 15min
log_statement = none
log_min_error_statement = panic
log_parameter_max_length = 0
log_parameter_max_length_on_error = 0
log_min_duration_statement = -1
track_commit_timestamp = off
log_connections = on
```

`pg_hba.conf`: local connections use `scram-sha-256` passwords over the loopback or Unix
socket. No role has `BYPASSRLS` or `REPLICATION`. App roles have no table privileges.

A voter name is forbidden in application, proxy, database, systemd and error logs exactly
as a matric number is. Logging and error paths must not serialize roster rows, function
payloads or rendered page context.

## Caddy

```text
official.example.edu {
    encode zstd gzip
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Frame-Options "DENY"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "no-referrer"
        Permissions-Policy "geolocation=(), camera=(), microphone=()"
        Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
        -Server
    }
    reverse_proxy 127.0.0.1:8000
}

admin.official.example.edu {
    encode zstd gzip
    header { ... same headers ... }
    reverse_proxy 127.0.0.1:8000
}
```

Access logs are off because URLs and cookies can carry tokens. They are off by having no `log`
directive at all: Caddy 2.11.7 adapts `log off` to an enabled logger named "off" (T271), so
`log off` must not appear and `scripts/deploy.sh` refuses a rendered Caddyfile that has any `log`
directive. Caddy's error log may
remain on at a low level but must not include request bodies or headers.

Optional candidate pictures are vetted WebP files preloaded by the operator in the app's
static folder, named by the SHA-256 digest of the exact bytes, about 400 px square and at
most 100 KB. They are served through a relative same-origin path under `img-src 'self'`;
there is no upload or third-party image host.

## Migration lifecycle

- Before production is created, migration files are editable development baselines.
  Local and VM probe databases are rebuilt from scratch after any migration change; they
  are not treated as upgrade targets.
- `scripts/check_migration_fingerprints.sh` records and compares SHA-256 fingerprints for
  every applied migration. Run it before every VM probe run, for example
  `MIGRATE_DATABASE_URL="$PROBE_DATABASE_URL" ./scripts/check_migration_fingerprints.sh`.
  It writes the canonical `migration-fingerprints.sha256`, prints `manifest_sha256=...`,
  exits `2` with a rebuild instruction on a pre-production mismatch, and exits `1` after
  production creation (hard stop) without editing the database's migration record.
- `scripts/rebuild_probe_db.sh` may drop and recreate only the explicitly approved
  `voting_probe` database after validating its name and URL. It refuses production names
  and any `MIGRATE_DATABASE_URL`/`PROBE_DATABASE_URL` whose database is not exactly
  `voting_probe`, terminates probe connections, bootstraps roles, applies every current
  migration in filename order, seeds `db/seed/test_election.sql`, and runs the T130
  fingerprint comparison. Supply the role password variables required by
  `bootstrap_db.sh`; override `PROBE_SUPERUSER`, `PROBE_PGHOST`, and `PROBE_PGPORT` for
  the target cluster. It can never target production.
- Immediately before production creation, record the migration fingerprints and deployed
  commit in `PROGRESS.md`. From that creation onward, applied migrations are immutable;
  any change is a new numbered forward migration, and any fingerprint mismatch is a hard
  stop.

## Deployment

`scripts/deploy.sh`:

1. `git pull --ff-only` in `/opt/voting`. Former removal of `/etc/voting/prebatch-gate` is **Superseded 2026-11-04: dormant, not built** because no sender gate is installed.
2. Check that the working tree is clean and the expected commit is checked out.
3. Activate the venv; `pip install -r requirements.txt`.
4. Compare migration fingerprints. Before production creation, rebuild the approved VM
   probe database if they differ. After production creation, stop on any mismatch.
5. On a fresh host only, run `scripts/bootstrap_db.sh` as the PostgreSQL superuser to
   create the roles, database, schema and `pgcrypto`. Then apply pending migrations with
   `psql` as the schema owner (`migrate.env`), inside a transaction where possible.
   `bootstrap_db.sh` also runs `db/bootstrap/0002_extension_function_privileges.sql` (T272), so PUBLIC and
   the application roles have no EXECUTE on `pgcrypto` functions. On a host built before T272 run, as
   `postgres`, `scripts/fix_extension_function_privileges.sh --check <database>` (read-only; exit 2 means a
   leak), then without `--check` to fix it, then `--check` again. It is idempotent and changes privileges only.
6. Install/verify the application, close, retention and backup units. Do not install the
   dormant `voting-send.service`, timer, prebatch gate or sudoers rule. Verify every
   referenced candidate WebP exists in the static folder, decodes as WebP, is at most
   100 KB and matches its digest filename before ballot freeze; record the operator's
   confirmation that its dimensions are about 400 px square.
7. `systemctl restart voting.service`.
8. If `deploy/Caddyfile` changed, validate with `caddy validate` then reload Caddy.
9. Run the complete automated test suite and `probes/run_probes.py` against the explicitly
   approved `voting_probe` database on the deployed target, never production. Any failure
   aborts the deploy report and alerts the operator.
10. Print the candidate deployed commit hash for rehearsal evidence, but do not publish it
    as frozen until T128. Verify that production hashes are exposed only at their lifecycle
    points: roster hash at roster freeze, ballot hash when open commits, and additions hash
    when close commits.

### First stub deploy (by Oct 30)

Deploy a stub page before the application is complete to flush out:

- Oracle Cloud ingress rule for TCP 443 (and 80 for ACME);
- the VM firewall (`ufw`/`nftables`) for 443/80;
- DNS for the official domain and the admin subdomain;
- Caddy certificate issuance and renewal;
- the systemd service and the `voting` user.

Record the evidence in `PROGRESS.md`.

## Close-day manual reconciliation

Before the tallies are announced, with the chairman and observers present:

1. Run the reconciliation report on `/admin/reconciliation`; observers witness the chairman's display in person and have no login, credential or page.
2. Confirm the published T equals the stored close, the published integer total window equals the whole-minute ceiling of the duration from actual `opens_at` to T, the frozen individual session window matches the value used at close, and derived grace equals that session window.
3. Confirm ballot rows per position equal voters marked voted.
4. Confirm no ballot row names an unknown or foreign choice.
5. Review post-freeze roster additions in the temporary chairman-only addendum: confirm
   every entry against the registry, its normalized registry/chairman authorization
   reference and its audit action ID.
6. Verify that `roster_additions_hash` matches the finalized canonical length-prefixed
   hash binding each sorted addition to its authorization reference and audit action ID;
   zero additions must match SHA-256 of zero bytes.
7. **Superseded 2026-11-04: dormant, not built** Former code-delivery check: compare every voter marked voted against `send_record`, Gmail Sent or the signed help-desk register.
8. **Superseded 2026-11-04: dormant, not built** Former unsent-code check: list and explain a vote whose code was never sent.
9. Record only the redacted counts, hashes, assertions and review attestation in the
   permanent reconciliation snapshot and `PROGRESS.md`; never copy the identifying
   addendum into either record.

## Probes

`probes/run_probes.py` runs against a separate test database with the real psycopg 3
driver and the real roles. It must pass on the VM before production opening. Each probe
prints a name, expected result, actual result and pass/fail; the process exits non-zero
on any failure.

**Superseded 2026-11-04: dormant, not built** Reason: T124, T125 and T134 gate only the
former sender. Their retained procedure follows. T124 and T125 may be implemented and non-sending-smoke-tested before activation, but the
send control and timer remain disabled for real recipients. After final deployed gate T068,
T134 records a clean target-VM migration-fingerprint check and the complete automated test
and probe suites passing with no skips, including T109 deployed logs, T110 restore and all
route/security/privilege probes. T134 then atomically writes `/etc/voting/prebatch-gate`
with the exact deployed commit and migration-fingerprint manifest hash. The route, sender
service and timer all refuse if the file is absent or stale; deployment removes it before
changing code or migrations. Only a matching gate may enable a real batch.

The gate file is ASCII with exactly two LF-terminated lines and no extra keys or
whitespace:

```text
commit=<40 lowercase hexadecimal characters>
manifest_sha256=<64 lowercase hexadecimal characters>
```

`manifest_sha256` is SHA-256 of T130's canonical
`migration-fingerprints.sha256` bytes. T124 and T125 use the same strict parser: reject a
symlink, wrong owner/mode, malformed/extra content, a commit unequal to the running
checkout, a digest unequal to the current manifest, any tracked or untracked worktree
change, or a checkout/virtualenv writable by the `voting` service account. T134 writes a
temporary root-owned file, fsyncs it, then renames it atomically into place. The sender
service repeats all checks at every start, not only when the gate is created.

### Probe matrix

| # | Probe | Expected |
| --- | --- | --- |
| 1 | `voter_app`, `admin_app`, `reporting`, `close_role` `SELECT/INSERT/UPDATE/DELETE/TRUNCATE` on every voting table or sequence | Denied |
| 2 | Invalid candidate-only ballot (missing position, including a missing unopposed selection; foreign choice; duplicate position; malformed UUID) | `invalid_ballot`, `has_voted` unchanged; retry with the sole unopposed candidate present succeeds |
| 3 | Real first-login `cast_vote` races a real second `voter_login` for the same voter on independent `voter_app` connections and token hashes; same-token duplicate submit as a supplemental case | Only first vote `ok` + second login `already_voted`, or first vote `invalid_session` + second login `ok` + second-token vote `ok`; `has_voted` set and exactly one selection per position, no missing, duplicate, partial or extra row |
| 4 | `EXPLAIN` on every function callable by `voter_app` while open; inert `reporting` allowlist | No per-choice estimate or count for voter calls; reporting has no active callable function |
| 5 | Closed `get_tally` before close; `admin_live_tally` while open; either tally inside a writing transaction | `get_tally` refused with `not_closed`; admin live tally returns counts and writes no snapshot; writing transaction refused |
| 6 | Close with an in-flight `cast_vote` | Close waits; no ballot lands after close |
| 7 | `voter_app` calls close/extend/admin functions | Denied |
| 8 | Temp table shadowing a table read by a function | Function still uses the real table (`search_path` pin) |
| 9 | `PUBLIC` EXECUTE on every application function (not built-ins) | None |
| 10 | After double submit, invalid ballot and after-close submit using synthetic matric and voter-name canaries: server log, `pg_stat_activity`; run the same name-canary scanner against a seeded leak control | The seeded name leak is detected; clean sources contain no matric, voter name, choice id, code or token and no parameter values |
| 11 | Matric-only login, reload, login again and vote; new login voids the first voting session | Matches FR-005/FR-007; no code or password accepted |
| 12 | **Superseded 2026-11-04: dormant, not built** Former per-code cooldown probe | Not an active gate; retained with FR-006's dormant design |
| 13 | **Superseded 2026-11-04: dormant, not built** Former unsent-code reconciliation fixture | Not an active gate |
| 14 | `track_commit_timestamp` | `off` |
| 15 | Backup restore | Identical `get_tally()` counts and candidate-image files/digests |
| 16 | Unknown, ineligible and malformed matric-only login | Byte-identical `invalid_credentials` result apart from CSRF; no existence detail |
| 17 | **Superseded 2026-11-04: dormant, not built** Former help-desk expiry/email probe | Not an active gate; retained with FR-022's dormant design |
| 18 | Independent freezes: after roster freeze bulk import is denied but a new authorized `admin_add_voter` succeeds and ballot edits remain allowed; after ballot freeze ballot edits are denied; neither freeze can be unset | Every transition matches FR-002A/FR-002B |
| 19 | Every voter/public page during voting | No voted, turnout or tally counts; `/verify` roster-verification counts are the sole count exception |
| 20 | CSP/cache headers and candidate pictures on voter pages | No third-party origins; HTML `no-store`; candidate WebPs same-origin and digest-named |
| 21 | `voter_app`, `admin_app` and `reporting` attempt DELETE/TRUNCATE or disabling triggers/guards on voting tables | Denied |
| 22 | Unknown-matric and ineligible-matric login pages | Byte-identical apart from the CSRF token |
| 23 | After open: `admin_set_settings`; `admin_extend_election`; dormant `admin_reset_daily_cap` | Settings call refused; non-shortening extension succeeds; cap reset has no active grant |
| 24 | **Superseded 2026-11-04: dormant, not built** Former sender daily-cap probe | Not an active gate |
| 25 | Concurrent lifecycle races: import versus roster freeze, ballot update versus freeze/open, authorized add-voter versus close | Election-row-first lock protocol serializes each race; no committed row falls outside its published hash or close addendum |
| 26 | Additions hash and frozen-state integrity: zero/one/many additions in different insertion orders; malformed hash/open attempt; image-digest changes; owner attempts to alter freeze timestamps, frozen hashes/counts/voter identity/image metadata, the one-per-election addendum or snapshots; public output before/after roster freeze, open and close | Canonical hashes match; empty additions use SHA-256 of zero bytes; image digest changes ballot hash while a position-group-only change leaves it unchanged and, after ballot freeze, any group change is rejected; roster hash/counts appear at roster-freeze commit, ballot hash only at open, additions hash only at close; frozen values remain immutable |
| 27 | Function execution allowlist for `voter_app`, `admin_app`, inert `reporting`, `close_role` and `PUBLIC` | Each active role can execute every and only its named functions; reporting and PUBLIC execute no application function |
| 28 | Administrative mutation-to-audit matrix in `db-functions.md` | Every successful mutation writes exactly its required append-only action; rejected mutations write no success action |
| 29 | Double login voids the first session | First session cannot vote |
| 30 | Second login voiding the first session races a vote from the first session: repeated natural races plus deterministic lock/barrier-controlled interleavings in which the real second login performs the void (ordering proved by observed lock waits, no sleep, no direct owner DML on `voter_session`) | No deadlock and no stale-session acceptance; the voided session returns `invalid_session`; the opposite order gives `ok` then `already_voted`; one selection per position per voter |
| 31 | **Superseded 2026-11-04: dormant, not built** Former sender/close race | Not an active gate; retained as former A-03 evidence |
| 32 | First, second and third shared-credential admin logins, including concurrent starts | First two sessions coexist; third evicts oldest by `(created_at,id)`; never more than two active; actor remains `chairman` |
| 33 | Ballot definition and submission | No Against or Abstain choice exists; every `is_abstain` is false; a one-candidate position is accepted, shown pre-selected and locked with an unopposed note in ballot/review/results, and still submits exactly one valid selection; its tally equals accepted ballots cast with no database special case |
| 34 | Post-close voter results login | Eligible matric session plus committed close and `results_audience='voters'` succeeds; every missing condition refuses |
| 35 | Actual-open timing configuration and close | Open at the scheduled boundary and 30 minutes late both grant the full configured duration from actual `opens_at`; no draft read model publishes a close estimate; extension recomputes duration from actual opening and is refused if its row-lock wait crosses T; grace equals the frozen session window; exact function privileges/search paths and ballot/migration fingerprints hold; close waits for in-flight votes |
| 36 | Candidate-picture validation, serving and hash | Missing, oversized, non-WebP, remote-path or digest-mismatched files are refused; vetted dimensions are reported for operator confirmation; valid image is same-origin and its digest changes ballot hash |
| 39 | Append-only guards on `admin_action` and `security_event` (T154) | As the owner under savepoints, UPDATE, DELETE and TRUNCATE are each refused with rows unchanged; `voting.purge_identifying_data = 'active'` permits only DELETE and TRUNCATE (never UPDATE) and only its exact value; `purge_identifying_data()` refuses before close/snapshots/dispute window and is not executable by application roles; application roles are denied by privilege; nothing is committed |
| 53 | Application-role `pg_roles` attributes, derived from the catalog (T183, read-only, no migration) | `voter_app`, `admin_app` and `close_role` have LOGIN and none of SUPERUSER, CREATEDB, CREATEROLE, BYPASSRLS, REPLICATION; dormant `reporting` is NOLOGIN with the same five false; `schema_owner` is no superuser, role creator, BYPASSRLS or REPLICATION; no role memberships and no owned objects; any other role holding an application grant fails the probe |
| 56 | Actual-open reconciliation migration cutover | An unmarked late Open action stored under the pre-0057 scheduled-opening rule closes after the cutover with no discrepancy or stored-value rewrite; a marked new extension or marked post-0057 opening with scheduled-based timing is reported |
| 57 | Manual Open not-before gate and concurrent-call serialization | Open before `scheduled_opens_at` returns `not_open_yet` without changing election or audit state; two independent simultaneous calls are both observed lock-blocked and then yield exactly one `ok`, one `not_draft`, one stored opening and one Open action |

### Re-run policy

Re-run all probes after any change to:

- the schema, roles, grants or triggers;
- any `SECURITY DEFINER` function;
- PostgreSQL logging or connection settings;
- the reverse-proxy header/log configuration.

After every schema or `SECURITY DEFINER` function task group, run both the complete probe
suite and the complete automated test suite. The task group does not count as complete
until both pass. Probe authoring alone is not a gate.

Before every VM probe run, compare applied migration fingerprints with the repository.
Before production creation, rebuild `voting_probe` from scratch on any mismatch. After
production creation, a mismatch is a hard failure and no probe or deployment continues.

Record the run date, commit hash and pass/fail in `PROGRESS.md`.

## Load test

`scripts/load_test.py`:

- Creates 200 test voters with matric numbers in the test database.
- Simulates concurrent matric-only login, candidate-only ballot fetch and submit from 200 threads.
- Measures success count, `already_voted`, errors, p50/p95 latency and peak memory.
- Run on the VM, not the development PC. Record `free -m` before, during and after.
- Pass: zero failed requests, exactly one ballot per voter, no 5xx, memory within the
  operating budget (swap is not in active use as a plan).

## Rehearsal checklist (Nov 6-8)

- [ ] Full active lifecycle on a 50-volunteer test election: import, freeze, configure
      total/session windows, open, vote, extend, close, tally, reconciliation, retention
      dry run. Former generate/send steps are **Superseded 2026-11-04: dormant, not built**.
- [ ] Real phones on mobile networks; reload/drop session; login again; submit once.
- [ ] Two shared-credential admin sessions coexist; a third login evicts the oldest.
- [ ] Admin live tallies work while voter/public counts remain hidden except roster verification.
- [ ] Post-close matric login obeys `results_audience`; no observer route or credential exists.
- [ ] Ballots have no Against or Abstain; a one-candidate position is pre-selected and locked with an unopposed note through review and submission, is labelled elected unopposed in results, and tallies once per accepted ballot; every candidate picture passes same-origin, WebP, size and digest checks.
- [ ] 200-voter load run; `free -m` before/after.
- [ ] Backup restore with identical tallies.
- [ ] All probes pass on the VM with the real driver.
- [ ] No sensitive values, including the synthetic voter-name canary, in app logs, Caddy logs, PostgreSQL logs or `pg_stat_activity`; the seeded-leak control is detected.
- [ ] Record rehearsal hashes as test-only; never present them as production hashes.
- [ ] Application/schema/function code freeze; later documentation/workspace cleanup does
      not alter the deployed commit. Any emergency code fix needs the operator's approval, a
      full probe re-run and a newly published deployed commit.
- [ ] After the freeze, publish the frozen deployed commit hash. Publish production
      roster/ballot/additions hashes only at their lifecycle points: roster freeze, open
      and close.

## pre-election checkpoint

If `cast_vote` and the active probes are not passing on the VM, tell the operator plainly on
pre-election so he can switch to Belenios on its public platform. The former issuance clause is
**Superseded 2026-11-04: dormant, not built**. Do not hide a slipping gate.

## Alerts

The app has no external monitoring service. Alerts are:

- systemd unit failure (`systemctl status`, journal);
- `voting-close.timer` failure logged and checked by the operator;
- **Superseded 2026-11-04: dormant, not built** former sender quota alert;
- Caddy certificate failure visible in its journal;
- database disk/memory checks by hand during election day.

No alert payload contains a matric number, voter name, code, token, email or choice.

## Canonical probe registry

The Probe matrix above is authoritative. This registry resolves numbers reused by older
task text; for Probes 37, 38 and 41, it records the active Phase 20 replacement scope that
completes the matrix. A replacement number preserves the competing older meaning for
traceability only and does not reactivate behavior made dormant or superseded by the
commission decisions. This registry controls wherever an unticked older task conflicts.

| Canonical # | Canonical meaning | Competing older task meaning | Replacement # |
| --- | --- | --- | --- |
| 11 | Matric-only login, reload and relogin; the new session voids the first and no code or password is accepted | T022: an old voting code remains usable and is consumed only by a committed vote (dormant) | 50 |
| 22 | Unknown- and ineligible-matric login pages are byte-identical apart from CSRF | T022: unknown-matric and code-cooldown page parity (dormant) | 51 |
| 23 | After open, settings are refused, extension can lengthen the window, and dormant cap reset has no active grant | T029: cap reset remains callable after open (dormant) | 52 |
| 32 | Two shared-credential admin sessions coexist and a third evicts the oldest | T054/T146: turnout/results audience and cross-audience visibility matrix (superseded) | 42 |
| 33 | Candidate-only ballot definition and submission, including the locked unopposed selection and its normal tally | T147 and T202's carry-over clause: selection UUIDv4, approved-column, no-identity/no-timestamp and no-choice-FK catalog checks | 43 |
| 34 | Eligible matric-only post-close results access under `results_audience` | T148: voting-code alphabet, randomness, HMAC storage and code/session boundaries (code scope dormant) | 44 |
| 35 | Draft-admin total/session timing, derived grace, frozen values and extension-only live changes | T149: deployed chairman password/TOTP, idle-expiry and step-up authentication | 45 |
| 36 | Candidate-picture validation, same-origin serving, byte digest and ballot-hash binding | T150: close boundaries, database clock, close waiting and deployed close timer | 46 |
| 37 | Admin and allowed matric-authenticated voter result parity after close, with reporting denied and live results admin-only | T151: chairman/reporting post-close parity (superseded) | 47 |
| 38 | No voter/public voting-period counts except `/verify`, plus POST-only, CSRF-no-write and count-free confirmation checks | T153: the old conditional-public-turnout HTTP composite (superseded) | 48 |
| 41 | Draft-admin timing audit/freeze companion to Probe 35, with derived grace and no owner-only assertions | T175: owner-only official-window configuration with independent grace and fixed default times (superseded) | 49 |

Probes 42 through 52 were unused before these remaps; Probes 53 through 57 are allocated and Probe 58 is the next unallocated
number. Probes 12, 13, 17, 24 and 31 retain their documented dormant meanings, while
Probes 39 and 40 each retain their single existing meaning.
