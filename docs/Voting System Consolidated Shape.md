# Voting System Consolidated Shape

Oct 17, 2026 · @operator

## Purpose and sources

This is the single shape document for writing the architecture. Each decision appears once, in final form. Where it differs from the earlier documents, this one wins; anything in the shape handoff it does not change still stands.

It consolidates:

- **Shape handoff** (`shape.txt`): the original shape and 14 reviewer questions.
- **First review** (`Voting System Shape Review.md`, Oct 16, 2026).
- **Second opinion** (`Voting System Shape Review – Second Opinion.md`, Oct 16, 2026).
- **Two independent probe runs on PostgreSQL 16.15.** One ran in the consolidating session; the other ran blind, from the three documents only. Both tested the documents' claims as the role an attacker would hold.

Evidence tags in brackets point to the probe files:

- **\[R:id\]** = `results.txt`, the blind run (39 probes; reproduced by `voting_probes.py`).
- **\[F:set\]** = `probe-facts.md`, the consolidating run (sets A to F; E is the tie-break against superuser-owned guards, F reproduces the close-and-tally attack).
- **\[V:n\]** = finding n of the fresh-eyes review of this doc (Oct 17, 2026). Findings 1, 2, 5 and 7 were reproduced on PostgreSQL 16.15; finding 3 is reasoning only.
- **\[B\]** = the blind build of this doc (Oct 17, 2026): D3 to D6 implemented from the text alone and attacked, on PostgreSQL 16.15 with psycopg 3.3.6. Results in `results-1.txt`; `probes.py` rebuilds and re-runs it with `build.sql`, `freeze.sql` and `reset.sh`.

A decision without a tag rests on the reviews' reasoning, not on a probe.

## Verdict

**Approved only if the controls below are added (option 3).** The structure stays: one monolith, one PostgreSQL database, email OTP, an atomic conditional update, per-position ballot rows and no receipts. What changes is where the logic lives and who is trusted.

The four changes that matter most:

1. **The app's database role touches no voting table.** It only calls database functions. That closes the leaks the app role had under direct grants \[R:S2-live, R:S3, F:A\]. Bound parameters close the one left under function-only access \[R:L6\].
2. **Leak channels the reviews missed are closed or contained.** Planner estimates, the error log and other sessions' query text are closed (D6, D7). Dump row order is contained by treating every dump as sensitive (D7, D12). The foreign-key lock, found by the second opinion, goes with the key (D3).
3. **The schema owner cannot log in from freeze until the database is destroyed.** Superuser-owned guards back this up where the host allows them. The superuser and the hosting provider are named as trusted, pending the product owner's sign-off \[F:E, R:G1, R:SU1, V:2\].
4. **Tallies go to observers once the status is closed, before any maintenance step.** There is no ballot export and no commitment hash \[R:H1, F:D\].

These parts of the shape handoff stand unchanged: scale and infrastructure (§3), no receipts (§8.4) and the operational model (§15). These stand with changes:

- **§2 Product scope:** each voter makes one choice per position, and that choice may be Abstain (D3).
- **§5 Components:** admins cannot edit contact details by hand (D1, D10), and there is no anonymised ballot export (D9).
- **§11.2 Polling:** every 30 to 60 seconds, not every 15 to 30 (D9).

## Trust model

**During voting, only the superuser, the hosting provider and whoever can deploy code can link a voter to a ballot or alter ballots undetected.** Procedure limits them, not the database. Everyone else is limited by controls the probes tested.

| Actor | Can link voter to ballot? | Can alter ballots? | Main controls | Evidence |
| --- | --- | --- | --- | --- |
| App database role, credentials stolen | No | No. It can stuff votes for non-voters through `cast_vote` | Function-only access, bound parameters, external reconciliation | R:S2-live, R:R2-I1, F:B |
| App process with modified code, or a code deployer | Yes: sees voter and choices in each request | Yes, for the votes passing through it | Code freeze, published commit hash, two-person hosting access | Second opinion item 8; not testable in the database |
| Schema owner | Yes, if it can log in (`xmin`, `EXPLAIN`, FK lock) | Yes without guards. With guards, only stuffing | No login from freeze until destruction; superuser-owned guards; catalog fingerprint | R:S1, R:R2-O1, R:G1, F:E, V:2 |
| Superuser or hosting provider, including backups | Yes | Yes. A careful rewrite leaves no trace in the tables; the WAL records it | Trusted. Tallies to observers at close; off-host WAL copy if the host allows | R:SU1, R:W1, R:H1, F:C |
| Help-desk officials, colluding | No | They can stuff votes for absent voters | Two officials per code, a candidate agent present, the per-code log | Second opinion item 2 |
| Admin (portal user) | No | No. Roster edits are blocked after freeze | No database role; registry-only emails; freeze | First review Q10 |
| Observer or reporting role | No | No | Turnout function only; tally runs only once the status is closed | R:T1, V:5 |

**Accepted, in writing:**

