# VM.md: current and fallback VM records

## Part A: VM (current)

The current VM was reconfirmed as 4 vCPUs, 3915 MiB RAM, no swap and a
60 GB disk. The new VM is meant to be identical, but its specifications must be
confirmed when it is created.

### SSH access

The PC's SSH config provides the `vm.example.org` host entry, including its identity file.
Do not print or record the key or its passphrase. The agent uses:

```bash
VMSSH="ssh vm.example.org"
$VMSSH 'hostname && whoami'
```

Expected: `vm.example.org` and `root`.

### Host layout

| Item | Owner / mode | State |
| --- | --- | --- |
| `voting` service user | system user; home `/opt/voting`; shell `/usr/sbin/nologin` | present |
| `/opt/voting` | `root:voting`, `0755` | application source present |
| `/opt/voting/.venv` | `root:voting`, `0755` | Python 3.12 virtual environment present |
| `/etc/voting` | `root:voting`, `0750` | present |
| `/var/log/voting` | `voting:voting`, `0750` | present |

### Candidate-picture backup before a deploy

Candidate pictures are not in Git or in the database backup. Before replacing the VM
checkout, copy them to the PC with non-deleting `rsync`, then compare regular-file counts:

```bash
mkdir -p "$HOME/voting-pictures"
rsync -a vm.example.org:/opt/voting/app/static/candidates/ "$HOME/voting-pictures/"

vm_picture_count="$(ssh vm.example.org \
  'find /opt/voting/app/static/candidates -maxdepth 1 -type f -printf . | wc -c')"
pc_picture_count="$(find "$HOME/voting-pictures" -maxdepth 1 -type f -printf . | wc -c)"
printf 'VM candidate pictures: %s\nPC candidate pictures: %s\n' \
  "$vm_picture_count" "$pc_picture_count"
test "$pc_picture_count" -eq "$vm_picture_count"
```

This election currently has `9` pictures. A different VM count is something to inspect,
not an error by itself; only a mismatch between the PC and VM counts fails this check.
The command has no `--delete` option and does not remove PC-side files.

## Part B: Oracle VM (fallback)

Recorded as found at commit 70ff997. Not verified since. The apex DNS record currently points at the VM, not at Oracle.

The Part A SSH alias, expected hostname and `root` user, hardware inventory,
`root:voting` checkout ownership rows and candidate-picture backup target do not apply
to Oracle. The current count of nine pictures has not been verified on Oracle. Use the
recorded Oracle values below instead.

The complete historical file follows verbatim, apart from the one-line "Oracle only" note added directly under its first heading.

<!-- oracle-verbatim-start -->
# VM.md: VM setup and stub deploy runbook

> **Oracle only.** This whole section is the record of the old Oracle VM as of commit 70ff997; it is not the VM (Part A above), and the procedure for a new VM is `docs/new-vm-bringup.md`.

For the coding agent. Run from the WSL Ubuntu project folder (`~/projects/voting`). This covers tasks T070 to T074 and T069 in `specs/001-online-student-election/tasks.md`. Read `AGENTS.md` first. Do nothing outside this file: no app code, no database roles, no migrations.

## Rules

- Evidence first. Run the read-only check, record its output in `PROGRESS.md`, then act on what it shows. Do not guess.
- Never print, store or commit secrets. Do not paste the SSH key or passphrase anywhere.
- No destructive commands. Do not flush firewall rules; add rules only. Do not run `do-release-upgrade`.
- If anything differs from what this file expects, stop and report the evidence to the operator.
- The VM is empty and single-purpose (about 954 MB RAM, 2 GB swap).

## Step 0: SSH access (the operator does this once per shell)

The key is passphrase-protected, so the agent cannot type the passphrase. the operator runs, in the shell the agent uses:

```bash
eval "$(ssh-agent -s)" && ssh-add ~/.ssh/id_ed25519
```

Then the agent uses (no alias in non-interactive shells):

```bash
VMSSH="ssh -i ~/.ssh/id_ed25519 operator@203.0.113.10"
$VMSSH 'hostname && whoami'
```

Expected: `vm.example.org` and `ubuntu`.

## Step 1: Evidence (T070, read-only)

```bash
$VMSSH 'cat /etc/os-release | head -4; free -m; df -h /; python3 --version; apt-cache policy postgresql | head -5; apt-cache policy caddy | head -5; timedatectl | head -4; sudo iptables -L INPUT -n --line-numbers; systemctl is-active ufw'
```

