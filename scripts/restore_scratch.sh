#!/usr/bin/env bash
# scripts/restore_scratch.sh
#
# Scratch restore test of one encrypted backup (T262; contracts/operations.md "Backups and
# restore"; docs/restore-runbook.md). the operator runs it by hand as root on the VM:
#
#     sudo /opt/voting/scripts/restore_scratch.sh /var/backups/voting/<timestamp>.sql.gpg
#
# What it does, in order:
#   1. asks for the backup passphrase at the keyboard (no echo) and checks that the file decrypts;
#   2. creates a NEW scratch database and restores the decrypted dump into it;
#   3. runs the comparisons operations.md requires (scripts/restore_compare.sql plus the picture
#      digest check): the restored get_tally() per-position counts equal the certified
#      tally_snapshot, and every stored candidate-picture digest equals the SHA-256 of the
#      digest-named file in the static folder;
#   4. drops the scratch database and removes every temporary file, also when anything fails.
#
# The passphrase:
#   * is read from /dev/tty into an unexported shell variable, so it is in no argument, no
#     environment variable, no file, no log and no shell history;
#   * reaches gpg only on a private descriptor (--passphrase-fd 3, fed by the printf builtin);
#   * is never echoed. There is no way to supply it non-interactively, on purpose.
#
# Output is counts and PASS/FAIL words only. The decrypted dump is streamed from gpg straight into
# psql and never written to disk. psql and gpg output is kept in a private temporary directory and
# is not shown, because PostgreSQL errors can quote rows. The script never prints a name, matric
# number, candidate label, picture path or ballot content.
#
# The scratch database must be named voting_restore_scratch[...] and must not exist yet; the
# production names and the test, dev and probe names are refused. A database this run did not
# create is never dropped.
#
# Usage: restore_scratch.sh [--scratch-db NAME] [--static-dir DIR] BACKUP_FILE
#   --scratch-db NAME   default voting_restore_scratch
#   --static-dir DIR    folder that holds candidates/<sha256>.webp (default /opt/voting/app/static)
#
# Environment overrides (non-secret; for tests and unusual hosts):
#   RESTORE_SUPERUSER   PostgreSQL superuser (default postgres). When it cannot connect directly and
#                       this runs as root, psql is run as the postgres OS user (peer authentication).
#   RESTORE_PGHOST, RESTORE_PGPORT   server socket directory and port (default: libpq's)
#   GPG                 gpg program (default gpg)
#
# Exit codes: 0 every applicable comparison passed; 1 operational error or refusal (nothing to
#             compare); 2 a comparison FAILED. A failed run still cleans up.
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DEFAULT_SCRATCH="voting_restore_scratch"
SCRATCH="${DEFAULT_SCRATCH}"
STATIC_DIR="/opt/voting/app/static"
GPG="${GPG:-gpg}"
SUPERUSER="${RESTORE_SUPERUSER:-postgres}"
[[ -z "${RESTORE_PGHOST:-}" ]] || export PGHOST="${RESTORE_PGHOST}"
[[ -z "${RESTORE_PGPORT:-}" ]] || export PGPORT="${RESTORE_PGPORT}"

# Names that must never be a restore target, whatever else the pattern below allows.
REFUSED_NAMES=(voting voting_test voting_dev voting_probe voting_prod voting_production
               postgres template0 template1)

say()  { echo "restore_scratch: $*"; }
die()  { echo "restore_scratch: ERROR: $*" >&2; exit 1; }

BACKUP=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --scratch-db) [[ $# -ge 2 ]] || die "--scratch-db needs a name."; SCRATCH="$2"; shift 2 ;;
        --static-dir) [[ $# -ge 2 ]] || die "--static-dir needs a folder."; STATIC_DIR="$2"; shift 2 ;;
        -h|--help)    sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*)           die "unknown option '$1'." ;;
        *)            [[ -z "${BACKUP}" ]] || die "only one backup file may be named."; BACKUP="$1"; shift ;;
    esac
done
[[ -n "${BACKUP}" ]] || die "name the backup file. Usage: restore_scratch.sh [--scratch-db NAME] [--static-dir DIR] BACKUP_FILE"

# --- 1. Refuse unsafe targets before touching anything ---
for refused in "${REFUSED_NAMES[@]}"; do
    [[ "${SCRATCH}" != "${refused}" ]] || die "refusing '${SCRATCH}': never a restore target."
done
[[ "${SCRATCH}" =~ ^voting_restore_scratch[a-z0-9_]{0,24}$ ]] \
    || die "the scratch database name must be voting_restore_scratch (optionally followed by up to 24 of a-z 0-9 _)."

