# New VM bring-up: fresh Linux VM to green smoke test, rehearsal-lite, reset, production

Prepared 2026-11-13 from `origin/site-favicon-final` (`70ff997`). Documentation only: no code, script,
template, test or migration was changed. The vote is the scheduled election day; production moves to a new Linux VM
(hosted Linux VM). `docs/VM.md` Part A records the current VM as
4 vCPUs, 3915 MiB RAM, no swap and a 60 GB disk and says the replacement is meant to be identical but must be
confirmed when it is created. Its address, SSH port and trial end date are not known to the repository; every
unconfirmed fact is marked **UNKNOWN** and collected in Section 12.

Read with: `docs/new-vm-host-references.md` (what is tied to the old host), `docs/election-day-runbook.md`,
`docs/host-owner-access-facts.md`.

Existing `docs/VM.md:<line>` citations in the original 2026-11-13 body use commit `70ff997`'s
line numbers; that exact historical file is preserved in `docs/VM.md` Part B. Citations of
`app/admin/routes.py`, `app/voter/routes.py` and `app/__init__.py` were re-checked against `0b85e04`
(those three files changed after `70ff997`; of `scripts/`, `deploy/` and `db/` only `scripts/load_test.py` did, so the script, unit file and migration citations stand).

## Known hazards on a fresh VM

- **The deployment database is not bootstrapped by the normal deploy path.** What happens: `deploy.sh`
  reaches `migrate.sh` with the configured database and role already expected to exist. Its later test gate
  bootstraps only an isolated disposable cluster. Avoid it: complete Section 8 before the first deploy.
  Proof: `scripts/deploy.sh:122-137,289-291`, `scripts/migrate.sh:17-25`,
  `scripts/run_vm_test_gate.sh:158-178` and `scripts/bootstrap_db.sh:66-100`.
- **A dirty checkout is printed, not rejected.** What happens: after an optional pull, `deploy.sh` runs
  `git status --short` but does not test its output, so dirt alone does not stop deployment. Avoid it:
  require the command to print nothing before deploying. Proof: `scripts/deploy.sh:60-76`.
- **Deploy does not install Pillow.** What happens: Pillow is deliberately absent from both requirements
  files, while deploy installs only `requirements.lock`. Already-compliant WebP uploads still work without
  it, but JPEG/PNG re-encoding and `prepare_candidate_image.py` need it. Avoid it: when that image workflow
  is required, install Pillow by hand into `/opt/voting/.venv` after the venv exists and verify the import.
  Proof: `scripts/deploy.sh:108-120`, `tests/test_prepare_candidate_image.py:97-100`,
  `app/candidate_upload.py:13-16,145-156` and `scripts/prepare_candidate_image.py:4-5,22-27`.
- **Deploy does not create `/var/backups/voting`.** What happens: the sandboxed backup and retention units
  name that path as writable, but deploy creates only the candidate and log directories. Avoid it: create
  the root-owned mode-0700 directory in Section 4 before either unit starts. A successful direct root run
  of `backup.sh` can also create it. Proof: `scripts/deploy.sh:160-194`,
  `deploy/systemd/voting-backup.service:21-23`, `deploy/systemd/voting-retention.service:22-24` and
  `scripts/backup.sh:93-95`.
- **The checkout must include real Git metadata.** What happens: an archive has no `.git`, records the
  deployed commit as `unknown`, cannot satisfy production's clean-tree check and cannot be cloned by the
  final gate. An `origin` remote makes deploy attempt `git pull --ff-only`. Avoid it: transfer a complete
  ordinary clone and, for this private no-credentials VM transfer, remove `origin` as Section 6.1 says.
  Proof: `scripts/deploy.sh:60-80`, `scripts/run_vm_test_gate.sh:158` and
  `scripts/create_production_db.sh:123-127`.
- **`[CADDY OK]` can come from the old DNS target.** What happens: DNS only has to resolve; the check then
  requests the public hostname and accepts any HTTP 200-499 response. Before DNS points to the new VM, the
  old host can answer and the message does not prove the new VM has a certificate. Avoid it: after the DNS
  repoint, confirm the certificate itself and repeat the external HTTPS check against the new VM. Proof:
  `scripts/lib_caddy_host.sh:121-139,180-186` and `scripts/deploy.sh:251-259`.
- **Only the apex address is provisioned.** What happens: `www.vote.example.edu` was reconfirmed as
  having no DNS record, while Caddy renders one configured hostname and no alias or redirect. Avoid it: use
  `https://vote.example.edu` in every announcement. Proof: `deploy/Caddyfile.template:5-8`,
  `scripts/lib_caddy_host.sh:91-104` and `docs/hostname.md:3-9`.
- **Ubuntu package maintenance can act without deploy.** What happens: Ubuntu 24.04 unattended upgrades
  run independently, and its packaged `needrestart` default automatically restarts affected services; a
  pending kernel reboot marker can also exist. Avoid surprise: check the APT timers and
  `/var/run/reboot-required` during bring-up and before voting; the operator decides the policy. No setting is
  recommended here. Proof on the current host:
  `/etc/apt/apt.conf.d/20auto-upgrades:1-2` and `/usr/share/doc/needrestart/README.Ubuntu:1-5`.

## 0. How to read this file

Each step has: **Who** (root = `sudo`/root shell; `voting` = the service account; nobody types as `voting`
by hand in this runbook, it only runs the app and the close timer), **Command**, **Expect**, **Verify**,
**Could go wrong**, and **Proof**.

**Proof labels** (what the repository itself says about a real run):

| Label | Meaning |
| --- | --- |
| `PROVEN-OLD` | Recorded in the repo as run on the old Oracle VM (`vm.example.org`), at the commit or step named. |
| `PARTIAL` | An older form of the step ran on the old VM; the current form (later commits) has no recorded run. |
| `NEVER` | The repo says it has never run on a real server or cluster. |
| `NOT RECORDED` | The repo has no evidence either way. |
| `ADDED` | A command or check I added for this runbook. It is not in the repo and was not run. |

Nothing in the original step sequence was run on the not-yet-created replacement VM. Current the VM provider
evidence is recorded in `docs/VM.md` Part A and must be confirmed again on the replacement.

**Hard rules that hold in every step** (`docs/VM.md:7-11`, `AGENTS.md` "Working agreements", `CLAUDE.md`):
evidence first; never print, store or commit secrets (no `set -x`, no `cat` of an env file, no echo of a
password or URL with a password); no destructive commands; do not flush firewall rules (add only); do not run
`do-release-upgrade`; if the host differs from what a step expects, stop and report the evidence.

**Order at a glance**

1. Facts about the host (read-only) 2. OS baseline 3. PostgreSQL 18 4. Accounts and directories
5. Firewall and SSH 6. Code onto the VM 7. Secrets and env files 8. Roles and `voting_test`
9. DNS, Caddy, TLS and `deploy.sh` 10. Smoke checks 11. Rehearsal-lite, reset, production (Sections 11.1 to 11.3)

---

## 1. Facts about the host (read-only)

### 1.1 Evidence check
- **Who:** root (via sudo). **Proof:** `PROVEN-OLD` (`docs/VM.md:30-36`, `docs/deploy-stub.md:9-33`).
- **Command** (from `docs/VM.md:33`, with the SSH pattern of `docs/VM.md:24`; the repo has no `-p` flag because the old VM used port 22):
  ```bash
  cat /etc/os-release | head -4; free -m; df -h /; python3 --version; apt-cache policy postgresql | head -5; apt-cache policy caddy | head -5; timedatectl | head -4; sudo iptables -L INPUT -n --line-numbers; systemctl is-active ufw
  ```
  `ADDED` (read-only, not in the repo): `nproc; systemd-detect-virt; sudo ss -tlnp`.
- **Expect:** nothing is fixed in advance. The old VM showed Ubuntu 24.04.5, 954 MB RAM, 2 GB swap, 48 GB disk,
  Python 3.12.3, ufw inactive, a REJECT rule in INPUT. The replacement is expected to match `docs/VM.md` Part A (4 vCPUs, 3915 MiB RAM, no swap, 60 GB disk) but its values are **UNKNOWN** until confirmed from this output; with no swap, the swap lines of the memory checks show zero.
