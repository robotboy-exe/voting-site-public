# Election-day runbook: operating the vote

Prepared 2026-11-13 from `origin/site-favicon-final` (`70ff997`). Documentation only. For the person who operates the vote on the scheduled election day on the new VM. Several repo documents still say "the election date"
(`AGENTS.md:7`, `docs/standby-failover.md:3`); the date is configuration, not code (`AGENTS.md:144`).

Every rule below names the file that states it. **UNKNOWN** marks anything the repository does not cover; those items are listed in Section 11. Nothing here has been run on the new VM. Setup of the VM itself is in
`docs/new-vm-bringup.md`; what the host owner can reach is in `docs/host-owner-access-facts.md`.

**Short forms used for sources:** `AGENTS` = `AGENTS.md`; `CONST` = `.specify/memory/constitution.md` (v2.0.3); `SPEC` = `specs/001-online-student-election/spec.md`; `OPS` = `specs/001-online-student-election/contracts/operations.md`;
`EDIT` = `docs/election-state-edit-rules.md`; `RESTORE` = `docs/restore-runbook.md`.

## 1. Who does what

- **The chairman credential is one shared pair: password plus an authenticator-app code.** Up to two admin sessions at once; a successful third login ends the oldest. Each session has its own token, idle timeout and step-up state (`AGENTS:102`, `SPEC` FR-017 line 208).
  Defaults: idle sign-out 15 minutes, a fresh code lasts 5 minutes (`db/migrations/0002_schema.sql:17-18`; both settable while draft on `/admin/settings`).
- **A fresh authenticator code is typed beside the action button** for the sensitive actions: roster freeze or change, ballot save and freeze, schedule, **open, extend, close, certify** (`app/admin/routes.py` `_code_problem`; `AGENTS:102`; `docs/ballot-helper.md` "Saving needs step-up"). Have the authenticator device in hand.
- **The root operator** (the operator) runs the host commands in this runbook with `sudo`. The service account `voting` only runs the app and the close timer (`deploy/systemd/voting.service`, `voting-close.service`).
- **Observers** watch the chairman's display in person. There is no observer login, credential or page (`AGENTS:7,98`, `CONST` V line 47).
- Every admin action is written to an append-only log with actor `chairman` (`AGENTS:102`); the page is `/admin/actions` (`app/admin/routes.py:1832`).

## 2. Before opening

Tick each item and write the result (names, counts, times, hashes only) in `PROGRESS.md`. No voter data goes into it (`OPS:337-339`).

### 2.1 The host
| # | Check | How | Expect | Source |
| --- | --- | --- | --- | --- |
| 2.1.1 | App running | `systemctl is-active voting.service` | `active` | `docs/new-vm-bringup.md` Section 10 |
| 2.1.2 | Three timers | `systemctl list-timers 'voting-*'` | `voting-close.timer` (every minute), `voting-backup.timer` (02:15), `voting-retention.timer` (03:30) | `deploy/systemd/*.timer` |
| 2.1.3 | Health | `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/healthz`, and `GET https://<host>/` from a phone on mobile data (never POST `/login`) | `200` | `scripts/deploy.sh:266` |
| 2.1.4 | Environment files | `sudo /opt/voting/scripts/check_env.sh` | `PASS: environment verified.` The three URL files must all name `voting_production`; `check_env.sh` does not compare them (`docs/held-findings.md:105`), so check with the P6 snippet in `docs/new-vm-bringup.md` | `docs/production-cutover.md:33-36` |
| 2.1.5 | Migration fingerprints | `( set -a; . /etc/voting/migrate.env; set +a; cd /opt/voting && ./scripts/check_migration_fingerprints.sh --production --no-write )` | `comparison=ok`. A mismatch after production creation is a hard stop; never edit `schema_migrations` | `OPS:273-276`, `scripts/check_migration_fingerprints.sh` |
| 2.1.6 | Production record exists | `sudo ls -l /etc/voting/production-creation.record` | one file, mode 0600; its commit and manifest are copied into `PROGRESS.md` | `docs/production-cutover.md:71,78` |
| 2.1.7 | Disk and memory | `df -h /` and `free -m` | space for the database and dumps; memory comfortable, swap not in use as a plan | `AGENTS:31`, `OPS:485` |
| 2.1.8 | Clock | the admin "Current Time" is database time; compare it with a trusted clock | agrees | all timing uses the database clock (`AGENTS` hard rule 8, `SPEC` FR-016). Time synchronisation on the new VM is **UNKNOWN** (nothing in the repo configures it) |
| 2.1.9 | Pre-election encrypted backup | `sudo /opt/voting/scripts/backup.sh` | `[backup] wrote /var/backups/voting/<UTC>.sql.gpg (... AES256, mode 0600)` | `OPS:183` ("keep the dump before election day"), `scripts/backup.sh:115` |
| 2.1.10 | Deployed commit published | the code is frozen; `git -C /opt/voting rev-parse HEAD` is the published hash. An emergency code fix needs the operator's approval, a full probe re-run and a newly published hash | recorded | `OPS:464-469` |
| 2.1.11 | Code and migrations unchanged | no `deploy.sh` run after the production database exists unless the migrations are byte-identical | – | `scripts/migrate.sh:47-51` |

