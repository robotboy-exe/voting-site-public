# Standby failover kit for election day (T269)

Election day is the configured date. The public name is `vote.example.edu`. This file says what to do if
the production VM is lost for good, and what the operator must ask the commission before anyone votes
again. **Nothing in it has been run on any server.** Every time is an estimate, not a measurement.
Section 6 lists what is not verified.

The kit has three parts: this document, `scripts/push_backup_to_standby.sh` (copies the newest
encrypted backup to a second host), and the existing `scripts/backup.sh`, `scripts/restore_scratch.sh`
and `scripts/deploy.sh`.

## 1. Which failures need the standby

| Failure | What happens | Action | Standby? |
| --- | --- | --- | --- |
| The Gunicorn service crashes | `deploy/systemd/voting.service` has `Restart=always`, `RestartSec=5s`. | Nothing. Watch `systemctl status voting`. If it keeps crashing, read the journal; that is a bug, not a lost VM. | No |
| PostgreSQL stops | Not covered by a restart policy in this repo (the stock Ubuntu unit restarts on a clean start only; not checked here). | `sudo systemctl restart postgresql`, then `systemctl status voting`. | No |
| The VM is hung or unreachable but exists | Voters get timeouts. The database on its disk is intact. | Reboot from the Oracle Cloud console (Instance, Reboot; use Force reboot only if the soft reboot does not return). Services and timers start at boot (they are enabled). Check `/healthz` and the admin dashboard afterwards. | No |
| The VM, its disk or its Oracle account access is gone and the console cannot bring it back | The database is lost. | Fail over (sections 2 to 5). | **Yes** |

Rule of thumb: if the Oracle console still shows the instance and a reboot can be tried, try it first.
A reboot costs a few minutes and loses no votes. A failover loses every vote after the last backup
(section 4). Decide to fail over only when the operator is sure the primary will not return in time.

A reboot or restart does not change the data, so none of the commission questions in section 4 apply.

## 2. Build a fresh Ubuntu 24.04 VM from the repository's own steps

Best done **before** election day as a pre-built standby, so that on the day only sections 3 and 5
remain. A second Oracle Always Free VM (same shape: about 954 MB RAM, 1 OCPU) is the assumption; the
standby must be a different host and, ideally, a different account or region than the primary. That
choice is the operator's.

The steps below are the ones already used for the primary. Follow the files, not memory:

1. **OS, timezone, PostgreSQL 18, settings, firewall, Caddy:** `docs/VM.md`, Steps 0 to 6 and "Host
   layout". Ubuntu 24.04, PostgreSQL major version 18 (same as the primary, because the dump is
   restored into the same major version), `Africa/Lagos`, the `voting.conf` settings in Step 4. Open
   TCP 80 and 443 in the Oracle security list **and** in the VM firewall (Step 5). Both layers.
2. **Code:** the frozen, published commit only. `docs/VM.md` records that the primary received it by streaming `git archive`; do not repeat that
   on a new host: with no `.git`, `scripts/deploy.sh` records the commit as `unknown` (`deploy.sh:60,79`) and its final gate cannot `git clone --local`
   the checkout (`run_vm_test_gate.sh:158`). Transfer a complete clone at the commit published at the code freeze, so the standby runs the same bytes
   (`docs/new-vm-bringup.md` Section 6.1, which also removes `origin`), and confirm with `git rev-parse HEAD` that it is that commit.
3. **Roles:** the dump refers to the five cluster roles (`schema_owner`, `voter_app`, `admin_app`,
   `reporting`, `close_role`). On the primary they were created when a test database was
   bootstrapped (`docs/VM.md`, "PostgreSQL state"). Create them the same way with
   `scripts/bootstrap_db.sh <test database name> postgres`, which refuses the production names, using
   **new** passwords for this host (the five `*_DB_PASSWORD` variables are needed only for roles that
   do not exist yet). The standby's passwords need not equal the primary's.
4. **Environment files in `/etc/voting`:** `migrate.env`, `voting.env`, `close.env`, `backup.env`,
   `admin.env` with the modes in `docs/VM.md` ("Environment files"), then `scripts/check_env.sh`.
   These files are **not** in the backup and not in the repository. The standby needs, from the operator's
   own safe copy kept off the primary VM: the app `SECRET_KEY`, `ADMIN_PASSWORD_HASH`,
   `ADMIN_TOTP_SECRET` (without it nobody can log in to the admin site), and the backup passphrase.
   If the operator does not hold these off the primary, the failover cannot complete; check that **now**.
   Do not paste any of them into chat, a ticket or the repository. Database URLs in the standby's
   files name the production database name (the one in the primary's `migrate.env`; `voting_production`
   is the script default) and `localhost`.
