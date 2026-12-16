# Incident Note: Nov 16 2026 Election

## What Happened

On Nov 16 2026, login used the matric number alone. During the live election, voters reported that their matric numbers had already been used to vote. About 450 of 513 were marked as voted by then; how many of those ballots were cast by someone else cannot be determined. The election was voided and re-held in person.

Matric-only login was a deliberate scope choice; emailed voting codes had been dropped on Nov 4, leaving impersonation unmitigated.

## Root Cause and Lesson

- **Identity cannot be proven by a public or guessable identifier alone:** Any party who knew or obtained another student's matric number could log in and submit a ballot before the real voter did.
- **Secret ballots prevent selective cleanup:** Because stored ballots in `selections` are intentionally unlinked from `voter` records and carry no timestamps, it is impossible to identify or remove unauthorized ballots after submission without guessing or breaking ballot secrecy.

## Future Work

Planned mitigations to address this before any future online deployment:

1. **Second factor:** Require a non-public verification factor (such as an emailed/issued one-time voting code or institutional SSO) in addition to the matric number.
2. **Venue IP allow-list:** Restrict ballot submission to approved on-campus or polling-station network addresses when running supervised online voting.
3. **Supervised voting:** Pair online ballot submission with in-person identity verification at supervised stations.
