# Feature Specification: Online Student Election

**Feature Branch**: `001-online-student-election`

**Created**: Oct 29, 2026

**Status**: Draft

**Historical input — Superseded 2026-11-04: dormant, not built**: Reason: later commission decisions replaced code login, help-desk support and Abstain. Original description: "Online student election for about 1,500 voters on election day. Voters log in with matric number plus a unique voting code emailed in advance, pick one choice per position (Abstain is a choice), review, and submit once. Secret ballot, automated close, admin dashboard, help-desk support, and post-election reconciliation."

**Decision update (2026-11-04)**: Voters authenticate with matric number alone. Voting-code issuance, sending and help-desk issuance are dormant and not built; ballots contain no Against or Abstain choice; a position with exactly one candidate is elected unopposed; and no observer login, credential or page is provisioned.

## Overview

A student body of about 1,500 eligible voters elects office holders online on election day. Voters identify with their matric number alone. Each voter picks one nominated candidate for every contested position; a position with exactly one candidate shows that candidate pre-selected and locked as elected unopposed. The voter reviews every selection and submits once. The electoral commission chairman runs the election and releases post-close results to voters when the election setting allows it. The election rules require a secret ballot: no voter, candidate, or agent can see how anyone voted.

## Actors

- **Voter:** An eligible student on the registry roster.
- **Chairman:** The electoral commission chairman; the primary official who uses either of the two identical admin consoles to monitor turnout and live per-position tallies and receives final results.
- **Help-Desk Official:** **Superseded 2026-11-04: dormant, not built** Reason: Matric-only login removes operational code recovery. Former scope retained for the dormant code feature: staff assist voters whose emailed code failed, with two officials plus a candidate agent present.
- **Observer / Candidate Agent:** Witnesses the chairman's review in person. No observer account, login, credential, page or direct system view is provisioned.
- **Administrator:** The technical operator, trusted and disclosed to the commission.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A voter casts a ballot (Priority: P1)

The voter opens the official site on a phone, enters their matric number, works through every position in screens containing one or a few positions with their nominated candidates and any optional vetted candidate pictures, explicitly picks exactly one candidate for each contested position, sees each sole candidate pre-selected and locked with an unopposed note, reviews every selection in one compact list, submits once, and sees a confirmation that does not repeat their choices or show voting-period counts.

**Why this priority**: Core purpose of the system. Without ballot submission, there is no election.

**Independent Test**: One eligible voter completes a ballot; the tally later counts exactly one vote per position for that voter.

**Acceptance Scenarios**:

1. **Given** an eligible matric number and polls open, **When** the voter submits a complete ballot, **Then** the ballot is recorded once and the voter sees a confirmation without their choices or voting-period counts.
2. **Given** one or more positions without selections, **When** the voter tries to advance from an incomplete screen or an incomplete ballot reaches review or server rejection, **Then** Next is disabled until every contested position on the current screen is selected, a clear message names what is missing, every incomplete review row is flagged and listed as a direct link to its position's screen, final submission remains disabled while anything is missing, nothing is recorded, and the session remains usable.
3. **Given** a ballot containing a choice that does not belong to its position, **When** submitted, **Then** nothing is recorded and the session remains usable.
4. **Given** a voter who already voted while polls remain open, **When** they log in or submit again, **Then** they see "Your vote is already recorded" without counts and nothing changes.
5. **Given** an unknown or ineligible matric number, **When** login is attempted, **Then** one generic failure message does not reveal whether the matric number exists.
6. **Given** committed close and a `results_audience` setting that permits voters, **When** an eligible voter logs in with their matric number, **Then** they see count-only per-position results with optional same-origin candidate pictures and no Against or Abstain entry; each sole candidate is labelled "Elected unopposed" and has one count per accepted ballot cast.
7. **Given** a position with exactly one candidate, **When** the ballot and review are shown, **Then** that candidate is pre-selected and locked with an unopposed note, the review includes the selection, and the final submission still carries it; omitting or altering it makes the whole ballot invalid.
8. **Given** a ballot screen containing a contested position, **When** the ballot first loads, **Then** no candidate is pre-selected for that position; only locked sole-candidate positions may be pre-selected, except that a server rejection restores the voter's own submitted selections.

---

### User Story 2 - A voter's phone drops the session (Priority: P1)

A voter's browser reloads or the phone kills the tab before submitting. They enter their matric number again and start the ballot over in a new session.

**Why this priority**: Network and phone interruptions on mobile devices are common; a lost session must not disqualify the voter.

**Independent Test**: Log in, reload or drop session, log in again, submit; the vote is recorded once.

**Acceptance Scenarios**:

