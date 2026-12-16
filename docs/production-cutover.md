# Production creation and cutover (T167)

Authored in cloud and **not yet run anywhere**. The creation path has never executed against a
real PostgreSQL cluster; see "What is not proven". Examples use synthetic names only. The real
election name, positions and candidates are entered by the operator through the admin pages and never
go into the repository.

## Rules

- Production is created fresh, once, by `scripts/create_production_db.sh`. Nothing here is done
  without the operator's explicit go-ahead (Constitution, Constraints).
- The script never drops, truncates, renames, repairs or reuses a database, and never creates or
  alters a role. It refuses any name other than `voting`, `voting_prod`, `voting_production`
  (exit 2), so `voting_dev`, `voting_probe`, `voting_test` and scratch copies cannot be targeted.
- If the database already exists, or the record file exists, it refuses with exit 3. It has no
  recovery path: recovery needs the operator's separate authorization, given for that case on its own.
  A go-ahead to create is not an authorization to recover.
- It does not open the election and does not touch positions, candidates or voters.

## Before running (on the VM, as root)

1. The rehearsal gate T234 has passed on the frozen commit, and the migration fingerprints are
   recorded in `PROGRESS.md`. From creation onward applied migrations are immutable.
2. Record the approved values: `git rev-parse HEAD` (clean tree, the frozen commit) and
   `scripts/check_migration_fingerprints.sh --no-compare --no-write` (`manifest_sha256=`).
3. The five cluster roles already exist and their attributes match the least-privilege matrix
   (`schema_owner` LOGIN CREATEDB; `voter_app`, `admin_app`, `close_role` LOGIN only; `reporting` NOLOGIN;
   none elevated). The script checks their attributes and refuses on any mismatch.
4. The official service targets are already written in `/etc/voting`: `migrate.env`
   (`MIGRATE_DATABASE_URL`, role `schema_owner`), `voting.env` (`DATABASE_URL_VOTER` as `voter_app`,
   `DATABASE_URL_ADMIN` as `admin_app`) and `close.env` (`CLOSE_DATABASE_URL` as `close_role`),
   each naming the production database.
   **Operator prerequisite:** during rehearsal and testing, `/etc/voting/*.env` targeted `voting_test`.
   Before running `create_production_db.sh`, the operator must edit or ensure that `migrate.env`,
   `voting.env` and `close.env` point to `voting_production`. The script checks them (role and
   database) and refuses if any target does not name `voting_production`. Run `scripts/check_env.sh` first.
5. the operator gives the go-ahead phrase in this session.

## Run

Dry run first (no connection, no file written):

```bash
scripts/create_production_db.sh --dry-run
```

Then, with the go-ahead (placeholders only; use the real recorded values):

```bash
scripts/create_production_db.sh \
  --go-ahead "OPERATOR-GO-AHEAD: create production database voting_production" \
  --expected-commit <40-hex frozen commit> \
  --expected-manifest-sha256 <64-hex recorded manifest> \
  --election-name "<official election name>" \
  --scheduled-opens-at "<official opening time with timezone>"
```

What it does, in order, stopping at the first failure:

| Step | Check or action |
|------|-----------------|
| 1 | go-ahead phrase matches exactly (else exit 4, nothing touched) |
| 2 | clean tree at `--expected-commit`; migration manifest equals `--expected-manifest-sha256` |
| 3 | `/etc/voting` targets name the production database with the right roles |
| 4 | database and record file absent (else exit 3); five roles present and attributes match matrix |
| 5 | `CREATE DATABASE`, `db/bootstrap/0001_roles.sql`, `db/bootstrap/0002_extension_function_privileges.sql`, owner `schema_owner` (via `runuser -u postgres` when root) |
| 6 | `scripts/migrate.sh` applies the final migrations with their fingerprints |
| 7 | `scripts/check_migration_fingerprints.sh --production` must say `comparison=ok` |
| 8 | one singleton election row in status `draft` |
| 9 | zero proof as `schema_owner`: 1 draft election, 0 voters marked voted, 0 ballot rows |
| 10 | writes `/etc/voting/production-creation.record` (mode 0600): commit, manifest, election id, per-file migration digests; no URL, password or voter data |

If a step fails after step 5 the half-built database is left exactly as it is and reported. Do not
drop it. Report to the operator; any recovery needs his separate authorization.

## After creation

1. Copy the record's commit and `manifest_sha256` into `PROGRESS.md`.
2. Restart `voting.service` so the app uses the production targets, and run the deployed smoke checks.
3. Author positions and candidates and import the roster through the admin pages, then freeze.
4. T245 (before opening): set the chairman-approved total `window_minutes` and set `session_minutes` to 10
   through the stepped-up admin paths and record the read-back (`tasks.md:657`). The creation script leaves the
   stored defaults (480 and 20) alone on purpose.
5. Open only through `admin_open_election`, whose own refusal and zero report require 0 voted and 0
   ballot rows at that moment. The creation-time zero proof does not replace it.
6. Any later fingerprint mismatch is a hard stop; never edit `schema_migrations`.

## What is not proven (cloud)

- A real run: `CREATE DATABASE`, bootstrap, migrations on a fresh database, the election insert and
  the zero proof have not been executed by this task. Cloud tests use a fake `psql` and only prove
  the refusals and the checks before any connection.
- Reading the `/etc/voting` files with real ownership, and the cluster-role precondition on the VM.
- That `voting.service` works against the new database.
Run the dry run, then the real run, on the VM once the operator gives the go-ahead.
