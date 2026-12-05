#!/bin/bash
# Zero-downtime deploy for the Oracle API.
#
# Runs ON the EC2 box (invoked by the GH Actions workflow via SSM, or by hand).
# Updates /home/ubuntu/oracle-api — the API-only checkout — to a given git ref,
# re-syncs deps, and SIGHUPs gunicorn so workers swap in the new code without
# dropping the listening socket.
#
# Explicitly does NOT touch /home/ubuntu/truthmachine (the pipeline's checkout).
# That tree carries unpushed atlas/progress commits from the ingest loop and
# has its own rebase-and-push lifecycle in infra/ec2_run.sh. Mixing the two
# responsibilities is what made earlier deploys risky; keeping them separate
# makes this script trivial.
#
# Usage:
#   bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh              # -> origin/main
#   bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh <commit-sha> # pin to a SHA
#   bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh --probe-only # run the functional probe, change nothing
#   DEPLOY_SKIP_PROBE=1 bash .../deploy_oracle.sh [<ref>]            # deploy without the functional probe
#
# A failed deploy is safe to re-run (retro#1110). "Nothing to do" means the target
# equals the last deploy that came up healthy (.deployed_sha), not the current
# HEAD; a venv that does not sync cleanly rolls the checkout and the venv back
# before exiting, without reloading the service. A deploy that is healthy but fails
# the functional probe on every attempt is rolled back the same way, then reloaded
# (retro#1115).
set -euo pipefail

# DEPLOY_* overrides exist for infra/tests/test_deploy_oracle.sh only, except
# DEPLOY_SKIP_PROBE, which is the operator's escape hatch (step 5).
API_DIR="${DEPLOY_API_DIR:-/home/ubuntu/oracle-api}"
REF="${1:-origin/main}"

# git and uv must run as ubuntu (the repo owner) whether this script is invoked as
# ubuntu (deploy-oracle.yml) or as root (a by-hand SSM run). Root-only steps go
# through sudo, which is passwordless for ubuntu on the box.
OWNER="${DEPLOY_OWNER:-ubuntu}"
SUDO="${DEPLOY_SUDO-sudo}"
AS_UBUNTU="${DEPLOY_AS_UBUNTU-sudo -u ubuntu HOME=/home/ubuntu}"
UV="${DEPLOY_UV:-/home/ubuntu/.local/bin/uv}"
SYSTEMCTL="${DEPLOY_SYSTEMCTL:-sudo /bin/systemctl}"
HEALTH_URL="${DEPLOY_HEALTH_URL:-http://127.0.0.1:8001/health}"
HEALTH_SLEEP="${DEPLOY_HEALTH_SLEEP:-1}"
# The last deploy that came up healthy. Untracked; written only at the end of a good deploy.
DEPLOYED_FILE="$API_DIR/.deployed_sha"
# GCE standby guard (Daatan/platform#72, step 2a): how this box tells GCE from EC2, and the marker
# the cutover creates on the GCE VM once it, not the EC2 box, runs the Oracul.
PRODUCT_NAME_FILE="${DEPLOY_PRODUCT_NAME_FILE:-/sys/class/dmi/id/product_name}"
ACTIVE_MARKER="${DEPLOY_ACTIVE_MARKER:-/etc/oracul/active}"

log() { echo "[deploy_oracle $(date '+%H:%M:%S')] $*"; }