1. **Given** a voter who logged in but did not submit, **When** they log in again, **Then** the old session is voided and a new session starts for the draft-configured individual voting window.
2. **Given** a voter who submitted but lost the confirmation screen, **When** they log in again, **Then** they see "Your vote is already recorded".
3. **Superseded 2026-11-04: dormant, not built** Reason: Per-code attempt accounting belongs to dormant code authentication. Former scenario: **Given** repeated wrong codes, **When** 5 failed attempts occur for a code, **Then** further attempts on that code enter a 15-minute cooldown, never a permanent lockout.

---

### User Story 3 - The chairman prepares and runs the election (Priority: P1)

The chairman imports and freezes the registry roster, manages candidate positions, choices and optional preloaded candidate-picture metadata, reviews any one-candidate position as unopposed, configures the total election and individual voting windows while draft, freezes the ballot, manually opens polls at or after the scheduled opening, watches admin-only turnout and live per-position tallies, may extend the total window after opening through the existing extension path, and closes the election on schedule. A successful Open action always starts the full configured total window; nothing opens automatically. Code generation and sending remain dormant and are not built.

**Why this priority**: The election lifecycle must be strictly controlled, auditable, and immutable once frozen.

**Independent Test**: On a test election with 50 volunteers, run the full lifecycle from roster import to scheduled close.

**Acceptance Scenarios**:

1. **Given** a roster from the registry, **When** the chairman freezes the roster, **Then** initial roster import is locked and the roster hash and verification counts are published while positions and choices remain editable until ballot freeze. The former code-generation and batch-sending unlock is **Superseded 2026-11-04: dormant, not built** because login is matric-only.
2. **Given** a frozen roster, **When** eligible students are omitted from the initial import, **Then** the chairman may add them individually until election close via a dedicated administrative database function that requires a non-empty registry or chairman authorization reference, rejects duplicate matric numbers, forbids edits or deletions of existing voters, logs each addition and authorization reference immutably next to the audit action ID, and records them for reconciliation; during voting only the roster-verification additions count is visible publicly, and at close the additions hash (`roster_additions_hash`) is public while the full identifying list is available only in the temporary chairman addendum.
3. **Given** positions and choices finalized, **When** the election opens, **Then** the database locks the election, validates the roster hash, computes and records the ballot hash, including each optional candidate-image digest, while atomically freezing the ballot if it was not frozen already, and only then transitions to open; both hashes are lowercase 64-character SHA-256 hex values and positions, choices and image metadata are immutable afterward.
4. **Superseded 2026-11-04: dormant, not built** Reason: Voting-code issuance and sending are not part of matric-only login. Former scenario: **Given** a frozen roster, **When** the chairman starts sending, **Then** codes go out in daily batches within the configured daily cap and each send is recorded.
5. **Given** polls are open, **When** either admin console views the dashboard, **Then** it sees registered, voted, turnout percentage and count-only live per-position tallies, refreshed every 45 seconds via meta tag, with no matric numbers identifying who has voted and no live snapshot write.
6. **Given** the closing time T has passed, **When** the frozen individual voting window elapses, **Then** the election closes automatically and waits for in-flight votes to complete; grace is derived as exactly that session window.
7. **Given** an active sensitive administrative action (open, close, extend or roster change), **When** attempted, **Then** it requires a second authentication factor and is appended to an action log. Former cap-reset and help-desk actions remain part of dormant code/sender documentation.
8. **Given** two active sessions for the shared chairman credentials, **When** a third login succeeds, **Then** the oldest active session ends and only the two newest remain, each retaining its own token, idle timeout and step-up state; all audit actors remain `chairman`.
9. **Given** a draft position with exactly one candidate, **When** the chairman saves or reviews it in the ballot editor, **Then** it remains a valid position and is marked unopposed, with no Against or Abstain choice created.

---

### User Story 4 - Results and reconciliation at close (Priority: P1)

While voting is open, the two admin consoles can read count-only live per-position tallies without writing a snapshot. When close commits, the closed tally is frozen and available to the chairman and, when `results_audience` permits, to eligible voters after matric-number login; permanent snapshot rows are written later by certification. Observers have no system view. The chairman also receives the reconciliation report.

**Why this priority**: Independent verifiability and reconciliation are essential for candidates and observers witnessing the chairman's review to accept the election outcome.

**Independent Test**: Close a test election; tallies match the known test ballots and every reconciliation check passes.

**Acceptance Scenarios**:

