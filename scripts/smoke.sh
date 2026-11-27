#!/usr/bin/env bash
# Run all four blocks against the broker for a short time, then show what
# reached the alert and money topics.
#
# Usage:  CP_PREFIX=team scripts/smoke.sh <env-file> [seconds] [run-name]
#
# The env file holds the broker sign-in (see .env.example). Logs of the four
# blocks go to LOG_DIR (default: a new temporary folder).
set -euo pipefail

env_file="${1:?usage: scripts/smoke.sh <env-file> [seconds] [run-name]}"
seconds="${2:-60}"
run="${3:-smoke}"
: "${CP_PREFIX:?set CP_PREFIX to the workspace prefix}"
log_dir="${LOG_DIR:-$(mktemp -d)}"
cli=".venv/bin/contract-pulse"

export CP_RUN="$run" CP_SIM_SPEED="${CP_SIM_SPEED:-60}"

"$cli" --env-file "$env_file" topics || echo "some topics are missing: see above"

pids=()
for role in gate trips engine simulator; do
  CP_ROLE="$role" "$cli" --env-file "$env_file" run >"$log_dir/$role.log" 2>&1 &
  pids+=("$!")
done
echo "four blocks started, logs in $log_dir, running for $seconds seconds"

sleep "$seconds"
kill -TERM "${pids[@]}" 2>/dev/null || true
wait "${pids[@]}" 2>/dev/null || true

for role in simulator gate trips engine; do
  echo "--- $role (last log line)"
  tail -n 1 "$log_dir/$role.log"
done
for topic in alerts money_state; do
  echo "--- ${CP_PREFIX}_cp_${run}_${topic}"
  "$cli" --env-file "$env_file" tail "${CP_PREFIX}_cp_${run}_${topic}" --last 4 --width 330
done
