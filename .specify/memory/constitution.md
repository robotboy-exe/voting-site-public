# Voting System Constitution

Non-negotiable principles for every spec, plan, task and line of code in this project.
Version 2.0.3, 2026-11-06. Amend only with the operator's explicit approval, and record the reason.

## Amendment History

- **2026-11-06 (v2.0.3, PATCH)**: Approved by the operator. Principle I records that a voter sees their own registry name on the ballot, review and confirmation pages after a successful matric login, and that this disclosure to anyone who submits an eligible unvoted matric number is accepted. Reason: voters need to confirm that the matric number they typed is theirs.
- **2026-11-04 (v2.0.2, PATCH)**: Approved by the operator. In Development Workflow, the build order no longer names code sending, help-desk issuance or the sender component. Reason: those features were dropped by the commission's decisions of 2026-11-04.
- **2026-11-04 (v2.0.1, PATCH)**: Approved by the operator. Principle V clarified: voters see no turnout, voted or tally counts during voting, while counts published once at roster freeze remain visible; the observer role is not used, no observer login or credential is provisioned, and an inert database role may remain. Reason: keeps the existing database design and the freeze verification page working without a redesign.
- **2026-11-04 (v2.0.0, MAJOR)**: Approved by the operator. Redefined Principle V: the two admin consoles see per-position tallies and turnout counts during voting; voters see no counts during voting and see per-position tallies only after close, after identifying by matric number; the observer role is no longer used. Principle I: voters are identified by matric number alone (accepted in writing by the chairman), and console holders can infer individual votes from live tallies (the commission is aware and decided it). Principle II: a ballot must carry a selection for every position (abstaining is not allowed), and the code wording is removed. Constraints: codes are no longer emailed; election day, voting window and per-voter ballot time limit are configuration. Reason: decisions of the electoral commission on 2026-11-04.
- **2026-11-01 (v1.1.2, PATCH)**: Approved by the operator. In Principle V, clarified that post-close tallies are released at the same moment to the chairman, observers and voters when voters are allowed by the election's results-audience setting. Reason: voters, as well as the chairman and observers, may see per-position tallies after close, at the same moment.
- **2026-10-31 (v1.1.1, PATCH)**: Approved by the operator. In Development Workflow, changed build order to "backend first (schema, roles, functions, probes), then the admin pages needed for roster import, freezing, code sending and help-desk issuance, then deployment of the admin and sender components, then voter pages, then full deployment and rehearsal". Reason: the admin pages cannot be used on Nov 3 without deployment.
- **2026-10-31 (v1.1.0, MINOR)**: Approved by the operator. In Development Workflow, changed build order from "backend first, then voter pages, then admin pages, then deployment and rehearsal" to "backend first (schema, roles, functions, probes), then the admin pages needed for roster import, freezing, code sending and help-desk issuance, then voter pages, then deployment and rehearsal". Reason: Nov 3 code issuance depends on the admin pages, and voter pages are first needed at the Nov 6 rehearsal.

## Core Principles

### I. Ballot secrecy from everyone except the trusted operators

No voter, candidate or candidate agent can learn how a particular person voted, and no application role can. The administrator (the operator) and the hosting provider can technically reach stored votes; the electoral commission chairman has accepted this in writing. The administrator does not look at ballot-linking data and writes any superuser use during voting into the reconciliation report.

Voters are identified by matric number alone, with no code or password. The chairman has accepted in writing that anyone who knows a matric number can attempt to vote as that person.

A voter who identifies with a matric number sees their own registry name on the ballot, review and confirmation pages after a successful login. the operator accepts that anyone who submits an eligible, unvoted matric number sees that voter's name. Names never appear on login failures, the already-voted page, closed or results pages, verification pages, or in any log.

The two admin consoles show live per-position tallies and the voted count during voting, so a console holder who knows when a particular person voted could infer that person's choice. The electoral commission is aware of this and decided that admins see live tallies.