1. **Given** polls are open, **When** a non-admin caller requests a tally through `get_tally`, **Then** it is refused; **When** a valid admin session requests the separate live tally, **Then** candidate counts are returned without writing a snapshot.
2. **Given** the election is closed, **When** close commits, **Then** the closed tally is frozen and becomes available at that moment to the chairman and to eligible matric-authenticated voters if `results_audience` permits voters (with permanent snapshot rows written later by certification), with no later audience-specific publication step.
3. **Given** results are displayed, **Then** every per-position result is a candidate count, optional candidate pictures are served from the same origin, no Against or Abstain entry exists, and no result percentage is displayed; a sole candidate is labelled "Elected unopposed" and that candidate's tally equals the number of accepted ballots cast.
4. **Given** the close report is produced, **Then** it shows registered and voted counts, ballot rows per position, duplicates blocked, hashes, published timing values and administrative access records.
5. **Superseded 2026-11-04: dormant, not built** Reason: Active reconciliation no longer depends on code delivery or help-desk evidence. Former scenario: **Given** voters marked as voted, **When** reconciled, **Then** every voted voter must correspond to an entry in the email sender's sent record or the signed paper register.

---

### User Story 5 - The help desk serves a voter whose email failed (Priority: P2)

**Superseded 2026-11-04: dormant, not built**

**Reason**: Matric-only login removes operational code resend and help-desk issuance. The former story remains below as non-normative dormant design.

A voter who never received or lost their code shows student ID to two officials, with a candidate agent present. Through the chairman's authenticated administration console, the desk issues a one-time code valid for 15 minutes, recorded in a signed paper register.

**Why this priority**: Guarantees voter enfranchisement when email delivery fails without altering official roster data or complicating the single-operator trust model.

**Independent Test**: Issue a desk code for a test voter through the chairman console and vote with it; reconciliation matches the signed paper register.

**Acceptance Scenarios**:

1. **Given** a valid desk code issued via the chairman session for an eligible matric number, **When** the voter submits a ballot within 15 minutes, **Then** it is accepted like any standard code.
2. **Given** a desk code issued, **Then** the email address on file remains unchanged.
3. **Given** a resend or desk code issued, **Then** the previous code for that voter is invalidated.

---

### User Story 6 - A logged-in voter follows turnout (Priority: P2)

**Superseded 2026-11-04: dormant, not built**

**Reason**: Voters and the public receive no voting-period voted, turnout or tally counts; roster-verification counts published at roster freeze remain visible.

A logged-in voter sees general election progress before and after voting: total registered voters, total ballots cast so far, and overall turnout percentage. If `turnout_audience` is `public`, a public page shows the same three figures.

**Why this priority**: Promotes voter engagement while preventing early release of partial candidate results.

**Independent Test**: Log in without voting and verify the ballot page shows registered, voted, and turnout figures that match the chairman's dashboard; vote and verify the confirmation and already-voted pages show the same calculation.

**Acceptance Scenarios**:

1. **Given** a logged-in voter who has not voted, **When** the ballot page loads, **Then** it displays registered count, voted count, and turnout percentage, with no per-position figures, no other percentages, and no matric numbers identifying who has voted.
2. **Given** a voter whose vote was just recorded, **When** the confirmation page loads, **Then** it displays the same three turnout figures and calculation without repeating any choices.
3. **Given** a voter who already voted and logs in again, **When** the "Your vote is already recorded" page loads, **Then** it shows the same three turnout figures.
4. **Given** `turnout_audience` is `public`, **When** anyone opens the public turnout page during voting, **Then** it shows only the same registered, voted, and turnout percentage figures; when the setting is `logged_in_voters`, that public page exposes no turnout figures.

---

### User Story 7 - Records are destroyed on schedule (Priority: P3)

After the designated dispute window, voting data that could link voters to ballots is destroyed; only final tallies, the reconciliation report, and published hashes remain.

**Why this priority**: Guarantees long-term voter privacy and compliance with data retention principles.

**Independent Test**: Verify that roster logs, sessions, dormant temporary credentials, and election backup archives can be purged after the dispute window without destroying the final tally report.

**Acceptance Scenarios**:

1. **Given** the dispute window has elapsed, **When** data retention procedures run, **Then** voter tracking flags and session archives, plus any dormant-feature code records, are purged while preserving certified tallies and reconciliation reports.
2. **Given** the identifying-data purge has run, **When** any voter attempts to read results, **Then** none can, because all voters and sessions are gone; before the purge, from close, a voter can read results when the election's `results_audience` setting allows it, and the chairman and administrators continue to read the certified snapshot through `get_tally` after the purge.

---

### Edge Cases

