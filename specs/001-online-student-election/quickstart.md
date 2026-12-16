# Quickstart: Online Student Election

**Feature**: `001-online-student-election` | **Date**: 2026-10-29

A runnable validation guide. It assumes the implementation from this plan exists. For
field definitions and function signatures, see [data-model.md](./data-model.md) and
[contracts/](./contracts/); this file does not repeat them.

## Prerequisites

- Ubuntu 26.04 development machine (or the VM) with:
  - PostgreSQL 18.x, or the major confirmed on the VM; local and VM must match
    (`psql --version`)
  - whatever `python3 --version` shows on the VM; the probes are the gate
  - Caddy 2 (`caddy version`) for the HTTPS smoke test
  - git, curl, `gpg`
- Secrets prepared outside the repo (never committed):
  - `SECRET_KEY`
  - `ADMIN_PASSWORD_HASH` (scrypt)
  - `ADMIN_TOTP_SECRET` (base32, from the authenticator enrollment)
  - database URLs for `voter_app`, `admin_app`, `close_role`
  - schema-owner URL for migrations only
  - `BACKUP_PASSPHRASE`

**Superseded 2026-11-04: dormant, not built**: former sender tests required a dedicated
Gmail account, `VOTING_CODE_HMAC_KEY`, `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`; the former
observer page required `REPORTING_PASSWORD` and a deployed reporting URL. Do not provision
them for the active election. A `reporting` role URL may exist only for inert-role probes.

Generate the values on the trusted machine and place them in `/etc/voting/voting.env`
and `/etc/voting/admin.env` (mode `0640`, root:voting) and the root-only files described
in [contracts/operations.md](./contracts/operations.md).

## 1. Local database

Create the roles, database, schema and `pgcrypto` once as the PostgreSQL superuser:

```bash
sudo -u postgres ./scripts/bootstrap_db.sh voting_dev
psql voting_dev -c "SELECT version();"
```

Apply the numbered migrations as the schema owner:

```bash
export MIGRATE_DATABASE_URL="postgresql://schema_owner@/voting_dev"
./scripts/migrate.sh
```

The bootstrap is the only step that runs as a superuser. It does not create
application table privileges; migrations and grants are owned by the schema owner.

Expected: all tables, roles, functions, grants and triggers are created; `EXECUTE` is
revoked from `PUBLIC`; the app roles have no table privileges. Verify quickly:

```bash
psql voting_dev -c "\dt"
psql voting_dev -c "SELECT proname, proacl FROM pg_proc WHERE pronamespace = 'public'::regnamespace ORDER BY 1;"
```

## 2. Python environment

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

Set the environment (example; use real values, never commit them):

```bash
set -a; . /etc/voting/voting.env; set +a
export FLASK_ENV=development
export DATABASE_URL_VOTER="postgresql://voter_app@/voting_dev"
export DATABASE_URL_ADMIN="postgresql://admin_app@/voting_dev"
```

## 3. Seed a test election

Use the test fixtures:

```bash
psql "$MIGRATE_DATABASE_URL" -f db/seed/test_election.sql
```

Expected: a `draft` election, 50 test voters from `db/seed/test_roster.csv`, 3 positions,
each with candidate choices only and every `is_abstain` value false. A fixture may include
one vetted digest-named WebP to verify image hashing. The seed is for the test database only. Never run
it against production.

## 4. Run the app

```bash
flask --app app run --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/`. Expected: matric-only login page, no voting-period counts,
and no third-party assets. `/verify` may show roster-verification counts after roster freeze.
Check headers:

```bash
curl -sI http://127.0.0.1:8000/ | grep -Ei 'cache-control|content-security|x-frame|referrer'
```

Expected: `Cache-Control: no-store`, a CSP with `default-src 'self'`, `X-Frame-Options:
DENY`, `Referrer-Policy: no-referrer`.

## 5. Manual voter walkthrough

Drop and recreate the test database, apply migrations, and load the seed (section 3) before starting this section.