- A voter lets someone else vote, or their school email is compromised.
- Voters discuss their choices; coercion outside the voting interface.
- A voter screenshots their own review screen.
- Login logs show roughly when each voter voted. That reveals participation, not choice.
- The superuser, the hosting provider (backups included) and anyone who can change the running app code are trusted during voting. This needs the product owner's sign-off (open question 12).

**Not accepted, enforced by controls:**

- Duplicate voting by one matric number.
- Live tally disclosure to any role, the owner included.
- The app or the schema owner linking a voter to a ballot, or altering ballots.
- An admin voting as a voter through roster edits.
- Ballot data in logs, monitoring tools or third-party scripts.

**Mitigated, detectable but not prevented:**

- Stuffing votes for non-voters, by the app or the help desk. Residual risk: an app that really sends codes to inboxes nobody reads is not caught; the unconfirmed-list count narrows it (D8).
- A phishing clone of the voting site.
- Using up rival voters' daily code cap.
- Exhausting the email provider's quota.
- An outage during polls.

The shape listed "database administrator changing ballots without detection" as not accepted. That item is now split: the schema owner stays not accepted and is enforced; the superuser and host move to accepted.

## Final decisions

Twelve decisions, D1 to D12. The change list and open questions refer to them by number.

### D1 Authentication

- **Method:** matric number plus a one-time code sent to the school email address, with an in-person help desk as fallback (D11). University SSO replaces the code only if IT already runs it and will support election day (open question 8).
- **Emails** come only from the registry export. Voters never supply them, and the portal has no free-text email editing.
- **Login response:** say whether the number was found and show the masked destination, for example "Code sent to s\*\*\*@…". Per-IP limits stop bulk lookups.
- **Official URL:** announced in advance and printed in every code email.
- **Readiness test,** one to two weeks before: the email carries a code that the voter enters on the official site, never a link to click. The unconfirmed count sizes the help desk.

### D2 Codes and sessions

| Setting | Value |
| --- | --- |
| Length | 6 digits |
| Expiry | 10 minutes |
| Active codes per voter | One; a new request voids the old one |
| Wrong tries per code | 5, then the code is void |
| Resend cooldown | 60 seconds |
| Codes per voter | 3 per 15 minutes; 10 per election day |
| Cooldown after 3 voided codes | 15 minutes, never permanent |
| Per-IP limit | 60 requests per 10 minutes, alert above that |
| Storage | Separate code table; HMAC-SHA256 with a server secret; constant-time compare |
| Voter session | 20 minutes from login, single use; ends when the vote commits |

- **Why these numbers:** 50 guesses per voter per day gives a 1 in 20,000 chance, or 0.075 expected takeovers across 1,500 voters \[R:M1\]. A plain hash of a 6-digit code was reversed in 0.34 seconds \[R:M2\].
- **Cap abuse:** anyone can use up a rival voter's daily cap. Alert when more than 20 voters hit it. The help desk can reset a cap, logged with both officials' IDs.
- **Email quota:** the worst case is 15,000 sends in a day. Size the provider plan for it and alert on the overall send rate.
- **Database functions issue codes and sessions.** One function records each code; another checks it and issues a session. `cast_vote` (D4) accepts only a session issued that way. A compromised app can still create a code without emailing it; a vote with that code has no matching send in the provider's log. An app that really sends the code is not caught this way (D8).

### D3 Ballot model and storage

- **Every position offers its candidates plus Abstain,** and the voter must choose one per position. Abstain is an ordinary choice row, created with the position.
- **One row per position:** `(id, election_id, position_id, choice_id)`. No shared ballot ID, no timestamps and no ORM auto-timestamps on ballots or on the voter's voted flag.
- **IDs are random UUIDv4** from `gen_random_uuid()`. Their order showed no link to voting order \[R:E3\].
- **No foreign key from `selections.choice_id` to `choices`.** The key's lock writes the voter's transaction ID onto the chosen candidate rows. The app role read every ballot that way under the first review's grants \[R:S2-live, R:S3\]. With guards hiding the ballot table, it still linked voters to choices for the owner, alongside planner estimates \[R:FK1, F:E\]. Without the key, `choices.xmax` stayed 0 \[R:R2-S1\].
- **`cast_vote` validates choices instead:** each choice exists, belongs to the position it is submitted for, and every position is covered exactly once. Foreign keys to `positions` and `elections` stay; they reveal participation only \[R:R2-S1\].
- **Freeze at ready:** roster, positions and choices freeze when the election leaves draft. A hash of the ballot definition is published alongside the roster hash.
- **Voter screens:** a review screen before submit, a confirmation that does not repeat the choices, `Cache-Control: no-store` on ballot pages, and submission by POST only.
- **Referenda** fit as a position with Yes, No and Abstain; no schema change.

### D4 Vote transaction

The vote is one `SECURITY DEFINER` function, `cast_vote`, owned by the schema owner with a pinned `search_path`. It runs these steps in one transaction:

1. Take the voter from the session argument, never from the request body. The session must be verified, unused and unexpired; otherwise return `invalid_session`.
2. Lock the election row with `FOR SHARE`. Accept only if the status is open and the time is before T, or the time is between T and T + 20 minutes and the session's credential was issued before T (D5). Otherwise return `polls_closed`. Time comes from `clock_timestamp()`; `now()` stayed frozen at transaction start \[R:C4\]. The function owner takes the lock, so the app needs no privilege on `elections`. Granting the app UPDATE for the lock let it reopen a closed election \[R:C2\].
3. **Validate the whole ballot before writing anything.** Each choice exists and belongs to the position it is submitted for, and every position is covered exactly once (D3). Choice IDs arrive as text and are parsed inside the function, so a malformed ID is just another invalid ballot \[B\]. An invalid ballot returns `invalid_ballot` with nothing written.
4. Flip `has_voted` from false to true only if it is false. Zero rows changed returns `already_voted`.
5. Insert one row per position.
6. Mark the session complete, then commit.

Rules around it:

- **Statuses:** `ok`, `invalid_session`, `polls_closed`, `invalid_ballot` and `already_voted`. Resubmitting a used session returns `invalid_session` \[B\].
- **Expected rejections return a status and never raise an error.** A raised error writes the failing statement to the server log by default \[F:A, R:L2\].
- **Every status is returned before the first write.** With validation after the flip, an invalid ballot committed `has_voted = true` with no ballot rows; the voter's retry then returned `already_voted` \[V:1\]. Any unexpected failure after a write must raise, so the whole transaction rolls back. To log a blocked duplicate (D7), the app calls a separate audit function after `already_voted`.
- **READ COMMITTED isolation, fixed in the app's connection settings.** A concurrent duplicate waited, then changed 0 rows \[R:C1, F:A\]. Under SERIALIZABLE the duplicate raised a serialization error instead of returning a status \[B\].
- **Every `SECURITY DEFINER` function pins `search_path` with `pg_temp` last.** Without it, a temporary table shadowed the real one and the function returned the temporary table's value \[B\].
- **A trigger makes `has_voted` one-way.** It stopped a direct UPDATE by the owner \[R:R2-I1\]. The owner can still disable it unless the guards are in place \[R:R2-O1\].
- **The close waits for in-flight votes.** No ballot landed after it \[R:C3, F:A, B\]. New votes still got the lock while the close waited, so steady traffic can delay it. Rehearse a close under load.
- **A duplicate submit shows "Your vote is already recorded",** not an error page.

### D5 Closing time

- At closing time T, new code requests and help-desk codes stop.
- After T, a ballot is accepted only if that voter's credential was issued before T. The credential is the emailed code, or the help-desk code.
- **At T + 20 minutes a scheduled close sets the status to closed.** That update waits for every in-flight vote holding the election lock \[R:C3\]; once it commits, nothing more is accepted.
- **Only the scheduler runs the close,** as the superuser or as a close role that holds nothing else (D6). The app never holds the close or extend functions \[B\].
- **The tally runs only on the committed closed status, and refuses inside any transaction that has written anything.**
  - A clock gate let a tally run while an accepted vote was still uncommitted, and the next tally's difference revealed that ballot \[V:5\].
  - A status gate alone also leaked. The app closed the election, ran the tally and rolled back, all in one transaction, and read exact live counts. Doing it around one vote gave that voter's exact ballot \[B, F:F\].
  - Refusing when `pg_current_xact_id_if_assigned()` is not null stopped it in both runs \[B, F:F\].
- **T and the window are set at open and published.** Only the two-person extend function can move T, and only before T; a superuser-owned trigger enforces this. With login, the owner moved T directly \[B\].
- The database clock is the only time source.
- The rule is published before election day. A closed election never reopens. Extensions are decided before T, under a pre-agreed rule that needs two admins and a logged reason. An emergency manual close also needs two admins.

### D6 Database roles and access

| Role | Gets | Never gets |
| --- | --- | --- |
| Schema owner | Owns the schema, the vote function and the code and session functions; runs migrations while in draft | Login at any time from freeze until the database is destroyed (D12). After close it could otherwise link every ballot until destruction \[V:2\]. Its credentials are split between two officials and kept off the app server |
| Tally role, no login | Owns the tally function. SELECT on the tables the tally reads, plus a row-level read policy on `selections` that applies only once the committed status is closed | Login, ever. Without SELECT the tally failed; without the policy it returned 0 rows \[V:2, B\] |
| Close role, only if the superuser does not run the scheduler | EXECUTE on the close function only; used only by the scheduler | Any other privilege |
| Voter app | EXECUTE on ballot, codes and sessions, vote, turnout, tally after close, and audit writes | Any privilege on any voting table; the close, extend, roster, help-desk and other admin functions \[B\] |
| Admin app | EXECUTE on the admin functions. Each checks database-issued admin sessions (D10) | Any privilege on any voting table; the vote function |
| Reporting | Turnout function; results function after close | Any table access |
| Backup | Platform snapshots, or dumps taken by the superuser. A non-superuser dump fails under forced row-level security \[V:7, B\] | `BYPASSRLS` or `REPLICATION` on any non-superuser role. A `REPLICATION` role took a physical backup in which `xmin` linked 96 of 98 ballot rows to voters \[B\] |
| Superuser | Installs guards; turns the owner's login off at freeze; owns and runs the close checks (D8); all maintenance after freeze, including admin-authenticator recovery (D10) and destruction (D12) | Use during voting, except emergencies by two people, logged in the reconciliation report |