# ── Functional probe (retro#1115) ────────────────────────────────────────────
# /health makes no LLM call. It stayed green through 41 h of 502s on /relevance after
# a litellm bump made litellm reject a parameter client-side (retro#1090). So after the
# health gate the deploy POSTs one canned (claim, article) pair to /relevance: one real
# LLM call through tm.llm -> litellm, with the model and parameters the running service
# is configured with (box drop-ins included). The body sets short_form=false, which
# keeps the call on the standard tier, off Vertex Flex.
#
# Each attempt is one of:
#   pass          200 with a relevance_score in the body;
#   fail          5xx, or no response (refused, or timed out after PROBE_TIMEOUT);
#   inconclusive  anything else (422, 429, ...): says nothing about the build.
# The deploy rolls back only when EVERY attempt failed. 3 attempts, 15 s then 30 s apart,
# each capped at 45 s. The cap outlasts tm.llm's first 30 s rate-limit backoff, so a
# throttled provider call can still answer within its attempt. One provider error
# therefore never reverts a deploy. The worst case, a provider outage longer than the
# attempts span (~50 s of fast 5xx, up to ~3 min of timeouts), is a false rollback: the
# previous build is re-deployed.
# No key, no body file, or 401/403 means the probe cannot run: it stops at once and the
# deploy goes through with a warning.
#
# The key is the ORACLE_API_KEY the service itself authenticates with: the unit's
# EnvironmentFile (infra/oracle-api.service), the same file infra/ec2_run.sh sources.
# It is read from that one line, handed to curl on stdin, and never logged or passed on
# a command line. Only HTTP codes are logged: SSM stdout lands in the public Actions log,
# and a 502 body carries a raw exception string. The reason is in oracle_log.txt.
PROBE_URL="${DEPLOY_PROBE_URL:-http://127.0.0.1:8001/relevance}"
PROBE_BODY_FILE="${DEPLOY_PROBE_BODY_FILE:-$API_DIR/infra/deploy_probe_relevance.json}"
ENV_FILE="${DEPLOY_ENV_FILE:-/home/ubuntu/truthmachine/.env}"
PROBE_BACKOFF="${DEPLOY_PROBE_BACKOFF:-15 30}"   # seconds before attempts 2, 3, ...
PROBE_TIMEOUT="${DEPLOY_PROBE_TIMEOUT:-45}"

api_key() {  # print ORACLE_API_KEY from ENV_FILE; the last assignment wins, as in systemd
  local v
  v=$(grep -E '^ORACLE_API_KEY=' "$ENV_FILE" 2>/dev/null | tail -n 1) || return 1
  v=${v#ORACLE_API_KEY=}
  v=${v%$'\r'}
  if [[ ${#v} -ge 2 && ( ${v:0:1} == '"' || ${v:0:1} == "'" ) && ${v: -1} == "${v:0:1}" ]]; then
    v=${v:1:${#v}-2}
  fi
  [[ -n "$v" ]] || return 1
  printf '%s' "$v"
}

# One canned /relevance call. Prints what happened (an HTTP code, 000 = no response).
# Returns 0 pass, 1 fail, 2 inconclusive, 3 cannot run.
probe_once() {
  local key out http
  [[ -r "$PROBE_BODY_FILE" ]] || { echo "no body file"; return 3; }
  key=$(api_key) || { echo "no ORACLE_API_KEY"; return 3; }
  out=$(printf 'x-api-key: %s\n' "$key" \
        | curl -s -w '\n%{http_code}' --max-time "$PROBE_TIMEOUT" -H @- \
               -H 'Content-Type: application/json' --data-binary @"$PROBE_BODY_FILE" "$PROBE_URL") || true
  http=${out##*$'\n'}
  case "$http" in
    200) if [[ "$out" == *'"relevance_score"'* ]]; then echo 200; return 0; fi
         echo "200 without a verdict"; return 2 ;;
    5??) echo "$http"; return 1 ;;
    ""|000) echo 000; return 1 ;;
    401|403) echo "$http"; return 3 ;;
    *) echo "$http"; return 2 ;;
  esac
}

# The retry policy above. Returns 0 pass, 1 every attempt failed (roll back),
# 2 inconclusive (keep the deploy, warn).
functional_probe() {
  local -a delays
  local attempts n=1 failures=0 rc code
  read -r -a delays <<<"$PROBE_BACKOFF"
  attempts=$(( ${#delays[@]} + 1 ))
  while :; do
    rc=0; code=$(probe_once) || rc=$?
    log "functional probe $n/$attempts: POST /relevance -> $code"
    case $rc in
      0) return 0 ;;
      1) failures=$((failures + 1)) ;;
      3) log "functional probe cannot run — check ORACLE_API_KEY in $ENV_FILE and $PROBE_BODY_FILE"
         return 2 ;;
    esac
    [[ $n -lt $attempts ]] || break
    log "functional probe: retrying in ${delays[n-1]} s"
    sleep "${delays[n-1]}"
    n=$((n + 1))
  done
  [[ $failures -eq $attempts ]] && return 1
  return 2
}

if [[ "$REF" == --probe-only ]]; then
  rc=0; functional_probe || rc=$?
  case $rc in
    0) log "probe-only: pass" ;;
    1) log "probe-only: FAIL on every attempt — a deploy would roll back" ;;
    *) log "probe-only: inconclusive — a deploy would go through with a warning" ;;
  esac
  exit "$rc"