1. Prepare the candidate-only ballot with at least two contested positions and one
   single-candidate position, plus any preloaded picture metadata, in `/admin/ballot`.
   Give two positions the same positive group and leave another ungrouped. Confirm the
   preview shows the grouped and standalone screens in display order, accepts the partial
   assignment, and marks the sole candidate unopposed; freeze the roster in
   `/admin/roster`, then freeze the ballot (step-up TOTP).
2. In `/admin/election`, set `scheduled_opens_at` a few minutes ahead with
    `admin_set_schedule` (step-up), wait until that time passes, then open the election
    with `admin_open_election`. For a test, this is required because
    `admin_open_election` refuses before the scheduled time and `voter_login` returns
    `polls_not_open` while the election is still draft. Confirm nothing opens by itself.
    Record actual `opens_at` and verify `closes_at = opens_at + window_minutes`; do not
    calculate close from the scheduled time.
3. **Superseded 2026-11-04: dormant, not built** Former step: generate and display one help-desk code in `/admin/codes/helpdesk`. Confirm that route is not registered in the active app.
4. Open `/` on a phone-sized viewport and enter the matric number only.
5. Confirm one screen at a time appears in the previewed order, with grouped positions
   together and the ungrouped position alone. No contested candidate is pre-selected; the
   sole candidate is pre-selected and locked with an unopposed note. Confirm the segmented
   progress bar distinguishes completed, current and later screens without a visible step
   counter, completed segments reopen and later segments do not skip ahead, and only the
   current screen's optional same-origin digest-named WebP pictures load. Select a contested
   choice, reload or use browser Back, and confirm no browser-restored contested choice
   overrides the state rendered by the server.
6. Leave a contested position unselected. Expected: Next remains disabled and a clear
   message names the position. Complete the screens, then use browser developer tools to
   bypass the disabled final control and remove one contested field from the final request;
   retry separately after removing the unopposed field. Expected for each server rejection:
   every incomplete row is flagged and directly linked to its screen, the first incomplete
   screen opens, the voter's other submitted selections are restored, nothing is recorded,
   the active session still works, and the sole candidate is restored pre-selected and locked.
7. Select every contested position and use the compact review. Confirm it has one row per
   position with title, chosen candidate, only that chosen candidate's small picture when
   present, an unopposed mark where applicable, and a Change link that opens the right screen.
   Then submit once with every selection, including the locked unopposed candidate, present.
   Expected: confirmation page with no choices repeated and no registered, voted, turnout
   or tally counts.
8. Reload the confirmation. Expected: the same count-free confirmation.
9. Log in again with the same matric number while polls are open. Expected: "Your vote is
   already recorded" with no counts; no new ballot opens.
10. On every voter/public page during voting, confirm no voted, turnout or tally figures
    appear; `/verify` roster-verification counts are the sole count exception.

## 6. Admin walkthrough

Drop and recreate the test database, apply migrations, and load the seed (section 3) before starting this section.

1. `/admin/login` with password + TOTP. Expected: dashboard.
2. Open two sessions with the shared credentials; both remain active with independent
   idle/step-up state. Log in a third time; the oldest session redirects to login and the
   two newest remain. Then leave a page without the dashboard meta refresh (for example `/admin/roster`) idle for
   `admin_idle_minutes`; the next request redirects to login. The dashboard refresh counts
   as activity, so idling there never expires the session.
3. Skip the import (the seed already loaded `db/seed/test_roster.csv`); test only the duplicate case by importing that same CSV again. Expected: duplicate matric numbers listed and nothing imported.
4. Freeze the roster. Expected: roster hash and voter count become public on `/verify`;
   bulk import becomes read-only while ballot editing remains available.
5. Save a position with exactly one candidate and confirm the editor previews it as
   unopposed without creating an Against or Abstain choice. Assign a vetted preloaded image
   path/digest to a candidate, then freeze the ballot and record its hash. Change the image
   metadata before freeze in a separate fresh draft and confirm the digest changes the
   resulting hash. After freeze, try to change a choice or image metadata. Expected: refused.
6. While still draft, use `/admin/settings` (step-up) to set a short individual
   `session_minutes` value for the close test. Confirm grace is read-only and equal to it.