### II. One voter, one vote

A matric number can have at most one recorded ballot. The vote is accepted or rejected as a whole: a voter never ends up with half a ballot, a ballot must carry a selection for every position (abstaining is not allowed), and an invalid ballot never uses up the voter's one vote.

### III. The database enforces the rules

Voting logic lives in the database as functions. The voter application and the admin application
have permission to call named functions only and no permission on any voting table. Rules that
matter (one vote, closing time, who may see tallies) are enforced there, not only in the
application.

### IV. No ballot data leaks into logs or third parties

Ballot contents, codes and session tokens never appear in application logs, proxy logs, database
logs, error trackers or monitoring. Pages load no third-party scripts, and all assets are
self-hosted. Ballot rows carry no timestamps.

### V. Tallies: admins live, voters after close

During voting, voters see no turnout, voted or tally counts. Roster counts published once at roster freeze remain visible on the verification page. The two admin consoles, which are identical and used independently, see registered, voted and turnout counts and live per-position tallies. After the election is closed, voters may see per-position tallies, after identifying by matric number and only when the election's results-audience setting allows it. The observer role is not used: no observer login or credential is provisioned, an inert database role may remain, and no other audience sees tallies at any time.

### VI. Every claim of security has a probe

A security rule is not done until a repeatable probe, run on the real server with the real database
driver, proves it. No feature ships past the checkpoint with a failing probe. Probes are re-run
after any change to the schema or the voting functions.

### VII. Small and survivable

One application, one database, one reverse proxy, on a single small server (1 GB of memory, one CPU
core, with swap). No extra services, queues or caches. Anything that needs more must be justified
against the memory budget and the schedule.

### VIII. Evidence before fixes

Never guess at a cause or a fix. Read the actual code, configuration or logs, or run a read-only
probe, form a hypothesis only from that evidence, then fix.

## Constraints

- Election day, voting window length and the per-voter ballot time limit are configuration set before opening, not code. Codes are no longer emailed.
- Checkpoint pre-election: if the vote function, code issuance and their probes are not passing, the
  project switches to a hosted off-the-shelf system.
- Secrets live in environment files outside the repository and are never printed or committed.
- Destructive actions on the production election database need the operator's explicit go-ahead.
- Test elections run in a separate database; production is created fresh and its zero report at
  open shows no ballots.

## Development Workflow

- Work follows the Spec Kit order: constitution, specify, clarify, plan, tasks, analyze, implement.
- Build order is backend first (schema, roles, functions, probes), then the admin pages needed for
  roster import, freezing, window settings and live results, then deployment of the admin component,
  then voter pages, then full deployment and rehearsal. Polish comes after the rehearsal.
- A change to the schema or voting functions MUST re-run the probes before the change is considered
  done.
- Work in small steps; commit after each passing step with a clear message and keep `PROGRESS.md`
  current.
- Every spec, plan and task MUST be checked against these principles before implementation.

## Governance

This constitution supersedes all other practices and documents in this project. Precedence when
documents conflict is: this constitution, then the feature spec, then `AGENTS.md`, then the old
shape document in `docs/`.

Amendments require the operator's explicit approval and a recorded reason. An amendment MUST update this
file, bump the version, update the dates, and re-check dependent specs, plans and tasks for
compliance. No amendment is valid until it is written here.

Versioning policy follows semantic versioning:

- **MAJOR**: a backward-incompatible governance change, or removal or redefinition of a principle.
- **MINOR**: a new principle or section, or materially expanded guidance.
- **PATCH**: clarifications, wording fixes and other non-semantic refinements.

Compliance review: every spec, plan and task MUST verify compliance with these principles. A
security claim without a passing probe on the real server with the real database driver does not
count. Any complexity beyond Principle VII MUST be justified against the memory budget and the
schedule. `AGENTS.md` is the runtime development guidance.

**Version**: 2.0.3 | **Ratified**: 2026-10-29 | **Last Amended**: 2026-11-06