Admins get no database role; their power is what the admin portal exposes.

Rules:

- **Functions only, never views, over ballot data.** A view filtered to return no rows while open still showed exact per-choice counts through `EXPLAIN` \[F:A\]. The same count as a function showed none.
- **Revoke EXECUTE from PUBLIC on every function.** New functions are executable by every role by default; the observer role could call `cast_vote` until the right was revoked \[R:F1\].
- **The owner cannot log in from freeze until the database is destroyed.** The superuser turns its login off at freeze. Functions owned by the owner kept working, and the app could not re-enable the login \[F:E\].
- **Superuser-owned guards are installed at freeze, where the host allows event triggers.** They are: a DDL-blocking event trigger, an append-only trigger on `selections` covering UPDATE, DELETE and TRUNCATE, forced row-level security on `selections`, a forward-only election status, and a trigger that lets T change only through the extend function.
  - **Policies under forced row-level security:** an INSERT policy for the schema owner, so `cast_vote` can write; the tally role's read-after-close policy; and no SELECT policy that applies to the owner at all. With none, the owner's `EXPLAIN` estimate collapsed to 1 row \[B\]. A policy whose condition is checked at run time, such as `session_user <> 'own'`, still let `EXPLAIN` show per-choice estimates \[F:E\].
  - In two runs the guards stopped every owner attack tried except stuffing, planner estimates and moving T \[R:G1, F:E, B\]. That is why the no-login rule is needed too.
  - The DDL guard is the only control for a trigger created and dropped during voting; the fingerprint misses it (D8) \[F:C, B\].
  - Vanilla PostgreSQL needs a true superuser to create event triggers; whether the host allows that is open question 1.

### D7 Logging and other leak channels

What the system records about voters:

| Event | Log it | Identity | Time precision | Retention |
| --- | --- | --- | --- | --- |
| Code requested, login, login failed | Yes | Matric (as typed, if failed) + IP | Second | Dispute window |
| Ballot page viewed | No | — | — | — |
| Vote submitted | No. The voted flag is the record. No counter row: a row updated by every vote carries the latest voter's transaction ID \[B\]. Turnout is counted from the voted flags on request | — | — | — |
| Duplicate submission blocked | Yes | Matric | Hour | Dispute window |
| Cap or lockout hit, or reset | Yes | Matric, plus both officials if reset | Second | Dispute window |
| Admin login | Yes | Admin ID + IP | Second | Election archive |
| Roster change, help-desk code issued | Yes | Admin ID + matric | Second | Election archive |
| Election opened, closed or extended | Yes | Admin ID | Second | Permanent |

Audit and admin logs are written only through functions and are append-only.

Database settings, to apply and then check on the host:

| Setting | Value | Why |
| --- | --- | --- |
| `log_statement` | `none` | `all` logged each vote with its values; `mod` logged direct inserts \[R:L5a, R:L5b\] |
| `log_min_error_statement` | `panic` | The default logged the full text of a failed vote \[F:A, R:L2\] |
| `log_parameter_max_length` and `log_parameter_max_length_on_error` | `0` | Duration logging wrote bound values by default \[R:L4\] |
| `log_min_duration_statement` | `-1`, or values off as above | Same |
| `track_commit_timestamp` | `off` | When on, every ballot row has an exact commit time \[R:CT1\] |
| `log_connections` | `on` | Makes any owner login attempt during voting visible |

Other channels:

- **The database driver must bind parameters on the server.** With values written into the SQL text, the error log and another app session's `pg_stat_activity` both showed the matric number and choices. With bound parameters they showed only `$1, $2` \[R:L2, R:L3, R:L6, F:A\].
- **App, proxy and monitoring:** never log the ballot payload, even at debug level. Proxy request-body logging off. Error-tracker and APM body capture off on the vote endpoint.
- **Voter portal:** no third-party scripts, all assets self-hosted, and a strict Content-Security-Policy that blocks outside script and connection origins.
- **Row order:** any unordered query or `pg_dump` returns ballots in voting order. With the login log, that rebuilt every ballot without any `xmin` \[R:E1, R:E2, F:D\]. Treat every dump, snapshot and WAL archive from the election period as sensitive (D12).

### D8 Tamper detection

