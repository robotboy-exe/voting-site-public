#!/bin/bash
# SessionStart hook (startup and resume). Cloud sessions only.
# Runs scripts/cloud_setup.sh (idempotent: PostgreSQL 18.6, voting_dev, voting_probe, .venv),
# then exports the cluster's non-secret connection variables to the session through
# $CLAUDE_ENV_FILE, and seeds the Spec Kit feature pointer for a fresh checkout.
set -euo pipefail

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

cd "${CLAUDE_PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"

LOG=/tmp/cloud_setup.hook.log
rc=0
./scripts/cloud_setup.sh >"$LOG" 2>&1 || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "cloud_setup.sh FAILED (exit $rc). Last lines of $LOG:" >&2
  tail -n 25 "$LOG" >&2
  exit 1
fi
# Readiness lines only (no secrets are printed by the script).
grep -E '^(PASS|FAIL|READY|NOT READY)' "$LOG" || true

ENV_SH=/tmp/pg18/env.sh
if [ ! -s "$ENV_SH" ]; then
  echo "cloud_setup.sh did not write $ENV_SH" >&2
  exit 1
fi

if [ -n "${CLAUDE_ENV_FILE:-}" ]; then
  line="source $ENV_SH"
  grep -qxF "$line" "$CLAUDE_ENV_FILE" 2>/dev/null || echo "$line" >> "$CLAUDE_ENV_FILE"
  line="export PYTHONPATH=\"$PWD\""
  grep -qxF "$line" "$CLAUDE_ENV_FILE" 2>/dev/null || echo "$line" >> "$CLAUDE_ENV_FILE"
fi

# Spec Kit scripts need a feature pointer; .specify/feature.json is gitignored, so a fresh
# checkout has none. Seed it through Spec Kit's own script, only when absent and only when
# exactly one numbered feature directory exists. No env var is exported, so a later
# /speckit-specify can still switch features.
if [ ! -f .specify/feature.json ]; then
  shopt -s nullglob
  dirs=(specs/[0-9][0-9][0-9]-*/)
  if [ "${#dirs[@]}" -eq 1 ]; then
    SPECIFY_FEATURE_DIRECTORY="${dirs[0]%/}" .specify/scripts/bash/check-prerequisites.sh --json >/dev/null
    [ -f .specify/feature.json ] && echo "Spec Kit feature pointer set to ${dirs[0]%/}"
  fi
fi
