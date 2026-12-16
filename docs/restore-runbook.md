# Restore runbook: scratch restore test of an encrypted backup

the operator runs this by hand, as root, on the VM. It proves that a backup can be decrypted and restored
and that the restored election still agrees with its certified result. It is the rehearsal gate
"Backup restore with identical tallies" in `specs/001-online-student-election/contracts/operations.md`
("Backups and restore").

The script is `scripts/restore_scratch.sh`. Test status: its logic is covered by synthetic tests in
`tests/test_t262_restore_scratch.py`, and its comparison SQL was run against the real schema and the
real `get_tally()`. The real `pg_dump` -> `gpg` -> restore round trip has **not** been run anywhere
yet (the cloud `pg_dump` is version 16, the server is 18). The first run on the VM is that proof.

## The command

Pick the backup file (`ls -l /var/backups/voting/`), then:

```bash
sudo /opt/voting/scripts/restore_scratch.sh /var/backups/voting/20261109T020000Z.sql.gpg
```

Replace the file name with the backup you want to test. It then asks:

```text
Backup passphrase (not shown):
```

Type the backup passphrase and press Enter. Nothing appears while you type. The passphrase goes
nowhere except into the decryption step: not an argument, not an environment variable, not a file,
not the shell history, not the output. It cannot be supplied any other way, and the script refuses to
run without a terminal.

Optional arguments (normally not needed):

| Argument | Meaning | Default |
| --- | --- | --- |
| `--static-dir DIR` | Folder that holds `candidates/<sha256>.webp` | `/opt/voting/app/static` |
| `--scratch-db NAME` | Scratch database name, must start `voting_restore_scratch` | `voting_restore_scratch` |

The script never restores into `voting`, `voting_test`, `voting_dev`, `voting_probe`, `voting_prod`,
`voting_production`, `postgres` or a template. It also refuses a scratch database that already
exists and never drops one it did not create. The live election database is not read or changed.

## Expected output

For a backup taken after close and certification:

```text
Backup passphrase (not shown):
restore_scratch: decrypt: ok (123456 bytes)
restore_scratch: restore: ok (into 'voting_restore_scratch')
restore_scratch: restored rows: voters=1500 voted=1100 ballot_rows=...
restore_scratch: PASS  one election row (status closed)
restore_scratch: PASS  restored get_tally() equals the certified snapshot: N per-position counts, V votes, 0 differences
restore_scratch: PASS  pictures: P of P stored digests equal the SHA-256 of their files
restore_scratch: cleanup: scratch database dropped, temporary files removed
restore_scratch: RESULT: PASS
```

The numbers are examples. Output holds counts and the words PASS, FAIL and N/A only: no name, matric
number, candidate, picture file name or ballot content. The exit code is 0 for PASS.

For a backup taken before the election is closed (the pre-election dump) the tally line reads
`N/A   tally vs certified snapshot: election status is open ...` (or `draft`), and the result is
`RESULT: PASS (1 check(s) not applicable to this backup, see N/A above)`. That is correct: there is no
certified result to compare yet. The restore itself, the single election row and the picture check
still run. The same applies to a closed backup taken before certification. The comparison that counts
for the rehearsal gate needs a backup taken after close and certification; a PASS with an N/A line is
not that proof.

## What the script compares

1. The backup decrypts with the typed passphrase.
2. The decrypted dump restores into the scratch database without an error.
3. The restored `get_tally()` (called as `admin_app`) equals the certified `tally_snapshot`
   position by position and candidate by candidate, and it is not empty.
4. Every stored candidate-picture reference is `candidates/<64 hex>.webp`, the file exists in the
   static folder, and the SHA-256 of its bytes equals the stored digest, which must also be the file name.

## If something fails

The scratch database and temporary files are removed whatever happens. Nothing about the live
database changes. Keep the backup file; do not delete it, and do not run retention by hand.

| Output | Meaning | What to do |
| --- | --- | --- |
| `decryption failed: wrong passphrase or damaged file` | The typed passphrase does not open the file, or the file is damaged. Nothing was restored. | Run again and retype carefully. If it still fails, try the previous night's file. A file that no known passphrase opens is not a usable backup: run `sudo /opt/voting/scripts/backup.sh` now and test the new file. |
| `restore failed` | Decryption worked but the dump did not load. The reason is hidden on purpose, because PostgreSQL errors can quote rows. | Check that the server and `psql` are the same major version as the one that made the dump, then retry once. If it fails again, treat this backup as unusable and take a new one. |
| `the comparison queries could not run on the restored database` | The restore finished but tables or functions are missing. | Same as `restore failed`. |
| `FAIL  restored get_tally() differs from the certified snapshot` | The restored ballots do not add up to the certified result. This is the serious failure. | Do not rely on this backup. Do not certify, purge or delete anything. Run the backup again, test the new file, and send the operator the full output (it holds only counts). If a fresh backup also differs, stop and investigate the live database before anything else. |
| `FAIL  restored get_tally() ... returned status ...` | The restored database refused to produce a tally (for example it is not closed after all). | Check the election status line above it. A closed election must give status `ok`. |
| `FAIL  pictures: ... missing files M` | A picture the ballot refers to is not in the static folder. | Check `--static-dir`. If the folder is right, restore the missing `candidates/*.webp` files from where they were prepared and run again. |
| `FAIL  pictures: ... wrong bytes W` | A picture file changed after it was vetted. | Do not open the election with it. Replace the file from the prepared original and run `scripts/verify_candidate_images.py`. |
| `malformed references` | A stored picture reference is not a digest-named `candidates/` path. | Treat as a data fault; send the operator the output. |
| `database ... already exists` | A scratch database from an earlier interrupted run. | Only if you are sure it is an old scratch copy: `sudo -u postgres dropdb voting_restore_scratch`. |
| `WARNING: scratch database ... could not be dropped` | Cleanup could not finish. | Drop it as above, then check `ls /tmp` for leftover `tmp.*` directories from the run. |

Exit codes: 0 every applicable comparison passed; 1 operational error or refusal (nothing was compared);
2 a comparison failed.

## After a PASS on the VM

Record the date, the backup file name (it holds only a timestamp) and the output lines in
`PROGRESS.md`. The `Backup restore with identical tallies` item in `operations.md` stays unticked until
this run has passed on the VM against a backup taken after close and certification.