- **At freeze, the superuser takes a catalog fingerprint.** It covers tables, functions with their `xmin` and source hash, triggers, policies and event triggers, plus the server start time; its hash is published. It caught a trigger the owner planted during setup \[R:P1, B\]. A source hash alone missed a swap-and-restore of `cast_vote`; the function's `xmin` caught it \[F:C, B\].
- **The fingerprint misses a trigger created and dropped between the two snapshots.** That attack left no change at all \[F:C, B\]. The DDL guard (D6) or an off-host WAL copy is the control for it.
- **At close, before any maintenance step, in front of observers:**
  - Recompute the fingerprint.
  - `selections` update and delete counters must be 0, and the server start time unchanged. A crash restart silently reset the counters \[F:C\].
  - Ballot rows per position must equal the number of voters marked voted. A voter marked voted with no ballot passed every other check \[B\].
  - The count of ballot rows whose `xmin` matches no voted voter must be 0. This catches a naive edit \[R:SU1\]. The superuser-owned function returns the count only.
  - The count of ballot rows naming an unknown choice must be 0.
  - T and the closing window must equal the values published at open.
- **Tallies are computed once the committed status is closed, and shown to observers at once.** Any later change shows against what they hold \[R:H1\].
- **Stuffing by the app** is caught only when the vote's code was never sent \[B\]. A compromised app can really send a code to an inbox the voter never reads and vote with it: the send log then matches, and the "vote recorded" email lands in the same unread inbox \[V:3\]. A careful stuff by an owner with login also passed every close check; only reconciliation caught it \[B\]. Controls:
  - A "your vote was recorded" email to the school address, without the choices.
  - A participation self-check, behind login so it is not a public lookup.
  - Reconciliation: every voter marked voted must appear in the email provider's send log or the paper help-desk register.
  - The reconciliation report counts votes from voters on the readiness test's unconfirmed list. Those are the voters this attack can use.
- **The help-desk record that reconciliation uses must sit outside the app:** a paper register signed by both officials and the candidate agent. The app alone issued desk codes under invented official IDs, and that desk-path vote passed reconciliation \[B\].
- **Stuffing by the help desk:** colluding officials can issue codes for absent voters. The controls are two officials per code, a candidate agent present, and the register (D11).
- **The WAL recorded every attack,** owner and superuser alike \[F:C, R:W1\]. It only helps if a copy leaves the host in real time, and that copy also holds the voter-to-ballot link (open question 1).

### D9 Observers and results

- **During voting:** registered voters, votes cast and turnout percentage, exact, refreshed every 30 to 60 seconds. No breakdowns of any kind. If a future election has positions with small separate electorates, never show their turnout separately.
- **Once the close commits:** per-position tallies including abstentions go to admins and observers at the same moment. Nobody sees them first. Certification publishes the same numbers marked final.
- **Public, after certification:** tallies, turnout and the reconciliation report. Election officials also get the admin action log.
- **No ballot export to agents and no commitment hash.** Shuffled per-position rows carry only the tallies; unordered ones rebuild ballots \[R:H1, F:D\]. If wanted, publish a hash of the tallies and the reconciliation report instead.
- **The reconciliation report contains:**
  - Registered and voted counts.
  - Ballot rows and abstentions per position.
  - The zero report at open: 0 ballots.
  - Help-desk codes issued, and duplicates blocked.
  - The external reconciliation result.
  - The close checks from D8, and any superuser use.

### D10 Admins, roster and code deployment

- **Admin login:** password plus authenticator-app TOTP, or university SSO with MFA if it exists. No separate break-glass account; a lost authenticator is recovered by the superuser under two-person control, logged in the reconciliation report.
- **Accounts:** two to four named people, no shared logins. Sessions end after 15 minutes idle and 8 hours absolute.
- **Step-up TOTP** for open, close, extend, roster change and cap reset.
- **Two-person approval** for opening polls, extending polls, issuing help-desk codes and any roster change after the readiness test. The database enforces it: each approver presents their own admin session, issued by a database function after their password and TOTP check, and the app cannot pass officials' IDs on their behalf \[B\].
- **Separate admin address,** not linked from the voter portal.
- **Roster:**
  - Emails come from the registry only (D1).
  - Before freeze, eligible matric numbers (not emails) go to candidates' agents for objections. Confirm the lawful basis with the data protection officer under the Nigeria Data Protection Act 2023 first, and tell voters in advance.
  - The roster freezes at ready, enforced in the database.
  - The roster hash and voter count are published at freeze.
- **Code deployment during voting:**
  - Code is frozen and the deployed commit hash is published before polls open.
  - Owner credentials stay off the app server and out of its environment variables.
  - Hosting-account access needs two people.

### D11 Fallback when email fails

1. The voter retries, using the self-service resend.
2. Then the in-person help desk. The voter shows a student ID to two officials, ideally with a candidate agent present.
3. The desk issues a one-time code bound to that matric number, valid for 15 minutes. The email on file is never changed at the desk.
4. The voter votes on their own phone or a desk device, in a private booth.
5. Each code is issued through both officials' admin sessions (D10) and written in a paper register signed by both officials and the agent. Reconciliation compares the two (D8). Desk codes issued before T count under the closing rule (D5).

Prevention before election day:

- A transactional email provider, on a domain with SPF, DKIM and DMARC.
- University IT allowlists the sender in the school mail system.
- The readiness test sizes the desk staffing.
- The provider plan covers the morning peak and the worst case in D2.

### D12 Retention

| Data | Keep | Then |
| --- | --- | --- |
| Code records | 24 hours after close | Delete |
| Roster with voted flags and emails | Dispute window | Delete; keep only counts and the roster hash |
| Authentication logs | Dispute window | Delete |
| Live database, physical backups, snapshots, WAL archives and dumps from the election period | Dispute window | Destroy; they hold the voter-to-ballot link \[R:S1, R:SEAL, R:E2\] |
| Admin action logs | Election archive, for example 2 years | Delete per institution policy |
| Final tallies, reconciliation report, published hashes | Permanent | — |

The dispute window is the petition period in the election rules; use 30 days if they set none. Confirm all periods with the data protection officer.

Election-period backups and dumps are encrypted and held under two-person control until they are destroyed. Test elections run in a separate database; production is created fresh, and the zero report at open proves it holds no ballots.

## Change list

The first group changes the schema, the roles or the vote transaction, so it is settled before any code. Items run in priority order inside each group.

**Must fix before implementation**

- [ ] Voter app and admin app get EXECUTE on their own named functions only and no privilege on any voting table; EXECUTE revoked from PUBLIC (D6)
- [ ] `cast_vote` as specified: session-bound, election-row lock, whole ballot validated before any write, one-way flag, named status returns instead of errors (D4)
- [ ] Every `SECURITY DEFINER` function pins `search_path` with `pg_temp` last; connections fixed at READ COMMITTED (D4)
- [ ] Owner has no login from freeze until destruction; a no-login tally role owns the tally; the superuser owns the close checks (D6)
- [ ] Tally gated on the committed closed status and refusing inside any writing transaction, for every role; no views over ballot data (D5, D6)
- [ ] Close run only by the scheduler; T movable only through the two-person extend function, before T (D5)
- [ ] Two-person actions checked in the database against each approver's own admin session (D10)
- [ ] No foreign key from selections to choices; no vote counter row (D3, D7)
- [ ] Per-position rows, Abstain as a choice, complete ballot, no timestamps, UUIDv4 (D3)
- [ ] Codes and sessions issued only by database functions; 20-minute single-use voter session (D2)
- [ ] Closing rule anchored on credential issuance; scheduled close at T + 20 minutes; `clock_timestamp()` (D5)
- [ ] Roster, positions and choices frozen at ready; roster and ballot-definition hashes published (D3, D10)
- [ ] Superuser-owned guards and their policies designed in, or a recorded decision that the host forbids them (D6, open question 1)
- [ ] Backup method chosen: platform snapshots or superuser dumps; no non-superuser role with `BYPASSRLS` or `REPLICATION` (D6)
- [ ] Database driver chosen and passing the bound-parameter tests (D7, Verification)

**Should fix before launch**

- [ ] Database logging settings applied and checked on the host (D7)
- [ ] Owner no-login procedure at freeze, with `log_connections` on (D6)
- [ ] Fingerprint at freeze and the close checks (D8)
- [ ] "Vote recorded" email, logged-in self-check, external reconciliation, unconfirmed-list count (D8)
- [ ] Reconciliation report, zero report at open, and tallies released to admins and observers at the same moment (D9)
- [ ] Code limits, HMAC storage, cap alert, help-desk cap reset, overall send-rate alert (D2)
- [ ] App, proxy and monitoring body logging off; no third-party scripts; strict CSP (D7)
- [ ] Ballot pages: review screen, `Cache-Control: no-store`, POST-only submission (D3)
- [ ] Admin TOTP, step-up and two-person rule; authenticator recovery through the superuser (D10)
- [ ] Code freeze, published commit hash, owner credentials off the app server, two-person hosting access (D10)
- [ ] Masked email on login, announced URL, code-based readiness test (D1)
- [ ] SPF, DKIM, DMARC, IT allowlist, provider plan sized (D11, D2)
- [ ] Help-desk procedure written and staffed, with a candidate agent present and a signed paper register (D11, D8)
- [ ] Election-period backups and dumps encrypted, under two-person control, destroyed on schedule; host deletion confirmed (D7, D12)
- [ ] Test elections in a separate database; production created fresh (D12)
- [ ] Lawful basis for sharing the matric list with agents (D10)
- [ ] Retention schedule agreed with the data protection officer (D12)
- [ ] Written outage, extension and emergency-close rule; one tested restore (D5)
- [ ] Rehearsal with about 50 volunteers, covering the help desk, a cap-exhaustion attack, a close under load and the close checks

**Later**

- [ ] University SSO, if IT offers it (D1)
- [ ] Referendum questions in the admin UI; the schema already supports them (D3)
- [ ] Turnout-over-time chart for observers (D9)
- [ ] WAL shipped in real time to a party independent of the host (D8)
- [ ] End-to-end verifiable voting, if tampering by the host must become detectable. That is a redesign, not a v1 change.

## Verification

