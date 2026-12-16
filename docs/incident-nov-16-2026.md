# Incident Note: pre-election6 2026 Election

## What Happened

On pre-election6 2026, the online election ran with matric-number-only voter authentication (no password, code, or second factor). Approximately 450 of 513 eligible voters had been marked as voted when legitimate voters arrived to cast their ballots and found their matric numbers already marked as voted.

The election was voided and re-held in person.

## Root Cause and Lesson

- **Identity cannot be proven by a public or guessable identifier alone:** Any party who knew or obtained another student's matric number could log in and submit a ballot before the real voter did.
- **Secret ballots prevent selective cleanup:** Because stored ballots in `selections` are intentionally unlinked from `voter` records and carry no timestamps, it is impossible to identify or remove unauthorized ballots after submission without guessing or breaking ballot secrecy.

## Future Work

Planned mitigations to address this before any future online deployment:

1. **Second factor:** Require a non-public verification factor (such as an emailed/issued one-time voting code or institutional SSO) in addition to the matric number.
2. **Venue IP allow-list:** Restrict ballot submission to approved on-campus or polling-station network addresses when running supervised online voting.
3. **Supervised voting:** Pair online ballot submission with in-person identity verification at supervised stations.