### 2.2 The election data (all through the admin pages)
Rules for what can be edited and when: `EDIT` (table lines 21-32 of that file).

1. **Roster.** UTF-8 CSV with the exact header `matric_number,name`; every name required; upload on `/admin/roster` (2 MB limit in the route, `EDIT:38`); a repeated or existing matric returns `conflicts` and writes nothing. **Freeze the roster**: it locks bulk import, publishes the roster hash and the roster-verification counts (on `/verify`) (`AGENTS:70`, `SPEC` FR-019). Check the count against the registry.
   After the freeze, individual additions are still possible until close, each needing an authorization reference (`/admin/roster/add-voter`, `EDIT:24` row "one at a time"); name and matric are then immutable.
2. **Ballot.** Positions and candidates on `/admin/ballot` (form editor, or the JSON helper `docs/ballot-helper.md`). Replacing the ballot replaces everything (`EDIT` row "Ballot positions"). No Abstain; a one-candidate position is pre-selected and locked ("automatic yes", `AGENTS:143`). Pictures are optional: WebP about 400 px, at most 100 KB, stored under SHA-256 names; upload and delete are draft-only (`AGENTS` hard rule 5).
   **Freeze the ballot**, or leave it to the Open action, which freezes it automatically (`EDIT:63-80`). The ballot hash, which includes picture digests, becomes public only when Open commits (`AGENTS:70`).
3. **Settings (while draft only; locked at open).** Opening time (a not-before gate), **total voting window** in minutes (default 480, form maximum 1440), **time per voter** `session_minutes` (default 20), `results_audience` (`voters` default or `admin_only`), dispute period in days (default 14, range 1 to 365), idle and fresh-code minutes. Read each value back and record it (T245, `docs/production-cutover.md:81-83`). T245 (`specs/001-online-student-election/tasks.md:657`, unticked) asks for the chairman-approved total window and `session_minutes` 10 instead of the stored 480/20 defaults; the approved production values are **UNKNOWN** (not in the repository). After Open nothing here changes except the extension (`EDIT:30-32`).
   The automatic close time is **opening + total window + time per voter** (grace always equals the session window and is not a separate setting, `AGENTS:144`, `SPEC` FR-014 line 203).
4. **Open gates (all enforced by the database)** (`EDIT:63-75`): roster frozen, non-empty and the hash recomputed matches; ballot valid and the hash matches; the current database time is not earlier than the scheduled opening (`not_open_yet`); **zero report**: no voter marked voted and no ballot row; every picture matches its digest (checked by the app route); step-up code and the confirmation box.

### 2.3 What is not covered
Voter announcements, the support arrangement for voters who cannot log in (the help desk is dormant, `AGENTS:80`), who attends, and when to tell voters the link are **UNKNOWN** (not in the repository).

## 3. Opening (only through the admin Open action)