**The build ships only if these probes pass against the final schema, on the real host, using the real driver.** `voting_probes.py` is the starting point; adapt it to the final schema. Both probe runs reproduced on PostgreSQL 16.15.

| Probe | Run as | Pass condition | Source |
| --- | --- | --- | --- |
| Direct table access | Voter app, admin app, reporting | Every read and write on every voting table is denied | R:S4, R:R2-S1, B |
| Invalid ballot | Voter app | Returns `invalid_ballot` for every malformed ballot; `has_voted` unchanged; a valid retry succeeds | V:1, B |
| Lock leak | Voter app, owner | No committed vote's transaction ID appears in `choices.xmax`. An aborted owner update can leave one there; that is not a leak | R:R2-S1, F:E, B |
| Planner leak | Voter app, reporting, owner | `EXPLAIN` on anything callable shows no per-choice estimate while open | F:A, F:E, B |
| Tally gate | Voter app, reporting | Tally refuses while an accepted vote is in flight in the closing window; runs only after the close commits | V:5, B |
| Close and tally in one transaction | Voter app | The voter app cannot call the close; the tally refuses inside any transaction that has written anything | B, F:F |
| Tally after close | Voter app | Returns the right counts under forced row-level security | V:2, B |
| Two-person actions | Voter app, admin app | The voter app cannot call close, extend or help-desk functions; admin functions refuse without two distinct valid admin sessions | B |
| search\_path pin | Voter app | A temporary table cannot shadow a table read by any function | B |
| Error log | Voter app | After a double submit, an invalid ballot and an after-close submit, the server log has no matric number, choice ID, token or code | R:L2, F:A, B |
| Session snooping | Second voter-app session | `pg_stat_activity` shows no values from another session | R:L6, B |
| Duration logging | Voter app | No parameter values in the log | R:L4, B |
| Duplicate submit | Voter app, two sessions | First returns `ok`, second `already_voted`; one set of ballot rows | R:C1, B |
| Close race | Voter app and scheduler | Close waits for in-flight votes; no ballot after close | R:C3, B |
| Function rights | Reporting | `cast_vote` refused; PUBLIC can execute no function | R:F1, B |
| Owner lockout | Owner | Login refused from freeze until destruction. With guards and login forced on, every attack except stuffing has no effect, and T cannot move | F:E, R:G1, V:2, B |
| Close checks | Superuser | Each check in D8 fails on its matching attack, including a voter marked voted with no ballot and a moved T | B |
| Fingerprint | Superuser | Detects a planted trigger and a function swap-and-restore | R:P1, F:C, B |
| Backup | Superuser | The chosen backup restores with identical tallies; no non-superuser role has `BYPASSRLS` or `REPLICATION` | V:7, B |
| Commit timestamps | Superuser | `track_commit_timestamp` is off on the host | R:CT1 |
| Stuffing detection | Voter app | A vote whose code was never sent, or whose desk code is not in the paper register, shows up in reconciliation | R:R2-I1, B |
| App and proxy logs | Rehearsal | No candidate IDs in any log after a vote | First review Q4 |

The blind build's `probes.py` is the most complete starting point: it implements the doc as written and runs every row above that a scratch database can test.

Not testable in a scratch database; check on the host or in the rehearsal:

- Managed backups, point-in-time recovery, snapshots and replicas: whether `xmin` and row order survive a restored copy, and whether copies can be deleted early.
- Freed disk blocks after rows are destroyed.
- Email-provider send logs and the help-desk log.
- The CSP, with a report endpoint, and the deploy freeze.

## Open questions

**The host is the question that unlocks the most; settle it first.** Nothing below has been decided silently.

| # | Question | Who answers | What it decides |
| --- | --- | --- | --- |
| 1 | Self-managed PostgreSQL on a small server, or a managed database? | Product owner | Whether event-trigger guards, WAL access, the logging settings and `track_commit_timestamp` are under your control. Without guards, the owner no-login rule carries the defence alone (D6, D8) |
| 2 | Can the host's backups, snapshots and point-in-time copies be deleted at the end of the dispute window? | Host | Whether D12 is achievable, or the provider holds the link until its own retention ends |
| 3 | Tech stack | Architecture step | Constrained, not free. The app is thin; the logic is SQL and PL/pgSQL; migrations are plain SQL; the driver binds parameters on the server; no third-party scripts. Leading candidate: Python with psycopg 3, the only combination tested in both runs |
| 4 | Who holds superuser access and the hosting account, and who can deploy code during voting? | Election officials | The trusted list and the two-person rules (D6, D10) |
| 5 | Unopposed positions: candidate plus Abstain, or Yes/No on the one candidate? | Election rules | Ballot definition (D3) |
| 6 | How long is the dispute window? | Election rules | Retention (D12); defaults to 30 days |
| 7 | What share of students can receive school email today? | Readiness test | Help-desk staffing (D11) |
| 8 | Does the university run SSO that could be used on election day? | University IT | Whether SSO replaces the code (D1) |
| 9 | What is the lawful basis for sharing the matric list with agents? | Data protection officer | Whether the objection step runs (D10) |
| 10 | Do the election rules require a ballot-level record for recounts? | Election rules | If yes, reinstate a randomly ordered export with a test for its order (D9) |
| 11 | What are the email provider's hourly and daily limits? | Provider | Whether a quota attack can block codes for everyone (D2) |
| 12 | Sign-off: are the superuser, the host with its backups, and anyone who can change the running app code accepted as trusted during voting? | Product owner | The trust model's accepted list. If not, the host and deployment choices must change |
| 13 | Is a 20-minute single-use voter session long enough? | Product owner, after the rehearsal | D2. It must cover filling the ballot on a slow phone |
| 14 | Where are the code HMAC secret and the session tokens stored, and how are codes compared in constant time? | Architecture step | D2. PL/pgSQL has no constant-time compare, and the doc does not place the secret |
| 15 | What runs the scheduled close: a database scheduler such as pg\_cron, or an external job using the close role? | Host | D5, D6. It must run outside the app |

