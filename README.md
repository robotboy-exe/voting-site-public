# Online Student Election System

> **Note:** This repository is a **portfolio snapshot** published from the private production repository. Operational hostnames, IP addresses, domains, credentials, and student/organisation identifiers have been removed or redacted.

> **Nov 16 2026 incident:** login used the matric number alone. During the live election, voters reported that their matric numbers had already been used to vote. About 450 of 513 were marked as voted by then; how many of those ballots were cast by someone else cannot be determined. The election was voided and re-held in person. See the full post-incident write-up and planned mitigations in [docs/incident-nov-16-2026.md](docs/incident-nov-16-2026.md).

A single-server online student election portal designed to run reliably on a constrained 1 GB RAM / 1 vCPU Linux VM. Voting state transitions, one-voter-one-vote enforcement, and ballot secrecy rules live inside PostgreSQL functions and triggers, while a thin Flask web tier renders mobile-first HTML pages with no third-party scripts or external assets.

## What It Does

- **Voter portal:** Matric-number login, multi-screen mobile-first ballot with optional same-origin candidate portraits, client-side (and no-JS server fallback) selection review, single-transaction vote submission (`cast_vote`), count-free confirmation and already-voted views, and audience-gated post-close results.
- **Public verification (`/verify`):** Exposes published `roster_hash`, `ballot_hash`, `roster_additions_hash`, registered counts at freeze, and official opening/closing timestamps without leaking turnout or tallies while polls are open.
- **Admin console (`/admin`):** Password + authenticator-app TOTP login (capped at 2 concurrent sessions), step-up TOTP verification for sensitive changes, CSV roster import and freeze, drag-free mobile ballot editor with screen grouping and WebP image sanitization (`400x400`, `<= 100 KB`, EXIF/XMP/ICC stripped), live count-only tallies during voting, manual open/extend/close controls, and append-only audit logging.
- **Operational automation:** `systemd` timers for scheduled close (`close_role`), nightly AES-256 `gpg`-encrypted `pg_dump` backups, and dispute-window retention cleanup.

## Screenshots (Synthetic Demo Data)

| Voter Login | Multi-Screen Ballot | Selection Review |
| :---: | :---: | :---: |
| ![Voter Login](docs/screenshots/voter-login.png) | ![Multi-Screen Ballot](docs/screenshots/voter-ballot.png) | ![Selection Review](docs/screenshots/voter-review.png) |

| Public Verification (`/verify`) | Admin Live Tally Dashboard |
| :---: | :---: |
| ![Public Verification](docs/screenshots/voter-verify.png) | ![Admin Live Tally Dashboard](docs/screenshots/admin-dashboard.png) |

## Stack

- **Backend:** Python 3.12, Flask 3, `psycopg` 3 (`psycopg_pool`), Gunicorn (`gthread`, 2 workers x 8 threads), `pyotp`, `itsdangerous`
- **Database:** PostgreSQL 18 (51 SQL/PL/pgSQL migrations in `db/migrations/`, `READ COMMITTED` isolation, least-privilege roles `schema_owner`, `voter_app`, `admin_app`, `close_role`, and inert `reporting`)
- **Frontend:** Server-rendered Jinja2 templates, self-hosted fonts and CSS (`app/static/app.css`), vanilla JS (`review.js`, `ballot-timer.js`, `ballot-editor.js`, `ballot-preview.js`), strict `Content-Security-Policy` (`'self'` only)
- **Proxy & Operations:** Caddy 2 (automatic HTTPS, security headers, access logs disabled), `systemd` service/timer sandboxing, `gpg` encrypted backups

## Documentation

- [Architecture Note](docs/architecture.md) — database role isolation, `cast_vote` transaction guarantees, log secrecy, and scheduled jobs
- [Incident Write-Up (Nov 16 2026)](docs/incident-nov-16-2026.md) — post-incident analysis of matric-number-only authentication and planned future mitigations
- [Known Issues](docs/known-issues.md) — verified open UI/upload/compatibility bugs

## How to Run (Local / Throwaway Database)

1. **Create a virtual environment and install hash-pinned dependencies:**
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install --no-deps --require-hashes -r requirements.lock
   ```

2. **Bootstrap and migrate a throwaway PostgreSQL 18 database** (never run `bootstrap_db.sh` against a production database):
   ```bash
   export SCHEMA_OWNER_DB_PASSWORD="dev-schema-owner-pass"
   export VOTER_APP_DB_PASSWORD="dev-voter-pass"
   export ADMIN_APP_DB_PASSWORD="dev-admin-pass"
   export CLOSE_ROLE_DB_PASSWORD="dev-close-pass"

   ./scripts/bootstrap_db.sh voting_dev postgres 5432 /var/run/postgresql
   export MIGRATE_DATABASE_URL="postgresql://schema_owner:${SCHEMA_OWNER_DB_PASSWORD}@localhost:5432/voting_dev"
   ./scripts/migrate.sh
   ```

3. **Seed synthetic test data** (optional for local exploration):
   ```bash
   psql "$MIGRATE_DATABASE_URL" -f db/seed/test_election.sql
   ```

4. **Configure environment variables and run the app** (see `.env.example`):
   ```bash
   export SECRET_KEY="$(openssl rand -hex 32)"
   export DATABASE_URL_VOTER="postgresql://voter_app:${VOTER_APP_DB_PASSWORD}@localhost:5432/voting_dev"
   export DATABASE_URL_ADMIN="postgresql://admin_app:${ADMIN_APP_DB_PASSWORD}@localhost:5432/voting_dev"
   export ELECTION_TIMEZONE="Africa/Lagos"

   .venv/bin/gunicorn --workers 2 --worker-class gthread --threads 8 --bind 127.0.0.1:8000 "app:create_app()"
   ```
   *(Note: Flask sets `SESSION_COOKIE_SECURE=True`, so browser logins require HTTPS via Caddy or a local TLS proxy.)*

## Running Tests and Security Probes

- **Automated VM gate (`scripts/run_vm_test_gate.sh`):** Spins up an isolated Linux network/mount namespace with a disposable PostgreSQL cluster (`voting_dev`, `voting_test`, `voting_probe`), runs `pytest -q`, rebuilds `voting_probe`, and runs all security/concurrency/secrecy probes (`probes/run_probes.py`).
- **Observed run on target Ubuntu 24.04 + PostgreSQL 18.7 VM (`scripts/run_vm_test_gate.sh`, isolated disposable cluster):**
  - `pytest`: **1,348 passed, 39 skipped** (0 failed; skipped checks are optional operator/browser dependencies outside `requirements.lock` — `Pillow`, `fontTools`/`brotli`, `pdftotext`, Node `playwright` under `env -i` — and root-only `sudo` tests run as `postgres`)
  - `probes/run_probes.py`: **36 of 36 passed** (`PROBE_DEPLOYED=0`, including real PostgreSQL 18 `pg_dump` -> `gpg` -> restore round-trip verification in Probe 15)

## License

Released under the MIT License — see [LICENSE](LICENSE).