Record the full output in `PROGRESS.md`. the operator's login banner showed Ubuntu 24.04.5 LTS and "System restart required", so expect that, but confirm from the output.

## Step 2: Updates and reboot

```bash
$VMSSH 'sudo apt update && sudo apt -y upgrade'
```

Ask the operator before rebooting. Then `$VMSSH 'sudo reboot'`, wait about a minute, and confirm `$VMSSH 'uptime && ls /var/run/reboot-required'` shows no restart pending.

## Step 3: PostgreSQL 18 (T071)

Local development runs PostgreSQL 18.6. The VM must run the same major version (18).

Read the `apt-cache policy postgresql` output from Step 1:

- If the candidate is already major 18, install `postgresql`.
- Otherwise, add the official PostgreSQL apt repository and install `postgresql-18`. Use the PostgreSQL project's own script: `sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh` (install the `postgresql-common` package first if the script is missing), then `sudo apt -y install postgresql-18`.

Do not upgrade the operating system to get PostgreSQL 18.

Then:

```bash
$VMSSH 'sudo timedatectl set-timezone Africa/Lagos; timedatectl | head -4; psql --version; sudo systemctl is-active postgresql'
```

## Step 4: PostgreSQL settings (T074)

Create `/etc/postgresql/18/main/conf.d/voting.conf` with the settings from `specs/001-online-student-election/contracts/operations.md` ("PostgreSQL configuration"):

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
timezone = 'Africa/Lagos'
```

Restart PostgreSQL, then verify each value, including `SHOW timezone` (expected `Africa/Lagos`), with `SHOW` through `sudo -u postgres psql`. If PostgreSQL rejects any value (for example `log_connections = on` in version 18), report the exact error and do not change the value yourself. Record the `SHOW` output in `PROGRESS.md`.

## Step 5: Firewall (T072)

Two layers, both required:

1. Oracle Cloud network rules: the operator adds ingress rules in the OCI console for TCP 80 and 443 from `0.0.0.0/0` on the instance's subnet security list or NSG. The agent cannot do this from the VM. Ask the operator to confirm it is done.
2. The VM's own firewall: from the Step 1 output, find where the REJECT rule sits in the INPUT chain. Insert ACCEPT rules for TCP 80 and 443 above it (`sudo iptables -I INPUT <line> -p tcp --dport 80 -j ACCEPT`, same for 443), then persist them (`netfilter-persistent` or the equivalent already on the host). Show `sudo iptables -L INPUT -n --line-numbers` before and after.

## Step 6: Caddy and the stub (T069)

The final hostname is undecided. For today's test only, use a hostname that resolves to the VM's IP, for example `203-0-113-10.vm.example.org`, so Let's Encrypt can issue a certificate. This is not the official hostname.

1. Install Caddy 2 from the official Caddy apt repository (check `apt-cache policy caddy` from Step 1 first).
2. Caddyfile:

```text
203-0-113-10.vm.example.org {
    respond "stub ok" 200
}
```

3. `caddy validate`, reload, then check:

```bash
curl -sI https://203-0-113-10.vm.example.org | head -5
```

If certificate issuance fails, read the Caddy journal (`journalctl -u caddy --no-pager | tail -30`), report the exact error, and do not retry in a loop (Let's Encrypt limits repeated failures).

4. the operator opens the same URL on a phone over mobile data and reports what he sees.

## Step 7: Record and stop

- Write the steps and results in `docs/deploy-stub.md` and `PROGRESS.md`.
- Report to the operator: OS and PostgreSQL versions, the `SHOW` values, the firewall before/after, the `curl` result and the phone result.
- Stop. Do not install the application.

## State after the pre-election checkpoint provisioning

This records names, paths, modes and state only. Secret values are not recorded here.

### Host layout

| Item | Owner / mode | State |
| --- | --- | --- |
| `voting` service user | system user; home `/opt/voting`; shell `/usr/sbin/nologin` | present |
| `/opt/voting` | `voting:voting`, `0755` | application source present |
| `/opt/voting/.venv` | `voting:voting`, `0755` | Python 3.12 virtual environment present |
| `/etc/voting` | `root:voting`, `0750` | present |
| `/var/log/voting` | `voting:voting`, `0750` | present |

### Environment files

| Path | Owner / mode | Variable names | State |
| --- | --- | --- | --- |
| `/etc/voting/bootstrap.env` | `root:root`, `0600` | `SCHEMA_OWNER_DB_PASSWORD`, `VOTER_APP_DB_PASSWORD`, `ADMIN_APP_DB_PASSWORD`, `REPORTING_DB_PASSWORD`, `CLOSE_ROLE_DB_PASSWORD` | written for bootstrap, then deleted after the zero-hit PostgreSQL log scan |
| `/etc/voting/migrate.env` | `root:root`, `0600` | `MIGRATE_DATABASE_URL`, `PGPASSWORD` | present |
| `/etc/voting/voting.env` | `root:voting`, `0640` | `SECRET_KEY`, `VOTING_CODE_HMAC_KEY`, `DATABASE_URL_VOTER`, `DATABASE_URL_ADMIN`, `DATABASE_URL_REPORTING`, `ELECTION_TIMEZONE` | present; `load_config()` passed as `voting` |
| `/etc/voting/close.env` | `root:voting`, `0640` | `CLOSE_DATABASE_URL` | present |

`/etc/voting/admin.env` was not written. `REPORTING_PASSWORD`, `GMAIL_ADDRESS`,
`GMAIL_APP_PASSWORD`, `ADMIN_PASSWORD_HASH` and `ADMIN_TOTP_SECRET` were not written.
`REPORTING_PASSWORD` is the observer results passphrase, not a database password; the
user chooses it at close as specified by
`specs/001-online-student-election/contracts/http-admin.md:254-256`.

### PostgreSQL state

- The `local all all` rule in `/etc/postgresql/18/main/pg_hba.conf` changed from `peer`
  to `scram-sha-256`; the `local all postgres peer` rule remains.
- The pre-change backup is
  `/etc/postgresql/18/main/pg_hba.conf.before-voting-probe`.
- Only the test database `voting_probe` was bootstrapped and migrated.
- The cluster-wide roles are `schema_owner`, `voter_app`, `admin_app`, `reporting` and
  `close_role`.

### Code and probes

- Commit `21ec6d8` was transferred by streaming `git archive HEAD` over SSH into
  `/opt/voting`. No Git remote, pull or overlay was used on the VM.
- All 11 registered probes passed on the VM with the real psycopg 3 driver.
- The probe process used `PROBE_DATABASE_URL`, `PROBE_VOTER_URL`, `PROBE_ADMIN_URL`,
  `PROBE_REPORTING_URL` and `PROBE_PG_LOG`. The runner does not read `PROBE_CLOSE_URL`.
- Probe 10 read `/var/log/postgresql/postgresql-18-main.log`.

### Database rebuild scripts

- `scripts/rebuild_probe_db.sh`: strictly rebuilds the approved `voting_probe` test database.
- `scripts/rebuild_test_db.sh`: strictly rebuilds the approved `voting_test` deployed test database using explicit `--confirm voting_test`. Refuses production and template names, refuses while sessions are active, and preserves cluster roles. When run as root, superuser calls automatically dispatch via `runuser -u postgres --`. After migration and fingerprint verification, a guarded rehearsal initializer automatically inserts one clean singleton draft election row into `voting_test` (refusing any other database), so admin login succeeds immediately.

### Rehearsal reset order (on the VM, as root)

1. Stop application services to close active connections:
   ```bash
   sudo systemctl stop voting.service voting-close.timer voting-close.service
   ```
2. Run the rehearsal reset script:
   ```bash
   sudo ./scripts/rebuild_test_db.sh --confirm voting_test
   ```
   The reset leaves candidate pictures in `app/static/candidates/` in place (the script touches the database only).
3. Restart application services:
   ```bash
   sudo systemctl start voting.service voting-close.timer
   ```
4. Log in through the admin console to configure and conduct the rehearsal election.

## VM test tools

Installed on the VM on during setup for the real-browser tests. This section records what the
VM operations report from that run stated. It was not verified from this repository or by a
later session, and the exact install commands were not recorded in the repo.

| Item | As reported |
| --- | --- |
| Node.js | 22.x, from the NodeSource signed apt repository (key fingerprint `6F71 F525 2828 41EE DAF8 51B4 2F59 B5F9 9B1B E0B4`) |
| npm | 10.9.9 |
| Playwright | 1.65.0, installed under `/opt/voting-tools` (root-owned, not writable by the `voting` user) |
| Browser | Chromium only (Chrome for Testing 158.0.8127.18, Playwright revision 1254) |
| Browser cache | `/opt/voting-tools/browsers` |
| Disk used | about 719 MiB |