- **Submission at the closing moment**: Accepted only if the session started before closing time T and submission completes before both its individual expiry and T plus the frozen session window.
- **Concurrent duplicate submissions**: If two requests from the same voter arrive simultaneously, exactly one is recorded and the other returns already voted.
- **Brute force or attempt exhaustion**: **Superseded 2026-11-04: dormant, not built** Reason: Per-code cooldown belongs to dormant code authentication. Former behavior: failed logins trigger a 15-minute cooldown per code after 5 attempts; permanent lockouts never occur.
- **Daily email quota reached**: **Superseded 2026-11-04: dormant, not built** Reason: Batch sending is dormant. Former behavior: batch sending halts cleanly, alerts the chairman, and resumes when the quota resets without tight retry loops.
- **Duplicate roster import**: Refused with a clear error identifying conflicting matric numbers.
- **Single-candidate position**: A position with exactly one candidate is elected unopposed. The ballot shows the candidate pre-selected and locked with an unopposed note, the review and submitted ballot retain that selection, and no Against or Abstain choice exists. Omitting the selection remains an invalid ballot under the unchanged exactly-one-valid-choice-per-position rule. The sole candidate's tally equals the number of accepted ballots cast; this is derived from the existing ballot and needs no database change.
- **Server restart during voting**: In-flight uncommitted transactions roll back cleanly; committed votes remain intact and duplicate votes remain blocked.
- **Slow mobile network connection**: The draft-configured individual session window must provide sufficient time to review and submit the ballot without premature expiration.

---

## Requirements *(mandatory)*

### Functional Requirements

**Roster and Eligibility**
- **FR-001**: System MUST import voters exclusively from the official registry export as UTF-8 CSV with header `matric_number,name`; email is no longer imported or required. Name MUST be present, normalized to Unicode NFC after trimming surrounding Unicode whitespace, contain 1 to 200 characters and no control characters, preserve case, and be displayed exactly as normalized. The existing voter email column MUST remain dormant and nullable; it MUST NOT be dropped. A post-freeze addition MUST carry matric number and name under the same normalization rules plus a non-empty free-text registry or chairman authorization reference establishing the official source. Voters MUST NOT supply or edit names or email addresses.
- **FR-002**: System MUST support independent freezes for the roster and the ballot:
  - **FR-002A (Roster Freeze & Post-Freeze Additions)**: Freezing the roster MUST lock bulk roster import, record the fixed initial roster hash (`roster_hash`) and immutable `initial_voter_count`, and set current `voter_count = initial_voter_count`. The former requirement to unlock code issuance and batch sending (`sender_start_batch`) is **Superseded 2026-11-04: dormant, not built** because login is matric-only. `voter_count` thereafter means the current registered total and increments for each committed addition. `roster_hash` MUST bind each canonical matric number and normalized name. `roster_hash`, `initial_voter_count`, the roster freeze timestamp, existing voter matric/name fields, and any dormant email value MUST be immutable after freeze, except that the owner-only retention path may delete identifying data after the dispute window. Until close, `admin_add_voter` MAY add one new voter with a required normalized name only when given a non-empty normalized authorization reference; it MUST reject duplicate matric numbers, forbid edits or deletions, append an immutable audit action containing the reference, and track the action ID for reconciliation. While open, `public_election_info()` MUST expose only the roster-verification additions count, never the additions identities, authorization references, additions hash, turnout or voted count. `close_election` MUST finalize `roster_additions_hash` in the same transaction that closes the election. The hash input binds each canonical addition's matric number and name to its authorization reference and audit action ID. The empty additions set MUST use SHA-256 of empty content (`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`), never null. The full identifying additions list, including matric number and name, MUST exist only in a temporary chairman-only reconciliation addendum and MUST be deleted with other identifying data at the dispute-window boundary. The permanent reconciliation snapshot MUST contain only the additions count, finalized hash, non-identifying assertions, and review attestation. Application roles MUST NOT be able to clear or unset the roster freeze.
  - **FR-002B (Ballot Freeze & Opening Gate)**: Positions, candidate choices and optional candidate-image path/digest metadata MAY be edited while in draft before opening. Opening MUST acquire the election-row lock first. If the ballot is not already frozen, `admin_open_election` MUST validate the complete ballot, including any image metadata, compute and record its canonical hash with each image digest in the hash input, set `ballot_frozen = true` and its freeze timestamp atomically, and only then set status to open in the same transaction. If it was frozen earlier, opening MUST recompute and match the recorded hash. The database MUST reject transition to open unless `roster_frozen = true`, the fixed roster hash is valid, the resulting `ballot_frozen = true`, and both hashes match lowercase `[0-9a-f]{64}` and are immutable. Application roles MUST NOT be able to clear or unset the ballot freeze.
  - **FR-002C (Hash Publication)**: The roster-freeze transaction MUST make the fixed initial `roster_hash`, immutable `initial_voter_count`, current `voter_count`, and `post_freeze_additions_count` publicly visible atomically when roster freeze commits. Before that commit those values MUST be absent. These roster-verification counts are the only voter/public counts visible during voting. A ballot hash computed by an explicit draft ballot freeze remains administrative-only until opening. The open transaction MUST recompute and match or atomically create the ballot hash, set `published_at = clock_timestamp()`, and make `ballot_hash`, T, and the published window publicly visible only when `status = 'open'` commits. While draft or open, public verification MUST omit `roster_additions_hash`; once close commits, it MUST show the finalized `roster_additions_hash`. `public_election_info()` MUST never return turnout, voted count, per-position figures, voter identities, authorization references, or the identifying addendum.
  - **FR-002D (Lifecycle Serialization)**: Every election lifecycle mutation, including roster import/addition/freeze, ballot update/freeze, schedule/settings changes, open, extend, and close, MUST lock the singleton election row `FOR UPDATE` before locking or changing any other mutable row. The fixed lock order is election, admin session, position, choice, voter, voting code, voter session, send batch, send record, admin action, temporary reconciliation addendum, then permanent snapshots. No lifecycle function may acquire a later lock and then an earlier one. `cast_vote` remains the deliberate exception: it takes the election row `FOR SHARE` before voter/code/session rows so close waits for in-flight votes. Concurrent import/freeze, ballot-update/open, and add-voter/close races MUST be covered by real-driver probes.

