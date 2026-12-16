# Realistic-arrival load test (T266)

This profile of `scripts/load_test.py` models voters arriving like people: most in the first
15 minutes, each pausing to read before acting. **It does not replace or change T246.** The T246
gate (200 voters released together, two admin consoles, every p95 below its limit) runs exactly as
before when `--profile` is absent. The thresholds below are **proposed, for this profile only**, and
are not the T246 gate.

## Command for the VM

Use the scratch database `voting_load` only (the script refuses any other, and refuses a database
that is not freshly migrated and empty, so recreate it before every run; voting rows are append-only):

```bash
./scripts/bootstrap_db.sh voting_load <superuser> <port> <host>
MIGRATE_DATABASE_URL=<schema_owner url for voting_load> ./scripts/migrate.sh
# point a temporary app instance (DATABASE_URL_VOTER and DATABASE_URL_ADMIN) at voting_load, then:
export LOAD_TEST_DATABASE_URL=<schema_owner url for voting_load>
free -m
python scripts/load_test.py --profile realistic --sample-steal --base-url http://127.0.0.1:8000
free -m
```

With no other flags this seeds a 1,500-voter roster, runs 500 voters over 30 minutes and takes about
32 minutes. Run it on the VM that serves the app; figures from any other machine are not VM figures.

## Flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--profile realistic` | `default` (T246) | Selects this profile. The flags below are refused without it. |
| `--voters` | 500 (200 for the T246 profile) | Voters who try to vote. Must not exceed `--roster` (default 1500). |
| `--burst-voters` | 400 | Voters arriving at random times in the first `--burst-minutes`. At most `--voters`; the rest go to the tail. |
| `--burst-minutes` | 15 | Length of the burst window. |
| `--tail-minutes` | 15 | Remaining voters arrive at random times in the window after the burst. |
| `--think-login` | 5,15 | Seconds (low,high, uniform) before submitting the login. |
| `--think-ballot` | 45,150 | Seconds between loading the ballot and submitting it (review and vote follow at once). |
| `--think-done` | 2,5 | Seconds on the done page before the voter leaves. |
| `--seed` | 1 | Seeds arrival times and every voter's pauses, so a run is reproducible. |
| `--time-scale` | 1 | Divides every arrival time and pause. Smoke runs only (see below). |
| `--sample-steal` | off | Reads `/proc/stat` every 5 s (Linux, no root) and reports CPU steal. Other platforms print `NOT MEASURED`. |
| `--roster`, `--positions`, `--base-url` | as T246 | Unchanged. |

Each voter runs the existing portal flow (login form, login, ballot, review, vote, done) with the
same synthetic roster. After each pause the client opens a new connection, as a browser does when the
server has dropped an idle one. The two admin consoles of T246 are not run in this profile.

## Reading the output

- **Voters started and completed, failures by type:** failures are named by outcome (`timeout`,
  `transport_error:<class>`, `server_error`, `login_failed` and so on), never by voter.
- **Peak concurrent voters mid-session** (between the first and last request, pauses included) and
  **peak in-flight requests** (requests waiting for a response at the same instant).
- **Per request type:** count, p50, p95, p99 and max latency in milliseconds for `login_form`,
  `login` (POST /login), `ballot`, `review`, `vote` (POST /vote) and `done`.
- **Arrivals per minute:** voters actually started in each wall-clock minute.
- **Bytes:** response status line, header lines and body as counted by the client, per request type
  and per completed voter. Request bytes and TLS or proxy overhead are not counted.
- **CPU steal:** mean over the whole run and the worst 5 s interval, measured on the machine that runs
  the script. Memory and peak database connections are sampled once a second.
- Output holds counts and timings only: no matric number, name, cookie or ballot content.

### Verdict (proposed thresholds, this profile only)

Printed only when `--time-scale` is 1. `REALISTIC PASS` needs all of:

- at least 99 percent of voters complete;
- zero 5xx responses;
- zero duplicate or lost votes (voters marked voted equal completed voters, and selections equal
  completed voters times positions, with no `already_voted` response);
- p95 at most 2 s for login, 3 s for ballot and 3 s for vote.

Otherwise it prints `REALISTIC FAIL:` followed by the failing items.

### Scaled runs

Any `--time-scale` other than 1 prints `NOT A VALID CAPACITY RESULT` at the start and the end, prints
no verdict and never prints PASS. Use it only to check that the script works, for example:

```bash
python scripts/load_test.py --profile realistic --voters 40 --roster 100 --positions 3 \
    --burst-voters 32 --time-scale 20 --sample-steal --base-url http://127.0.0.1:8000
```

## External mode: run from a PC against a public HTTPS rehearsal server (T268)

