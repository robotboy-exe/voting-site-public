# Voting System Shape v1.0: Trusted Operators and Pre-issued Codes

Oct 29, 2026 · @operator

## Purpose and status

This document changes the Consolidated Shape (Oct 17, 2026) for the build that will actually run. Everything the consolidated shape says and this document does not change still stands, and decision numbers (D1 to D12) refer to it. Where the two differ, this one wins.

Two things changed the design:

1. **Trust.** The electoral commission chairman accepted that the system administrator can technically access stored votes. That closes open question 12 and removes the operator-proof machinery. Keep the chairman's WhatsApp reply (a screenshot is enough) as the written record.
2. **Authentication.** Free email tiers cap daily sends, so voters get a unique voting code by email in advance, in batches, instead of a one-time code at login.

## Inputs on record

- The election rules call for a secret ballot. Read here as: other voters and candidates cannot see how anyone voted. The administrator is disclosed, not hidden (see Trust model).
- Only the commission chairman runs and watches the system on election day. The chairman can show the results dashboard to students.
- The registry supplies an email address per matric number.
- Host: self-managed PostgreSQL on the Oracle Always Free VMs (1 GB RAM, 1 OCPU, with swap). The second VM can hold encrypted backups.
- The election is less than two weeks away. Development has about one week.
- No readiness test. No SSO.

## Trust model

**Trusted during voting:** the administrator (superuser, server access, whoever deploys code) and the hosting provider. This is disclosed to the chairman and accepted.

**Working agreement:** the administrator does not look at ballot-linking data (ballot rows together with voted flags, backups or dumps). Any use of superuser access during voting is written in the reconciliation report.

**Not accepted, enforced by controls:**

- Duplicate voting by one matric number.
- Live tally disclosure to any role other than the turnout count.
- The voter app or the reporting role touching any voting table.
- Ballot data in logs, monitoring tools or third-party scripts.
- An admin voting as a voter through roster edits.

**Mitigated, detectable but not prevented:** stuffing votes for non-voters by the app or the help desk; a phishing clone of the voting site; an outage during polls.

**Accepted, as in the consolidated shape:** a voter lets someone else vote or their email is compromised; voters discuss their choices; a voter screenshots their own review screen; login logs show roughly when each voter voted.

## What drops

These defend against operators, who are now trusted.

- **D6:** the schema owner login lockout, superuser-owned guards (event triggers, forced row-level security, the trigger that fixes T) and the no-login tally role with its read policy. The tally becomes a function owned by the schema owner that keeps both gates in D5.
- **D8:** the catalog fingerprint, the `xmin` checks and the off-host WAL copy.
- **D10:** database-enforced two-person approvals and database-issued admin sessions. The chairman uses one admin login (password plus authenticator-app TOTP) with step-up TOTP for open, close, extend, roster change and cap reset, and every action goes in the log.
- **D12:** treating backups and dumps as link-bearing special data. The deletion schedule stays.
- **D1, D8:** the readiness test, the unconfirmed-list count and the "vote recorded" email. The recorded email would need another five days of free-tier quota. The confirmation screen and a logged-in participation self-check replace it.
- **D1:** SSO.

## What stays

- **D6, function-only access.** The voter app and admin app hold EXECUTE on named functions only and no privilege on any voting table. EXECUTE is revoked from PUBLIC on every function. No views over ballot data.
- **D4, `cast_vote`.** One `SECURITY DEFINER` function, session-bound, with the election-row lock, the whole ballot validated before any write, a one-way voted flag and named statuses returned instead of errors. Every `SECURITY DEFINER` function pins `search_path` with `pg_temp` last. Connections are fixed at READ COMMITTED.
- **D3.** One ballot row per position, Abstain as a choice, a complete ballot required, no timestamps, UUIDv4 IDs, no foreign key from `selections.choice_id` to `choices`, and no vote counter row. Review screen, `Cache-Control: no-store` and POST-only submission.
- **Simple triggers as bug guards:** the voted flag is one-way and `selections` is append-only. The owner is trusted, so these protect against mistakes in your own code, not against an attacker.
- **D5, closing.** Only the scheduler closes, and the voter app never holds the close or extend functions. The tally runs only once the committed status is closed and refuses inside any transaction that has written anything. The database clock is the only time source (`clock_timestamp()`).
- **D7, logging.** `log_statement` none, `log_min_error_statement` panic, parameter-length settings 0, `track_commit_timestamp` off, `log_connections` on. The driver binds parameters on the server. No ballot payload in app, proxy or monitoring logs. No third-party scripts and a strict Content-Security-Policy.
- **D8, reconciliation.** At close, ballot rows per position must equal the voters marked voted, no ballot row may name an unknown choice, and T and the window must equal the values published at open. Every voter marked voted must appear in the Gmail account's Sent folder or the paper help-desk register.
- **D9.** During voting: registered, voted and turnout only, refreshed every 30 to 60 seconds. At close: per-position tallies including abstentions go to the chairman and observers together. No ballot export.
- **D11.** In-person help desk as fallback, with a signed paper register.
- **D12.** Retention schedule, test elections in a separate database, production created fresh with a zero report at open.