fi

# ── 0. Ownership ─────────────────────────────────────────────────────────────
# One root-owned file in a venv makes `uv sync` (run as ubuntu) fail halfway, after it
# has already removed packages: on 2026-11-26 two __pycache__ entries left by a root
# diagnostic on 11-18 cost litellm + fastapi, and the next worker recycle took the API
# down (retro#1110). Everything under the checkout belongs to ubuntu, so hand back
# whatever isn't, before git or uv touch the tree. `|| true`: find exits non-zero
# on a directory it may not enter, and that directory is itself counted anyway.
foreign=$( { find "$API_DIR" -xdev ! -user "$OWNER" 2>/dev/null || true; } | wc -l)
if [[ "$foreign" -gt 0 ]]; then
  log "ownership: $foreign entries under $API_DIR not owned by $OWNER — chown -R"
  $SUDO chown -R "$OWNER:$OWNER" "$API_DIR"
fi

# ── 1. Fetch + decide ────────────────────────────────────────────────────────
cd "$API_DIR"
log "fetching origin/main..."
$AS_UBUNTU git fetch origin main --quiet

BEFORE=$($AS_UBUNTU git rev-parse HEAD)
TARGET=$($AS_UBUNTU git rev-parse --verify "${REF}^{commit}")
DEPLOYED=$(cat "$DEPLOYED_FILE" 2>/dev/null || true)

# Compare with the last *good* deploy, not HEAD: a run that died in `uv sync` used to
# leave HEAD at the target, and the retry then skipped the sync it needed (retro#1110).
if [[ "$TARGET" == "$DEPLOYED" && "$BEFORE" == "$TARGET" ]]; then
  log "no change — ${TARGET:0:8} is already the deployed commit"
  exit 0
fi

# Where to go back to if the new commit's deps can't be installed, or it fails the probe.
ROLLBACK="${DEPLOYED:-$BEFORE}"

log "resetting to ${REF} (was ${BEFORE:0:8}, last good deploy ${DEPLOYED:-none})"
$AS_UBUNTU git reset --hard "$TARGET" --quiet
AFTER=$($AS_UBUNTU git rev-parse HEAD)
log "now at ${AFTER:0:8}: $(git log -1 --pretty=%s)"

# ── 2. Sync Python deps ──────────────────────────────────────────────────────
# Each step returns explicitly: `set -e` is suspended inside a function called under `if`.
sync_venv() {
  # An uninstall that dies halfway can leave a package's dist-info dir with its METADATA
  # already deleted. uv still counts that version as installed, so neither a re-sync nor
  # `--reinstall` restores the package's missing files; with the stub removed, one sync
  # restores the venv exactly (uv 0.11.2, reproduced for retro#1110). METADATA is
  # mandatory, so a dist-info dir without it is never a valid install.
  local stale
  stale=$( { find "$API_DIR/api/.venv/lib" -mindepth 3 -maxdepth 3 -type d -name '*.dist-info' \
             ! -exec test -e '{}/METADATA' ';' -print 2>/dev/null || true; } )
  if [[ -n "$stale" ]]; then
    log "removing dist-info dirs with no METADATA (an interrupted uninstall): $(xargs -n1 basename <<<"$stale" | tr '\n' ' ')"
    xargs -d '\n' $AS_UBUNTU rm -rf -- <<<"$stale" || return 1
  fi
  ( cd "$API_DIR/api" && $AS_UBUNTU $UV sync --frozen --quiet ) || return 1
  # The sync's exit code is not enough: after a failed sync the in-place rollback exited 0
  # with litellm's files gone. `uv pip check` failed on that venv and on the 2026-11-26
  # one (fastapi removed); importing the top-level packages passed the first. It does not
  # import forecast_api.main, which validates settings at import and needs the unit's
  # environment (oracle_api_key is required).
  ( cd "$API_DIR/api" && $AS_UBUNTU $UV pip check --python "$API_DIR/api/.venv/bin/python" ) || return 1
}