7. In `/admin/election`, use the schedule form to set `scheduled_opens_at` a few minutes
   ahead and short `window_minutes` (for example 3) through `admin_set_schedule`
   (step-up), then wait until that time passes, as in section 5 step 2.
8. Open the election. Expected: `opens_at`, `closes_at`, published window and ballot hash
    become public on `/verify`; the roster hash was already public. Repeat in a fresh test
    while deliberately waiting 30 minutes past `scheduled_opens_at`: the election remains
    draft until Open is pressed, and `closes_at` is still actual `opens_at + window_minutes`.
9. Extend T before it passes, with a reason. Expected: later T, old/new values in
   `/admin/actions`.
10. Attempt to extend after T. Expected: refused.
11. Try to close before `T + session_minutes`, the derived grace boundary. Expected: refused.

## 7. Scheduled close and results

Drop and recreate the test database, apply migrations, and load the seed (section 3) before starting this section.

Freeze, set a short `session_minutes` value in `/admin/settings` and verify derived grace
equals it, set
`scheduled_opens_at` and short `window_minutes` through the `/admin/election` schedule
form, wait until it passes, and open the election as in section 6. Then:

```bash
./scripts/close_election.sh
```

Expected before `T + session_minutes`: refusal. Expected after `T + session_minutes`: `closed`,
and the close waits for an in-flight vote.

Before close, open `/admin/results`: the valid admin session sees the live count-only
candidate tally while `get_tally` remains refused and no snapshot is written. After close,
open `/admin/results`, then log in on the voter portal with an eligible matric number when
`results_audience = 'voters'`. Expected: both show the same candidate counts, with optional
same-origin pictures and no Against or Abstain; the one-candidate position labels its sole
candidate elected unopposed and that tally equals the accepted ballot count. Only the admin
page shows registered/voted/turnout and reconciliation. Set `results_audience = 'admin_only'` in a fresh draft test and confirm
voter results are refused. No observer passphrase or observer results route exists.

Certify results. Expected: `tally_snapshot` and `reconciliation_snapshot` rows with
hashes; no voter or ballot identifiers in either payload.

## 8. Probes

Run against the dedicated test database, with the real roles and driver. The probes need
the schema-owner URL for setup and separate URLs for each login-capable application role
and the close role. The retained `reporting` role is an inert, passwordless `NOLOGIN` role;
the harness never requires or attempts a reporting login and checks it from the catalog.

```bash
export PROBE_DATABASE_URL="postgresql://schema_owner@/voting_probe"
export PROBE_VOTER_URL="postgresql://voter_app@/voting_probe"
export PROBE_ADMIN_URL="postgresql://admin_app@/voting_probe"
export PROBE_CLOSE_URL="postgresql://close_role@/voting_probe"
export PROBE_PG_LOG="/var/log/postgresql/postgresql-18-main.log"
MIGRATE_DATABASE_URL="$PROBE_DATABASE_URL" ./scripts/check_migration_fingerprints.sh
python probes/run_probes.py
```

Catalog assertions verify `rolcanlogin=false`, zero table/sequence privileges and zero
active function grants for `reporting`; no reporting credential is configured in the app.

Rebuild the approved probe database only with:

```bash
PROBE_SUPERUSER=postgres ./scripts/rebuild_probe_db.sh
```

It refuses any database other than `voting_probe`, then bootstraps, migrates, seeds and
checks fingerprints. Production names and URLs are rejected before any drop.

Before the probe run, the fingerprint check must exit `0`. A pre-production mismatch exits
`2` and requires rebuilding the approved `voting_probe` database; after production creation
the same mismatch is a hard stop (`1`).

Probe 10 must read the PostgreSQL log. Run the probe as a user that can read the log file,
or point it at the journal instead of a file (for example `PROBE_PG_LOG=journal` and read
with `journalctl -u postgresql`). Document which source was used in `PROGRESS.md`.

In deployed environments (such as the target VM or staging), set `PROBE_DEPLOYED=1` and
`PROBE_BASE_URL=https://<domain>`. When deployed, Probe 10 automatically exercises the
HTTPS Caddy-to-Gunicorn-to-Flask path with invalid and double submits, captures fresh journal
evidence from both Caddy (`journalctl -u caddy`) and the application (`journalctl -u voting.service`),
asserts that Caddy access logging is disabled, verifies that no sensitive values (matric numbers,
voting codes, session tokens, or choice IDs) appear in proxy or application logs, and requires all
sources to be present and active (failing immediately if any log source is missing).