5. **Candidate pictures:** they are not in the database or in git. Copy the digest-named
   `candidates/*.webp` files into `/opt/voting/app/static/candidates/` from where they were prepared,
   then run `scripts/verify_candidate_images.py`. Keep a copy off the primary VM.
6. **Application and timers:** `scripts/deploy.sh`. Before running it on this host, confirm the file
   is the current one: `grep -n 'render-only' scripts/deploy.sh` must show the `--render-only` case
   handler near the top (see `docs/held-findings.md`, 2026-11-08 entry: an old copy on the primary
   started a full deploy when given `--render-only`). Pre-stage the standby against a name that
   resolves to the standby, for example an `vm.example.org` name as in `docs/VM.md` Step 6
   (set that as `VOTING_URL`; see `docs/hostname.md`), so the certificate path works before the real
   name moves. The deploy ends with the isolated test gate; its run time on this VM is unknown.
7. **Hold the close timer:** after the deploy, run
   `sudo systemctl stop voting-close.timer voting.service` on the standby and leave them stopped.
   The close timer fires every minute (`OnCalendar=*-*-* *:*:00`) and would close a restored election
   whose time has passed, before the commission has decided anything (section 4).
8. **Backup receiving account:** create a user `voting-push` on the standby with no password and no
   shell access beyond what rsync needs, and a directory it may write (say `/srv/voting-standby`,
   owner `voting-push`, mode 0700). On the primary, create a dedicated key
   (`ssh-keygen -t ed25519 -N '' -f /etc/voting/standby_ed25519`, mode 0600, never used for anything
   else). Install the public half in the standby user's `authorized_keys` restricted, for example:

   ```text
   restrict,from="<primary public IP>",command="rrsync -wo /srv/voting-standby" ssh-ed25519 AAAA... voting-push-to-standby
   ```

   `rrsync` ships with rsync (Ubuntu: `/usr/bin/rrsync` or under the rsync docs; confirm the path on
   the standby). `-wo` makes the key write-only and confined to that directory. With such a key the
   env value `STANDBY_DEST_DIR` is `.`. Pin the standby's host key on the primary:
   `ssh-keyscan -t ed25519 <standby host> > /etc/voting/standby_known_hosts` and **check the
   fingerprint against the standby's console** before trusting it.
9. **The push script's env file** `/etc/voting/standby.env` (root, mode 0600; paths and names only,
   no secret value):

   ```bash
   STANDBY_HOST='<standby host or IP>'
   STANDBY_USER='voting-push'
   STANDBY_SSH_KEY='/etc/voting/standby_ed25519'
   STANDBY_KNOWN_HOSTS='/etc/voting/standby_known_hosts'
   STANDBY_DEST_DIR='.'
   ```

   Test: `sudo /opt/voting/scripts/push_backup_to_standby.sh --dry-run` (checks everything locally,
   connects nowhere), then once without `--dry-run`, then look at `ls -l` on the standby.
10. **Schedule during voting.** The nightly backup (`voting-backup.timer`, 02:15) is far too coarse
    for election day: the gap in section 4 would be up to a day. Run the backup and the push every
    5 minutes **during the voting window only**. As root on the primary, add a drop-in and a push
    timer (text below; not tested):

    ```ini
    # /etc/systemd/system/voting-backup.timer.d/voting-day.conf   (remove after close)
    [Timer]
    OnCalendar=
    OnCalendar=*-*-* *:00/5:00
    ```

    ```ini
    # /etc/systemd/system/voting-push-standby.service
    [Unit]
    Description=Push newest encrypted backup to the standby
    After=voting-backup.service
    [Service]
    Type=oneshot
    ExecStart=/opt/voting/scripts/push_backup_to_standby.sh
    ```

    ```ini
    # /etc/systemd/system/voting-push-standby.timer
    [Unit]
    Description=Push the newest backup to the standby every 5 minutes
    [Timer]
    OnCalendar=*-*-* *:02/5:00
    AccuracySec=10s
    [Install]
    WantedBy=timers.target
    ```

    The push is offset by two minutes from the backup so it picks up a finished file. `OnCalendar=`
    on its own line clears the nightly value; run `systemctl daemon-reload` and
    `systemctl list-timers 'voting-*'` to see the result. A 5-minute `pg_dump` plus `gpg` on a
    1 OCPU VM that is also serving voters adds load that has not been measured; look at `free -m`
    and the dashboard after the first few runs and lengthen the interval if voters feel it.
    Each run writes a new file in `/var/backups/voting` (about 288 per day) and the standby gets
    each one; check the file size and disk space after the first runs.
    `voting-push-standby.service` is installed by hand and is not covered by `check_env.sh`,
    `deploy.sh` or any test.