# The one rollback: checkout and venv back to the last good deploy. It does not touch
# the service; a caller that already reloaded the new code reloads again afterwards.
# If the old venv does not sync either, HEAD now equals the marker, so a re-run of the
# last good ref would say "no change" over a broken venv: drop the marker so the next
# run syncs.
rollback() {
  if $AS_UBUNTU git reset --hard "$ROLLBACK" --quiet && sync_venv; then
    return 0
  fi
  $AS_UBUNTU rm -f "$DEPLOYED_FILE"
  log "ROLLBACK FAILED: the checkout or venv at ${ROLLBACK:0:8} could not be restored (git reset / uv sync / uv pip check) — the next worker recycle may fail to boot; fix the venv by hand"
  return 1
}

log "uv sync --frozen..."
if ! sync_venv; then
  log "FAIL: the venv did not sync cleanly at ${AFTER:0:8} — rolling back to ${ROLLBACK:0:8}"
  if rollback; then
    log "rolled back: checkout and venv are at ${ROLLBACK:0:8} and pass uv pip check; the service was not reloaded"
  fi
  exit 1
fi
cd "$API_DIR/api"   # the steps below ran from api/ before retro#1110; keep it that way

# ── 2a. Re-install the sidecar timers ────────────────────────────────────────
# The fetch+reset above already updated the unit files in the checkout, but a
# systemd unit file only takes effect once it's copied to /etc/systemd/system
# and daemon-reload runs — each installer does both and is idempotent (see its
# own docstring), so it's safe and cheap to re-run on every real deploy rather
# than only when these specific files changed. Metaculus sync (retro#754),
# Polymarket paper bot (retro#620; its installer also runs the bot project's
# uv sync), Manifold paper bot (retro#918).
#
# Not on the GCE standby (Daatan/platform#72). Each timer writes a ledger that exists once, so the
# timers run on one box only, and until the cutover that box is EC2. On GCE (DMI product name
# "Google Compute Engine") they are installed only once the cutover has created $ACTIVE_MARKER.
# Anywhere else, the EC2 box included, and when the product name cannot be read, nothing changes.
# Like the rest of this script, the guard runs from the copy already on the box, so it protects a
# box only after its checkout holds this version: on the VM, gce_bootstrap.sh syncs it.
on_gce_standby() {
  local product=""
  product=$(cat "$PRODUCT_NAME_FILE" 2>/dev/null) || true
  [[ "$product" == "Google Compute Engine" && ! -e "$ACTIVE_MARKER" ]]
}
install_sidecars() {
  if on_gce_standby; then
    log "GCE standby (no $ACTIVE_MARKER): sidecar timers not installed"
    return 0
  fi
  if [[ -f "$API_DIR/infra/install_metaculus_timer.sh" ]]; then
    log "re-installing metaculus-sync timer..."
    sudo bash "$API_DIR/infra/install_metaculus_timer.sh" || return 1
  fi
  if [[ -f "$API_DIR/infra/install_polymarket_paper_timer.sh" ]]; then
    log "re-installing polymarket-paper timer..."
    sudo bash "$API_DIR/infra/install_polymarket_paper_timer.sh" || return 1
  fi
  if [[ -f "$API_DIR/infra/install_manifold_paper_timer.sh" ]]; then
    log "re-installing manifold-paper timer..."
    sudo bash "$API_DIR/infra/install_manifold_paper_timer.sh" || return 1
  fi
}
install_sidecars

