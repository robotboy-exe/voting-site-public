# Architecture

This system is a single-server online student election application built around a thin Flask web tier and a PostgreSQL database that owns all election state and enforcement logic.

## Components and Request Flow

- **Reverse proxy (Caddy):** Terminates HTTPS with automatic TLS, injects security headers (`Strict-Transport-Security`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, and a strict `Content-Security-Policy` allowing `'self'` only), disables access logging (no `log` directive in `deploy/Caddyfile.template`), and proxies requests to Gunicorn on `127.0.0.1:8000`.
- **Web application (Flask + Gunicorn):** Serves server-rendered Jinja2 HTML pages and self-hosted static assets (`app/static/`, including fonts, CSS, and vanilla JS for ballot navigation/timer/admin editor). Runs with `2` `gthread` workers (`8` threads each) behind `deploy/systemd/voting.service` with `systemd` sandboxing (`ProtectSystem=strict`, `NoNewPrivileges=true`, `MemoryDenyWriteExecute=true`, writable only in `app/static/candidates`).
- **Database (PostgreSQL):** Enforces state transitions, ballot rules, and role boundaries in SQL/PL/pgSQL functions across 51 numbered migrations in `db/migrations/`. All application connections use `psycopg` 3 server-side parameter binding at `READ COMMITTED` isolation (`app/db.py`).

## Database Role Isolation

Application database roles have **no direct privileges on any voting table** (`voter`, `voter_session`, `selections`, `election`, etc.) and no `PUBLIC` execute grants exist on functions (`db/bootstrap/0001_roles.sql`, `0002_extension_function_privileges.sql`):

| Role | Granted Access | Purpose |
| --- | --- | --- |
| `schema_owner` | Owns schema, tables, and functions | Runs migrations (`scripts/migrate.sh`), backups (`scripts/backup.sh`), and retention (`scripts/retention.sh`) |
| `voter_app` | `EXECUTE` on named voter functions only | Voter login/session, ballot read, `cast_vote`, count-free status pages, public `/verify`, and post-close voter results |
| `admin_app` | `EXECUTE` on named admin functions only | Admin sessions, roster/ballot editing and freezes, open/extend/close, live count-only tallies, and results; cannot call `cast_vote` |
| `close_role` | `EXECUTE` on the scheduled close function only | Invoked once per minute by `voting-close.timer` to close the election after `closes_at + session_minutes` |
| `reporting` | `NOLOGIN`, no active function or table grants | Inert role retained for schema continuity |

## Vote Integrity and Ballot Secrecy

- **Single-transaction `cast_vote`:** Validates the active hashed `voter_session`, locks the `election` row `FOR SHARE`, checks the open window (or in-window grace for sessions started before close), validates that every position has exactly one valid choice (no Abstain option), atomically flips `voter.has_voted` from `false` to `true`, inserts one row per position into `selections` with random UUIDv4 primary keys (`gen_random_uuid()`), and marks the session completed.
- **No vote-order or choice linkage:** `selections` carries no timestamps, no foreign key to `choices`, and no voter identifier; `voter.has_voted` carries no timestamp. Append-only / one-way triggers guard `selections` and `voter.has_voted`.
- **Log secrecy:** PostgreSQL disables statement/duration/parameter logging (`log_statement = none`, `log_min_error_statement = panic`, `log_parameter_max_length = 0`, `log_min_duration_statement = -1`, `track_commit_timestamp = off`), Caddy has no access log, and Flask error handlers log only exception type and endpoint name (`app/__init__.py`).
- **Admin authentication & step-up:** Admin login uses a shared password hash plus authenticator-app TOTP (`pyotp`), allows at most two concurrent sessions (a third login evicts the oldest), and requires fresh TOTP step-up for sensitive actions (roster edits, picture upload/delete, open, extend, close).
- **Candidate images:** Uploaded images are sniffed by magic bytes, re-encoded/stripped of metadata into `400x400` WebP files (`<= 100 KB`), stored under their SHA-256 filename in `app/static/candidates/`, and bound into the published `ballot_hash` at election open.

## Scheduled Jobs and Backups

- `voting-close.timer` / `voting-close.service`: Runs `scripts/close_election.sh` every minute as `voting` (`close_role`).
- `voting-backup.timer` / `voting-backup.service`: Pipes `pg_dump` directly into symmetric AES-256 `gpg` (`scripts/backup.sh`); refuses to write dumps past the configured retention window while voter rows remain.
- `voting-retention.timer` / `voting-retention.service`: Cleans expired dumps and supports post-dispute-window purge (`scripts/retention.sh`).