- **Verify:** record the full output in `PROGRESS.md` (`docs/VM.md:36`), minus anything secret.
- **Could go wrong / decide from it:**
  - RAM and CPU decide whether the sizes in `db/conf.d/99-voting.conf` ("Tuned for a 1 GB RAM VM", line 3), `voting.service` (2 workers x 8 threads) and the
    `run_vm_test_gate.sh` memory guards (refuses under 300 MB available, aborts under 150 MB: lines 141, 57) still fit.
  - The OS decides the PostgreSQL 18 route (Section 3) and the Python version (`requirements.lock` was built for 3.12, `requirements.lock:2`).
  - `systemd-detect-virt` returning a container type (`lxc`, `openvz`) means the deploy's last step may fail: `scripts/run_vm_test_gate.sh:254` needs `unshare --mount --net --pid` and `mount --bind` (**UNKNOWN** whether this VM allows it).

---

## 2. OS baseline

### 2.1 Updates and reboot
- **Who:** root. **Proof:** `PROVEN-OLD` (`docs/deploy-stub.md:35-39`).
- **Command** (`docs/VM.md:41`, `docs/deploy-stub.md:37`): `sudo DEBIAN_FRONTEND=noninteractive apt update && sudo DEBIAN_FRONTEND=noninteractive apt -y upgrade`
  Ask the operator before rebooting (`docs/VM.md:44`), then `sudo reboot`.
- **Expect:** upgrade completes. **Verify:** `uptime && ls /var/run/reboot-required` shows no pending restart (`docs/VM.md:44`).
- **Could go wrong:** a reboot on a trial VM may change nothing but cost minutes; do not run `do-release-upgrade` (`docs/VM.md:9`).

### 2.2 Timezone
- **Who:** root. **Proof:** `PROVEN-OLD` (`docs/deploy-stub.md:45`).
- **Command** (`docs/VM.md:60`): `sudo timedatectl set-timezone Africa/Lagos; timedatectl | head -4`
- **Expect:** `WAT`, UTC+01:00. **Verify:** `timedatectl` shows `Africa/Lagos`.
- **Could go wrong:** the nightly backup and retention timers have no timezone suffix
  (`deploy/systemd/voting-backup.timer:7` `02:15:00`, `voting-retention.timer:9` `03:30:00`), so they follow the system timezone. Probe 41 needs `Africa/Lagos` (`CLAUDE.md`).

### 2.3 Packages the scripts need
- **Who:** root. **Proof:** the PostgreSQL and Caddy installs are `PROVEN-OLD`; the other package names are `ADDED` (the repo names the programs, not the packages).
- **Programs the repo's scripts call** (so the packages must exist): `git` (`deploy.sh:60`, `run_vm_test_gate.sh:158`, `create_production_db.sh:125`);
  `python3` with `venv` (`deploy.sh:112`, and `scripts/pg_conn.sh:17` runs `python3`); `curl` (`deploy.sh:269`, `lib_caddy_host.sh:183`);
  `getent` (`lib_caddy_host.sh:124`); `gpg` and `pg_dump` (`backup.sh:65-66`); `psql`; `sha256sum`; `runuser`, `unshare`, `mount`, `ip`
  (`run_vm_test_gate.sh`); `pg_config` (`run_vm_test_gate.sh:27`); `caddy` (`lib_caddy_host.sh:145`); `iptables`/`netfilter-persistent`
  (`docs/VM.md:93`); `rsync` only for the optional standby (`push_backup_to_standby.sh`).
- **Command (ADDED):** `sudo apt -y install git python3-venv python3-pip curl gnupg ca-certificates` (package names are the Debian/Ubuntu names; `util-linux`, `iproute2`, `coreutils`, `libc-bin` are normally present).
- **Expect / Verify:** `command -v git curl gpg getent unshare runuser ip python3` all print a path; `python3 -m venv --help` works.
- **Could go wrong:** which package supplies `pg_config` on the old VM is not recorded (**UNKNOWN**); on Debian/Ubuntu it normally comes with `libpq-dev`,
  which is the likely route but unverified. Without it the deploy's last step (the gate) stops at its first command.
  Browser tests need Node and Playwright (`docs/VM.md:196-207`, "as reported", install commands not recorded); without them those tests skip as "NOT VERIFIED" (`tests/test_t171_review_browser.py:5`), so they are not required for a green gate.

---

## 3. PostgreSQL 18

### 3.1 Install PostgreSQL 18
- **Who:** root. **Proof:** `PROVEN-OLD` (`docs/deploy-stub.md:41-49`: 18.6-1.pgdg24.04+2 on Ubuntu 24.04).
- **Command** (`docs/VM.md:53`): `sudo apt -y install postgresql-common` if the script is missing, then
  `sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y` and `sudo apt -y install postgresql-18`.
  If `apt-cache policy postgresql` already shows candidate 18, install `postgresql` instead (`docs/VM.md:52`).
- **Expect:** `psql --version` prints 18.x; `systemctl is-active postgresql` prints `active`; cluster `18/main`.
- **Verify:** `psql --version; sudo systemctl is-active postgresql; pg_dump --version` (all 18.x).
- **Could go wrong:** the major version must be 18 (the dump is restored into the same major, `docs/standby-failover.md:36-38`). A `pg_dump` 16 refuses an 18 server
  (`CLAUDE.md` "What cannot run here"), so `backup.sh` fails if the client is not 18. Do not upgrade the OS to get 18 (`docs/VM.md:55`).

### 3.2 Paths the repo expects
Debian/PGDG layout: config `/etc/postgresql/18/main/` (`docs/VM.md:65,155`), socket `/var/run/postgresql/.s.PGSQL.5432`
(`bootstrap_db.sh:14`, `create_production_db.sh:174`, `rebuild_test_db.sh:83`), log `/var/log/postgresql/postgresql-18-main.log` (`probes/run_probes.py:2205`, `docs/VM.md:170`),
OS user `postgres` (`create_production_db.sh:38`, `rebuild_test_db.sh:95-96`, `run_vm_test_gate.sh`). **UNKNOWN** if the new image differs.

### 3.3 Voting settings (must be active before any role password is created)
- **Who:** root. **Proof:** `PROVEN-OLD` (`docs/deploy-stub.md:51-93`, including `log_connections = on` accepted by 18).
- **Command** (the repo template is `db/conf.d/99-voting.conf`, identical to the list in `docs/VM.md:67-84`; it reaches the VM only by hand, `docs/VM.md:65`).
  After the code is on the VM (Section 6): `sudo install -m 0644 /opt/voting/db/conf.d/99-voting.conf /etc/postgresql/18/main/conf.d/voting.conf && sudo systemctl restart postgresql`
- **Expect / Verify** (`docs/VM.md:86`): `sudo -u postgres psql -c "SHOW log_statement;"` is `none`, and likewise `log_min_error_statement = panic`,
  `log_parameter_max_length = 0`, `log_parameter_max_length_on_error = 0`, `log_min_duration_statement = -1`, `track_commit_timestamp = off`, `log_connections = on`,
  `max_connections = 20`, `timezone = Africa/Lagos`.
- **Could go wrong:** if PostgreSQL rejects a value, report the exact error and do not change it yourself (`docs/VM.md:86`). The memory values assume 1 GB (**UNKNOWN** for the new VM).
  Do this **before** Section 8 so that role passwords can never be logged (`log_statement = none`); the old VM scanned the PostgreSQL log for them with zero hits (`docs/VM.md:142`; the scan method is not recorded, **UNKNOWN**).
  Check the file is read: `conf.d` is included by the Debian default `postgresql.conf` (**ADDED** assumption; the `SHOW` values prove it).

### 3.4 Authentication (`pg_hba.conf`)
- **Who:** root. **Proof:** `PROVEN-OLD` as a state (`docs/VM.md:155-158`), reason **UNKNOWN**.
- The old VM changed the `local all all` rule from `peer` to `scram-sha-256`, kept `local all postgres peer`, and saved `pg_hba.conf.before-voting-probe`.
  `operations.md:212-213` says local connections use `scram-sha-256` passwords. Whether the new VM needs it depends on whether the env-file URLs use the Unix socket or `localhost`
  (`.env.example` uses `localhost:5432`; the production URLs are not recorded, **UNKNOWN**). Keep `local all postgres peer`: the scripts reach the superuser through `runuser -u postgres` and peer authentication.
- **Verify listening:** `ADDED`: `sudo ss -tlnp | grep 5432` shows `127.0.0.1` (and `::1`) only. The repo never sets `listen_addresses`; nothing may expose 5432.

---

## 4. Accounts and directories

