#!/bin/bash
# TruthMachine EC2 Run Loop
# Continuously ingests articles, extracts predictions, renders atlas, and pushes to GitHub.
#
# Usage:
#   nohup bash ~/truthmachine/infra/ec2_run.sh >> ~/truthmachine/pipeline_log.txt 2>&1 &
#   echo $! > ~/truthmachine/run.pid
#
# Monitor:  tail -f ~/truthmachine/pipeline_log.txt
# Stop:     kill $(cat ~/truthmachine/run.pid)
set -euo pipefail

# Ensure uv is on PATH (not set in non-interactive SSM shells)
export PATH="$HOME/.local/bin:$PATH"

WORKDIR="$HOME/truthmachine"
DATA_DIR="$WORKDIR/data"
PIPELINE_DIR="$WORKDIR/pipeline"
SLEEP_INTERVAL=300   # seconds between cycles (5 min — short pause to avoid hammering APIs)

# This script is one long-running process (`while true` below), so syncing the tree
# updates ec2_run.sh ON DISK while the loop keeps executing the version it started
# with — forever, since systemd only restarts on exit. A fix merged to main is then
# "shipped" but inert. Record our own hash now so a cycle can notice and re-exec.
SELF="$WORKDIR/infra/ec2_run.sh"
SELF_HASH_AT_START="$(sha256sum "$SELF" 2>/dev/null | cut -d' ' -f1 || echo unknown)"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

# ── Ownership (retro#1118) ───────────────────────────────────────────────────
# deploy_oracle.sh's step-0 guard (retro#1110), ported as is: one root-owned file under
# the tree (a root SSM diagnostic, a `uv sync` or a bare `python` run as root, which
# writes __pycache__) makes this loop's own git and uv, running as ubuntu, fail halfway.
# Hand every such entry back before git or uv touch the tree. `|| true`: find exits
# non-zero on a directory it may not enter, and that directory is itself counted anyway.
# The count is re-taken after the chown: a chown that did not take (no passwordless sudo,
# an entry even root cannot change) returns 1, so the cycle is skipped and the loop
# sleeps its interval (run_pipeline's `|| return 1`). It never exits: an exit would make
# systemd restart this script every 30 s into the same failure. The overrides are for
# infra/tests/test_ec2_run_guards.sh; `sudo -n` never waits for a password.
ensure_tree_ownership() {
  local owner="${EC2_RUN_OWNER:-ubuntu}" sudo_cmd="${EC2_RUN_SUDO-sudo -n}" foreign
  foreign=$( { find "$WORKDIR" -xdev ! -user "$owner" 2>/dev/null || true; } | wc -l)
  if [[ "$foreign" -eq 0 ]]; then
    return 0
  fi
  log "ownership: $foreign entries under $WORKDIR not owned by $owner — chown -R"
  # shellcheck disable=SC2086  # sudo_cmd is a command and its flags, or empty
  $sudo_cmd chown -R "$owner:$owner" "$WORKDIR" || log "WARNING: ownership: chown -R exited non-zero"
  foreign=$( { find "$WORKDIR" -xdev ! -user "$owner" 2>/dev/null || true; } | wc -l)
  if [[ "$foreign" -ne 0 ]]; then
    log "ERROR: ownership: $foreign entries under $WORKDIR are still not owned by $owner — skipping this cycle"
    return 1
  fi
  return 0
}

# Before `source .env` as well: a root-owned .env that ubuntu cannot read fails that line,
# and under `set -e` the script would exit and be restarted into the same failure.
# Non-fatal here; every cycle checks again.
ensure_tree_ownership || log "WARNING: ownership check failed at startup — every cycle retries it"

# Load secrets
set -a; source "$WORKDIR/.env"; set +a
export DATA_DIR

cell_stats() {
  python3 - <<'PY'
import json, os
p = os.path.join(os.environ["DATA_DIR"], "progress.json")
try:
    s = json.load(open(p))
    cells = s.get("cells", {})
    done  = sum(1 for v in cells.values() if v.get("status") == "done")
    nopred= sum(1 for v in cells.values() if v.get("status") == "no_predictions")
    fail  = sum(1 for v in cells.values() if v.get("status") == "failed")
    pend  = sum(1 for v in cells.values() if v.get("status") == "pending")
    total = len(cells)
    print(f"{done}/{total} done | {nopred} no_pred | {fail} failed | {pend} pending")
except Exception:
    print("?/? (progress.json unreadable)")
PY
}