**Login and Dormant Codes**
- **FR-003**: **Superseded 2026-11-04: dormant, not built** Reason: Generated voting codes are not used by matric-only login. Former requirement: System MUST generate one unique, random voting code of 12 characters from an unambiguous alphabet for each voter, readable case-insensitively. Only a keyed hash of the code MUST be stored.
- **FR-004**: **Superseded 2026-11-04: dormant, not built** Reason: Voting-code validity and consumption are not part of active authentication. Former requirement: Standard emailed voting codes MUST be valid from issue until election close and MUST be consumed only when a vote is successfully recorded, never at login. Help-desk code validity was governed separately by FR-022.
- **FR-005**: Login MUST accept one normalized matric number with no code or password and return one generic failure message for an unknown or ineligible number without revealing whether the matric number exists. Only a successful open-period login for an eligible voter who has not voted MAY create a voting session that discloses that voter's normalized name: the ballot page MUST show a `Voting as <name>` banner with a log-out link, the review section MUST show the same name, and the confirmation page MUST show the same name. During open-period login, a voted matric MUST receive no voting session and no name. No name may appear on a login failure, already-voted page, closed or not-open page, `/results`, `/verify`, an admin list other than the roster and restricted reconciliation addendum, or in logs. This deliberately allows anyone who submits an eligible unvoted matric while polls are open to see that voter's name, as accepted by the operator on before the election. After committed close, an eligible matric login MUST create access to results only when `results_audience` permits voters and MUST NOT disclose the name.
- **FR-006**: **Superseded 2026-11-04: dormant, not built** Reason: Per-code failed-attempt accounting and cooldown are not part of matric-only login. Former requirement: Failed login attempts MUST be limited to 5 per code, followed by a 15-minute cooldown period without permanent lockout.
- **FR-007**: Voting sessions MUST expire after the individual `session_minutes` configured by the admin while draft and frozen at open. A new login MUST void any previous active voting session for that voter, and a successful vote MUST complete it. A post-close result session MAY read allowed results but MUST NOT cast a vote.
- **FR-008**: **Superseded 2026-11-04: dormant, not built** Reason: Code emailing and batching are not part of matric-only login. Former requirement: Voting codes MUST be emailed in daily batches subject to a configurable cap (default 300 per rolling 24 hours), one message per voter, stating the official site address and instructing voters to enter the code only directly on the official site.