## Superseded recommendations

These were in the earlier documents and are no longer the design. Everything else from them is folded into the decisions above.

| Was | Source | Now | Why |
| --- | --- | --- | --- |
| App role inserts ballots and reads aggregated results directly | Shape §10 | Function-only access (D6) | Direct grants leaked every ballot to the app \[R:S2-live\] |
| App reads voters and choices, updates the voted flag, inserts selections | First review Q9 | Function-only access (D6) | Same leak; the election lock also needed an UPDATE grant that let the app reopen polls \[R:C2\] |
| Audit-export role and export function | First review Q9 | Removed (D9) | There is no export |
| Emergency access through the owner role | First review Q9 | The superuser, two people, logged (D6) | The owner never logs in after freeze \[V:2\] |
| Lost-authenticator recovery through the owner role | First review Q10 | Superuser recovery (D10) | The owner cannot log in during voting \[V:8\] |
| Reads through "functions or views" | Second opinion, item 1 | Functions only (D6) | A view leaked exact counts through `EXPLAIN` \[F:A\] |
| Keep the foreign key behind function-only grants | Consolidating run, first pass | Drop it (D3) | Under guards it still linked voters to choices for the owner \[F:E\] |
| Owner login returns after the close checks | This doc, first version | No owner login until destruction (D6) | After close the owner could link every ballot \[V:2\] |
| Validate the ballot after flipping the voted flag | This doc, first version | Validate before any write (D4) | An invalid ballot locked the voter out with no ballot recorded \[V:1\] |
| Seal at close: copy, shuffle, drop | First review Q3 | Tallies to observers first; destroy the live database after the dispute window (D8, D12) | The seal was an unobserved owner step, and dropped rows stayed in WAL \[R:SEAL\] |
| Export ballots to agents, with a commitment hash at close | First review Q8 | No export, no hash (D9) | The shuffled export equals the tallies; an unordered one rebuilds ballots \[R:H1, F:D\] |
| Export-and-quarantine; re-validate choices at export | Second opinion, items 1 and 4 | Quarantine kept, export dropped; validation in `cast_vote` and at close (D3, D8) | No export remains to validate |
| Closing rule: logged in before T, 10-minute cap | First review Q6 | Credential issued before T, 20-minute cap (D5) | Second opinion item 5; late email would exclude voters |
| Tally refuses until the clock passes T + 20 | Second opinion, item 5 | Tally gated on the committed closed status (D5) | A clock gate revealed an in-flight ballot \[V:5\] |
| Same login response for known and unknown numbers | First review Q1 | Say if found; show the masked email (D1) | Second opinion item 10; matric numbers are not secret |
| Readiness email with a confirm link | First review Q1 | Code entered on the official site (D1) | Second opinion item 11; a link trains the phishing habit |
| Timestamps coarse, delayed or batched if needed | Shape §8.2 | None on ballots (D3) | The transaction ID and row order are the stronger channels; timestamps add only risk |
| "Database administrator changing ballots without detection": not accepted | Shape, threat model | Split: owner enforced; superuser and host trusted, pending sign-off (Trust model) | A superuser edit got past the append-only trigger, and a careful rewrite left no trace in the tables \[R:SU1\] |
| Tally gated on the closed status alone | This doc, second version | Committed status, and refusal inside any writing transaction (D5) | The app read live tallies through its own uncommitted close \[B, F:F\] |
| One app role holding all admin actions, including close and extend | This doc, second version | Separate voter-app, admin-app and close roles; two-person actions checked in the database (D6, D10) | The app alone extended T and issued desk codes under invented official IDs \[B\] |
| Aggregate counter incremented on each vote | First review Q4 | Turnout counted from the voted flags (D7) | A counter row carries the latest voter's transaction ID \[B\] |
| Only BYPASSRLS named as the backup danger | This doc, second version | No non-superuser role with BYPASSRLS or REPLICATION (D6) | A REPLICATION role's physical backup linked 96 of 98 ballot rows to voters \[B\] |