Estimate for building the standby from nothing: 1.5 to 3 hours (OS and PostgreSQL 45 min, code and
roles 20 min, env files and pictures 20 min, deploy with the gate 20 to 60 min). Not measured.

## 3. Restore the latest encrypted backup into the production database name

The backup is a plain-format `pg_dump` encrypted with `gpg --symmetric` (AES256), file
`/srv/voting-standby/<UTC timestamp>.sql.gpg` on the standby. The passphrase is **typed by the operator**
at the standby's terminal. It is never stored on the standby, never put in an env file, never passed
as an argument, never written in chat.

There is no script for restoring into the production name: `scripts/restore_scratch.sh` refuses it on
purpose. The commands below do the same thing by hand. Run them as root on the standby over an
interactive SSH session (a terminal is needed for the passphrase prompt).

1. **Pick the newest file and look at it.**

   ```bash
   ls -l /srv/voting-standby/ | tail -3
   NEWEST=$(ls /srv/voting-standby/*.sql.gpg | sort | tail -1); echo "$NEWEST"
   ```

   The name is a UTC timestamp; write it down. It tells the commission how old the data is.
   (`/var/backups/voting` on the standby holds nothing unless the standby had its own backups.)
2. **Optional but recommended, about 2 to 5 minutes: prove the file first.**
   `sudo /opt/voting/scripts/restore_scratch.sh "$NEWEST"` and type the passphrase. It restores into a
   scratch database, compares, and drops the scratch database. Its PASS (possibly with N/A for an
   open election) says the file decrypts and loads; see `docs/restore-runbook.md`.
   If it fails, try the next older file: `ls /srv/voting-standby/*.sql.gpg | sort | tail -2 | head -1`.
