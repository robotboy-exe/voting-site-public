# Automatic Opening Design Note

This is a read-only design assessment for T303. It does not authorize or implement automatic
opening. The delivered behavior remains manual: `scheduled_opens_at` is a not-before gate and
nothing opens by itself.

## Required Design

Automatic opening would need a new external systemd service and timer, separate from the voter
application. The service would connect through a dedicated least-privilege `open_role` that can
execute one named database function and has no table privilege or other function grant. The
database function would take the election row lock first, use `clock_timestamp()`, enforce the same
roster, ballot, zero-report, image-digest and timing gates as manual opening, and perform the same
single opening transaction. Concurrent manual and timer calls would serialize on that row; one
could return `ok` and the other only an expected already-open status.

An authenticator code cannot safely be stored for later use. It is short-lived and must never enter
a timer command, environment file, log or database row. Instead, while the election is draft, the
chairman would enter a current code on a new explicit "Authorize automatic opening" action. The app
would verify the code through the existing step-up path, and a security-definer admin function would
store an append-only authorization record and narrowly scoped election state such as the authorized
scheduled instant and the frozen roster and ballot fingerprints. Changing the schedule or either
bound fingerprint would invalidate that authorization. The timer would exercise the authorization,
not the original code.

## Not-Ready Behavior

The safest design requires the roster and ballot to be frozen and valid before authorization is
accepted. At the scheduled instant, any missing freeze, hash mismatch, invalid candidate picture,
non-zero pre-open report or changed authorization binding must fail closed without a partial write.
The attempt should consume or expire the authorization and alert the operator with status-only
output. It should not silently open later after somebody repairs readiness, because that would make
the eventual opening time unpredictable. The existing stepped-up manual Open action would remain the
recovery path; re-authorizing a later automatic attempt would require a new current code.

## Governance And Probes

No constitution amendment appears necessary: database enforcement, log secrecy, repeatable probes
and the single-server design remain compatible with Principles III, IV, VI and VII. The feature would
nevertheless reverse the current specification and AGENTS.md decision that nothing opens
automatically, so the operator and the commission would need to approve and record that behavior change
before implementation.

Required probes would cover exact role grants and pinned `search_path`; refusal before the scheduled
instant; success at or after it with the full window; missing/stale authorization; each freeze/hash/
picture/zero-report refusal with no write; timer-versus-manual and timer-versus-ballot races;
idempotence after service restart or a missed timer tick; no code, token, matric or ballot value in
database/systemd logs; unchanged ballot fingerprints; and installation, enablement and operation of
the timer on the real VM. Rehearsal must also test host downtime at the scheduled instant and the
manual fallback.

## Estimate And Risk

Estimated effort is two to four engineering days plus a full VM rehearsal: schema/authorization and
role work, lifecycle refactoring, admin controls, systemd units, probes and operational documentation.
Risk is medium-high because opening is irreversible and unattended, a missed or stale authorization
can delay the election, and an unsafe retry policy can open unexpectedly. Manual opening remains the
smaller and safer design for one election.