[[ -f "${BACKUP}" && -r "${BACKUP}" ]] || die "backup file is missing, not a regular file or not readable."
[[ -s "${BACKUP}" ]] || die "backup file is empty."
BACKUP="$(readlink -f -- "${BACKUP}")"
command -v "${GPG}" >/dev/null 2>&1 || die "gpg not found."
command -v psql >/dev/null 2>&1 || die "psql not found."
command -v sha256sum >/dev/null 2>&1 || die "sha256sum not found."
[[ -f "${SCRIPT_DIR}/restore_compare.sql" ]] || die "scripts/restore_compare.sql is missing."
( : </dev/tty ) 2>/dev/null || die "needs a terminal: the passphrase is typed at the keyboard and cannot be supplied any other way."

# --- Temporary state and guaranteed cleanup ---
WORK="$(mktemp -d)"
export GNUPGHOME="${WORK}/gnupg"
mkdir -m 0700 "${GNUPGHOME}"
CREATED=0
CLEANED=0
PASS=""
RUN_AS=()

su_psql() { "${RUN_AS[@]}" psql -X -q -t -A -v ON_ERROR_STOP=1 -U "${SUPERUSER}" "$@"; }

cleanup() {
    local rc=$?
    [[ "${CLEANED}" -eq 0 ]] || return 0
    CLEANED=1
    PASS=""
    stty echo </dev/tty 2>/dev/null || true
    if [[ "${CREATED}" -eq 1 ]]; then
        if su_psql -d postgres -c "DROP DATABASE IF EXISTS \"${SCRATCH}\" WITH (FORCE)" >/dev/null 2>&1; then
            CREATED=0
        else
            echo "restore_scratch: WARNING: scratch database '${SCRATCH}' could not be dropped; drop it by hand." >&2
            rc=1
        fi
    fi
    rm -rf -- "${WORK}"
    if [[ -e "${WORK}" ]]; then
        echo "restore_scratch: WARNING: temporary directory could not be removed." >&2
        rc=1
    fi
    return "${rc}"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

# --- Superuser access (direct, else the postgres OS user when root) ---
if psql -X -q -U "${SUPERUSER}" -d postgres -c 'SELECT 1' >/dev/null 2>&1; then
    RUN_AS=()
elif [[ "$(id -u)" -eq 0 ]] && id -u postgres >/dev/null 2>&1 && command -v runuser >/dev/null 2>&1 \
     && runuser -u postgres -- psql -X -q -U "${SUPERUSER}" -d postgres -c 'SELECT 1' >/dev/null 2>&1; then
    RUN_AS=(runuser -u postgres --)
else
    die "cannot connect to PostgreSQL as '${SUPERUSER}' (directly or, as root, through the postgres OS user)."
fi
if [[ "$(su_psql -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = '${SCRATCH}'")" != "0" ]]; then
    die "database '${SCRATCH}' already exists; this run will not touch a database it did not create. Drop it yourself if it is an old scratch copy."
fi
[[ "$(su_psql -d postgres -c "SELECT count(*) FROM pg_roles WHERE rolname IN ('schema_owner','admin_app')")" == "2" ]] \
    || die "roles schema_owner and admin_app must exist (restore into the production cluster, not a bare one)."

# --- 2. Passphrase from the keyboard, then decrypt check ---
IFS= read -r -s -p "Backup passphrase (not shown): " PASS </dev/tty >/dev/tty 2>&1 || true
echo >/dev/tty
[[ -n "${PASS}" ]] || die "no passphrase entered."

decrypt() {
    "${GPG}" --batch --yes --quiet --no-symkey-cache --pinentry-mode loopback \
        --passphrase-fd 3 --decrypt "${BACKUP}" 3< <(printf '%s' "${PASS}") 2>"${WORK}/gpg.err"
}

DECRYPTED_BYTES="$(decrypt | wc -c; exit "${PIPESTATUS[0]}")" || {
    PASS=""
    die "decryption failed: wrong passphrase or damaged file. Nothing was restored."
}
(( DECRYPTED_BYTES > 0 )) || { PASS=""; die "the backup decrypted to nothing. Nothing was restored."; }
say "decrypt: ok (${DECRYPTED_BYTES} bytes)"

# --- 3. Scratch database and streamed restore ---
su_psql -d postgres -c "CREATE DATABASE \"${SCRATCH}\" TEMPLATE template0 OWNER schema_owner" >/dev/null 2>"${WORK}/create.err" \
    || die "could not create the scratch database."
CREATED=1

if ! decrypt | su_psql -d "${SCRATCH}" >"${WORK}/restore.out" 2>"${WORK}/restore.err"; then
    PASS=""
    die "restore failed. The cause is not shown because PostgreSQL errors can quote rows."
fi
PASS=""
say "restore: ok (into '${SCRATCH}')"

# --- 4. Comparisons ---
su_psql -d "${SCRATCH}" -f "${SCRIPT_DIR}/restore_compare.sql" >"${WORK}/compare.out" 2>"${WORK}/compare.err" \
    || die "the comparison queries could not run on the restored database (a missing table or function means the restore is incomplete)."

declare -A K=()
while IFS='=' read -r key value; do
    [[ "${key}" =~ ^[a-z_]+$ && "${value}" =~ ^[a-z0-9_]+$ ]] && K["${key}"]="${value}"
done <"${WORK}/compare.out"
for need in election_rows election_status snapshot_rows voter_rows voted_rows selection_rows picture_refs tally_status; do
    [[ -n "${K[${need}]:-}" ]] || die "the comparison output is incomplete."
done

FAILS=0
NA=0
fail() { say "FAIL  $*"; FAILS=$((FAILS + 1)); }
ok()   { say "PASS  $*"; }
na()   { say "N/A   $*"; NA=$((NA + 1)); }

say "restored rows: voters=${K[voter_rows]} voted=${K[voted_rows]} ballot_rows=${K[selection_rows]}"

if [[ "${K[election_rows]}" == "1" ]]; then
    ok "one election row (status ${K[election_status]})"
else
    fail "expected exactly one election row, found ${K[election_rows]}"
fi

if [[ "${K[election_status]}" != "closed" ]]; then
    na "tally vs certified snapshot: election status is ${K[election_status]}, not closed (nothing to compare yet)"
elif [[ "${K[snapshot_rows]}" == "0" ]]; then
    na "tally vs certified snapshot: closed but not certified, so no snapshot exists"
else
    if [[ "${K[tally_status]}" != "ok" ]]; then
        fail "get_tally() on the restored database returned status ${K[tally_status]}"
    elif [[ -z "${K[tally_counts]:-}" || "${K[tally_counts]}" == "0" ]]; then
        fail "the restored tally has no per-position counts, so the comparison would prove nothing"
    elif [[ "${K[tally_counts]}" == "${K[snapshot_counts]}" && "${K[tally_votes]}" == "${K[snapshot_votes]}" \
            && "${K[tally_mismatches]}" == "0" ]]; then
        ok "restored get_tally() equals the certified snapshot: ${K[tally_counts]} per-position counts, ${K[tally_votes]} votes, 0 differences"
    else
        fail "restored get_tally() differs from the certified snapshot: counts ${K[tally_counts]} vs ${K[snapshot_counts]}, votes ${K[tally_votes]} vs ${K[snapshot_votes]}, differing counts ${K[tally_mismatches]}"
    fi
fi

# Candidate pictures: hash the exact bytes of the digest-named file against the stored digest.
su_psql -d "${SCRATCH}" -F ' ' -c "SELECT image_path, image_sha256 FROM choice WHERE image_path IS NOT NULL ORDER BY 1, 2" >"${WORK}/pictures.txt" 2>"${WORK}/pictures.err" \
    || die "could not read the picture references from the restored database."
PIC_TOTAL=0; PIC_OK=0; PIC_MISSING=0; PIC_DIFF=0; PIC_BADREF=0
while IFS=' ' read -r path digest; do
    [[ -n "${path}" ]] || continue
    PIC_TOTAL=$((PIC_TOTAL + 1))
    if [[ ! "${path}" =~ ^candidates/([0-9a-f]{64})\.webp$ || "${BASH_REMATCH[1]}" != "${digest}" ]]; then
        PIC_BADREF=$((PIC_BADREF + 1)); continue
    fi
    file="${STATIC_DIR}/${path}"
    if [[ ! -f "${file}" ]]; then
        PIC_MISSING=$((PIC_MISSING + 1)); continue
    fi
    actual="$(sha256sum -- "${file}")"
    if [[ "${actual%% *}" == "${digest}" ]]; then PIC_OK=$((PIC_OK + 1)); else PIC_DIFF=$((PIC_DIFF + 1)); fi
done <"${WORK}/pictures.txt"
if [[ "${PIC_TOTAL}" -eq 0 ]]; then
    ok "pictures: none stored, nothing to hash"
elif [[ "${PIC_OK}" -eq "${PIC_TOTAL}" ]]; then
    ok "pictures: ${PIC_OK} of ${PIC_TOTAL} stored digests equal the SHA-256 of their files"
else
    fail "pictures: ${PIC_OK} of ${PIC_TOTAL} verified; missing files ${PIC_MISSING}, wrong bytes ${PIC_DIFF}, malformed references ${PIC_BADREF}"
fi

# --- 5. Cleanup, then the verdict ---
RESULT_RC=0
cleanup || RESULT_RC=1
if [[ "${RESULT_RC}" -eq 0 ]]; then
    say "cleanup: scratch database dropped, temporary files removed"
else
    say "cleanup: INCOMPLETE (see warning above)"
fi
if [[ "${FAILS}" -gt 0 ]]; then
    say "RESULT: FAIL (${FAILS} comparison(s) failed)"
    exit 2
fi
[[ "${RESULT_RC}" -eq 0 ]] || { say "RESULT: PASS, but cleanup failed"; exit 1; }
if [[ "${NA}" -gt 0 ]]; then
    say "RESULT: PASS (${NA} check(s) not applicable to this backup, see N/A above)"
else
    say "RESULT: PASS"
fi
exit 0