# True when the staged diff changes more than the two timestamps every cycle rewrites
# (progress.json `last_updated`, the atlas footer "Generated …"). Committing those alone
# produced ~1,640 no-op commits + Pages deploys a day (retro#959).
#
# The last stage reads its whole input (`grep -c`, not `grep -q`). `grep -q` exits at the first
# match, and under systemd (IgnoreSIGPIPE=yes) the stages still writing then get EPIPE, print
# "write error: Broken pipe" and exit 2. `pipefail` made that a false "no real change" whenever
# the staged diff outgrew the pipe buffer, and commit_and_push discarded the cycle's progress:
# nothing was pushed from 2026-12-04 10:27 UTC (Daatan/platform#69).
has_real_change() {
  git diff --cached -U0 | grep -E '^[+-]' | grep -vE '^(\+\+\+|---)' \
    | grep -vE 'last_updated|Generated [0-9]{4}-[0-9]{2}-[0-9]{2}' | grep -c . >/dev/null
}

# Timestamp-only diff: restore the tracked files so the index stays clean for the next
# rebase/sync. Safe — the only bytes that differ are the two rewritten timestamps.
discard_timestamp_only_change() {
  git reset -q HEAD -- factum_atlas.html data/progress.json 2>/dev/null || true
  git checkout -q -- factum_atlas.html data/progress.json 2>/dev/null || true
}