### 4.1 Service user and directories
- **Who:** root. **Proof:** `PROVEN-OLD` as a recorded state (`docs/VM.md:130-136`); the creating command is not recorded (**UNKNOWN**).
- **Target state** (`docs/VM.md:132-136`, `deploy.sh:164-194`, `operations.md:12-24`):

  | Path | Owner / mode | Created by |
  | --- | --- | --- |
  | user `voting` | system user, home `/opt/voting`, shell `/usr/sbin/nologin` | by hand |
  | `/opt/voting` | after deploy `root:voting`, dirs 0755, files 0644 (executables 0755) | code transfer, `deploy.sh:142-146` |
  | `/etc/voting` | `root:voting` 0750 | **by hand**; `deploy.sh:169-172` fixes ownership only if it exists |
  | `/var/log/voting` | `voting:voting` 0750 | `deploy.sh:191-194` |
  | `/opt/voting/app/static/candidates` | `voting:voting` 0755 | `deploy.sh:163-166` |
  | `/var/backups/voting` | `root:root` 0700 | **by hand, before the first timer run** (see below) |

- **Command (ADDED, from the attributes above):** `sudo useradd --system --home-dir /opt/voting --no-create-home --shell /usr/sbin/nologin voting`;
  `sudo install -d -m 0750 -o root -g voting /etc/voting`; `sudo install -d -m 0700 -o root -g root /var/backups/voting`
- **Verify:** `id voting; stat -c '%U:%G %a %n' /etc/voting /var/backups/voting`
- **Could go wrong:**
  - `/var/backups/voting`: `voting-backup.service:22` and `voting-retention.service:23` set `ReadWritePaths=/var/backups/voting` with `ProtectSystem=strict`.
    `deploy.sh` does not create the directory; `backup.sh:94` does (`install -d -m 0700`) but only once it runs. systemd normally refuses to start a unit whose `ReadWritePaths` entry does not exist
    (status 226/NAMESPACE). This is my reading of systemd, **not verified**; creating the directory first removes the question.
  - A user whose UID differs from the old VM's is harmless; nothing stores a UID.

---

## 5. Firewall and SSH

### 5.1 Firewall: ports that must be open
- **Who:** root. **Proof:** `PROVEN-OLD` on Oracle (`docs/deploy-stub.md:95-116`); the the VM provider panel is **UNKNOWN**.
- Two layers (`docs/VM.md:90-93`): the **provider's network rules** (Oracle used its console; the provider's equivalent is **UNKNOWN**) and the **VM's own firewall**.
  Required inbound: **TCP 80** (ACME challenge for the certificate, `operations.md:313`) and **TCP 443** (voters), plus the SSH port. Nothing else. PostgreSQL (5432) and Gunicorn (8000) are loopback only
  (`voting.service:13`, `deploy/Caddyfile.template:21`).
- **Command** (`docs/VM.md:93`, `docs/deploy-stub.md:98-103`): first `sudo iptables -L INPUT -n --line-numbers`, find the REJECT line, then insert above it:
  `sudo iptables -I INPUT <line> -p tcp --dport 80 -j ACCEPT`, `sudo iptables -I INPUT <line+1> -p tcp --dport 443 -j ACCEPT`, then persist: `sudo netfilter-persistent save` (or the equivalent already on the host).
- **Expect:** the INPUT chain shows ACCEPT for 80 and 443 above the REJECT (`docs/deploy-stub.md:106-116`). **Verify:** rerun the list; from outside, `curl -sI http://<host-or-ip>/` gets an answer after Caddy is up (Section 9).
- **Could go wrong:** add rules only, never flush (`docs/VM.md:9`). `netfilter-persistent` may not be installed (`ADDED`: package `iptables-persistent`). If the image uses ufw or nftables the iptables rows differ (**UNKNOWN**). Opening only the VM firewall is not enough if the provider also filters.

### 5.2 SSH access on the right port
- **Who:** the operator (the operator). **Proof:** `NOT RECORDED` for any port other than 22.
- **What the repo defines:** key-based access with a passphrase-protected key loaded by hand into an agent, then an explicit command without an alias, because aliases do not exist in non-interactive shells (`docs/VM.md:15-26`):
  `eval "$(ssh-agent -s)" && ssh-add <key>` and `VMSSH="ssh -i <key> <user>@<host>"`. The repo records no SSH port other than the standby script's default 22 (`push_backup_to_standby.sh:70`, `STANDBY_SSH_PORT`).
- **UNKNOWN:** the new VM's login user, key, sshd port (the task states the current VM uses 22; the repo does not), whether password login is on, whether root login is allowed, how sshd is configured, and how the provider's console reaches the VM if SSH breaks.
- **Could go wrong (general, not from the repo):** if the sshd port is changed, open the new port in both firewall layers and test it in a second session before closing the first.

---

## 6. Code onto the VM

### 6.1 Transfer a complete clone, then remove `origin`
- **Who:** root on the VM (after the files arrive). **Proof:** `PARTIAL`: the first transfer on the old VM was `git archive HEAD` streamed over SSH, no Git remote (`docs/VM.md:165-166`); how later updates reached it is not recorded (**UNKNOWN**).
- **Why a clone with `.git`, not an archive:** `scripts/run_vm_test_gate.sh:158` does `git clone --local` of the checkout; `scripts/create_production_db.sh:125-127` runs `git status --porcelain` and `git rev-parse HEAD`
  and refuses unless the tree is clean at `--expected-commit`; `deploy.sh:60` only runs its git block when `.git` exists and otherwise records the commit as `unknown` (`deploy.sh:79`). An archive without `.git` therefore deploys but cannot create production or finish the gate.
- **Which commit:** the frozen deploy commit is **UNKNOWN** (to be chosen by the operator). The task states the current VM runs `f1e5d99` or later. `f1e5d99` ("Merge pull request #43 from robotboy-exe/chain-d35") is an ancestor of `70ff997`;
  23 commits sit between them, including changes to `scripts/create_production_db.sh` and `scripts/rebuild_test_db.sh` (git diff of `f1e5d99..70ff997`), so the old VM's copy of those two scripts may be older than this branch.