**Ballot and Submission**
- **FR-009**: Every position included in the approved frozen ballot MUST offer one or more nominated real candidates, with no generated or implicit Against or Abstain choice. A position with exactly one candidate MUST remain on the ballot and that candidate is elected unopposed. The ballot MUST show the sole candidate pre-selected and locked with an unopposed note, and the submitted ballot MUST still carry that selection. Voters MUST select one candidate for every contested position. The server rule requiring exactly one valid choice for every position and the rule that abstaining is not allowed remain unchanged; a missing unopposed selection is invalid. The sole candidate's tally MUST equal the number of accepted ballots cast. Unopposed status is derived from the ballot definition and requires no database change or stored flag. `choice.is_abstain` MUST remain present and always be `false`. A candidate MAY have one optional vetted WebP picture, about 400 px square and at most 100 KB, preloaded by the operator under a SHA-256 filename in the app's static folder; the choice MUST store its optional same-origin image path and SHA-256 digest, and the digest MUST enter the ballot hash. No upload feature or third-party image URL is allowed.
- **FR-010**: The ballot interface MUST keep every position in one ballot form on one page and in one DOM while self-hosted JavaScript presents one screen at a time. Each position MAY have an optional integer `group` of 1 or greater; equal group numbers share a screen, each ungrouped position has its own screen, partial grouping is valid, and with no groups every position has its own screen. Screen order MUST follow `display_order`: a grouped screen occupies the place of its lowest-`display_order` position, and positions within it follow `display_order`. Previous and Next MUST provide navigation only, with no server-side draft; Next MUST remain disabled until every contested position on the current screen has a selection, treating a locked pre-selected sole candidate as complete, and a clear message MUST name each missing position on that screen. No contested candidate may be pre-checked on an initial ballot. The only pre-checked controls MUST be locked sole-candidate positions and, after server rejection, the voter's own submitted selections, so every contested selection in an accepted ballot comes from an explicit voter action and unopposed positions are the only exception. The form MUST ask the browser not to restore form state, and on load the self-hosted script MUST reset every control to the state rendered by the server so reload or back navigation cannot display a choice that the voter did not just make. A visual progress bar MUST have one segment per screen: completed segments are filled and have a check mark, the current segment is marked, later segments are empty, and ARIA attributes or visually hidden text state every segment's status so meaning does not rely on colour. It MUST show no visible step count or `Step X of N` text. A voter MAY open a completed segment but MUST NOT skip to a later segment. After the last screen, review MUST be one compact list with one row per position showing its title, selected candidate name, an unopposed mark when applicable, a Change link that opens that position's screen, and a small picture only when the selected candidate has one; no unselected candidate image may be loaded for review. If review or a server-rendered rejection has any incomplete position, every incomplete row MUST be flagged and every incomplete position MUST be listed as a direct link opening its screen at that position, the final submit MUST remain disabled, and after rejection the voter's submitted selections MUST be restored and the first incomplete screen MUST open. Only the active screen's candidate images may load, with each image source set by the self-hosted script when that screen becomes active; there MUST be no inline script and the existing CSP remains unchanged. Without JavaScript all positions MUST remain visible together on the page. Group is presentation-only, MUST NOT enter the ballot hash, and becomes immutable with its position at ballot freeze. The review MUST include each locked unopposed selection, and exactly one final `POST /vote` MUST carry every selection; `cast_vote`, the selection schema, whole-ballot server validation, reload/new-login start-over behavior, and the individual voter-session window remain unchanged.
- **FR-011**: Submission MUST validate the entire ballot prior to recording any data and MUST return one of: `ok`, `invalid_session`, `polls_closed`, `invalid_ballot`, or `already_voted`.
- **FR-012**: Recorded ballot selections MUST carry no timestamps and MUST NOT contain any link associating a voter with their choices accessible to application or reporting roles. A voter name MUST never be copied into a ballot row.
- **FR-013**: Ballot pages MUST NOT be cached by client browsers or proxies and MUST submit via POST only. Candidate pictures MUST be served from the same origin under the existing `img-src 'self'` policy.

**Timing and Scheduling**
- **FR-014**: While the election is draft, the authenticated admin MUST configure the scheduled start, total election `window_minutes`, and individual voting `session_minutes` through the admin console; existing defaults MAY remain written as defaults and every change MUST be audited. The scheduled start MUST be a not-before gate for the manual Open action and MUST NOT open anything automatically. Opening MUST freeze those values, set actual `opens_at` from the database clock, establish and publish `closes_at = opens_at + window_minutes` and the total window, and derive automatic-close grace as exactly the frozen individual session window rather than as a separate setting. A late manual opening MUST therefore retain the full configured window. Before opening, no read model or page may present a calculated closing instant. After open, only the existing authenticated extension path MAY lengthen T and the total window with a logged reason; it MUST recompute integer `window_minutes` from immutable actual `opens_at` (rounding a requested partial minute up), never shorten the window, and never change the session window.
- **FR-015**: The election MUST close automatically at T plus the frozen individual session window via a process outside the voter application, allowing an unexpired session started before T to conclude and waiting for in-flight votes.
- **FR-016**: All timing checks MUST rely exclusively on the database clock.

**Administration and Audit**
- **FR-017**: The shared chairman credentials MUST authenticate using password plus an authenticator-app second factor, with mandatory second-factor confirmation for active sensitive actions including open, close, extend and roster modification. At most two admin sessions MAY be active concurrently; each has its own token, idle timeout and step-up state. A successful third login MUST atomically end the oldest active session, with a deterministic tie-break, and audit entries from either admin session MUST identify the actor as `chairman`. Idle admin sessions MUST terminate after the configured `admin_idle_minutes`. Former cap-reset and help-desk actions are dormant with their sender/code features.
- **FR-018**: Every administrative action MUST be written to an append-only action log.