Expected: every probe in the matrix passes and the process exits `0`. A single failure
exits non-zero. Run the same command on the VM after every schema or function change.

The probes cover:

- direct table access denied for all app roles;
- invalid ballot, double submit, after-close submit;
- matric-only login/relogin and generic invalid-matric responses;
- `EXPLAIN` showing no per-choice estimates from voter-callable functions while open;
- admin live tally, closed-only `get_tally`, and writing-transaction refusal;
- no voter/public voting-period counts except roster-verification counts;
- post-close matric-authenticated results obeying `results_audience`;
- two admin sessions coexisting and the third evicting the oldest;
- no Against or Abstain choice; a one-candidate position is accepted, pre-selected and
  locked through ballot/review/submission, rejects a missing sole selection, and tallies
  once per accepted ballot without a database special case;
- derived grace equal to the individual session window and extension-only post-open timing change;
- candidate-image WebP, size, same-origin, digest-name and ballot-hash checks;
- close waiting for in-flight votes;
- `search_path` pinning and no `PUBLIC` EXECUTE;
- no matric/code/choice/token in logs or `pg_stat_activity`;
- **Superseded 2026-11-04: dormant, not built** former code lifecycle/cooldown probes;
- **Superseded 2026-11-04: dormant, not built** former unsent-code reconciliation probe;
- `track_commit_timestamp` off;
- backup restore with identical tallies and candidate-image digests;
- **Superseded 2026-11-04: dormant, not built** former help-desk expiry probe;
- freeze enforcement;
- CSP/cache headers.

## 9. Automated tests

```bash
pytest -q
```

Expected: route, security and database-function tests pass. Tests use a disposable
database and never touch production.

## 10. Load test

On the VM:

```bash
free -m
python scripts/load_test.py --voters 200 --base-url http://127.0.0.1:8000
free -m
```

Expected:

- all 200 voters log in by matric number and submit candidate-only ballots exactly once;
- zero failed requests and zero `5xx`;
- p95 page response within the operating target;
- memory stays within the 1 GB budget and swap is not actively used as a plan.

Record the before/after `free -m` output in `PROGRESS.md`.

## 11. Deployment smoke test

Follow [contracts/operations.md](./contracts/operations.md) and run:

```bash
./scripts/deploy.sh
curl -sI https://<official-domain>/ | head
curl -s https://<official-domain>/verify
```

Expected: HTTPS with a valid certificate, HSTS, CSP, `no-store` on voter pages, only the
hashes/times and roster-verification counts whose lifecycle publication point has committed
visible on `/verify`, valid same-origin candidate images, and no access log containing tokens or choices. Do this stub
deploy by Oct 30 to catch Oracle firewall, VM firewall, DNS and HTTPS problems early.

## 12. Rehearsal gate (Nov 6-8)

- [ ] 50-volunteer full lifecycle on real phones.
- [ ] Reload/drop session and submit once.
- [ ] Two admin sessions coexist; third login evicts oldest.
- [ ] Admin live tallies, no voter/public voting-period counts, and audience-gated post-close voter results.
- [ ] No Against or Abstain; unopposed ballot/review/submission/results behavior verified;
      candidate-picture assets and ballot-hash digests verified.
- [ ] 200-concurrent load run with `free -m` evidence.
- [ ] Backup restore with identical tallies.
- [ ] All probes pass on the VM with the real driver.
- [ ] No sensitive values in any log.
- [ ] Rehearsal hashes recorded as test-only, with production roster/ballot/additions
      hashes reserved for roster-freeze/open/close commits.
- [ ] Application/schema/function code frozen, then frozen deployed commit hash published
      and reviewed against the constitution.

If the pre-election checkpoint fails (`cast_vote` or the active probes), stop and tell the operator so
the project can switch to Belenios. The former issuance gate is **Superseded 2026-11-04: dormant, not built**.