- **Transfer:** any method that carries the whole working clone including `.git` (mechanism is the operator's choice; the repo does not name one). Exclude `.venv` and any local env or secret files (`.venv` is git-ignored, `.gitignore`).
  Candidate pictures are **not** in git (`.gitignore` ignores `/app/static/candidates/`, T319): copy `app/static/candidates/*.webp` separately if you use pictures (`docs/standby-failover.md:59-61`).
- **Command on the VM (the `origin` removal is the point):**
  ```bash
  sudo git -C /opt/voting remote            # lists origin if the clone kept it
  sudo git -C /opt/voting remote remove origin
  sudo git -C /opt/voting remote            # must print nothing
  sudo git -C /opt/voting rev-parse HEAD    # must equal the frozen commit
  sudo git -C /opt/voting status --short    # must print nothing (candidate pictures are ignored)
  ```
- **Why:** `deploy.sh:64-69` runs `git pull --ff-only` only if `git remote` contains `origin`, and exits 1 ("git pull failed") when it fails. A transferred clone keeps `origin`, the repository is private and the VM has no credentials, so the pull would fail.
  With no `origin`, the deploy takes the checkout as it is (`deploy.sh:63`, comment "else confirm clean tree").
- **Verify:** the three outputs above. Also `ls /opt/voting/scripts/deploy.sh` and `grep -n 'render-only' /opt/voting/scripts/deploy.sh` (the `--render-only` handler near the top, `deploy.sh:30-42`; an old copy on the previous VM started a full deploy when given `--render-only`, `docs/held-findings.md:130-135`).
- **Could go wrong:** git "dubious ownership" if the files belong to another user than the one running git (**ADDED** caution; fix the owner, do not weaken git config). `postgres` must be able to read and traverse the repo for the bootstrap scripts
  (`rebuild_test_db.sh:160-163`, `create_production_db.sh:221-227` refuse otherwise), so do not leave the directory 0700. A later code update has no `origin` to pull from: how to apply it (a new transfer, or a local fetch) is **UNKNOWN** in the repo, and after the production database exists **any** change to `db/migrations/` is a hard stop (`migrate.sh:47-51`).
  Python version on the VM: **UNKNOWN**; `requirements.lock` is hash-pinned for 3.12 and verified only on 3.13 in the cloud (`docs/held-findings.md:24`).

### 6.2 Python virtual environment and Pillow
- `deploy.sh:110-120` creates `/opt/voting/.venv` if missing and runs `pip install --no-deps --require-hashes -r requirements.lock` (needs outbound HTTPS to PyPI). **Proof:** `PARTIAL` (`PROGRESS.md:66`: install under the VM's Python "Not verified").
- **Pillow is not in `requirements.txt` or `requirements.lock`, so `deploy.sh` never installs it** (`grep -i pillow requirements.*` is empty). It is an operator-only dependency (`CLAUDE.md`, `scripts/prepare_candidate_image.py` header).
  Effect: `app/candidate_upload.py:13-17` says that without Pillow the admin upload accepts only WebP files that already fit (400 px, at most 100 KB) and tells the admin that phone photos need "the photo tool".
  If you want JPEG/PNG upload or `scripts/prepare_candidate_image.py`: install Pillow into the venv by hand as root **after** `deploy.sh` has created it (`deploy.sh` re-owns the venv but does not uninstall extra packages): `sudo /opt/voting/.venv/bin/pip install Pillow` (`prepare_candidate_image.py` header: "python3 -m pip install Pillow"). **Proof:** `NEVER` on a VM; Pillow is not recorded as installed on the old VM.
- **Could go wrong:** `voting.service:33` sets `MemoryDenyWriteExecute=true`. Whether Pillow's WebP encoder runs under that sandbox was never tested in the repo (**UNKNOWN**); test an upload on `voting_test`. Pillow versions are not hash-pinned, so this one install is outside the supply-chain pin of `requirements.lock`.

---

## 7. Secrets and env files (without printing anything)

### 7.1 What each file holds
Names and modes from `scripts/check_env.sh:92-107`, `deploy.sh:173-188`, `docs/VM.md:138-151`, `operations.md:12-24`. The repo no longer holds the secrets runbook (removed by the operator on Nov 3, `PROGRESS.md:304`); **how each value is generated is UNKNOWN** in the repo.

| File | Owner / mode | Variable names | Read by |
| --- | --- | --- | --- |
| `/etc/voting/bootstrap.env` (temporary) | `root:root` 0600 | `SCHEMA_OWNER_DB_PASSWORD`, `VOTER_APP_DB_PASSWORD`, `ADMIN_APP_DB_PASSWORD`, `CLOSE_ROLE_DB_PASSWORD` (`bootstrap_db.sh:70-79`; no password for `reporting`) | role creation only; delete afterwards (`docs/VM.md:142`) |
| `/etc/voting/migrate.env` | `root:root` 0600 | `MIGRATE_DATABASE_URL` (role `schema_owner`), `PGPASSWORD` | `deploy.sh`, `migrate.sh`, `backup.sh`, `retention.sh`, `rebuild_test_db.sh`, `create_production_db.sh` |
| `/etc/voting/voting.env` | `root:voting` 0640 | `SECRET_KEY` (at least 32 bytes, `app/config.py:28-32`), `DATABASE_URL_VOTER` (`voter_app`), `DATABASE_URL_ADMIN` (`admin_app`), `ELECTION_TIMEZONE`, **`VOTING_URL`** (`https://<host>`; `deploy.sh` requires it, `check_env.sh` does not check it, `docs/held-findings.md:114-118`) | `voting.service` (systemd `EnvironmentFile`), `deploy.sh` |
| `/etc/voting/admin.env` | `root:voting` 0640 | `ADMIN_PASSWORD_HASH` (checked with `werkzeug.security.check_password_hash`, `app/admin/routes.py:269`), `ADMIN_TOTP_SECRET` (base32, `pyotp`, `app/security.py:59-63`) | `voting.service` (`EnvironmentFile=-`) |
| `/etc/voting/close.env` | `root:voting` 0640 | `CLOSE_DATABASE_URL` (role `close_role`) | `close_election.sh` as `voting`, every minute |
| `/etc/voting/backup.env` | `root:root` 0600 | `BACKUP_PASSPHRASE` (at least 16 characters, `backup.sh:45,63`; **write the value single-quoted**, the file is sourced by bash, `backup.sh:20-21`) | `backup.sh` as root |

- `check_env.sh` also does not compare the database named in the three URL files (`docs/held-findings.md:105`); Section 11.3 adds a non-printing check for that.
- **Reuse versus new:** `docs/standby-failover.md:51-55` says the operator keeps `SECRET_KEY`, `ADMIN_PASSWORD_HASH`, `ADMIN_TOTP_SECRET` and the backup passphrase in a safe copy off the VM. Reusing the old `ADMIN_PASSWORD_HASH` and `ADMIN_TOTP_SECRET` keeps the chairman's authenticator enrolment valid.
  A new `SECRET_KEY` only invalidates open sessions (`docs/standby-failover.md:246-248`). Whether the operator has that copy is **UNKNOWN**.
- Database passwords are **new** on a new host; they need not equal the old ones (`docs/standby-failover.md:47-49`). The password in each URL must equal the one given to the role at creation.

### 7.2 Creating the files without displaying values
- **Who:** root, in an interactive shell. **Proof:** `NOT RECORDED` (method).
- **Pattern, `ADDED`, not from the repo, untested.** The point is that a secret travels only through shell variables and bash builtins (`printf` is a builtin, so it never appears in `ps`), is written straight into a file made under `umask 077`, and is never echoed:
  ```bash
  set +o history; umask 077
  gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }   # prints into the variable only
  SO=$(gen); VA=$(gen); AA=$(gen); CR=$(gen)
  printf 'SCHEMA_OWNER_DB_PASSWORD=%s\nVOTER_APP_DB_PASSWORD=%s\nADMIN_APP_DB_PASSWORD=%s\nCLOSE_ROLE_DB_PASSWORD=%s\n' "$SO" "$VA" "$AA" "$CR" > /etc/voting/bootstrap.env
  printf 'MIGRATE_DATABASE_URL=%s\nPGPASSWORD=%s\n' "postgresql://schema_owner:${SO}@localhost:5432/voting_test" "$SO" > /etc/voting/migrate.env
  # ...voting.env, close.env, admin.env, backup.env the same way; then: unset SO VA AA CR; set -o history
  ```
  `token_urlsafe` output is URL-safe, so the passwords need no percent-encoding in the URLs. Use `chown`/`chmod` from the table in 7.1 afterwards (`deploy.sh:173-188` also re-applies them).
  For `ADMIN_PASSWORD_HASH` and `ADMIN_TOTP_SECRET`, either copy the old values from the operator's safe copy or generate new ones. A new TOTP secret must be shown **once** to the chairman for enrolment in an authenticator app; that is the one place a secret is deliberately displayed, on the chairman's own screen, never in a log or chat. The repo has no script for it (**UNKNOWN**).
- **During rehearsal every database URL names `voting_test`** (`docs/production-cutover.md:33-36`). The environment switch to `voting_production` is Section 11.3.
- **Expect / Verify:** `sudo ./scripts/check_env.sh` prints `PASS: environment verified.` (it prints only `[VARIABLE SET] NAME`, never a value, `check_env.sh:66-88`). `stat -c '%U:%G %a %n' /etc/voting/*.env` matches the table.
- **Could go wrong:** `check_env.sh` demands `backup.env` and `admin.env` (`check_env.sh:98-107`), so `deploy.sh` stops at its preflight (`deploy.sh:198-201`) if either is missing. An unquoted special character in a sourced file breaks `close_election.sh`/`backup.sh` (bash) but not systemd. `bootstrap.env` must be deleted after Section 8.

---

## 8. Roles and the `voting_test` database

### 8.1 First migration and the rehearsal database
- **Who:** root (the script dispatches the superuser calls to the `postgres` OS user with `runuser`, `rebuild_test_db.sh:98-104`). **Proof:** `PARTIAL`: an older form ran on the old VM (`--db-only` as `postgres`, then migrate as root, `docs/held-findings.md:75`); the current `runuser` form (T320, T334) ran only on throwaway clusters in the cloud (`PROGRESS.md:7`) and is **not recorded on any VM**.
- **Why this step first:** `deploy.sh:132-137` refuses without `MIGRATE_DATABASE_URL`, `migrate.sh` needs the database and role to exist, and `deploy.sh` does **not** run `bootstrap_db.sh` (contrary to `operations.md:287-290`). The roles and the database are created here, by the rehearsal-reset script, because `rebuild_test_db.sh` creates missing roles (`bootstrap_db.sh`) when their password variables are set.
- **Command** (`docs/VM.md:185`; the role passwords must be in the environment for first-time creation, `rebuild_test_db.sh:139-152`):
  ```bash
  cd /opt/voting
  ( set -a; . /etc/voting/bootstrap.env; set +a; \
    REHEARSAL_OPENS_AT="<a future timestamptz, e.g. 2026-11-14T09:00:00+01:00>" \
    ./scripts/rebuild_test_db.sh --confirm voting_test )
  ```
  `REHEARSAL_OPENS_AT` defaults to `<election-opens-at>` (`rebuild_test_db.sh:264`), which is in the past today; whether the insert accepts a past value was not checked (**NOT VERIFIED**).
- **What it does** (`rebuild_test_db.sh`): refuses any name but `voting_test`; refuses while another session is connected; drops and recreates the database; runs `bootstrap_db.sh voting_test` (creates the five roles if missing, `db/bootstrap/0001_roles.sql` and `0002_extension_function_privileges.sql`, sets owner `schema_owner`); reads `/etc/voting/migrate.env` (must be `root:root` 0600, line 212); validates it names `voting_test`; applies all migrations; compares fingerprints; inserts one clean singleton draft election and checks `1|1|0|0`.
- **Expect:** ends with `==> Rebuild of 'voting_test' complete.` and `Rehearsal draft election <uuid> initialized`. **Verify:** `sudo -u postgres psql -Atc "select rolname,rolcanlogin,rolsuper,rolcreatedb from pg_roles where rolname in ('schema_owner','voter_app','admin_app','close_role','reporting') order by 1;"` gives `schema_owner|t|f|t`, `voter_app|t|f|f`, `admin_app|t|f|f`, `close_role|t|f|f`, `reporting|f|f|f`
  (the matrix `create_production_db.sh:206-217` demands at production time).
- **Then:** `sudo shred -u /etc/voting/bootstrap.env` or `rm` (`docs/VM.md:142`, deleted after bootstrap on the old VM). `ADDED`: unset the exported variables in the shell.
- **Could go wrong:** `REFUSED: ... MIGRATE_DATABASE_URL points at database X, not voting_test` if `migrate.env` names another database; `... is not readable`/`must be owned by root:root with mode 0600`; `cannot connect to PostgreSQL as superuser` (peer authentication, Section 3.4); `... cannot execute bootstrap_db.sh (path is not traversable)` (repo permissions, Section 6.1);
  `WARNING: existing role reporting still has LOGIN or a password` (only if the role pre-existed; `RETIRE_REPORTING_LOGIN=yes`, `0001_roles.sql`; not expected on a fresh cluster). The migrations print many "no privileges could be revoked" warnings; they are harmless (`PROGRESS.md:18`).

---

## 9. DNS, Caddy, TLS and `deploy.sh`

### 9.1 DNS
- **Who:** whoever controls the domain's DNS. The provider and the account are **UNKNOWN** (`docs/standby-failover.md:337-338`). **Proof:** `NOT RECORDED` for the real domain.
- **Facts from the repo:** the public name is `vote.example.edu` (`docs/standby-failover.md:3`). Create an **A record** to the new VM's public IP. Lower the TTL to 300 s (or the provider minimum) **at least one old-TTL ahead** of the switch, because a TTL lowered during an outage does nothing for resolvers that already cached the old value; check for an **AAAA** record and remove or repoint it (`docs/standby-failover.md:260-264`).
  Expect clients to move within about 5 to 15 minutes at 300 s, with a tail of an hour or more (general DNS behaviour, not measured, `docs/standby-failover.md:277-282`).
- **Verify:** `getent ahosts vote.example.edu` on the VM prints the VM's own public address (`docs/standby-failover.md:270-271`; `deploy.sh` prints the resolved addresses and says "Compare this with the server's public address", `lib_caddy_host.sh:134`).
- **The domain currently points at the old host.** Two consequences from reading the code:
  1. `deploy.sh` only requires that the name **resolves to something** (`lib_caddy_host.sh:122-135`); it does not compare the address with the VM's. With DNS still on the old host it passes this check.
  2. `apply_caddyfile` then requests `https://<host>/` and accepts **any HTTP code 200 to 499** (`lib_caddy_host.sh:183-186`). While the domain still points at the old host, that request is answered by the **old** host, so `[CADDY OK]` can appear even though the new VM holds no certificate and received no traffic. (Reading of the code; not run.)
  So: do not trust `[CADDY OK]` until DNS points at the new VM. Verify with the new VM's own address: `curl -sI --resolve vote.example.edu:443:<new-vm-ip> https://vote.example.edu/` (`ADDED`).
- **Pre-staging option the repo already uses:** deploy first under an `vm.example.org` name (set as `VOTING_URL`), so the certificate path works before the real name moves (`docs/standby-failover.md:65-68`, `docs/VM.md:97`). Then set `VOTING_URL=https://vote.example.edu` after DNS moves and deploy again (`docs/standby-failover.md:267-274`). Not proven on a new host.

### 9.2 What Caddy needs for TLS
- **Facts (`docs/hostname.md:16-21`, `docs/VM.md:95-116`, `deploy/Caddyfile.template`):** a Caddy 2 install (the old VM ran 2.11.7 from the official Caddy repository on cloudsmith, `docs/deploy-stub.md:120`; the repo records no install commands, **UNKNOWN**; T271's "no `log` directive" behaviour was observed on 2.11.7, so keep that version or later); the DNS name resolving to this VM; **ports 80 and 443 reachable from the internet** (Let's Encrypt must reach the server by that name); outbound access to Let's Encrypt; `/etc/caddy/` present (deploy skips Caddy with `[CADDY SKIPPED]` if the directory does not exist, `deploy.sh:253-262`).
  The template sets HSTS, CSP, no `Server` header and reverse-proxies to `127.0.0.1:8000`; it contains no `log` directive and the deploy refuses a rendered file that has one (`check_no_log_directive`, `lib_caddy_host.sh:110`).
- **Install:** `UNKNOWN` commands; first check the candidate with `apt-cache policy caddy` (Ubuntu's own package was 2.6.2, `docs/deploy-stub.md:22`, older than the version the T271 note was observed on). **Proof:** `PROVEN-OLD` (stub, `docs/deploy-stub.md:118-146`: HTTP/2 200 "stub ok").
- **Could go wrong:** certificate failure: read `journalctl -u caddy --no-pager | tail -30`, report the exact error, and **do not retry in a loop** (Let's Encrypt limits repeated failures, `docs/VM.md:114`). A stub phone test over mobile data was the old VM's last step (`docs/VM.md:116`).

### 9.3 The deploy
- **Who:** root. **Proof:** `PARTIAL`. Older forms ran on the old VM (T179 at `cbdc85e`, T180 at `1639e43`, `PROGRESS.md:174,178`). The current form (T232 preflight, T267 hostname rendering, T271 no-log check) has no recorded VM run: T232 "has never been run" (`PROGRESS.md:51`), T271 "VM not yet re-checked" (`docs/held-findings.md:139`). The old VM's `deploy.sh` also had a stale `--render-only` (`docs/held-findings.md:130`).
- **Preconditions:** Sections 3 to 8 done; `/etc/voting/voting.env` has `VOTING_URL`; DNS resolves; no `origin` remote.
- **Preview first (no root, no install, no DNS):** `cd /opt/voting && ./scripts/deploy.sh --render-only` prints the Caddyfile for `VOTING_URL` (`docs/hostname.md:52-59`).
- **Command** (`docs/hostname.md:63-65`): `cd /opt/voting && sudo ./scripts/deploy.sh`
- **What it does, in order** (`deploy.sh` header and body): git pull only if `origin` (none) and `git status --short`; reads and validates `VOTING_URL`, renders the Caddyfile, refuses a `log` directive, checks DNS; creates the venv and installs `requirements.lock`; runs `migrate.sh` as `schema_owner`; sets ownership (`root:voting`, 755/644); creates the candidates directory and `/var/log/voting`; re-applies env file modes; runs `check_env.sh` and `verify_candidate_images.py`; copies exactly seven unit files (`voting.service`, `voting-close.{service,timer}`, `voting-retention.{service,timer}`, `voting-backup.{service,timer}`), `daemon-reload`, enables the service and the three timers; restarts `voting.service`; starts the timers; installs the Caddyfile (saves the previous one as `Caddyfile.prev-<date>-<time>-<pid>`), validates, reloads, waits up to 120 s for `https://<host>/`; smoke checks; **last, the isolated test gate** (`run_vm_test_gate.sh`).
- **Expect (green lines):** `[SERVICE ACTIVE] voting.service is active`, `[CADDY OK] Caddy validated, reloaded and answering for <host>`, `[SMOKE OK] Gunicorn responded 200 on http://127.0.0.1:8000/healthz`, three `[TIMER OK]` lines, then gate output ending `T179_RUN_COMPLETE`, `HARNESS_SUCCESS`, and finally `=== Deployment Complete Successfully ===` with the commit hash.
- **Verify:** Section 10.
- **Could go wrong:**
  - Exits before installing anything on a bad `VOTING_URL` or an unresolvable name (`deploy.sh:86-106`); on `check_env.sh` failure (`deploy.sh:198-201`); on a candidate-picture problem (`deploy.sh:204-207`).
  - The site is **already live and the timers started** when the gate runs (step 9). A gate failure (memory under 300 MB available, `unshare` not allowed, `pg_config` missing, tests or probes failing) makes the script exit non-zero after the service, Caddy and timers are installed. The gate's run time on the current suite (1296 tests collected by `pytest --collect-only -q` at `0b85e04`, plus the probes) is **UNKNOWN**; the recorded gate on the old VM ran 165 tests and 19 probes (`PROGRESS.md:174`).
  - `git pull failed` means `origin` was not removed (Section 6.1).
  - The journal may show "Control server error: Read-only file system: /opt/voting/.gunicorn" at each Gunicorn start (reported on the old VM, cause and effect not diagnosed, `docs/held-findings.md:126-129`).
  - Obsolete units from earlier versions are not removed by `deploy.sh`; a fresh VM has none (`docs/held-findings.md:67-68`).
  - A deploy after the production database exists runs `migrate.sh` against it: any changed migration is a hard stop (`migrate.sh:47-51`).

---

## 10. Smoke checks (green means all of these)

| # | Check | Command | Expect | Who | Proof |
| --- | --- | --- | --- | --- | --- |
| 10.1 | App service | `systemctl is-active voting.service` | `active` | root | `PROVEN-OLD` (older deploy) |
| 10.2 | Three timers | `systemctl list-timers 'voting-*'` (`docs/standby-failover.md:136`) | `voting-close.timer` (every minute), `voting-backup.timer` (02:15), `voting-retention.timer` (03:30) | root | `PARTIAL` |
| 10.3 | Health on loopback | `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/healthz` (`deploy.sh:266`) | `200` | root | `PROVEN-OLD` |
| 10.4 | Home page over the public name | `curl -sI https://<host>/` (**GET `/`, never `/login`**) | `HTTP/2 200`, headers `strict-transport-security`, `content-security-policy` (default-src 'self'), `x-frame-options: DENY`; **no** `server` header | anyone | `PROVEN-OLD` for the stub only |
| 10.5 | Ports | `sudo ss -tlnp` (`ADDED`) | 80, 443 and the SSH port on all interfaces; 5432 and 8000 on loopback only | root | `ADDED` |
| 10.6 | Environment | `sudo /opt/voting/scripts/check_env.sh` | `PASS: environment verified.` | root | `PARTIAL` |
| 10.7 | Migration fingerprints | `( set -a; . /etc/voting/migrate.env; set +a; cd /opt/voting && ./scripts/check_migration_fingerprints.sh --no-write )` | `comparison=ok` and a `manifest_sha256=` line | root | `PROVEN-OLD` (older) |
| 10.8 | No access log | `journalctl -u caddy --since "<deploy time>" --no-pager` | no request lines (`docs/hostname.md:40-41`: "not checked from this repository") | root | `NOT RECORDED` (T271 VM re-check pending) |
| 10.9 | App journal | `journalctl -u voting.service -n 50 --no-pager` | Gunicorn started; no matric number, name, token or ballot content (Constitution IV) | root | `NOT RECORDED` |
| 10.10 | Memory | `free -m` before and after the gate (`AGENTS.md` "Memory budget") | available memory stays comfortable; swap not in active use | root | `PROVEN-OLD` (T179 numbers) |

**About health URLs.** `GET /` returns the login page and touches the database only if a session cookie is present (`app/voter/routes.py:195-230`), so it proves Caddy, TLS and Gunicorn, not the database. `GET /healthz` (`app/voter/routes.py:714-715`) runs `SELECT 1` through the voter pool and returns `ok`/`unavailable` (it is what `deploy.sh` and `docs/standby-failover.md:205,283` use). `GET /health` (`app/__init__.py:127`) returns `ok` without a database call. All three are safe GETs. `POST /login` is the voter login (it creates a voting session); never POST it, and never submit a real matric number, in a smoke test.

If any row fails, stop and report the evidence; do not work around it (`AGENTS.md` "Working agreements").

---

## 11. Rehearsal-lite, reset, production

Everything in 11.1 runs against `voting_test`. It uses synthetic data only (`RUN/2026/NNNN` matrics, "Rehearsal Dummy NNNN", `docs/load-test-realistic.md:97,146`). No real roster, candidate or voter is used.

### 11.1 Rehearsal-lite on `voting_test`
**Goal:** prove on this VM what no record proves yet: admin login, one full lifecycle, the close timer as `voting`, a certified result, an encrypted backup and its restore. Exact browser steps live in the admin pages; the rules are in `docs/election-state-edit-rules.md`.

| Step | Action | Command or place | Expect / verify | Proof |
| --- | --- | --- | --- | --- |
| R1 | Admin login | `https://<host>/admin/login`: password + authenticator code | dashboard shows `draft`, 0 registered | `PARTIAL` (older versions on Oracle). Needs the singleton election row, which `rebuild_test_db.sh` inserts; without it the login shows the generic credentials error (`docs/held-findings.md:98`) |
| R2 | Settings while draft | `/admin/settings`, `/admin/election/schedule` | total window, session window, results audience, dispute period saved; defaults 480 / 20 min / `voters` / 14 days (`db/migrations/0002_schema.sql:11-19`). The opening time must be in the future (`docs/election-state-edit-rules.md:47`) | `PARTIAL` |
| R3 | Synthetic roster | on a PC: `python scripts/make_synthetic_roster.py --count 520 --csv rehearsal_roster.csv --matric-file rehearsal_matrics.txt` (`docs/load-test-realistic.md:125`); upload on `/admin/roster` (header exactly `matric_number,name`, step-up) and freeze | roster frozen, hash shown | `PARTIAL` |
| R4 | Ballot | `/admin/ballot` form editor (T276) or the JSON helper `scripts/make_ballot_json.py` (`docs/ballot-helper.md`); freeze, or let Open freeze it | ballot saved, hash computed; pictures optional | `PARTIAL` |
| R5 | Open | wait until the clock passes `scheduled_opens_at`; admin **Open**: tick the confirmation box and enter a fresh authenticator code (`app/admin/routes.py:1354-1422`) | success message with the actual opening and closing time (`closes_at = opens_at + window`) | `PARTIAL` |
| R6 | Load smoke over the public name | on a PC: `python scripts/load_test.py --profile realistic --external --base-url https://<host> --confirm-rehearsal-host <host> --matric-file rehearsal_matrics.txt --voters 20 --burst-voters 16 --time-scale 20` (`docs/load-test-realistic.md:132-134`) | about 1 minute, no verdict (scaled run prints `NOT A VALID CAPACITY RESULT`); then in the admin console voted = the completed count the client printed and each position's counts sum to it (the client does not verify integrity, `docs/load-test-realistic.md:153-155`) | `NEVER` on this host. The same test on the old VM **failed** at higher load (CPU steal 60 to 70 percent, clean only up to about 25 to 50 concurrent flows, T246 unticked, `docs/held-findings.md:85-91`) |
| R7 | Optional full run | the 500-voter, about 32-minute run (`docs/load-test-realistic.md:138-142`); needs a total window of at least about 35 minutes (derived from the 32 minutes plus think time) | `EXTERNAL PASS (client side only ...)`; record `free -m` on the VM before and after | `NEVER` |
| R8 | Close | normal path: nothing to do; the timer closes at `closes_at` + the session window (`close_election.sh`). Recovery path: the admin **Close Election** button (card "Close the Election If It Did Not Close by Itself" on the Voting Controls page, reason + fresh code, `app/admin/routes.py:1505`, `app/templates/admin/election.html:208-222`) is **not** an early close: the database refuses it with `too_early` before `closes_at` + the session window, the same gate as the timer (`db/migrations/0053_voter_names_roster.sql:455-460`, `tests/test_lifecycle_functions.py:285-296`). To make a rehearsal close quickly, set a short total window and session window while draft | `journalctl -u voting-close.service --since "<time>" --no-pager` shows `closed (actor scheduler): closed_at=... roster_additions_hash=...` | `NEVER` recorded for the timer on a VM (T041 "no VM/systemd execution", `PROGRESS.md:151`) |
| R9 | Reconciliation and certify | `/admin/reconciliation` shows ten checks; **Certify results** with a fresh code (`app/admin/routes.py:1771`) | "Results certified. A permanent copy of the tally and checks is saved, with no names." Certification works even with discrepancies and then attests `discrepancies_noted` (`0050_active_results_reconciliation.sql`) | `PARTIAL` |
| R10 | Encrypted backup | `sudo /opt/voting/scripts/backup.sh` | `[backup] wrote /var/backups/voting/<UTC>.sql.gpg (... bytes, AES256, mode 0600)` | `NEVER` on a VM (`PROGRESS.md:96`) |
| R11 | Restore proof | `sudo /opt/voting/scripts/restore_scratch.sh /var/backups/voting/<file>.sql.gpg`, passphrase typed at the prompt (`docs/restore-runbook.md:15-30`) | `restore_scratch: RESULT: PASS` with the tally line comparing to the certified snapshot (a backup taken after close and certification, `docs/restore-runbook.md:62-68`) | `NEVER`: "The real pg_dump -> gpg -> restore round trip has not been run anywhere yet" (`docs/restore-runbook.md:9-11`) |

**Order after the vote.** After the vote, always in this order: close (the timer does it), certify the results with a fresh authenticator code, run `sudo /opt/voting/scripts/backup.sh` by hand, then copy that backup, the certified results and the candidate pictures off the host. R8 to R11 rehearse the first three steps and the restore proof; the copy-off step has no procedure in the repository and is not rehearsed here (`docs/election-day-runbook.md` Sections 5 to 8).

**Could go wrong in 11.1:** the client load test needs the election open on a throwaway database only; the script refuses unless the host is confirmed and every matric matches `^RUN/2026/[0-9]{4}$` (`docs/load-test-realistic.md:92-100`). Rehearsal data and dumps stay on the host (Section 11.2).

### 11.2 Reset of `voting_test` (`docs/VM.md:177-192`)
- **Who:** root. **Proof:** `PARTIAL` (older script form on the old VM; current `runuser` form not recorded on a VM).
- **Command:**
  ```bash
  sudo systemctl stop voting.service voting-close.timer voting-close.service
  cd /opt/voting && sudo REHEARSAL_OPENS_AT="<future timestamptz>" ./scripts/rebuild_test_db.sh --confirm voting_test
  sudo systemctl start voting.service voting-close.timer
  ```
  (No role password variable is needed: the five roles already exist after Section 8, and the script never alters existing roles or their passwords; it asks for the `*_DB_PASSWORD` variables only for a missing role, `rebuild_test_db.sh:139-152`.)
- **Expect:** a new empty `voting_test` with one draft election. **Verify:** admin login works and shows `draft`, 0 registered.
- **Could go wrong:** it refuses while any session is connected, and never terminates sessions (`rebuild_test_db.sh:130-132`), so stop the services first. It never touches the five roles' passwords. It leaves `app/static/candidates/` untouched (`docs/VM.md:187`). It does **not** remove rehearsal backups: they sit in `/var/backups/voting` under timestamp names that look the same as production dumps (`backup.sh:95`), so note which files predate the production close before the election-day copy.
  After the production switch this reset path is closed: `rebuild_test_db.sh:190-193` refuses when `migrate.env` names a production database.

### 11.3 Production creation and the one-way environment switch
Rules: `docs/production-cutover.md:8-18` (never drops, truncates, renames or reuses a database; refuses any name but `voting`, `voting_prod`, `voting_production`; exit 3 if the database or the record file exists; **no recovery path**; the go-ahead is the operator's, given in the session). **Proof: `NEVER`** on a real server (`docs/production-cutover.md:1-5,88-95`); the root path ran only against a throwaway PostgreSQL 18 cluster in `/tmp` (T334, `PROGRESS.md:7`).

| Order | Step | Command / action | Expect | Who |
| --- | --- | --- | --- | --- |
| P1 | Preconditions | rehearsal gate T234 passed on the frozen commit; fingerprints recorded in `PROGRESS.md` (`docs/production-cutover.md:22-24`). Per `specs/001-online-student-election/tasks.md:635-636` **T233 and T234 are unticked**, so this precondition is not yet met in the repo's own records | stated explicitly by the operator | the operator |
| P2 | Record identity | `git -C /opt/voting rev-parse HEAD` (clean tree) and `/opt/voting/scripts/check_migration_fingerprints.sh --no-compare --no-write` (the `manifest_sha256=` line) (`docs/production-cutover.md:25-26`). Current repo manifest: `migration-fingerprints.sha256`, 51 migrations | a 40-hex commit and a 64-hex manifest, written down | root |
| P3 | Roles match the matrix | the five cluster roles exist with the attributes of 8.1 (the script checks and refuses on mismatch) | – | root |
| P4 | Stop the close timer (`ADDED`, derived) | `sudo systemctl stop voting-close.timer`. `close_election.sh:73-76` re-reads `close.env` every minute, so a half-switched `close.env` would make it fail each minute until the database exists | timer inactive | root |
| P5 | **Switch the three env files** | edit `migrate.env`, `voting.env`, `close.env` so each URL names `voting_production` with the same roles (`schema_owner`, `voter_app`, `admin_app`, `close_role`); passwords stay | – | root |
| P6 | Verify the targets without printing secrets (`ADDED`; same parsing as `create_production_db.sh:132-155`; the snippet is below the table) | prints only `variable role\|database` for the four URL variables | `MIGRATE_DATABASE_URL schema_owner\|voting_production`, `DATABASE_URL_VOTER voter_app\|voting_production`, `DATABASE_URL_ADMIN admin_app\|voting_production`, `CLOSE_DATABASE_URL close_role\|voting_production` | root |
| P7 | Check files | `sudo ./scripts/check_env.sh` (first, `docs/production-cutover.md:36`) | `PASS` | root |
| P8 | Dry run | `scripts/create_production_db.sh --dry-run` (no connection, no secret read, no file) | the plan and the required phrase | root |
| P9 | **Create** | `scripts/create_production_db.sh --go-ahead "OPERATOR-GO-AHEAD: create production database voting_production" --expected-commit <40-hex> --expected-manifest-sha256 <64-hex> --election-name "<official election name>" --scheduled-opens-at "<official opening time with timezone>"` | `PASS` lines: created, fingerprints match, singleton election in draft, zero proof (0 voted, 0 ballot rows), and `RECORD /etc/voting/production-creation.record` | root, with the operator's go-ahead |
| P10 | Read the record | `sudo cat /etc/voting/production-creation.record` (commit, manifest, election id, per-file digests; no URL, password or voter data) and copy commit and manifest into `PROGRESS.md` | – | root |
| P11 | Use the production targets | `sudo systemctl restart voting.service`; `sudo systemctl start voting-close.timer`; rerun Section 10 | 200 on `/healthz`; admin login shows `draft` on the production database; close timer logs `election is not open: nothing to do.` | root |
| P12 | Author the election | positions, candidates and roster through the admin pages; freeze; set the chairman-approved windows (T245: total window and session window, `docs/production-cutover.md:81-83`) | read back and recorded | chairman |
| P13 | Open | only through the admin Open action (`docs/production-cutover.md:84-85`); see `docs/election-day-runbook.md` | zero report 0 voted / 0 ballot rows | chairman |

P6 snippet (`ADDED`, not from the repo; it reads the files and prints no password; run once in this session against throwaway files with fake passwords, never on a VM):

```bash
for pair in migrate.env:MIGRATE_DATABASE_URL voting.env:DATABASE_URL_VOTER voting.env:DATABASE_URL_ADMIN close.env:CLOSE_DATABASE_URL; do
  python3 -I - "/etc/voting/${pair%%:*}" "${pair##*:}" <<'PY'
import sys, urllib.parse
path, var = sys.argv[1], sys.argv[2]
val = ""
for line in open(path, encoding="utf-8"):
    line = line.strip()
    if line.startswith(var + "="):
        val = line[len(var) + 1:].strip().strip("'\"")
p = urllib.parse.urlsplit(val)
q = urllib.parse.parse_qs(p.query)
role = (q.get("user") or [urllib.parse.unquote(p.username or "")])[-1]
db = (q.get("dbname") or [urllib.parse.unquote(p.path.lstrip("/"))])[-1]
print(var, role + "|" + db)
PY
done
```

**Could go wrong in 11.3:** any step failing after the `CREATE DATABASE` leaves the half-built database as it is; it is never dropped, and recovery needs the operator's separate authorization (`docs/production-cutover.md:73-75`). Exit codes: 2 wrong name, 3 already exists or record file exists, 4 no or wrong go-ahead, 1 any other precondition (`create_production_db.sh:20-22`). After creation `migrate.env` names production, so `deploy.sh`, `backup.sh` and `retention.sh` now act on production (backups from now on are production dumps, the `voting_test` reset is closed, and a changed migration is a hard stop). Any later fingerprint mismatch is a hard stop; never edit `schema_migrations` (`docs/production-cutover.md:86-87`).

---

## 12. UNKNOWN (cannot be derived from the repository)

1. **The new VM:** operating system and version, CPU count, RAM, swap, disk (`docs/VM.md` Part A gives the expected 4 vCPUs, 3915 MiB RAM, no swap, 60 GB disk; unconfirmed), virtualization type (whether `unshare`/`mount` work for the deploy gate), public IPv4 and IPv6 addresses, and the **trial end date**.
2. **SSH:** login user, key, whether sudo works, whether root login is allowed, the sshd port (the task says the current VM uses 22; no file in the repository mentions it), how sshd is configured on this image, and the provider console as a fallback.
3. **Provider network rules:** where and how the VM provider filters ports 80, 443 and SSH (Oracle used console ingress rules, `docs/VM.md:92`); the image's default firewall (iptables, ufw or nftables).
4. **Package names and install commands** for Caddy (the repo names only the official repository, `docs/deploy-stub.md:120`), `python3-venv`, `iptables-persistent`, and the source of `pg_config`; the exact `useradd` command (only the attributes are recorded, `docs/VM.md:132`).
5. **The frozen deploy commit.** The task states the current VM runs `f1e5d99` or later. Which commit the new VM should run is not recorded; `T233`/`T234` are unticked.
6. **Moving the repo:** which transfer mechanism was used after the first `git archive` (`docs/VM.md:165`), and how a code update is applied on a VM that has no `origin`.
7. **How secrets were generated and enrolled:** the secrets runbook was removed from the repo (`PROGRESS.md:304`); the creation of `ADMIN_PASSWORD_HASH` and `ADMIN_TOTP_SECRET`, and whether the operator holds an off-VM copy of the old ones, the backup passphrase and the pictures.
8. **Database URL host and `pg_hba.conf`:** whether the production URLs use `localhost` or the Unix socket, and why the old VM changed the `local all all` rule (`docs/VM.md:155`).
9. **Python and Pillow:** the VM's Python version versus the 3.12 lock; whether Pillow is wanted; whether Pillow runs under `MemoryDenyWriteExecute=true`.
10. **Gate cost:** the current `run_vm_test_gate.sh` run time and memory on a smaller or different VM; the gate was last recorded on the old VM at 165 tests and 19 probes.
11. **Capacity:** no VM has ever passed the 200-voter load gate; the old VM failed it under CPU steal (T246 unticked). Whether the new VM does is unknown.
12. **DNS:** provider, account holder, current TTL, existing AAAA record, and whether the domain currently serves anything the vote must not disturb.
13. **Whether the trial outlasts the retention timeline:** with the default 14-day dispute period, a the scheduled election day close puts the expiry at about the retention expiry date (`closed_at + dispute_window_days`); the trial end date decides whether the host is still there for the purge and the dump deletion.
14. **Old-VM state:** whether the current VM already has `f1e5d99`'s successors, the Caddy 2.11.7 no-log re-check (T271), and any proof that the current `deploy.sh` ran there.
15. **Real runs that have never happened anywhere:** `create_production_db.sh` against a real cluster, the `pg_dump` -> `gpg` -> `restore_scratch.sh` round trip, the backup and retention timers on a VM, the close timer as `voting`, the deployed Probe 10 journal scan (T199), the 50-volunteer rehearsal (T233).
16. **The PostgreSQL log scan** the old VM used to confirm no role passwords were logged (method not recorded).
17. **Whether a standby host exists** for the new setup (`docs/standby-failover.md` assumes a second Oracle VM; that kit is untested and Oracle-specific).

---

## 13. Contradictions found between documents and code

Each row names both sides. Nothing was fixed in the original pass (documentation only). Since then, on `docs-audit-1`: row 11 is annotated in `docs/held-findings.md`, and `docs/hostname.md` was corrected where it said the application uses `VOTING_URL` (the neighbour of row 15); row 9 was resolved by the new close card; the other rows stand.

| # | Document says | Code or another document says |
| --- | --- | --- |
| 1 | `operations.md:284`: deploy runs `pip install -r requirements.txt` | `scripts/deploy.sh:120` installs `requirements.lock` with `--no-deps --require-hashes` |
| 2 | `operations.md:287-290`: deploy runs `bootstrap_db.sh` on a fresh host | `scripts/deploy.sh` never calls `bootstrap_db.sh` (no occurrence in the file); roles and database must exist before the first deploy |
| 3 | `operations.md:12-13`: `/opt/voting` is `root:voting` 0750; `docs/VM.md:133-134`: `voting:voting` 0755 | `scripts/deploy.sh:142-146`: `root:voting`, directories 0755, files 0644 |
| 4 | `operations.md:236-240`: a second Caddy site for an admin subdomain | `deploy/Caddyfile.template` has one site; the admin pages are paths under `/admin` |
| 5 | `operations.md:165-166`: delete dumps "older than `dispute_window_days`" | `scripts/retention.sh:148-157`: at the absolute expiry every dump is deleted, whatever its age |
| 6 | `operations.md:49`: the backup timer runs "nightly and once before election day" | `deploy/systemd/voting-backup.timer:7`: nightly only; the pre-election dump is a manual run |
| 7 | `operations.md:283`: deploy checks that the working tree is clean; `scripts/deploy.sh:63` comment "else confirm clean tree" | `scripts/deploy.sh:70` only prints `git status --short`; a dirty tree does not stop it |
| 8 | `docs/restore-runbook.md:9-11`: the real `pg_dump` -> `gpg` -> restore round trip "has not been run anywhere" | `PROGRESS.md:56` and `CLAUDE.md:46`: on a PC with matching PostgreSQL 18.6, Probe 15's real dump -> gpg -> psql restore passed. `restore_scratch.sh` itself has not run on any server |
| 9 | Resolved by `admin-badges-1`: `app/templates/admin/election.html:208-210` said "Close the Election Early (emergency only)"; the card on the Voting Controls page now says "Close the Election If It Did Not Close by Itself" and "This cannot end voting early." (button "Close Election") | `db/migrations/0053_voter_names_roster.sql:457-460` refuses with `too_early` before `closes_at` + the session window, for the chairman too; `tests/test_lifecycle_functions.py:285-296` |
| 10 | `docs/production-cutover.md:22`: the rehearsal gate T234 must have passed | `specs/001-online-student-election/tasks.md:635-636`: T233 and T234 are unticked |
| 11 | `docs/held-findings.md:75`: the root invocation of `rebuild_test_db.sh` fails under peer authentication | `scripts/rebuild_test_db.sh:98-104` now dispatches through `runuser` (T320); `docs/VM.md:185` documents the root run. The finding is older than the fix; the fix has no recorded VM run |
| 12 | `PROGRESS.md:51`: `scripts/deploy.sh` "has never been run" | `PROGRESS.md:174,178` and `docs/VM.md:165-166` record deployments on the old VM at earlier commits |
| 13 | `docs/VM.md:144`: `voting.env` on the old VM held `VOTING_CODE_HMAC_KEY` and `DATABASE_URL_REPORTING` | `scripts/check_env.sh:4-6` and `operations.md:14`: no reporting, code-HMAC or Gmail credential is provisioned or required |
| 14 | `AGENTS.md:7` and `docs/standby-failover.md:3`: election day is the configured date | The vote is now the scheduled election day (date is configuration only) |
| 15 | `docs/hostname.md:7-9` presents `VOTING_URL` as the single source of the hostname | `scripts/check_env.sh:95-96` never checks it (`docs/held-findings.md:114-118`); only `scripts/deploy.sh` reads and validates it |
| 16 | Task brief: health check is `GET /` | The code's own health routes are `GET /healthz` (database `SELECT 1`, `app/voter/routes.py:714-715`, used by `scripts/deploy.sh:266`) and `GET /health` (`app/__init__.py:127`); `GET /` is the login page |