**Turnout and Results**
- **FR-019**: During voting, only a valid admin session MAY see total registered, total voted, turnout percentage and live count-only per-position candidate tallies; the chairman dashboard MUST refresh every 45 seconds via meta refresh and MUST show no matric number identifying who has voted. Voter and public pages MUST show no voted, turnout or tally counts during voting. The roster-verification counts published at roster freeze under FR-002C remain visible on `/verify` and are not turnout.
- **FR-020**: `get_tally` MUST refuse before committed close for every caller and MUST refuse inside a transaction that has written. A separate admin-only live tally function MUST read count-only per-position candidate totals during voting and MUST write no snapshot. When close commits, the closed tally is frozen and available to eligible viewers (through get_tally), with permanent snapshot rows written later by certification, without exporting raw ballot rows. Per-position results MUST contain candidate counts only, with no Against or Abstain entry and no percentages. For an unopposed position, the sole candidate MUST be identified as elected unopposed and that candidate's count MUST equal the number of accepted ballots cast.
- **FR-021**: At election close, the system MUST generate a redacted reconciliation report confirming: ballot count per position equals voters marked as voted; no ballot names an invalid choice; published close time equals the stored close, the published integer total window equals the whole-minute ceiling of the duration from actual `opens_at` to `closes_at`, and derived grace matches the frozen session window; the post-freeze additions count; and that `roster_additions_hash` matches the canonical hash finalized by `close_election`. The chairman MUST review the full additions list, including names, authorization references, and audit action IDs against the registry through a separate temporary identifying addendum. Permanent snapshots MUST never contain matric numbers, names, emails, voter IDs, or the identifying list. **Superseded 2026-11-04: dormant, not built** Reason: Active reconciliation no longer requires each marked voter to correspond to a delivery record or signed paper register; that former assertion belongs to dormant code delivery.

**Help Desk and Retention**
- **FR-022**: **Superseded 2026-11-04: dormant, not built** Reason: Help-desk codes are not used by matric-only login. Former requirement: System MUST support one-time help-desk codes bound to a normalized matric number, valid for 15 minutes, issued exclusively through the chairman's authenticated administration console and documented in a signed paper register. The security-definer issuance function MUST resolve the matric number internally, immediately void any prior active codes for that voter in the same transaction, and never modify the email address on file.
- **FR-023**: Voter rows, including names and dormant email values, roster voted flags, authentication logs, the temporary identifying reconciliation addendum, database dumps, and backup archives MUST be destroyed after the configured post-election dispute window (default 14 days). Only redacted final tallies, redacted reconciliation summaries, review attestations and published hashes MUST be retained permanently. **Superseded 2026-11-04: dormant, not built** Reason: active code records are not created. Former requirement: Active code records MUST be deleted 24 hours after close.
- **FR-024**: **Superseded 2026-11-04: dormant, not built** Reason: Voter-facing voting-period turnout was withdrawn. Former requirement: Every logged-in voter, including a voter who has not yet voted, MUST see registered count, voted count, and turnout percentage from the same source and calculation as the chairman's dashboard. The ballot, confirmation, and already-voted screens MUST show those figures without any per-position breakdown.
- **FR-025**: **Superseded 2026-11-04: dormant, not built** Reason: There is no public or voter turnout page during voting; `turnout_audience` remains in the design but is inactive. Former requirement: The election-row setting `turnout_audience` MUST accept only `logged_in_voters` (default) or `public`. During voting, the chairman, observers, and every logged-in voter MUST see turnout under either value. When the value is `public`, a public page MUST additionally show only the same registered, voted, and turnout percentage figures; when it is `logged_in_voters`, no public turnout figures may be returned.
- **FR-026**: The election-row setting `results_audience` MUST accept only `voters` (default) or `admin_only`. The chairman MUST always receive post-close results. Eligible voters MUST receive them after matric-number login only when the value is `voters`. When close commits, the closed tally is frozen and available to eligible viewers (through get_tally), with permanent snapshot rows written later by certification, with no audience-specific release step. No observer or public results route is provisioned.
- **FR-027**: `results_audience` MUST be changeable only while the election is in draft, stored on the election row, fixed when the election opens, and enforced by database functions and guards rather than only by routes or templates. The former active `turnout_audience` control is **Superseded 2026-11-04: dormant, not built** because voter/public voting-period turnout is prohibited; the column may remain dormant in the design.
- **FR-028**: The following visibility rules are fixed and not configurable: nobody may learn how a person voted; only the two valid admin sessions may receive count-only live per-position tallies before committed close, through the separate read-only live tally function; every other pre-close tally request MUST be refused; and the chairman may not learn which matric numbers have voted.
- **FR-029**: For the admin dashboard and closed snapshot, `registered` MUST equal `count(*)::integer` from the voter roster and `voted` MUST equal `count(*)::integer` where `has_voted = true`. `turnout_percent` MUST be `0.0` when `registered = 0`; otherwise it MUST use the existing database expression `round((voted::numeric / registered::numeric) * 100.0, 1)`, PostgreSQL numeric rounding to one decimal place. Voter/public pages MUST NOT receive these voting-period values.

