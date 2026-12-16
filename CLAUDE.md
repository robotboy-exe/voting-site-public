# CLAUDE.md: runbook for Claude Code sessions

Read `AGENTS.md` first in every session. It holds the project rules and precedence
(constitution, then spec, then AGENTS.md). Where it is silent, ask the operator; do not invent.
Constitution v2.0.3 (`.specify/memory/constitution.md`) binds.

## Start of every cloud session (automatic)

`.claude/settings.json` registers a `SessionStart` hook (matcher `startup|resume`, timeout 120 s,
status message "Preparing cloud database") that runs `.claude/hooks/session-start.sh`. The wrapper:

- exits 0 immediately unless `CLAUDE_CODE_REMOTE` is `"true"` (so local machines are unaffected);
- runs `scripts/cloud_setup.sh` (idempotent; PostgreSQL 18.6 in `/opt/pg18`, throwaway trust-auth
  cluster in `/tmp/pg18/data`, socket `/tmp`, port 5432, `voting_dev`, `voting_probe`, `.venv`), keeps
  its full output in `/tmp/cloud_setup.hook.log` and prints only its PASS/FAIL/READY lines;
- exits 1 with the log tail on stderr if setup fails;
- appends `source /tmp/pg18/env.sh` and `export PYTHONPATH=<repo>` to `$CLAUDE_ENV_FILE`, so the
  session's shell already has `PGUSER`, `PGHOST`, `*_SUPERUSER`, `PROBE_*` (no secrets) and tests need no
  manual export;