commit_and_push() {
  local msg="$1"
  cd "$WORKDIR"
  # Render latest atlas before committing
  uv run --project "$PIPELINE_DIR" python -m tm.render_atlas 2>&1 | tail -5
  STATS=$(cell_stats)
  git add factum_atlas.html data/progress.json 2>/dev/null || true
  # Don't push an empty atlas — only commit when we have real done cells
  DONE_COUNT=$(python3 -c "
import json, os
from pathlib import Path
p = Path(os.environ['DATA_DIR']) / 'progress.json'
try:
    cells = json.loads(p.read_text()).get('cells', {})
    print(sum(1 for v in cells.values() if v.get('status') == 'done'))
except: print(0)
" 2>/dev/null)
  if [[ "${DONE_COUNT:-0}" -gt 0 ]] && ! git diff --cached --quiet && has_real_change; then
    git commit -m "atlas: ${msg} — ${STATS}"
    git fetch origin main
    git rebase origin/main || { git rebase --abort; log "WARNING: rebase failed, skipping push"; return 0; }
    git push origin main
    log "Pushed: ${msg} — ${STATS}"
  elif ! git diff --cached --quiet; then
    discard_timestamp_only_change
  fi
}

# A git process that dies mid-operation leaves .git/index.lock behind, and every
# later git op in this tree then fails on it — including the `reset --hard` that is
# supposed to be the sync's own fallback. The tree keeps running whatever code it
# last had, indefinitely, while the loop reports only a generic "cycle failed".
#
# Seen twice: 2026-07-02 → 08-16 (six weeks on stale code, no atlas pushes) and
# 2026-08-17 → 08-19, the second time stranding retro#549's settlement guard on the
# API checkout while this tree — the larger producer — kept emitting the rows the
# guard exists to neutralise (retro#553).
#
# Reap it only when it is provably nobody's: no live git process in this repo, and
# the lock older than a full cycle (a lock younger than that may belong to a job
# still starting up).
reap_stale_git_lock() {
  local lock="$WORKDIR/.git/index.lock"
  [[ -e "$lock" ]] || return 0

  if pgrep -a git 2>/dev/null | grep -q "$WORKDIR"; then
    log "WARNING: .git/index.lock present but a git process is live here — leaving it"
    return 0
  fi

  local age=$(( $(date +%s) - $(stat -c %Y "$lock") ))
  if (( age < SLEEP_INTERVAL )); then
    log "WARNING: .git/index.lock is only ${age}s old — leaving it for now"
    return 0
  fi

  log "ERROR: reaping stale .git/index.lock (age ${age}s, no live git process)"
  rm -f "$lock"
}

# The same disease in a second organ (retro#838). A `git rebase` that dies between
# creating its state directory and finishing leaves `.git/rebase-merge` behind, and
# every later `git rebase` then stops with "there is already a rebase-merge
# directory". commit_and_push treats that as "skip the push", so the loop kept
# committing the atlas locally and never published it: 2026-08-23 → 09-19, 27 days,
# with `progress:` pushes still landing to make it look alive. The directory held a
# single `autostash` file — nothing `git rebase --abort` could even read.
#
# Same proof of abandonment as the lock: no live git process here, older than a cycle.
reap_stale_rebase_state() {
  local dir age stash
  for dir in "$WORKDIR/.git/rebase-merge" "$WORKDIR/.git/rebase-apply"; do
    [[ -d "$dir" ]] || continue

    if pgrep -a git 2>/dev/null | grep -q "$WORKDIR"; then
      log "WARNING: ${dir##*/} present but a git process is live here — leaving it"
      continue
    fi

    age=$(( $(date +%s) - $(stat -c %Y "$dir") ))
    if (( age < SLEEP_INTERVAL )); then
      log "WARNING: ${dir##*/} is only ${age}s old — leaving it for now"
      continue
    fi

    log "ERROR: reaping stale ${dir##*/} (age ${age}s, no live git process)"
    # An intact rebase aborts cleanly and puts HEAD back; a gutted one cannot.
    git -C "$WORKDIR" rebase --abort 2>/dev/null || true
    if [[ -d "$dir" ]]; then
      # Keep whatever the autostash pointed at reachable before the pointer goes.
      stash="$(cat "$dir/autostash" 2>/dev/null || true)"
      if [[ -n "$stash" ]] && git -C "$WORKDIR" cat-file -e "$stash" 2>/dev/null; then
        git -C "$WORKDIR" update-ref "refs/rescued/autostash-$(date +%Y%m%d%H%M%S)" "$stash" || true
      fi
      rm -rf "$dir"
    fi
  done
  return 0
}

# Bring the tree to origin/main and PROVE it landed there. Without the assertion a
# failed sync is indistinguishable from a successful one — which is exactly how the
# tree ran two-day-old code while every cycle logged a generic failure.
sync_to_main() {
  reap_stale_git_lock
  reap_stale_rebase_state

  git fetch origin main
  git merge --ff-only origin/main || {
    log "WARNING: fast-forward failed — force-syncing to origin/main"
    # Tolerated deliberately. `run_pipeline` is called as `run_pipeline || log ...`,
    # and bash SUSPENDS errexit inside a function invoked that way — so a failing
    # reset here never aborted anything; the loop simply carried on and ran the
    # pipeline on stale code. That is the whole bug. Swallow it explicitly and let
    # the assertion below be the thing that decides, in both calling contexts.
    git reset --hard origin/main || log "WARNING: force-sync also failed"
  }

  local head origin behind ahead
  head=$(git rev-parse HEAD)
  origin=$(git rev-parse origin/main)
  if [[ "$head" != "$origin" ]]; then
    behind=$(git rev-list --count "HEAD..origin/main" 2>/dev/null || echo "?")
    # Ahead-only is not stale: the tree holds all of origin/main plus this loop's own
    # unpushed atlas/progress commits. `merge --ff-only` is a successful no-op there,
    # so the reset fallback above never ran, and the equality check then refused with
    # "0 commit(s) behind" — every cycle, until main happened to move (retro#838).
    # Try to publish them; whether or not that works, the code is current.
    if [[ "$behind" == "0" ]]; then
      ahead=$(git rev-list --count "origin/main..HEAD" 2>/dev/null || echo "?")
      log "WARNING: batch tree is ${ahead} unpushed commit(s) ahead of origin/main ${origin:0:9} — not stale, pushing them"
      git push origin main || log "WARNING: push of unpushed commits failed — will retry with the next atlas push"
      return 0
    fi
    log "ERROR: batch tree did NOT sync — HEAD ${head:0:9} is ${behind} commit(s) behind origin/main ${origin:0:9}; REFUSING to run on stale code"
    return 1
  fi
  log "Synced to origin/main ${head:0:9}"
}

# Re-exec into a newly synced copy of ourselves. Safe only here — at the top of a
# cycle, before any pipeline work starts, so there is no in-flight state to lose.
# If exec fails the process dies and systemd restarts it (Restart=always), which
# lands in the same place.
reexec_if_self_changed() {
  local now
  now="$(sha256sum "$SELF" 2>/dev/null | cut -d' ' -f1 || echo unknown)"

  # Written as plain `if`s, and always returning 0, so behaviour does not depend on
  # whether errexit happens to be suspended in the caller — misreading exactly that
  # is what let this class of bug hide in the first place.
  if [[ "$now" != "unknown" && "$SELF_HASH_AT_START" != "unknown" && "$now" != "$SELF_HASH_AT_START" ]]; then
    log "ec2_run.sh changed on disk (${SELF_HASH_AT_START:0:9} -> ${now:0:9}) — re-exec'ing into the new version"
    exec /bin/bash "$SELF"
  fi
  return 0
}

# Liveness for daatan's evidence-health cron, served on Oracul /health as `batch_loop`
# (retro#996). Atlas commits used to be that signal, but since retro#959 an idle loop
# with a drained queue commits nothing, so "no commit for 12h" no longer meant "dead".
#   last_cycle_ok_at   — advances only on a cycle that did not fail; a loop that keeps
#                        cycling but refuses to sync (the index.lock class) goes stale here.
#   oldest_unpushed_at — oldest local commit not on origin/main. A failing push is logged
#                        but the cycle still counts as OK (sync_to_main, ahead-only), so
#                        "runs but never publishes" (retro#838) is only visible here.
# Untracked (.gitignore) — committing it would bring back retro#959's no-op commits.
write_heartbeat() {
  local ok="$1" head oldest
  head="$(git -C "$WORKDIR" rev-parse HEAD 2>/dev/null || true)"
  oldest="$(git -C "$WORKDIR" log --reverse --format=%cI origin/main..HEAD 2>/dev/null | head -n1 || true)"
  HB_OK="$ok" HB_HEAD="$head" HB_OLDEST="$oldest" python3 - <<'PY'
import json, os, tempfile
from datetime import datetime, timezone
d = os.environ["DATA_DIR"]
path = os.path.join(d, "heartbeat.json")
now = datetime.now(timezone.utc).isoformat(timespec="seconds")
try:
    prev = json.load(open(path))
except Exception:
    prev = {}
try:
    cells = json.load(open(os.path.join(d, "progress.json"))).get("cells", {})
    counts = {k: sum(1 for v in cells.values() if v.get("status") == k)
              for k in ("done", "no_predictions", "failed", "pending")}
except Exception:
    counts = None
ok = os.environ["HB_OK"] == "1"
# dict(...) rather than a {...} literal: a lone `}` line would end this function for
# infra/tests/test_ec2_run_guards.sh's extractor.
hb = dict(
    last_cycle_at=now,
    last_cycle_ok=ok,
    last_cycle_ok_at=now if ok else prev.get("last_cycle_ok_at"),
    head=os.environ["HB_HEAD"] or None,
    oldest_unpushed_at=os.environ["HB_OLDEST"] or None,
    cells=counts,
)
# tmp + rename so /health never reads a half-written file
fd, tmp = tempfile.mkstemp(dir=d, prefix=".heartbeat.", suffix=".tmp")
with os.fdopen(fd, "w") as f:
    json.dump(hb, f)
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

run_pipeline() {
  cd "$WORKDIR"

  # ── 1. Pull latest event/source definitions ───────────────────────────────
  # `|| return 1` is load-bearing: errexit is suspended inside this function (see
  # sync_to_main), so a bare call would log the refusal and then run anyway.
  log "Pulling latest from main..."
  ensure_tree_ownership || return 1
  sync_to_main || return 1
  reexec_if_self_changed

  # ── 2. Ingest: fetch articles in batches of 10 events per cycle ─────────
  log "Ingest starting — $(cell_stats)"
  ALL_EVENTS=$(python3 -c "
import pathlib, os, json
events_dir = pathlib.Path(os.environ['DATA_DIR']) / 'events'
print(' '.join(sorted(p.stem for p in events_dir.glob('*.json'))))
" 2>/dev/null)
  read -ra ALL_ARR <<< "$ALL_EVENTS"
  TOTAL_ALL=${#ALL_ARR[@]}
  BATCH_SIZE=10
  OFFSET_FILE="$DATA_DIR/ingest_offset"
  OFFSET=$(cat "$OFFSET_FILE" 2>/dev/null || echo 0)
  OFFSET=$(( OFFSET % TOTAL_ALL ))
  INGEST_EVENTS=("${ALL_ARR[@]:OFFSET:BATCH_SIZE}")
  # wrap around if batch crosses end of list
  REMAINING=$(( BATCH_SIZE - ${#INGEST_EVENTS[@]} ))
  if [[ $REMAINING -gt 0 ]]; then
    INGEST_EVENTS+=("${ALL_ARR[@]:0:REMAINING}")
  fi
  NEW_OFFSET=$(( (OFFSET + BATCH_SIZE) % TOTAL_ALL ))
  echo "$NEW_OFFSET" > "$OFFSET_FILE"
  log "Ingesting events ${INGEST_EVENTS[*]} (offset $OFFSET/$TOTAL_ALL)"
  uv run --project "$PIPELINE_DIR" python -m tm.gnews_ingest --events "${INGEST_EVENTS[@]}" 2>&1
  log "Ingest complete — $(cell_stats)"

  # Push progress.json after ingest so local clone sees live status
  cd "$WORKDIR"
  git add data/progress.json 2>/dev/null || true
  if ! git diff --cached --quiet && has_real_change; then
    git commit -m "progress: ingest batch ${INGEST_EVENTS[*]} — $(cell_stats)"
    git fetch origin main
    git rebase origin/main || { git rebase --abort; log "WARNING: progress push rebase failed"; }
    git push origin main && log "Pushed progress.json after ingest"
  elif ! git diff --cached --quiet; then
    discard_timestamp_only_change
  fi

  # ── 3. Extract: run orchestrator in batches of 5 events, commit after each ─
  log "Extraction starting — $(cell_stats)"

  # Get all event IDs that have articles in raw_ingest
  EVENTS=$(python3 -c "
import os, pathlib
raw = pathlib.Path(os.environ['DATA_DIR']) / 'raw_ingest'
events = set()
if raw.exists():
    for src_dir in raw.iterdir():
        for evt_dir in src_dir.iterdir():
            if any(evt_dir.glob('*.json')):
                events.add(evt_dir.name)
print(' '.join(sorted(events)))
" 2>/dev/null)

  if [[ -z "$EVENTS" ]]; then
    log "No raw_ingest articles found — skipping orchestrator."
  else
    read -ra EVENT_ARR <<< "$EVENTS"
    TOTAL_EVENTS=${#EVENT_ARR[@]}
    log "Orchestrating ${TOTAL_EVENTS} events in batches of 5..."

    BATCH=0
    for (( i=0; i<TOTAL_EVENTS; i+=5 )); do
      BATCH=$((BATCH + 1))
      BATCH_EVENTS=("${EVENT_ARR[@]:i:5}")
      log "Batch ${BATCH}: events ${BATCH_EVENTS[*]}"

      timeout 600 uv run --project "$PIPELINE_DIR" python -m tm.orchestrator local_file \
        --retry-empty \
        --events "${BATCH_EVENTS[@]}" 2>&1 \
        || log "WARNING: orchestrator batch ${BATCH} timed out or failed — continuing"

      log "Batch ${BATCH} done — $(cell_stats)"
      commit_and_push "batch ${BATCH} (${BATCH_EVENTS[*]})"
    done
  fi

  log "Extraction complete — $(cell_stats)"

  # ── 4. Oracle API fill-in: search for articles for events that are still empty ─
  # Runs once every 4 cycles (offset-based) to avoid hammering Oracle on every cycle.
  ORACLE_TURN_FILE="$DATA_DIR/oracle_fill_turn"
  ORACLE_TURN=$(cat "$ORACLE_TURN_FILE" 2>/dev/null || echo 0)
  ORACLE_TURN=$(( (ORACLE_TURN + 1) % 4 ))
  echo "$ORACLE_TURN" > "$ORACLE_TURN_FILE"
  if [[ "$ORACLE_TURN" -eq 0 ]] && [[ -n "${ORACLE_API_KEY:-}" ]]; then
    EMPTY_EVENTS=$(python3 -c "
import json, os
from pathlib import Path
data = Path(os.environ['DATA_DIR'])
raw = data / 'raw_ingest'
cells = json.loads((data / 'progress.json').read_text()).get('cells', {})
# Events where every known source is no_predictions AND has no raw articles
from collections import defaultdict
event_has_articles = defaultdict(bool)
if raw.exists():
    for src_dir in raw.iterdir():
        for evt_dir in src_dir.iterdir():
            if any(evt_dir.glob('*.json')):
                event_has_articles[evt_dir.name] = True
# Events with no articles at all
events_dir = data / 'events'
all_events = {p.stem for p in events_dir.glob('*.json')}
empty = sorted(e for e in all_events if not event_has_articles[e])
print(' '.join(empty))
" 2>/dev/null)
    if [[ -n "$EMPTY_EVENTS" ]]; then
      read -ra EMPTY_ARR <<< "$EMPTY_EVENTS"
      log "Oracle API fill: ${#EMPTY_ARR[@]} events with no articles — searching via Oracle"
      for (( i=0; i<${#EMPTY_ARR[@]}; i+=5 )); do
        FILL_BATCH=("${EMPTY_ARR[@]:i:5}")
        timeout 600 uv run --project "$PIPELINE_DIR" python -m tm.orchestrator api \
          --retry-empty \
          --events "${FILL_BATCH[@]}" 2>&1 \
          || log "WARNING: Oracle fill batch timed out or failed — continuing"
        commit_and_push "oracle-fill (${FILL_BATCH[*]})"
      done
      log "Oracle API fill complete — $(cell_stats)"
    fi
  fi

  # Snapshot atlas+vault2 to the snapshot store (GCS since retro#1264) so a replaced EC2 instance can resume with
  # prior state. Non-fatal — failures are logged but don't break the loop.
  # Runs unconditionally after the extraction phase because vault2/ grows on
  # every article processed, not only when a commit happens.
  if [[ -x "$WORKDIR/infra/snapshot_atlas.sh" ]]; then
    bash "$WORKDIR/infra/snapshot_atlas.sh" || log "snapshot_atlas exited non-zero (non-fatal)"
  fi
  # Small irreplaceable ledgers/series (paper bots, Jev cache, oracle-series)
  # — platform#42 item B. Same non-fatal contract.
  if [[ -x "$WORKDIR/infra/snapshot_state.sh" ]]; then
    bash "$WORKDIR/infra/snapshot_state.sh" || log "snapshot_state exited non-zero (non-fatal)"
  fi
}

# ── Main loop ─────────────────────────────────────────────────────────────────
log "=== TruthMachine pipeline starting ==="
log "DATA_DIR=$DATA_DIR"
log "Cycle interval: ${SLEEP_INTERVAL}s (5 min)"

while true; do
  log "─── Cycle start ───────────────────────────────────"

  CYCLE_FAILED=0
  run_pipeline || { CYCLE_FAILED=1; log "ERROR: cycle failed, will retry next interval"; }
  # `||` matters: errexit is live here, and a failed heartbeat write must not kill the loop.
  write_heartbeat "$((1 - CYCLE_FAILED))" || log "WARNING: heartbeat write failed"

  # Skip sleep if there are still failed or pending cells
  OUTSTANDING=$(python3 - <<'PY'
import json, os
from pathlib import Path
try:
    p = Path(os.environ['DATA_DIR']) / 'progress.json'
    cells = json.loads(p.read_text()).get('cells', {})
    # A `failed` cell at the retry cap is parked (orchestrator.MAX_FAILED_ATTEMPTS) — it is
    # not outstanding work, or the loop would spin on it forever (retro#959).
    print(sum(1 for v in cells.values()
              if v.get('status') == 'pending'
              or (v.get('status') == 'failed' and v.get('failed_attempts', 0) < 3)))
except Exception:
    print(0)
PY
)
  # "Retry immediately" is for a cycle that RAN and left work behind. A cycle that
  # failed — a refused sync above all — has nothing new to try a moment later: with 6
  # permanently-failed cells this spun at ~2 cycles/second, a `git fetch` each, for
  # most of every day (retro#838). The log line always said "next interval"; now it is.
  if [[ "$CYCLE_FAILED" -eq 1 ]]; then
    log "─── Cycle failed. Sleeping ${SLEEP_INTERVAL}s... ────"
    sleep "$SLEEP_INTERVAL"
  elif [[ "${OUTSTANDING:-0}" -gt 0 ]]; then
    log "─── Cycle done. ${OUTSTANDING} cells still pending/failed — retrying immediately ────"
  else
    log "─── Cycle done. Sleeping ${SLEEP_INTERVAL}s... ────"
    sleep "$SLEEP_INTERVAL"
  fi
done