- **Nothing opens automatically.** The scheduled opening is only a not-before gate (`AGENTS:144`, `SPEC` FR-014, `docs/auto-open-design-note.md:3-5`). Automatic opening was assessed and is **not** built.
- **Action:** `/admin/election` card "Open Election": tick "I understand, and I want to open the election now.", type a fresh authenticator code, press "Open Election Now" (`app/templates/admin/election.html:149-178`, `app/admin/routes.py:1354-1422`).
- **What it does:** starts voting at once; stores the **actual** opening time from the database clock; sets `closes_at = actual opening + total window` and publishes the closing time, the window and the ballot fingerprint on the public verification page; locks all settings. A late opening keeps the full window (`SPEC` FR-014; `election.html:152-160`).
- **Expect:** "Election opened <time>. Voting lasts <N> minutes, until <time>." Then record the actual opening time, the closing time, the "Closes by itself" time shown on the Voting Controls page, and the ballot hash.
- **If refused:** the page shows the reason in plain words (`app/admin/routes.py:58-76`), for example "it is not yet the scheduled opening time", "freeze the roster first", "you cannot do this at this stage" (zero report failed). Fix the cause; do not work around it (`AGENTS:142`, "stop and report").
- **After opening:** log in as a test is **not** allowed with a real voter's matric. UNKNOWN whether a tester roster entry should exist; the repo gives none.

## 4. During voting

### 4.1 What to watch
- **Admin dashboard and `/admin/results`:** registered, voted, turnout and live count-only tallies per position. The page reloads itself every 45 seconds (`AGENTS:53,97`, `SPEC` FR-019). Voters and the public see no voted, turnout or tally counts during voting (`CONST` V).
- **A successful dashboard or results refresh keeps that admin session active.** Each 45-second reload
  passes through `require_admin` and advances `last_seen_at`, preventing idle sign-out while the page stays
  open and requests keep succeeding. It does not renew the fresh-code period, and a failed or suspended
  refresh or a third successful login can still end the session (`app/templates/admin/dashboard.html:6-16`,
  `app/templates/admin/results.html:6-16`, `app/admin/routes.py:156-216`,
  `db/migrations/0008_admin_session_functions.sql:143-155`,
  `db/migrations/0044_two_admin_sessions.sql:36-46`).
- **Host, by hand** (the app has no external monitoring, `OPS:477-487`): `systemctl is-active voting.service`; `free -m`; `df -h /`; `systemctl list-timers 'voting-*'`; `journalctl -u voting.service -n 50 --no-pager`; `journalctl -u caddy -n 50 --no-pager` for certificate trouble.
  The close timer logs "not due yet ... nothing to do" every minute until the close time; that is normal (`scripts/close_election.sh:128-131`).
- **Alerts are only these:** a failed systemd unit, a failed `voting-close.timer` run, a Caddy certificate failure, and disk or memory checked by hand (`OPS:477-487`). No alert contains a matric number, name, code, token, email or choice.
- **Capacity risk:** no VM has passed the 200-voter load gate; the old VM failed it under heavy CPU steal (`docs/held-findings.md:85-91`). The new VM's behaviour is **UNKNOWN**.
- **Voter-side facts that explain tickets:** login is by matric alone; a failed login gives one generic message; a second login voids the first session; a voter who already voted sees "Your vote is already recorded" without counts; an unexpired session that started before the closing time may still finish (`AGENTS:73-74`, `AGENTS:82-91`).

### 4.2 What must not be touched
- **Do not run superuser or owner SQL against the election database.** The administrator does not look at ballot-linking data, and any superuser use during voting is written into the reconciliation report (`CONST` I lines 20-21). "Never touch the production election database destructively without the operator's explicit go-ahead" (`AGENTS:140`).
- **Do not change code, migrations, units, timers, the Caddyfile or the env files.** Code is frozen (`OPS:464-469`); `deploy.sh` restarts the service and runs migrations. Whether a service restart during voting is acceptable is **UNKNOWN** (the repo does not say; `cast_vote` writes nothing before it validates and commits as one transaction, `AGENTS:82-91`).
- **Do not stop or edit `voting-close.timer`** or `/etc/voting/close.env`: the close is scheduled outside the app and is the normal way to close (`AGENTS:95`, `SPEC` FR-015).
- **Do not create `/etc/voting/retention-go-ahead` yet** and do not run `retention.sh` by hand (`OPS:168-171`, `RESTORE:81-82`).
- **Do not share the dashboard on a screen others can see.** A console holder who knows when a person voted can infer that person's choice; the commission decided admins see live tallies (`CONST` I line 26). The chairman may not learn which matrics have voted (`SPEC` FR-028).
- **Do not run `restore_scratch.sh` or other heavy jobs during voting.** The repo is silent; this is a caution, not a repo rule (`docs/held-findings.md:85-91` shows the VM was CPU-starved under load).