3. **Create the empty production database.** Use the same name the primary used (the database in the
   primary's `/etc/voting/migrate.env`; written here as `voting_production`). It must not exist yet;
   if it does, stop and ask the operator. The standby's pre-staging should have used a test database name,
   not this one.

   ```bash
   sudo -u postgres psql -X -v ON_ERROR_STOP=1 -c 'CREATE DATABASE voting_production TEMPLATE template0 OWNER schema_owner'
   ```

4. **Decrypt and load in one pipe; no plaintext file is written.** gpg asks for the passphrase on the
   terminal; the operator types it.

   ```bash
   gpg --no-symkey-cache --pinentry-mode loopback --decrypt "$NEWEST" \
     | sudo -u postgres psql -X -q -v ON_ERROR_STOP=1 -d voting_production
   ```

   Do not add `--passphrase`. On a wrong passphrase gpg stops and nothing is loaded. If psql reports an
   error, do not retry into the same database; drop it (`dropdb voting_production`, only on the standby
   and only now, while it holds nothing real) and start again from step 3, or use an older file.
   Do not paste the psql error into chat: PostgreSQL errors can quote rows.
5. **Check the result** (counts only):

   ```bash
   sudo -u postgres psql -X -d voting_production -c "SELECT status, scheduled_opens_at, closes_at FROM election"
   sudo -u postgres psql -X -d voting_production -c "SELECT count(*) AS voters, count(*) FILTER (WHERE has_voted) AS voted FROM voter"
   ```

   Record `voted`. The primary's last dashboard reading, if anyone saw it, gives the size of the gap.
   Then `scripts/check_migration_fingerprints.sh` (run as in `PROGRESS.md`) and `scripts/check_env.sh`.
6. **Point the services at it and start the app only.** Make sure `voting.env`, `close.env` and
   `migrate.env` on the standby name `voting_production`, then `sudo systemctl start voting.service`.
   Leave `voting-close.timer` **stopped** (section 2, step 7) until the commission has decided.
   Check `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/healthz` returns 200.

Estimate: 10 to 20 minutes for a small database, including typing and checks. The dump size and the
restore time on this hardware are unknown.

If the standby will serve voters before DNS moves (section 5), do not announce anything yet.

## 4. What the commission must decide about votes after the last backup

A vote cast after the last backup that reached the standby is **gone**. The restored database is
consistent with itself: for each voter it holds either the vote and `has_voted = true`, or neither. So
nobody is counted twice and no ballot is half there. But a voter who voted inside the gap now has
`has_voted = false` on the standby and **can vote again**, and no record on the standby says who they
are. The system cannot list them. (The Gmail and paper-register reconciliations are dormant, per
`AGENTS.md`.)

The size of the gap is: time since the newest backup file's timestamp, plus the time it took to notice
and fail over, up to the time the standby accepts votes. With the 5-minute schedule and a push that
works, expect the file to be at most about 5 to 10 minutes old at the moment the primary died; the time
spent deciding and building is the larger part. If the push had not been running, the newest file is the
02:15 nightly one and the gap is the whole day so far.

the operator should put these to the commission chairman **before** reopening the site. They are the
commission's decisions, not the system's, and not the operator's alone:

1. **Extend the voting window** so the people in the gap have time to come back. Whether that is possible
   depends on timing: `admin_extend_election` (`db/migrations/0043_derived_grace_lifecycle.sql`) works
   only while the election is `open` and the database clock is **before** the published close time `T`.
   After `T` it returns `too_late`. So the standby must be serving **before T** for this to be an option.
   The extension needs the normal admin login and step-up code, so the admin secrets in section 2, step 4
   must be on the standby. Extending is also the only supported way; there is no supported way to reopen
   an election that has passed `T` or closed.
2. **Announce the outage** in the channels voters already use: voting was interrupted from about
   `<last backup time>` to `<time back>`; if you voted during that period and now see the ballot again,
   vote again; if you see "Your vote is already recorded", you are counted. This recovers people who
   notice. It cannot recover people who saw a confirmation, believe they are done and never come back.
3. **Accept the loss** and say so in the published report: some votes cast in the stated period may not
   be counted. Whether the margins make that acceptable is for the commission.
4. **Something else** (for example a rerun). Out of scope here; nothing in this repository supports it,
   and no database edit should be improvised on the day.

The commission also decides who is told and in what words. A session that was open when the primary
died is not valid on the standby if `SECRET_KEY` differs, and a voter who was in the middle of a ballot
simply logs in again; a new login voids the old session. Both are harmless.

Whatever is decided: write the decision, the backup timestamp used, the time the standby went live, and
the new close time in `PROGRESS.md` (names and times only; no voter data).

Only after the decision, and after any extension is done, start the close timer:
`sudo systemctl start voting-close.timer`. If `T` plus the session window has already passed when the
timer starts, the next minute's run closes the election at once. Do not start it before then unless the
commission has chosen to accept that outcome.

## 5. Switch the A record for `vote.example.edu`

1. **Before election day:** find the TTL of the current A record at the DNS provider and lower it to 300
   seconds (or the provider's minimum) **at least one old-TTL ahead of the election**, so resolvers have
   already dropped the long value. A TTL lowered during the outage does nothing for resolvers that
   already cached the old one. Look for an `AAAA` record too; a stale `AAAA` pointing at the dead VM
   would keep IPv6 clients on it. Remove it or point it at the standby.
2. **At failover**, after section 3 is done and the commission has chosen: change the A record to the
   standby's public IP. the operator owns the DNS account; the agent cannot do this.
3. **Set the hostname on the standby.** In the standby's `/etc/voting/voting.env` set
   `VOTING_URL=https://vote.example.edu` (`docs/hostname.md`). Caddy needs the real name to resolve to
   the standby before it can obtain a certificate (Let's Encrypt must reach the server by that name), and
   `scripts/deploy.sh` refuses while the name does not resolve. Check from the standby and from the operator's
   phone on mobile data: `getent ahosts vote.example.edu` (it must print the standby's IP). Then
   `sudo /opt/voting/scripts/deploy.sh`, or, if only the name changed and the app is already running,
   re-render and reload Caddy as `docs/hostname.md` describes. Preview first with
   `scripts/deploy.sh --render-only` (only after the grep in section 2, step 6).
   Do not retry certificate issuance in a loop: Let's Encrypt limits repeated failures
   (`docs/VM.md`, Step 6).
4. **Expected delay.** The record itself changes at the provider within about a minute. After that,
   clients see the new address once their resolver's cached copy expires: up to the old TTL, and with
   a 300 s TTL most clients move within about 5 to 15 minutes. Some resolvers and some mobile networks
   keep records longer than the TTL; plan for a tail of voters who still reach the dead address for an
   hour or more. During that time the certificate issuance on the standby can also be delayed. These
   figures are general DNS behaviour, not measured for this domain or its provider.
5. **Check:** `curl -sI https://vote.example.edu/healthz` from outside, a phone on mobile data, and
   the admin login. Compare the DNS answer with the standby's public address (`curl -s ifconfig.me` run
   on the standby, or the Oracle console).

Because DNS is the slow part, the commission decision (section 4) and the DNS change should be started
**in parallel**; the site can be held back by leaving `voting.service` stopped until the decision is made.

## 6. Checklist, times and what is not verified

Times are estimates for a pre-built standby; the "from nothing" figure in section 2 applies if there is
none. Start the clock at the moment the operator decides the primary is lost.

| # | Step | Estimate | Done when |
| --- | --- | --- | --- |
| 0 | Try the Oracle console reboot first (section 1) | 5 to 10 min | Reboot returned or console shows the instance gone |
| 1 | Tell the commission chairman that failover has started and that votes after the last backup may be lost | 5 min | Chairman acknowledged |
| 2 | Start DNS TTL/record work in parallel (section 5, items 1 to 3 as far as possible) | 5 min to start; propagation 5 to 60 min | A record changed |
| 3 | Pick the newest file; write down its timestamp (section 3, step 1) | 2 min | Timestamp recorded |
| 4 | Prove the file with `restore_scratch.sh` (optional) | 2 to 5 min | PASS, or an older file chosen |
| 5 | Create the production database, decrypt and load with the typed passphrase | 5 to 10 min | `voted` count read and recorded |
| 6 | `check_migration_fingerprints.sh`, `check_env.sh`, `voting.service` started, `/healthz` 200 | 5 min | All green |
| 7 | Commission decision (section 4); extension done if chosen and before `T` | 10 to 30 min, depends on people | Decision written down |
| 8 | Set `VOTING_URL`, deploy or reload Caddy, certificate issued | 5 to 20 min (after DNS resolves) | `https://vote.example.edu/healthz` returns 200 |
| 9 | Start `voting-close.timer`; confirm the close time on the admin dashboard | 2 min | Timer active, close time as decided |
| 10 | Announce (section 4, option 2 if chosen); record times in `PROGRESS.md` | 5 min | Posted |
| 11 | After close: delete the standby copies when the absolute expiry passes (below) | 5 min | `/srv/voting-standby` empty |

Total with a pre-built standby, if the people decide quickly: roughly 45 to 90 minutes from the decision
to voters reaching the new site, DNS tail not included. These are guesses.

**Dispute-window expiry applies to the standby too.** A dump holds identifying data. `scripts/retention.sh`
deletes the primary's dumps at `closed_at + dispute_window_days`; it does not touch the standby, and the
write-only key cannot delete there. When that date arrives (or if the failover never happens and
the election closes normally), the operator deletes the files in `/srv/voting-standby` by hand, and turns off
the 5-minute timers (`systemctl disable --now voting-push-standby.timer`, and remove the backup drop-in).
Also delete the standby's copy of the pictures and env files if the standby is being decommissioned.

### Not verified

- Nothing in this document or in `scripts/push_backup_to_standby.sh` has run on any server. The script's
  logic is covered by hermetic tests with stub `ssh` and `rsync` (`tests/test_t269_push_backup_to_standby.py`).
  A real rsync over SSH, a real `rrsync` forced-command key, the checksum verification against a real
  remote, the systemd units above and the 5-minute drop-in are all untested. The `rrsync` path, option
  support (`-wo`) and whether `--dry-run --checksum` works against an `rrsync -wo` receiver must be tried
  once on the real pair of hosts before election day.
- The manual restore into the production name (section 3, steps 3 and 4) has never been executed. The
  real `pg_dump` to `gpg` to restore round trip has not run anywhere (`docs/restore-runbook.md`).
- The standby build (section 2) has not been done; the times are guesses. The deploy script's behaviour on
  a host with a restored production database, and whether its isolated test gate behaves there as on the
  primary, are untested.
- The load of a 5-minute `pg_dump` and `gpg` on the 1 OCPU VM during voting is unmeasured; the VM already
  shows heavy CPU steal in load runs (`docs/held-findings.md`).
- Whether the commission wants any of the options in section 4 is not known. `admin_extend_election`'s
  `too_late` and `not_open` results are read from the migration, not run for this scenario.
- DNS delay figures are general, not measured; the DNS provider, current TTL and any `AAAA` record are
  not known to this repository.
- Whether the operator holds the admin TOTP secret, password hash, `SECRET_KEY`, backup passphrase and the
  candidate pictures off the primary VM is unknown. If not, failover cannot finish.
- Oracle account or capacity limits on creating a second Always Free VM are not checked.