## What changes: credentials and login (D1, D2, D5)

**Voting code.** One per voter, random, 12 characters from an unambiguous 32-character alphabet (about 60 bits), shown in groups of four and read case-insensitively. That length is a proposal; it must be long because the code lives for days. Only an HMAC-SHA256 of the code is stored.

**Where the HMAC is computed (proposed, resolves open question 14).** The app computes it with a server secret held in the app environment, and the database function looks the code up by hash equality. At 60 bits, timing leaks from the lookup are not a practical concern.

**Validity.** From issue until close. A code is used up only when `cast_vote` commits. Logging in does not consume it, so a reload, a dead phone or a killed tab costs the voter their picked choices and nothing else.

**Login.** The voter enters matric number and code on one form. Failure returns a generic message that does not say whether the matric number exists. Wrong tries per code: 5, then a 15-minute cooldown, never a permanent lock, so an attacker cannot burn a rival's code. Successful logins are not counted against the limit but stay rate-limited. Per-IP limit 60 requests per 10 minutes, with an alert above that.

**Session.** 20 minutes from login. A new login voids the old session, so there is one active session per voter. It ends when the vote commits. A voter who logs in after a committed vote sees "Your vote is already recorded".

**Issuance, in order:**

1. Import the roster from the registry export. Emails come from the registry only.
2. Freeze the roster, positions and choices, and publish the roster hash and ballot-definition hash. The freeze happens before the first batch.
3. Generate codes with a database function.
4. Send in daily batches from the dedicated Gmail account, at most 300 per rolling 24 hours. The email contains the code and the official URL, says to enter the code only on the official site and never through a link, and says what the voter does if it does not arrive.
5. Use the Gmail Sent folder as the independent send log, and collect bounce notices from the account's inbox. The bounce list sizes the help desk.
6. Open the polls after the last batch, plus one buffer day.

**Resends** go through the help desk and use leftover daily quota. A resend issues a new code and voids the old one.

**Closing rule (D5, simplified).** Every code is issued before T. A session started before T may finish within 20 minutes after T. The scheduled close sets the status to closed at T + 20 minutes and waits for in-flight votes. T and the window are set at open and published. Extensions are decided before T under a pre-agreed rule and logged.

**Provider limit.** Codes go out from a dedicated Gmail account over SMTP with an app password. A personal Gmail account allows about 500 recipients per rolling 24 hours, but Google can throttle bursts earlier, so the sender is capped at 300 a day. 1,500 voters then take five sending days. Run an early test to Gmail, Yahoo, Outlook and a school inbox before the first batch.

## Help desk (D11, adjusted)

The voter shows a student ID to two officials, ideally with a candidate agent present. The desk issues a one-time code bound to that matric number, valid for 15 minutes. The email on file is never changed. Each code goes in a paper register signed by both officials and the agent, and reconciliation compares the register with the issue log. Whether the chairman alone or named officials issue desk codes from admin sessions is open question 2 below.

## Scope for one week

**Must ship**

- Schema, roles and the functions: `cast_vote`, code issuance, login and session, turnout, tally, close, audit writes.
- Voter portal: login, ballot with all positions, review screen, single submit, confirmation.
- Admin portal for the chairman: roster import and freeze, code generation, batch send, open, extend, close, help-desk codes, turnout and results.
- The scheduled close, logging settings and the reconciliation report.
- The probes below, passing on the VM.