### 4.3 What you may do
- **Extend the voting window** (`/admin/election`, "Extend Voting Time"): enter a new closing time (election time, e.g. `the election date 18:00:00`), a reason and a fresh code. It works only while the election is open, **only before the current closing time**, only to a **later** time; it never shortens, never changes the session window, and recomputes the total window from the actual opening (`app/admin/routes.py:1426-1502`, `db/migrations/0057_actual_open_window.sql:444-446`, `EDIT:31`, `SPEC` FR-014). After the closing time has passed it returns `too_late` (`app/admin/routes.py:66`).
- **Add one voter** after the roster freeze, with an authorization reference (`/admin/roster/add-voter`, `EDIT` row "one at a time"). It appears in the temporary close addendum for review (`OPS:329-334`).
- **Open a second admin session** on another device (two are allowed, `AGENTS:102`).
- If the whole VM is lost: `docs/standby-failover.md` (written for an Oracle pair and **never run**; it needs adapting, and votes after the last backup are lost, section 4 of that file).
- **There is no in-app emergency pause or early-close control.** The "Close Election" button (card "Close the Election
  If It Did Not Close by Itself") still returns `too_early` before `closes_at` plus the session window. To suspend the web
  application, the root operator can run `sudo systemctl stop voting.service`; this takes both voter and
  admin pages offline but does not mark the election closed or stop `voting-close.timer`. The clock keeps
  running while the service is stopped: the timer still closes the election at `closes_at` plus the session
  window through the database (`scripts/close_election.sh:99-108`), the extension cannot be used because it
  is an admin-page action that works only before `closes_at`
  (`db/migrations/0057_actual_open_window.sql:444-446`), and an admin session with no successful request for
  the idle time (15 minutes by default) ends, so after a restart the chairman signs in again with a fresh
  code (`db/migrations/0008_admin_session_functions.sql:143-155`). The repository
  does not define safe restart or in-flight-request behaviour (`app/templates/admin/election.html:208-225`,
  `db/migrations/0053_voter_names_roster.sql:450-460`, `tests/test_lifecycle_functions.py:285-295`,
  `deploy/systemd/voting.service:6-15`, `deploy/Caddyfile.template:21`).

## 5. Close

**Order after the vote.** After the vote, always in this order: close (the timer does it), certify the results with a fresh authenticator code, run `sudo /opt/voting/scripts/backup.sh` by hand, then copy that backup, the certified results and the candidate pictures off the host. Sections 5 to 8 follow this order; the restore proof in Section 7 checks the new backup and does not change it.

- **Normal close:** `voting-close.timer` runs `scripts/close_election.sh` every minute as `voting` using `close_role`; the database function `close_election('scheduler')` refuses until **`closes_at` + the frozen session window** on the database clock, takes `FOR UPDATE` on the election row so it waits for in-flight votes, closes exactly once and answers `already_closed` afterwards (`scripts/close_election.sh:1-31`, `AGENTS:95`, `SPEC` FR-015). No ballot lands after close.
- **Evidence:** `journalctl -u voting-close.service --since "<time>" --no-pager` shows `closed (actor scheduler): closed_at=<time> roster_additions_hash=<hash>` (`scripts/close_election.sh:123`). Write both values in `PROGRESS.md`; the additions hash is published when close commits (`OPS:304-308`).
  The admin Election page then shows status Closed. Voters see the polls-closed page; eligible voters can log in by matric to see results only when `results_audience` is `voters` (`SPEC` FR-026).
- **Recovery close (exceptional):** if the timer did not close by the time, the admin Voting Controls page has the card "Close the Election If It Did Not Close by Itself" (button "Close Election") with a reason and a fresh code. As the card says, the database refuses it with `too_early` before `closes_at` + the session window, the same gate as the timer (`db/migrations/0053_voter_names_roster.sql:457-460`, `tests/test_lifecycle_functions.py:285-296`). It is a recovery for a timer that did not run, not a way to end voting sooner. Closing cannot be undone.
- If the timer shows failed runs: `systemctl status voting-close.service`, `journalctl -u voting-close.service`; the usual error text is "see the PostgreSQL server log" (`scripts/close_election.sh`). The PostgreSQL log is `/var/log/postgresql/postgresql-18-main.log` (path on the PGDG layout, `docs/new-vm-bringup.md` 3.2).

## 6. Review and certify (a fresh authenticator code)

1. **Reconciliation page** `/admin/reconciliation` (available only after close): ten checks, shown to the chairman in plain words (`app/admin/routes.py:1677-1688`): one vote per position for each voter who voted; no position with more votes than voters; no vote naming an unknown candidate; voted not above registered; published closing time equals the closing time used; published window equals the window used; extra time equals the time per voter; closed at or after closing time plus session window; number of late additions matches the recorded additions; the late-additions fingerprint matches a fresh calculation.
   Observers watch the chairman's display in person (`AGENTS:98`, `OPS:321-339`).
2. **Late-additions list** `/admin/reconciliation/addendum` (`app/admin/routes.py:1736`): holds **names and matrics**, is temporary, and is deleted with the other names when the dispute period ends (`app/templates/admin/reconciliation_addendum.html`). Check every entry against the registry, its authorization reference and its audit action ID; confirm the additions hash matches (zero additions equals the SHA-256 of zero bytes) (`OPS:329-334`). Never copy this list into `PROGRESS.md` or any permanent record (`OPS:337-339`).
3. **Certify** (`/admin/reconciliation`, "Certify Results"; tick the box, type a fresh code; `app/admin/routes.py:1771-1829`): writes the **permanent** tally snapshot and reconciliation snapshot, with no names, and the chairman's attestation. It works only after close, once (`already_certified` afterwards) (`db/migrations/0050_active_results_reconciliation.sql:228-300`).
   It does **not** stop on a failed check: if any assertion failed it records `discrepancies_noted` with the failed names instead of `no_discrepancy` (same file). Look before you press it.
4. Record only the redacted counts, hashes, assertions and the attestation in `PROGRESS.md` (`OPS:337-339`). Certified results are what the permanent record keeps (`SPEC` FR-023, line 218).

## 7. Encrypted backup, then a restore proof

1. **Back up by hand immediately after certification:** after the page reports successful certification,
   run `sudo /opt/voting/scripts/backup.sh`. Certification does not trigger a backup, and the automatic
   timer is nightly only (`app/admin/routes.py:1800-1819`, `deploy/systemd/voting-backup.timer:4-10`,
   `scripts/backup.sh:1-30`). `pg_dump` of one consistent snapshot is piped straight into
   `gpg --symmetric --cipher-algo AES256`; no plaintext dump is written. Result:
   `/var/backups/voting/<UTC timestamp>.sql.gpg`, mode 0600, directory `root:root` 0700.
   The passphrase is `BACKUP_PASSPHRASE` in `/etc/voting/backup.env` on the same host (`scripts/backup.sh:20-21`). The nightly timer (02:15) also writes dumps. All dumps hold identifying data and ballots (`OPS:188`).
   A nightly dump that lands after close but before certification holds no certified snapshot, so its restore proof prints N/A for the tally comparison (`RESTORE:62-68`); it does not replace this run.
2. **Prove it restores:** `sudo /opt/voting/scripts/restore_scratch.sh /var/backups/voting/<file>.sql.gpg`, passphrase typed at the prompt (`RESTORE:15-30`). A PASS that also compares the tally with the certified snapshot needs a backup taken **after close and certification**; a PASS with an N/A line is not that proof (`RESTORE:62-68`). Expected last line `restore_scratch: RESULT: PASS`.
   This round trip has never been run on any server (`RESTORE:9-11`). If it fails, keep the backup, do not run retention, and follow the table in `RESTORE:84-95`.
3. If a backup is refused: "the absolute expiry (closed_at + dispute window) has passed and identifying rows still exist; no new dump is written" (`scripts/backup.sh:89`).

## 8. Copy everything off the host

**The repository gives no procedure for this step.** `AGENTS.md` and the docs do not describe copying a dump, the certified results or the pictures to another machine, except the standby kit for dumps and the statement that pictures and secrets must be kept off the VM (`docs/standby-failover.md:51-61`). What follows is what the repo says about each item; the mechanism is **UNKNOWN**.

| Item | Where it is on the host | What the repo says | Mechanism in the repo |
| --- | --- | --- | --- |
| Encrypted dump(s) taken after certification | `/var/backups/voting/<UTC>.sql.gpg` | Binary GnuPG symmetric files; contain identifying data and ballots, so they expire with the dispute window (`OPS:188`, `SPEC` FR-023) | Only `scripts/push_backup_to_standby.sh` (rsync of the newest dump to a second host over SSH with a pinned host key and a restricted key; **never run on a server**, `docs/standby-failover.md:320-327`). Otherwise **UNKNOWN** |
| Backup passphrase | `/etc/voting/backup.env` (`root:root` 0600) | Must be held **off** the VM or the dumps cannot be opened if the host is lost (`docs/standby-failover.md:51-55,339-340`) | none; **UNKNOWN** how the operator stores it. Never send it with the dump |
| Certified results | database tables `tally_snapshot`, `reconciliation_snapshot`; displayed on `/admin/results` and `/admin/reconciliation`; the hashes are shown after certify | Retained permanently, redacted (`SPEC` FR-023). No export function or ballot export exists (`AGENTS:97`) | none; **UNKNOWN** how to take them off the host (the dump contains them) |
| Candidate pictures | `/opt/voting/app/static/candidates/<sha256>.webp` | Not in git (`.gitignore`) and not in the dump (the dump holds only digests); the restore proof checks them (`RESTORE:36,76-77`) | none; `docs/standby-failover.md:59-61` says keep a copy off the VM |
| Env files and secrets | `/etc/voting/*.env` | Not in the backup and not in the repository (`docs/standby-failover.md:51-55`) | none; **UNKNOWN** |
| Published hashes and the `PROGRESS.md` record | the repository checkout | roster hash at freeze, ballot hash at open, additions hash at close, deployed commit hash (`OPS:304-308`) | `PROGRESS.md` |

After copying, verify each copy against the original (for example `sha256sum` on both sides, `ADDED`, not from the repo). Whether a restore from the off-host copy works is **UNKNOWN**.

## 9. Retention after the vote

All of this is driven by the database: **absolute expiry = `closed_at` + `dispute_window_days`**, compared on the database clock (`scripts/retention.sh:1-10`, `OPS:154-176`). The default is 14 days; for a close on the election date that is about the retention expiry date (arithmetic, not a repo value).

| When | What happens | Source |
| --- | --- | --- |
| Before close | `retention.sh` exits and changes nothing | `scripts/retention.sh:92-102` |
| After close, before expiry | nothing is deleted; "dispute window of N days has not elapsed" | `scripts/retention.sh:103-106` |
| Daily 03:30 timer | runs `retention.sh` as root; schedule comes from the database | `deploy/systemd/voting-retention.timer` |
| At or after expiry, **with** `/etc/voting/retention-go-ahead` | `purge_identifying_data` runs: deletes voter sessions, ballots (`selection`), voters, the late-additions addendum, security events, admin actions and admin sessions. It first requires complete certified snapshots (else status `incomplete_snapshots`, exit 1, "the chairman must certify"). The permanent snapshots are untouched | `scripts/retention.sh:110-146`, `db/migrations/0022_retention_functions.sql` (`purge_identifying_data`) |
| At or after expiry, **without** the go-ahead file | the purge is refused, nothing is deleted from the database, exit 0 | `scripts/retention.sh:145` |
| At or after expiry, either way | **every** `*.sql.gpg`, `*.sql.gpg.tmp` and `*.sql` in `/var/backups/voting` is deleted, whatever the day it was written. An election that was never certified loses its dumps at expiry too | `scripts/retention.sh:148-157`, `docs/held-findings.md:50-52` |
| After expiry | `backup.sh` refuses to write a new dump while voter rows still exist | `scripts/backup.sh:78-91` |
| After the purge | all voters and sessions are gone, so no voter can read results; admins read the certified snapshot | `OPS:173-176` |

- **The go-ahead file** is the operator's explicit decision: a regular file `/etc/voting/retention-go-ahead`, not a symlink, owned by root, with no group or other write bit (`scripts/retention.sh:111-120`, `OPS:168-171`). The content is not specified (**UNKNOWN**; only existence, type, owner and mode are checked). Create it only when the purge is wanted and the results are certified and copied.
- **Copies off the host must be destroyed at the same deadline** (`SPEC` FR-023 names "database dumps, and backup archives"). The scripts only delete inside `/var/backups/voting`; the standby kit says the operator deletes the standby copies by hand and turns the 5-minute timers off (`docs/standby-failover.md:313-318`). Deleting any other copy (laptop, phone, cloud drive) is manual and has no tool (**UNKNOWN**).
- **Not covered by any retention rule:** candidate pictures, the env files and secrets, the Caddy and journal logs, the PostgreSQL log, the `voting_test` rehearsal data and its dumps (they sit in the same backup directory under timestamp names and are deleted with the others at the expiry computed from the production election), and the whole host after the trial. All **UNKNOWN**.
- **The host's lifetime:** whether the hosted VM lasts past the expiry date is **UNKNOWN**. If it ends earlier, the purge cannot be run and the host owner holds the disk (`docs/host-owner-access-facts.md`).

## 10. Quick reference of commands (root unless noted)

```bash
systemctl is-active voting.service
systemctl list-timers 'voting-*'
journalctl -u voting-close.service --since "<time>" --no-pager     # close evidence
sudo /opt/voting/scripts/check_env.sh
sudo /opt/voting/scripts/backup.sh                                   # encrypted dump
sudo /opt/voting/scripts/restore_scratch.sh /var/backups/voting/<file>.sql.gpg   # typed passphrase
sudo /opt/voting/scripts/retention.sh                                # do not run by hand before the expiry decision
```

## 11. UNKNOWN (not covered by the repository)

1. How the certified results, the pictures and the dumps are to be copied off the host, where to, and by whom (no procedure exists; only the optional, never-run standby push for dumps).
2. Where the backup passphrase, the admin secrets and `SECRET_KEY` are stored off the host.
3. Time synchronisation (NTP) on the new VM, and a check that its clock is right.
4. Whether restarting `voting.service` during voting is acceptable.
5. Voter announcements, the support arrangement, staffing and who attends the close review.
6. What the retention-go-ahead file should contain (only its type, owner and mode are checked).
7. Deletion of copies outside `/var/backups/voting`, of pictures, env files and logs, and decommissioning of the host disk.
8. Whether the trial outlasts the expiry (about the retention expiry date at the default 14 days).
9. Capacity of the new VM under real arrival; the VM that preceded it failed the load gate.
10. Whether a tester entry should exist on the production roster for a pre-open check of the voter flow (the repo allows only synthetic matrics on `voting_test`, `docs/load-test-realistic.md:97`).
11. The standby/failover plan for the new setup (the existing kit is Oracle-specific and unrun).
12. The chairman-approved production values for the total window and `session_minutes` (T245 names `session_minutes` 10, `tasks.md:657`; the spec's approved-value assumption is recorded there as missing).
13. Whether a browser tab left on the dashboard keeps refreshing when the phone or PC screen is locked or the tab is in the background (the 45-second refresh is a `<meta>` tag, `app/templates/admin/dashboard.html:7`; browser behaviour is outside the repository).