`--external` runs this same realistic profile from another machine against a rehearsal server
reachable over HTTPS. It makes **no database access, no seeding and no database check**, and the
T246 gate is not involved. Use it only against a rehearsal server whose election is a throwaway:
every vote it casts is a real vote there.

### Safety guards (all checked before the first request; any failure prints `REFUSED` and sends nothing)

- `--external` needs `--profile realistic`; `--matric-file` and `--confirm-rehearsal-host` are refused without `--external`.
- `--base-url` must be `https://` with no path, query or credentials.
- `--confirm-rehearsal-host <host>` is required and must equal the host in `--base-url` exactly (no port, no trailing dot).
- Every line of `--matric-file` must match `^RUN/2026/[0-9]{4}$` exactly, with no repeats. One other line
  refuses the whole run, so real matrics cannot be sent by a typo. Blank lines are skipped.
- `--roster` and `--positions` are refused (they size the database seed, which does not exist here).
- The first output line is `EXTERNAL MODE: target host <host> port <port>`.

### Requirements: Python 3.9+ standard library only (T270)

External mode, `--help` and `scripts/make_synthetic_roster.py` need **only the Python 3.9+ standard
library**. They do not import `psycopg`, `psycopg_pool`, Flask, Werkzeug, pyotp or anything from `app/`
or `probes/` (those load only for database seeding, verification and admin sessions in the non-external
modes). No `pip install` and no virtual environment are needed; a plain checkout is enough.

On a phone (Termux), with `matrics.txt` made on the PC and copied over (or made on the phone with
`make_synthetic_roster.py`):

```bash
pkg install python git
git clone <repository url> voting-site && cd voting-site
python scripts/load_test.py --profile realistic --external \
    --base-url https://REHEARSAL-HOST --confirm-rehearsal-host REHEARSAL-HOST \
    --matric-file matrics.txt --voters 20 --burst-voters 16 --time-scale 20
```

### Commands, on your PC (from a checkout of this repository)

```bash
# 1. Generate the rehearsal roster CSV and the matching matric file (RUN/2026/0051 upward):
#    520 voters = 20 for the smoke run plus 500 for the full run.
python scripts/make_synthetic_roster.py --count 520 \
    --csv rehearsal_roster.csv --matric-file rehearsal_matrics.txt

# 2. Import rehearsal_roster.csv on the rehearsal server (admin console, Roster), freeze, set the
#    ballot and open the election there. Rehearsal server only.

# 3. Smoke run first: the first 20 matrics, scaled down, about 1 minute, no verdict.
python scripts/load_test.py --profile realistic --external \
    --base-url https://REHEARSAL-HOST --confirm-rehearsal-host REHEARSAL-HOST \
    --matric-file rehearsal_matrics.txt --voters 20 --burst-voters 16 --time-scale 20

# 4. The full run: the other 500 matrics (the smoke voters have voted; a voter who already voted gets
#    already_voted and is reported as a failure), about 32 minutes.
tail -n +21 rehearsal_matrics.txt > full_matrics.txt
python scripts/load_test.py --profile realistic --external \
    --base-url https://REHEARSAL-HOST --confirm-rehearsal-host REHEARSAL-HOST \
    --matric-file full_matrics.txt --sample-steal
```

Replace `REHEARSAL-HOST` with the same host in both places. `--voters` takes the first N matrics of the file.
The generator refuses to overwrite files without `--force`, and the roster CSV passes the admin import
(exact header `matric_number,name`, upper-case matrics, plain-text names "Rehearsal Dummy NNNN").

### What the report means

- The client sees only statuses and the done page. `EXTERNAL PASS (client side only ...)` needs at least
  99 percent completion, zero 5xx, no `already_voted`, and the p95 limits above. Latency includes your
  network path and TLS, so it is **not** a server or VM figure, and CPU steal is that of your PC.
- **Vote integrity is NOT VERIFIED by the client.** After the run, check on the server in the admin console
  tally: voted equals the completed count printed by the client (plus any earlier rehearsal votes) and each
  position's counts sum to that figure. Nothing in this mode checks that.
- A run with `--time-scale` other than 1 prints `NOT A VALID CAPACITY RESULT` and no verdict, as before.

## Assumptions behind the defaults

- **500 voters:** a planning figure for the number who vote in one sitting out of about 1,500 registered; it is not a measured turnout.
- **80 percent in the first 15 minutes:** voters cluster right after polls open or after an announcement; 400 of 500 in the burst and 100 over the next 15 minutes.
- **1 to 3 minute sessions:** 5 to 15 s to log in, 45 to 150 s to read and choose, 2 to 5 s on the confirmation page, plus request time. This is an estimate of a person on a phone, not a measurement.
- Uniform draws inside each range and uniform arrivals inside each window are simplifications.

None of these has been checked against real voters. The thresholds are proposals for the operator to confirm or change; until then this profile gives numbers, not a gate.