# ── 2b. Write build provenance (read by /version and /health) ─────────────────
# Generated, environment-specific — not committed (see .gitignore). The runtime
# git fallback in _build.py covers dev where this file is absent. The semver is
# always read from package metadata by _build.py, so it's not written here.
# Describes HEAD, so a rollback rewrites it for the commit it goes back to.
BUILD_FILE="$API_DIR/api/src/forecast_api/_build_info.json"
write_build_info() {
  local sha branch build
  sha=$($AS_UBUNTU git rev-parse HEAD) || return 1
  branch=$($AS_UBUNTU git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "main")
  # Build number = HEAD's committer time, UTC, as YYYYMMDDHHMMSS (retro#1116); the one
  # definition is tm.build_info.build_from_commit_time, and test_build_info.py pins this
  # line to it. It was the commit count, ~99% of which are atlas: data commits, so moving
  # or rewriting those (retro#889) would have sent it backwards. Committer time along main
  # has never gone backwards, and every value (14 digits) is above every commit-count build
  # ever written (< 87,000). A redeploy of the same commit keeps its number.
  build=$(date -u -d "@$($AS_UBUNTU git show -s --format=%ct HEAD 2>/dev/null)" +%Y%m%d%H%M%S 2>/dev/null) || build=0
  $AS_UBUNTU bash -c "printf '{\"git_sha\":\"%s\",\"git_branch\":\"%s\",\"built_at\":\"%s\",\"build\":%s,\"source\":\"deploy\"}\n' \
    '$sha' '$branch' '$(date -u +%FT%TZ)' '$build' > '$BUILD_FILE'" || return 1
  log "wrote build info: build $build @ ${sha:0:8} ($branch)"
}
write_build_info

# ── 2c. Drop-in drift: warn only (retro#1118) ─────────────────────────────────
# The committed drop-ins under infra/oracle-api.service.d/ are hand-synced to the box
# (docs/ORACLE_DEPLOY.md, "systemd drop-ins"), so the live flags can drift from the repo
# without anyone noticing. This step only SAYS so: it never installs, removes or reloads
# anything. It names files only, never content or a diff: SSM stdout lands in the public
# Actions log, and a drop-in can hold a value nobody should see there. A difference can be
# deliberate (a parked drop-in, one waiting on a dependency), so it is a log line, not an
# Actions ::warning::, and it is silent when the two sets match. It runs in a subshell under
# `||`, so nothing in it, not even a crash, can fail or roll back the deploy. Like every
# change to this script, it first runs on the deploy AFTER the one that ships it (each
# deploy runs the copy already on the box).
DROPIN_SRC="$API_DIR/infra/oracle-api.service.d"
DROPIN_DIR="${DEPLOY_DROPIN_DIR:-/etc/systemd/system/oracle-api.service.d}"
dropin_drift() {
  local f name rc n=0
  if [[ -e "$DROPIN_DIR" && ! ( -d "$DROPIN_DIR" && -r "$DROPIN_DIR" && -x "$DROPIN_DIR" ) ]]; then
    log "WARN: drop-in drift: could not read $DROPIN_DIR — not compared"
    return 0
  fi
  for f in "$DROPIN_SRC"/*.conf; do
    [[ -e "$f" ]] || continue
    name=${f##*/}
    if [[ ! -e "$DROPIN_DIR/$name" ]]; then
      log "WARN: drop-in drift: $name is committed but not installed"
      n=$((n + 1))
      continue
    fi
    rc=0
    cmp -s "$f" "$DROPIN_DIR/$name" || rc=$?
    case "$rc" in
      0) ;;
      1) log "WARN: drop-in drift: $name differs from the committed copy"; n=$((n + 1)) ;;
      *) log "WARN: drop-in drift: $name could not be compared"; n=$((n + 1)) ;;
    esac
  done
  for f in "$DROPIN_DIR"/*.conf; do
    [[ -e "$f" ]] || continue
    name=${f##*/}
    if [[ ! -e "$DROPIN_SRC/$name" ]]; then
      log "WARN: drop-in drift: $name is installed but not committed"
      n=$((n + 1))
    fi
  done
  if [[ "$n" -gt 0 ]]; then
    log "WARN: drop-in drift: $n difference(s) between the committed drop-ins and $DROPIN_DIR. Deploy does not sync drop-ins; see docs/ORACLE_DEPLOY.md"
  fi
}
( set +e; dropin_drift ) || log "WARN: drop-in drift check failed (ignored)"

# ── 3. Health probe helper ───────────────────────────────────────────────────
# Require N *consecutive* 200s rather than the first 200. A SIGHUP reload runs
# new workers alongside gracefully-draining old ones; a single early 200 can be
# served by an old (still-good) worker even when the new workers are broken
# (e.g. a native-dep upgrade where SIGHUP swaps the httptools C-extension under
# an already-imported uvicorn — the bug that took the API down on 2026-06-02).
# Demanding consecutive 200s spanning the drain window catches that.
GRACEFUL_DRAIN="${DEPLOY_GRACEFUL_DRAIN:-30}"   # must exceed gunicorn --graceful-timeout so old workers are gone
healthy() {
  local need=5 streak=0 http
  for _ in $(seq 1 "$((GRACEFUL_DRAIN + 12))"); do
    http=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$HEALTH_URL" || echo 000)
    if [[ "$http" == "200" ]]; then
      streak=$((streak + 1))
      [[ "$streak" -ge "$need" ]] && return 0
    else
      streak=0
    fi
    sleep "$HEALTH_SLEEP"
  done
  return 1
}

