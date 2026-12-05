#!/usr/bin/env bash
#
# on_box.sh: the Oracul watchdog's entry point ON the box (Daatan/daatan#2467).
#
# .github/workflows/oracle-watchdog.yml sends this file over IAP to the GCE VM `oracul` and runs it
# with sudo. Lines in front of it set JEV_B64 and REL_B64 (the two check scripts, base64) and
# FORCE / BREAK_LOG. It prints one `WATCHDOG_MODE=<mode>` line and then, when it runs the checks,
# their `JEV|…` and `REL|…` lines. It sends nothing itself.
#
# Modes, from the cutover marker that infra/gce_cutover.sh `activate` creates:
#   standby  no /etc/oracul/active: this VM is not the live Oracul, so there is nothing to watch.
#   warmup   the marker is younger than WARMUP_HOURS whole hours. With no state file, a check looks
#            back two complete hours. Any hour before the DNS flip has no /relevance calls, so it
#            reads as quiet, which counts as broken, and the first real run would page a false 🚨 or
#            ⚠️. The first checked hour must start at least an hour after the marker:
#            floor_hour(now) - 3h >= marker. That gap leaves time for the flip itself.
#   active   watch: both checks run with their real state files.
# In standby and warmup the checks run only when FORCE=1 (a test message or the broken-log drill).
# They then run with a throwaway state, so a pre-cutover run cannot leave a "broken" state behind
# that would send a false ✅ on the first real run.
#
# BREAK_LOG=1 points both checks at a log path that does not exist. Each then prints an `error`
# line, and the workflow goes red. A check exits before touching its state when the log is
# unreadable, so the drill leaves the real state untouched.
#
# Test hooks: ORACUL_MARKER (marker path), WATCHDOG_NOW_EPOCH (the clock).

set -uo pipefail

MARKER="${ORACUL_MARKER:-/etc/oracul/active}"
NOW_EPOCH="${WATCHDOG_NOW_EPOCH:-$(date +%s)}"
WARMUP_HOURS="${WARMUP_HOURS:-3}"
FORCE="${FORCE:-0}"
BREAK_LOG="${BREAK_LOG:-0}"

if [[ -e "$MARKER" ]]; then
  marker_epoch=$(stat -c %Y "$MARKER")
  if (( NOW_EPOCH / 3600 * 3600 - WARMUP_HOURS * 3600 >= marker_epoch )); then
    mode=active
  else
    mode=warmup
  fi
else
  mode=standby
fi
echo "WATCHDOG_MODE=$mode"

if [[ "$mode" != active && "$FORCE" != 1 ]]; then
  exit 0
fi

if [[ -z "${JEV_B64:-}" || -z "${REL_B64:-}" ]]; then
  echo "JEV|error|-|0|0|0|0|-|-|on_box.sh got no check script"
  echo "REL|error|-|0|0|0|0|-|-|-|-|on_box.sh got no check script"
  exit 0
fi

if [[ "$mode" != active ]]; then
  scratch=$(mktemp -d)
  trap 'rm -rf "$scratch"' EXIT
  export JEV_STATE="$scratch/jev" REL_STATE="$scratch/rel"
fi
if [[ "$BREAK_LOG" == 1 ]]; then
  export ORACLE_LOG=/nonexistent/oracle_log.txt
fi

base64 -d <<<"$JEV_B64" | bash
base64 -d <<<"$REL_B64" | bash
exit 0