---

### Key Entities

- **Election**: Represents the election instance; tracks status (draft, open, closed), total election window, individual session window, derived grace equal to that session window, immutable initial voter count, current registered count, published verification hashes, dormant `turnout_audience`, and active `results_audience`.
- **Position**: An office to be elected; contains title, display order, an optional positive presentation group, and allowed choices. Positions with the same group share a ballot screen; an ungrouped position has its own screen. The group freezes with the position but is excluded from the ballot hash. Exactly one allowed choice denotes an unopposed position without a separate stored flag.
- **Choice**: A nominated candidate for a position; retains `is_abstain = false` and may carry an optional same-origin candidate-image path and SHA-256 digest.
- **Voter**: Eligible student record; contains matric number, required normalized name, dormant nullable email, and a one-way voted indicator (without timestamp).
- **Voting Code**: **Superseded 2026-11-04: dormant, not built** Former credential design retained in the repository; stores keyed hash, issuance timestamp, void status, and consecutive failed attempt count independently of the voter record.
- **Session**: Temporary voter access token created by matric-number login; tracks hashed token, expiration timestamp, state and whether it is a voting or post-close results session.
- **Selection**: Recorded vote choice; contains position reference and choice reference; contains no voter reference or timestamp.
- **Audit Log**: Append-only log capturing administrative actions and security events.
- **Temporary Reconciliation Addendum**: Chairman-only identifying close record containing additions and their immutable authorization/action references; deleted at the dispute-window boundary and never copied into permanent reporting snapshots.

---

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In a rehearsal with 50 volunteers on mobile phones, 100% of completed ballots are recorded exactly once and no voter can vote twice.
- **SC-002**: A simulated peak arrival of 200 concurrent voters complete ballots with zero failed requests and server memory remaining within operating budget.
- **SC-003**: 100% of defined security and privilege verification probes pass on the target deployment before production opening.
- **SC-004**: At close, tallies match 100% of test ballots cast and all reconciliation assertions pass without discrepancy.
- **SC-005**: 100% of voters who reload their browser or drop connection before submission can log in again with their matric number and complete voting once.
- **SC-006**: Zero voter matric numbers, voter names, voting choices, voting codes, or session tokens appear in system or server logs during and after testing.
- **SC-007**: 0% of voter/public pages reveal voted, turnout, candidate or position counts while voting is open; roster-verification counts published at roster freeze are the sole count exception.

---

## Assumptions

- The existing default scheduled opening is the configured date, at 09:00 Africa/Lagos, the existing default total election duration is 480 minutes, and the existing default individual session window is 20 minutes. No default closing instant exists until manual Open succeeds. These are configurable defaults, not hard-coded election rules; the commission's current 120-minute total and 10-minute individual values are reference values for the admin to set while draft. Automatic-close grace is always derived as exactly the configured session window.
- The institutional registry supplies one required name per eligible matric number; email is not supplied or required for the active election.
- **Superseded 2026-11-04: dormant, not built** The former sender assumption was that a dedicated sending account would be announced alongside the official election domain; code sending is not part of the active build.
- **Unopposed positions — decided 2026-11-04**: A position with exactly one candidate is elected unopposed. It remains in the ballot, review, submission and results; its sole candidate is pre-selected and locked with an unopposed note, and no Against or Abstain choice is added. Existing whole-ballot validation makes the candidate's tally equal accepted ballots cast without a database change.
- **Superseded 2026-11-04: dormant, not built** The former help-desk assumption was that codes would be issued solely through the chairman's authenticated administration console; help-desk issuance is not part of the active build.
- The dispute window has a configurable default of 14 days and is fixed at open; after it elapses, all identifying logs, voter flags, and temporary database archives are permanently purged.
- Voter results access ends at the purge (clarification approved by the operator): before `purge_identifying_data` runs, from close, a voter can read results when the election's `results_audience` setting allows it; after it runs, all voters and sessions are gone, so no voter can read results, while admins still read the certified snapshot through `get_tally`.
- The admin-configured individual session duration must be tested on low-bandwidth mobile connections.
- Observers, including candidate agents, have no account, login, credential, page or direct system view; they may witness the chairman's review in person.
- Active numeric limits (total election window, individual session window, admin idle timeout, step-up validity and dispute window) are settings fixed when the election opens, as defined in data-model.md. Grace is derived as exactly the session window and is not a separate setting. After open, only the authenticated extension path may lengthen T and the total window. Dormant code/cooldown/help-desk/send-cap defaults remain documented with those dormant features. Do not hardcode active values in functions.