# ── 4. Reload, then verify — escalate to full restart if unhealthy ────────────
# SIGHUP first (zero-downtime: keeps the listening socket, no 502 window). If
# the reloaded workers aren't durably healthy, a full restart gives a fresh
# master that imports the whole upgraded stack consistently. Only if *that*
# still fails do we go red. A probe rollback reloads the old code the same way.
reload_healthy() {
  log "reloading oracle-api (SIGHUP)..."
  $SYSTEMCTL reload-or-restart oracle-api || { log "systemctl reload-or-restart failed"; return 1; }
  if healthy; then
    log "healthy after SIGHUP reload"
    return 0
  fi
  log "reload unhealthy — full restart (SIGHUP can't swap native worker deps)..."
  $SYSTEMCTL restart oracle-api || { log "systemctl restart failed"; return 1; }
  if healthy; then
    log "healthy after full restart"
    return 0
  fi
  return 1
}

if ! reload_healthy; then
  log "FAIL: /health not durably 200 after reload+restart — service is unhealthy"
  exit 1
fi

# ── 5. Functional probe: record the deploy, or roll it back ──────────────────
# DEPLOY_SKIP_PROBE=1 is for a by-hand run when /relevance is known to be failing for a
# reason the build can't fix (a provider outage), or when the probe on the box is itself
# wrong. Each deploy runs the script already on the box, so a broken probe would roll
# back the commit that fixes it.
probe=0
if [[ "${DEPLOY_SKIP_PROBE:-}" == 1 ]]; then
  log "WARN: functional probe skipped (DEPLOY_SKIP_PROBE=1)"
  echo "::warning::deploy_oracle: functional probe skipped (DEPLOY_SKIP_PROBE=1)"
else
  functional_probe || probe=$?
fi

if [[ $probe -ne 1 ]]; then
  if [[ $probe -eq 2 ]]; then
    log "WARN: functional probe inconclusive — deploy kept; see POST /relevance in oracle_log.txt"
    echo "::warning::deploy_oracle: functional probe inconclusive at ${AFTER:0:8}; deploy kept"
  fi
  $AS_UBUNTU bash -c "echo '$AFTER' > '$DEPLOYED_FILE'"
  log "ok — deployed ${AFTER:0:8}"
  exit 0
fi

if [[ "$ROLLBACK" == "$AFTER" ]]; then
  log "FAIL: the functional probe failed on every attempt at ${AFTER:0:8}, and there is no earlier deploy to roll back to — it stays live, not recorded"
  exit 1
fi

log "FAIL: the functional probe failed on every attempt at ${AFTER:0:8} — rolling back to ${ROLLBACK:0:8}"
rollback || exit 1
install_sidecars || log "WARN: re-installing the sidecar timers at ${ROLLBACK:0:8} failed; continuing the rollback"
write_build_info || log "WARN: could not rewrite build info for ${ROLLBACK:0:8}; /health may report ${AFTER:0:8}"
if ! reload_healthy; then
  $AS_UBUNTU rm -f "$DEPLOYED_FILE"
  log "ROLLBACK FAILED: ${ROLLBACK:0:8} is not durably healthy after reload+restart — fix by hand"
  exit 1
fi
# One more call, for the log only: is it the build or the provider?
rc=0; code=$(probe_once) || rc=$?
case $rc in
  0) log "rolled back: ${ROLLBACK:0:8} is serving again and passes the probe — the failure is specific to ${AFTER:0:8}" ;;
  1) log "rolled back: ${ROLLBACK:0:8} is serving again but fails the probe too ($code) — likely the provider, not the build; re-run the deploy once /relevance recovers" ;;
  *) log "rolled back: ${ROLLBACK:0:8} is serving again; its probe was inconclusive or could not run ($code)" ;;
esac
exit 1