**Defer:** referenda UI, turnout chart, SSO, authenticator recovery tooling.

## Verification

The build ships only if these pass on the real VM with the real driver.

- Voter app and reporting role: every read and write on every voting table is denied.
- An invalid ballot returns `invalid_ballot`, the voted flag is unchanged and a valid retry succeeds.
- A double submit from two sessions gives one `ok`, one `already_voted` and one set of ballot rows.
- `EXPLAIN` on anything the app or reporting role can call shows no per-choice estimate while polls are open.
- The tally refuses until the close commits and refuses inside any transaction that has written anything. The voter app cannot call close or extend.
- The close waits for in-flight votes and no ballot lands after it.
- A temporary table cannot shadow a table read by any function. PUBLIC can execute no function.
- After a double submit, an invalid ballot and an after-close submit, the server log holds no matric number, choice ID or code. No parameter values appear in the log, and a second session sees none in `pg_stat_activity`.
- A login then reload then login again works and the code is still valid. A code is refused after its vote commits. Five wrong tries cool down and do not lock permanently. A code stays valid across several days.
- A vote whose code was never sent shows up in reconciliation.
- `track_commit_timestamp` is off. One backup restores with identical tallies.
- Rehearsal: about 50 volunteers on real phones, a close under load, and a load run on the 1 GB VM watching memory.

## Schedule

Election day is a configured date, assuming polls open that day. On the free email tier, codes go out the pre-election window and the buffer day is the buffer day, so the issuance side must be stable by Nov 2.

- **Oct 29 to 31:** runbook, VM setup (PostgreSQL, reverse proxy, HTTPS), domain and sender verification, schema, `cast_vote` and issuance functions with their probes.
- **pre-election (checkpoint):** if `cast_vote`, issuance and their probes are not passing, switch to Belenios on its public platform.
- **pre-election and 2:** roster import and freeze, code generation, batch sender and the basic admin portal. The roster export from the registry is needed by Nov 2.
- **the pre-election window:** code batches go out, at most 300 a day (to be checked with the provider). Build the voter portal, tally, scheduled close, logging settings and reconciliation in these days.
- **Nov 6 to 8:** rehearsal on real phones, load run on the 1 GB VM, backup restore and code freeze.
- **the buffer day:** buffer day. Polls open the election date, after the last batch.

Start today, in parallel: the roster export from the registry (needed by Nov 2), a domain and sender verification, and the voting window length.

## Open questions

| # | Question | Who answers | What it decides |
| --- | --- | --- | --- |
| 1 | Election date and voting window length | Chairman | The whole schedule and the first batch date |
| 2 | Who issues help-desk codes: the chairman only, or named officials with their own admin accounts? | Chairman | The desk procedure and admin accounts (D10, D11) |
| 3 | Dispute window length | Election rules | Retention (D12); default 30 days |
| 4 | Whether code emails from the Gmail account reach school inboxes (early test) | Provider | Number of sending days and help-desk sizing |
| 5 | Unopposed positions: candidate plus Abstain, or Yes/No on the one candidate? | Election rules | Ballot definition (D3) |
| 6 | Is a 20-minute session long enough on a slow phone? | Chairman, after the rehearsal | D2 |
| 7 | Lawful basis for holding and emailing the roster, and the retention periods | Data protection officer | Whether and how emails go out; D12 |

**Closed by decision:** host (own PostgreSQL on the Oracle VM); trusted operators (chairman accepted); backups (on the VMs); readiness test and SSO (dropped); scheduler (cron or pg\_cron on the VM, outside the app); HMAC placement (proposed above, pending your confirmation).

## Superseded by this document

| Was | Now | Why |
| --- | --- | --- |
| One-time 6-digit code, 10 minutes, at each login | Pre-issued 12-character code valid until close, used up at vote commit | Free email tiers cap daily sends |
| Owner login lockout, guards, fingerprint, off-host WAL copy | Removed | Operators are trusted and disclosed |
| Database-enforced two-person approvals | One chairman admin login with step-up TOTP and an action log | Only the chairman runs the system |
| Readiness test, unconfirmed list, "vote recorded" email | Bounce report, help desk, confirmation screen and self-check | No time, and the quota is needed for codes |
| Login shows masked email on a found matric number | Generic failure message | The voter now supplies both matric number and code |