- seeds `.specify/feature.json` (gitignored; Spec Kit's own script writes it) when absent and exactly one
  `specs/NNN-*` directory exists, so `.specify/scripts/bash/*.sh` work in a fresh checkout without
  `SPECIFY_FEATURE_DIRECTORY`.

If the hook did not run (check that `/tmp/.s.PGSQL.5432` exists), run it by hand:

```bash
./scripts/cloud_setup.sh          # as root; ends with PASS/FAIL per item, READY on success
source /tmp/pg18/env.sh
export PYTHONPATH="$PWD"
```

psql and pg_dump are version 16. Trust authentication and generated throwaway passwords are for this
environment only. The hook is synchronous: the session waits for it (about 5 s warm, longer on a cold
container).

## Spec Kit commands in Claude Code

Spec Kit 1.2.5 (`.specify/integration.json`) installs Claude Code integration as skills in
`.claude/skills/speckit-<name>/SKILL.md`, invoked as `/speckit-specify`, `/speckit-plan`, and so on
(hyphen, not dot). `.opencode/commands/speckit.*.md` is the OpenCode integration and stays as is. Do not
hand-edit either set; the project stays on 1.2.5 (no upgrade).

## Run the checks

```bash
# Full test suite (chain-d13 local gate: 442 passed, 2 skipped; both skips are unavailable Playwright browser checks, while the matching-version pg_dump round trip passed. chain-d14 cloud gate: 485 passed, 1 skipped (baseline 443 plus 42 new T232 and T246 tests). chain-d15 cloud gate: 482 passed, 2 skipped without Pillow (the Pillow-dependent tests/test_prepare_candidate_image.py now skips with "Pillow not available (NOT VERIFIED)"); 486 passed, 1 skipped after installing T249's operator-only Pillow dependency from scripts/prepare_candidate_image.py. Pillow is deliberately absent from runtime requirements. chain-d18 cloud gate: 518 passed, 2 skipped without Pillow (baseline 482 plus 36 new tests from T159, T183 and T154). chain-d19: T167 adds 23 hermetic tests in tests/test_t167_production_creation.py. chain-d19 cloud gate: 541 passed, 2 skipped without Pillow (the skips are Pillow and the pg_dump 16 vs 18 round trip), 31 of 31 probes. chain-d20: T256 adds 31 hermetic tests in tests/test_t256_clean_roster.py; chain-d20 cloud gate: 572 passed, 2 skipped, 31 of 31 probes; after the multi-file input change (22 more tests in tests/test_t256_clean_roster_inputs.py, whose real-pdftotext test skips without poppler) 594 passed, 2 skipped, 31 of 31 probes; after the title-rows-above-header fix (5 more tests) 599 passed, 2 skipped, 31 of 31 probes. The Playwright test tests/test_t241_screens_browser.py failed once in one full run and passed in five solo runs and the repeat full run; treat a single failure there as a flake to re-run, not as proof of a regression. chain-d17: T258 changes only tests/browser/t241_screens.js (waits for the screen 2 image request together with the Next click, no sleeps); cloud gate 599 passed, 2 skipped, 31 of 31 probes, and 20 of 20 consecutive solo runs of that test passed. Cloud never showed the flake, so those runs cannot prove the race is gone; the proof is repeated runs on the VM after merge. chain-d20 merged with master (T258 included): after the ART/UB pattern hint (4 more tests) and tests/test_t256_matric_shape.py (1 more), the merge result gave 604 passed, 2 skipped, 31 of 31 probes. chain-d21: T259 adds 27 hermetic tests in tests/test_t259_make_ballot_json.py (T260 is documentation only and already satisfied by master); chain-d21 cloud gate after merging origin/master `03d1c10`: 631 passed, 2 skipped, 31 of 31 probes. chain-d22 (from master `c8fe9bd`): T262 adds 42 passing tests plus 1 skip in tests/test_t262_restore_scratch.py (the real pg_dump round trip, NOT VERIFIED while pg_dump is 16 and the server 18); chain-d22 cloud gate: 673 passed, 3 skipped (Pillow and the two pg_dump 16 vs 18 round trips), 31 of 31 probes. chain-d23 (from master `32c4730`): T266 adds 36 hermetic tests in tests/test_t266_load_test_realistic.py; chain-d23 cloud gate: 709 passed, 3 skipped (same three), 31 of 31 probes. chain-d24 (from master `b7de06e`): T267 adds 47 hermetic tests in tests/test_t267_hostname.py; chain-d24 cloud gate: 756 passed, 3 skipped (same three), 31 of 31 probes. chain-d26 (from master `31779d7`): T268 adds 51 hermetic tests in tests/test_t268_load_test_external.py; chain-d26 cloud gate: 807 passed, 3 skipped (same three), 31 of 31 probes. chain-d27 (from master `3d1d14d`): T269 adds 35 tests in tests/test_t269_push_backup_to_standby.py; chain-d27 cloud gate: 842 passed, 3 skipped (same three), 31 of 31 probes. chain-d29 (from master `08c10ab`): T271 adds 23 tests plus 1 skip (the `caddy adapt` check, skipped without a caddy binary) in tests/test_t271_no_access_log.py; chain-d29 cloud gate: 873 passed, 4 skipped (the same three plus the caddy skip), 31 of 31 probes. chain-d31 (from master `2fafdf2`): T272 adds 31 tests in tests/test_t272_extension_function_privileges.py and Probe 54; chain-d31 cloud gate: 904 passed, 4 skipped (the same four), 32 of 32 probes. chain-d30 (rebased onto master `a192298`; renumbered from T272 after chain-d31 took T272): T273 adds 54 tests in tests/test_t273_console_cleanup.py. After T274 (7 more tests): chain-d30 cloud gate on master `a192298`: 965 passed, 4 skipped (same four), 32 of 32 probes. chain-d32 (from master `7114937`): T275 adds 14 tests in tests/test_t275_plain_admin_language.py; chain-d32 cloud gate: 979 passed, 4 skipped (same four), 32 of 32 probes. chain-d34 (from master `de5cee2`): T286 to T290 add 80 tests plus one real-Chromium test; after T291 to T301 the chain-d34 cloud gate is 1174 passed, 3 skipped with Pillow installed in the venv (the pg_dump 16 vs 18 round trips and the caddy check); 33 of 33 probes. Run `./scripts/cloud_setup.sh` after checking out chain-d34 in a session that started on master: migration 0056 is needed.)
.venv/bin/pytest -q -p no:cacheprovider
# chain-d35 local gate: 1187 passed, 3 skipped; 33 of 33 probes after rebuild.

# Active probes (rebuild the probe database first, as the VM gate does; expected: Total 33, Passed 33 (chain-d31 added Probe 54; chain-d18 added Probes 39 and 53, baseline was 29); Probe 15 passes here only because the cloud `env.sh` sets `PROBE_ALLOW_PG_DUMP_MISMATCH=1`, which swaps its dump and restore for a TEMPLATE copy and says NOT VERIFIED)
./scripts/rebuild_probe_db.sh
PROBE_PG_LOG=/tmp/pg18/postgres.log PROBE_DEPLOYED=0 .venv/bin/python probes/run_probes.py
```

`/tmp/pg18/env.sh` (sourced for you by the hook) exports `PROBE_PG_LOG`, `PROBE_DEPLOYED=0` and the `PROBE_*_URL`
values. The `PGUSER`, `PGHOST` and `*_SUPERUSER` variables from it are required: several tests use
libpq defaults and otherwise fail with `role "root" does not exist`. Probe 41 needs the cluster
timezone `Africa/Lagos`, which the script sets.

## What cannot run here

- Deployed probes (`PROBE_DEPLOYED=1`, HTTPS, Caddy and journal checks): no domain, Caddy or systemd units.
- Load figures for the 1 GB Oracle VM: this machine has far more memory and CPU. Do not quote results as VM figures.
- The VM test gate (`scripts/run_vm_test_gate.sh`, isolated namespaces under `/opt/voting`): run only on the VM.
- A real `pg_dump` -> `gpg` -> restore round trip: the cloud `pg_dump` is version 16 and refuses the version 18.6 server. Backup restore on the VM, firewall, domain and certificate checks.

## Working rules

- Constitution v2.0.3 binds. Never guess at causes: read the code, config and logs first, state the evidence, then fix.
- Never weaken, skip or delete a test or probe. A failing one is fixed at its cause or reported.
- Tick a task in `tasks.md` only on evidence from your own run in this session.
- One commit per task, with files staged by name (no `git add -A`).
- Never print secrets (passwords, tokens, env file contents, connection strings with passwords).
- Never push to master. Push only to the branch you were given.
- Never touch a production election database. Throwaway databases here are `voting_dev` and `voting_probe`, plus the transient copies `voting_scratch_snapshot` and `voting_scratch_retention` (tests), `voting_probe_snapshot` (Probe 37) and `voting_probe_backup_src`, `voting_probe_backup_restored` and `voting_probe_backup_expired` (Probe 15) that are created and dropped around committed-snapshot checks.
- After merging any branch that adds migrations, re-run `./scripts/cloud_setup.sh`: the SessionStart hook migrates `voting_dev` and `voting_probe` only at session start.

## Phone notifications (ntfy.sh)

`.claude/settings.json` adds three hooks, all `async` (background) and always exit 0:

- `UserPromptSubmit` writes a start timestamp to `/tmp/ntfy_hook_start` (outside the repo).
- `Stop` (main agent only; subagents fire `SubagentStop`, which is not hooked) sends
  `<branch>: done in <Xs|XmYs>` via `scripts/ntfy_notify.py`: `done-quiet` under 10 s,
  `done-default` under 90 s, otherwise `done`.
- `Notification` sends `<branch>: needs you` as `needs-you`.

The topic comes from the environment variable `UB_NOTIFY_TOPIC` (set in the cloud environment, never
printed). If it is unset or the request fails, the script prints one line and exits 0. The environment's
network allowlist must include `ntfy.sh`. Messages hold fixed text, branch name and duration only: never
task text, report text, file contents or voter/ballot data (Constitution IV). Test:

```bash
python3 scripts/ntfy_notify.py test "hello"
```
