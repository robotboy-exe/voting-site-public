# Making the ballot JSON in Termux (T259)

`scripts/make_ballot_json.py` turns a plain text list of positions and candidates into the JSON
that the **Ballot JSON Payload** box on `/admin/ballot` accepts. One file, Python standard library
only: no `pip`, no `git clone`, nothing from the repository is imported. Candidate names are public,
so the helper prints positions and names. It never changes your text file and never overwrites an
existing output file unless you add `--force`.

## Run it (Termux)

Download the helper with `gh` (already signed in on your phone), then run it on your text file. If Termux cannot yet see your phone storage, run `termux-setup-storage` once first.

```bash
gh api "repos/robotboy-exe/voting-site/contents/scripts/make_ballot_json.py?ref=master" -H "Accept: application/vnd.github.raw" > make_ballot_json.py
python3 make_ballot_json.py ~/storage/downloads/positions.txt
```

The JSON is written beside your text file as `positions.ballot.json` (or name it with
`-o other.json`). To refresh the helper later, run the first command again.

## Where to paste the JSON

Open `positions.ballot.json`, copy all of it, and paste it into the **Ballot JSON Payload** box on
`https://<your-admin-address>/admin/ballot` (replacing what is there), then press **Save Ballot**. Saving needs step-up. Check the preview below the box, then freeze when it is right.
Pictures are not included; add them afterwards on the same page if you use them.

## Text layout

```
1. President.
Candidate: ADA NWOSU.
2. Vice President.
Candidates: BOLA EZE.
CHIDI OKON.
```

* A position line is a number, a dot and a title.
* `Candidate:` or `Candidates:` starts the list, with the **first name on the same line**; more
  names follow one per line until the next numbered position.
* One trailing period on a title or name is dropped. Invisible direction marks (U+200E, U+200F and
  similar), zero-width spaces, non-breaking spaces and stray spaces are removed or turned into one
  plain space. Otherwise names stay exactly as written: nothing is recased or reordered.
* Positions and candidates are numbered 1, 2, 3 in the order listed (the typed numbers are not used
  for ordering; a gap or repeat in them prints a `number_out_of_sequence` warning).

## What it checks (the app's own rules)

Anything it cannot place is reported by **line number and a reason code**; nothing is guessed and
no file is written while any problem remains (exit code 1).

| Code | Meaning |
| --- | --- |
| `text_before_first_position`, `line_before_candidates` | a line that is neither a numbered position nor a name in a list |
| `candidates_without_position`, `duplicate_candidates_header` | a `Candidate(s):` line in the wrong place |
| `empty_title`, `empty_first_candidate`, `empty_name` | nothing left after cleaning |
| `position_without_candidates` | a position the app would refuse |
| `duplicate_title`, `duplicate_name` | the same title twice, or the same name twice in one position (exact match, case-sensitive, as the database does) |
| `abstain_choice` | a candidate named Abstain or Against (the app has no such choice) |
| `control_character`, `encoding_unreadable`, `no_positions` | unusable text or file |

A name that differs from another in the same position only by case is allowed by the app, so it is a
`case_variant_name` warning, not a problem.

## One candidate on a position (unopposed)

The app allows it. Voters see the sole candidate **pre-selected and locked**, the ballot still
records that selection, and the candidate's tally equals the ballots cast; no Against or Abstain
choice is added. The admin preview marks it "Unopposed". The helper prints how many positions have a
single candidate so you can check it matches what you expect.
