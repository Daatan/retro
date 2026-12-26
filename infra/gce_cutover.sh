#!/bin/bash
# Step-3 cutover of the Oracul from the EC2 box to the GCE VM `oracul` (Daatan/platform#72).
#
# One phase per call, in this order. The runbook (platform#72) says when each one runs and what
# happens on the EC2 box in between. Every phase is idempotent, and --dry-run logs what it would do
# and changes nothing.
#
#   check                     read-only: what the window still needs (certs, push access, how fresh
#                             the snapshots in the snapshot store are)
#   certs                     Let's Encrypt certs for oracle. and bayes. by HTTP-01 through nginx's
#                             /var/www/certbot, which renewal then uses too. Refuses unless both names
#                             already resolve to this VM (its static address is reserved, so they do
#                             on a rebuilt one). Before `web` it serves the challenge from a temporary
#                             HTTP-only site; with the real vhosts enabled it leaves nginx's config
#                             alone. Also installs the certbot deploy hook that reloads nginx after a
#                             renewal (infra/gce/certbot-deploy-reload-nginx.sh).
#                             `certs --webroot` is an accepted alias.
#   web                       the committed nginx vhosts from the API checkout (needs the certs), nginx
#                             enabled and (re)loaded; removes the temporary site of `certs`. Safe before
#                             `activate`: it answers 502 while oracle-api is stopped.
#   restore --after <UTC>     moves the VM's rehearsal state aside, then restores atlas/vault2, the
#                             state archive and the one-off cutover/extra.tgz from the snapshot store.
#                             Refuses unless all three are newer than <UTC>, the end of the old box's
#                             final snapshot (2026-12-06T09:30:00Z for the EC2 box in the 2026-12-05
#                             window; in a rebuild, a time just before the newest snapshot times that
#                             `check` prints). cutover/extra.tgz holds what the per-cycle snapshots
#                             leave out because of its size: data/raw_ingest (the downloaded articles;
#                             without them the loop fetches every cell again) and
#                             data/v2_playground_jobs. Only a planned move uploads it, from the old box
#                             (runbook W3 did, from the EC2 box). A rebuild has none: --skip-extra
#                             restores without it, with a warning.
#   activate --yes-cut-over   creates /etc/oracul/active, enables and starts oracle-api, checks /health,
#                             the process environment and the functional probe
#   batch                     needs the marker: checks push access and that this VM can write the
#                             snapshot store, then puts the batch tree at origin/main, syncs its venv,
#                             installs truthmachine.service with its committed drop-ins and the
#                             GCE-only ADC drop-in, enables and starts it, installs the sidecar timers
#                             and the oracle-series cron. This is how a rebuilt VM gets the batch loop.
#
# Only `activate` creates the marker, and only `batch` installs or starts the batch loop, a timer or
# the cron. `batch` refuses without the marker, so truthmachine.service never exists on a standby. Nothing here touches a secret: the push credential for the
# batch tree is set up by hand beforehand (see the runbook), and `check`/`batch` only test it.
# Nothing is deleted: `restore` moves the rehearsal state to /home/ubuntu/cutover-aside-<ts>/.
#
# Usage, on the VM, from the API checkout (synced by deploy-oracle-gce.yml / gce_bootstrap.sh):
#   sudo bash /home/ubuntu/oracle-api/infra/gce_cutover.sh check
#   sudo bash /home/ubuntu/oracle-api/infra/gce_cutover.sh restore --after 2026-12-06T09:30:00Z --dry-run
set -uo pipefail   # no -e: every change goes through act(), which stops the script on a failure

EXPECT_VM="${GCE_EXPECT_VM:-oracul}"
API_DIR=/home/ubuntu/oracle-api
TM=/home/ubuntu/truthmachine
SERIES_DIR=/home/ubuntu/oracle-series
MARKER=/etc/oracul/active
UNIT_DIR=/etc/systemd/system
TM_DROPIN_DIR="$UNIT_DIR/truthmachine.service.d"
HEALTH_URL=http://127.0.0.1:8001/health
UV=/home/ubuntu/.local/bin/uv
# The snapshot store is the one the batch loop writes: infra/snapshot_store.sh, GCS since retro#1264.
# That file names the cloud CLI; this script only calls its functions. SNAPSHOT_STORE_URL (or the old
# ATLAS_SNAPSHOT_BUCKET) picks another store, e.g. `sudo env SNAPSHOT_STORE_URL=s3://<bucket> bash
# .../gce_cutover.sh check`. use_store resolves it once per run, so check, restore's freshness checks,
# both restore scripts and batch's write probe all see the same store.
STORE_LIB="$API_DIR/infra/snapshot_store.sh"
PROBE_KEY=snapshots/.gce-write-probe
HOSTS=(oracle.daatan.com bayes.daatan.com)
WEBROOT=/var/www/certbot
RENEW_HOOK=/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
EXTRA_KEY=cutover/extra.tgz
EXTRA_DIRS=(raw_ingest v2_playground_jobs)
SKIP_EXTRA=0
WEBROOT_FLAG=0
# The temporary challenge site of `certs`. "zz-" sorts after the real vhosts, so they win.
NGINX_DIR=/etc/nginx
AS_UBUNTU=(sudo -u ubuntu HOME=/home/ubuntu)
DRY=0

log() { echo "[gce_cutover $(date -u '+%H:%M:%S')] $*"; }
die() { log "FAIL: $*"; exit 1; }
# Every change goes through act: --dry-run logs it instead, and a failure stops the script.
act() {
  if [[ $DRY -eq 1 ]]; then log "dry-run: would run: $*"; return 0; fi
  "$@" || die "failed: $*"
}
as_ubuntu() { "${AS_UBUNTU[@]}" "$@"; }

# Epoch seconds of a snapshots/state-<YYYY-MM-DDTHH-MM-SSZ>.tgz key; empty if the name does not parse.
state_key_epoch() {
  local ts
  ts=$(sed -n -E 's/^state-([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2})-([0-9]{2})-([0-9]{2})Z\.tgz$/\1T\2:\3:\4Z/p' <<<"$1")
  [[ -n "$ts" ]] && date -u -d "$ts" +%s
}

# Moves every top-level entry of <tree>/data that holds no tracked file into <aside>/data.
# restore_atlas.sh and restore_state.sh never overwrite an existing entry, so whatever the
# rehearsal left behind would otherwise shadow the EC2 box's state. Tracked entries stay: git
# already holds the EC2 box's pushed copy of them.
aside_untracked() {  # <tree> <aside>
  local tree=$1 aside=$2 e name n=0
  act mkdir -p "$aside/data"
  for e in "$tree"/data/* "$tree"/data/.[!.]*; do
    [[ -e "$e" || -L "$e" ]] || continue
    name=${e##*/}
    [[ -n "$(as_ubuntu git -C "$tree" ls-files -- "data/$name" | head -n1)" ]] && continue
    act mv "$e" "$aside/data/$name"
    n=$((n + 1))
  done
  log "moved $n untracked data/ entries to $aside/data"
}

# Sets SNAPSHOT_STORE_URL for the run (snapshot_store.sh exits 2 on a malformed one).
use_store() {
  [[ -r $STORE_LIB ]] || die "no $STORE_LIB: the API checkout predates retro#1264"
  # shellcheck source=snapshot_store.sh
  . "$STORE_LIB"
  log "snapshot store: $SNAPSHOT_STORE_URL"
}

# Runs one snapshot_store.sh function as ubuntu, the identity the loop writes with, against the store
# use_store resolved. Usage: store <function> <args...>
store() {
  # shellcheck disable=SC2016  # expanded by the inner bash, from its positional arguments
  as_ubuntu env SNAPSHOT_STORE_URL="$SNAPSHOT_STORE_URL" bash -c '. "$1" || exit 2; shift; "$@"' _ "$STORE_LIB" "$@"
}

newest_state_key() {
  { store store_list_names snapshots/state- || true; } | { grep -E '^state-.*\.tgz$' || true; } | sort | tail -n1
}

key_epoch() {  # <key>: when the store's <key> was last written, in epoch seconds; fails if unreadable
  local ep
  ep=$(store store_mtime "$1") || return 1
  [[ $ep =~ ^[0-9]+$ ]] || return 1
  echo "$ep"
}
latest_tgz_epoch() { key_epoch latest.tgz; }

# <key> <dir>: unpacks the store's <key> into <dir> as ubuntu, keeping every file already there.
# Streamed, so the archive never lands on disk; pipefail makes a failed download fail the call.
restore_extra() {
  ( set -o pipefail; store store_get "$1" - | as_ubuntu tar -xzf - --skip-old-files -C "$2" )
}

# The loop's snapshot scripts exit 0 when an upload fails, so a VM that cannot write the store would
# run without a backup and say so only in pipeline_log.txt. Writes and deletes one empty object, as
# ubuntu. The probe is a regular file ubuntu can read: root's mktemp is 0600, and aws-cli v2 refuses
# /dev/null as a body (the window's first real run died on that, platform#72).
store_write_ok() {
  local probe err rc=0
  probe=$(mktemp) || { log "mktemp failed"; return 1; }
  chmod 644 "$probe"
  err=$(store store_put "$probe" "$PROBE_KEY" 2>&1 >/dev/null) || rc=$?
  rm -f "$probe"
  if [[ $rc -ne 0 ]]; then
    log "cannot write $SNAPSHOT_STORE_URL/$PROBE_KEY: ${err//$'\n'/ }"
    return 1
  fi
  store store_rm "$PROBE_KEY" >/dev/null 2>&1 \
    || log "WARN: could not delete $SNAPSHOT_STORE_URL/$PROBE_KEY (the snapshots/ lifecycle expires it)"
  return 0
}

# A dry-run push of origin/main onto itself: always a fast-forward (the batch tree is usually
# behind main, and a dry-run push of a stale HEAD is refused before it authenticates), yet it
# still opens receive-pack, so a missing or read-only credential fails it. It does not exercise
# the main-ci-gate ruleset; the runbook (P4) covers that. Fetches origin/main first.
push_ok() {
  local out
  out=$( { as_ubuntu env GIT_TERMINAL_PROMPT=0 git -C "$TM" fetch --quiet origin main &&
           as_ubuntu env GIT_TERMINAL_PROMPT=0 git -C "$TM" push --dry-run --quiet origin \
             refs/remotes/origin/main:refs/heads/main; } </dev/null 2>&1 ) && return 0
  # Never print a credential embedded in a remote URL.
  log "git: $(sed -E 's#://[^/@[:space:]]+@#://***@#g' <<<"$out" | tail -n 3 | tr '\n' ' ')"
  return 1
}

# Puts the batch tree's tracked files at origin/main. The loop also re-syncs every cycle, but the
# API serves tracked data/ (events, leaderboards) from the moment `activate` starts it.
sync_tree() {
  act as_ubuntu git -C "$TM" fetch --quiet origin main
  act as_ubuntu git -C "$TM" reset --hard --quiet origin/main
}

wait_health() {
  local _
  for _ in $(seq 1 60); do
    curl -fs -o /dev/null -m 2 "$HEALTH_URL" 2>/dev/null && return 0
    sleep 2
  done
  return 1
}

no_wif_env() {  # <unit>: GOOGLE_APPLICATION_CREDENTIALS must be absent from the unit's processes
  local main pid
  main=$(systemctl show -p MainPID --value "$1")
  [[ "$main" =~ ^[1-9][0-9]*$ ]] || die "$1 has no main PID"
  for pid in $main $(pgrep -P "$main" || true); do
    [[ -r /proc/$pid/environ ]] || continue
    if tr '\0' '\n' < "/proc/$pid/environ" | grep -q '^GOOGLE_APPLICATION_CREDENTIALS='; then
      die "GOOGLE_APPLICATION_CREDENTIALS is set in $1 pid $pid: the GCE ADC drop-in did not take effect"
    fi
  done
  log "$1: GOOGLE_APPLICATION_CREDENTIALS absent (ADC = the VM's own SA)"
}

# ── phases ───────────────────────────────────────────────────────────────────

phase_check() {
  local missing=() h key ep u
  log "VM $EXPECT_VM, marker: $([[ -e $MARKER ]] && echo present || echo absent)"
  log "API checkout: $(as_ubuntu git -C "$API_DIR" rev-parse --short HEAD); batch tree: $(as_ubuntu git -C "$TM" rev-parse --short HEAD 2>/dev/null || echo none)"
  for u in oracle-api truthmachine nginx metaculus-sync.timer polymarket-paper.timer; do
    log "  $u: $(systemctl is-active "$u" 2>/dev/null)/$(systemctl is-enabled "$u" 2>/dev/null)"
  done
  for h in "${HOSTS[@]}"; do
    if [[ -s /etc/letsencrypt/live/$h/fullchain.pem ]]; then
      log "cert $h: $(openssl x509 -enddate -noout -in "/etc/letsencrypt/live/$h/fullchain.pem")"
    else missing+=("cert for $h (phase certs)"); fi
  done
  if [[ -x $RENEW_HOOK ]]; then log "certbot deploy hook: $RENEW_HOOK"
  else missing+=("certbot deploy hook $RENEW_HOOK (phase certs)"); fi
  [[ -s $TM/.env ]] || missing+=("$TM/.env (gce_bootstrap.sh)")
  if push_ok; then log "batch tree can push to origin/main"
  else missing+=("push access for $TM (the batch tree's credential, set up by hand)"); fi
  key=$(newest_state_key)
  log "newest state snapshot: ${key:-none}"
  if ep=$(latest_tgz_epoch); then log "latest.tgz: $(date -u -d "@$ep" '+%Y-%m-%dT%H:%M:%SZ')"
  else missing+=("readable $SNAPSHOT_STORE_URL/latest.tgz"); fi
  if ep=$(key_epoch "$EXTRA_KEY"); then log "$EXTRA_KEY: $(date -u -d "@$ep" '+%Y-%m-%dT%H:%M:%SZ')"
  else log "$EXTRA_KEY: not in the store (only a planned move uploads it; a rebuild restores with --skip-extra)"; fi
  log "disk: $(df -h / | awk 'NR==2 {print $4 " free of " $2}')"
  if [[ ${#missing[@]} -eq 0 ]]; then log "READY for the window"; return 0; fi
  for h in "${missing[@]}"; do log "MISSING: $h"; done
  return 1
}

vm_ip() {
  curl -s -m 3 -H 'Metadata-Flavor: Google' \
    http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip
}

# certonly has no installer, so without this hook nothing reloads nginx after certbot.timer renews a
# cert, and nginx keeps serving the old one until it expires. The hook does nothing while nginx is
# not running, so it is safe on a standby before the web phase.
install_renew_hook() {
  act install -D -m 755 "$API_DIR/infra/gce/certbot-deploy-reload-nginx.sh" "$RENEW_HOOK"
  log "certbot deploy hook in place: $RENEW_HOOK reloads nginx after each renewal"
}

# The HTTP-01 challenge must be served on port 80 before the certs exist. With both real vhosts enabled
# they serve it already, and nginx's config is left alone. Otherwise the temporary HTTP-only site does.
serve_acme() {
  act install -d -m 755 "$WEBROOT"
  if [[ -e $NGINX_DIR/sites-enabled/oracle && -e $NGINX_DIR/sites-enabled/bayes ]]; then
    act systemctl start nginx
    return 0
  fi
  act install -m 644 "$API_DIR/infra/nginx/acme-http.conf" "$NGINX_DIR/sites-available/zz-acme"
  act ln -sfn "$NGINX_DIR/sites-available/zz-acme" "$NGINX_DIR/sites-enabled/zz-acme"
  act nginx -t -q
  act systemctl reload-or-restart nginx
}

# No contact address, like the EC2 box's ACME account (Let's Encrypt sends no expiry mail anyway).
phase_certs() {
  local h ip got
  install_renew_hook
  ip=$(vm_ip) || true
  [[ -n "$ip" ]] || die "cannot read this VM's external IP from the metadata server"
  for h in "${HOSTS[@]}"; do
    got=$(getent ahostsv4 "$h" | awk 'NR==1 {print $1}')
    [[ "$got" == "$ip" ]] || die "$h resolves to ${got:-nothing}, not this VM ($ip); HTTP-01 needs the name to point here"
  done
  serve_acme
  for h in "${HOSTS[@]}"; do
    act certbot certonly --webroot --webroot-path "$WEBROOT" --non-interactive --agree-tos \
      --register-unsafely-without-email --keep-until-expiring --cert-name "$h" -d "$h"
  done
  log "certs in place; they renew by HTTP-01 through $WEBROOT"
}

phase_web() {
  local h
  for h in "${HOSTS[@]}"; do
    [[ $DRY -eq 1 || -s /etc/letsencrypt/live/$h/fullchain.pem ]] || die "no cert for $h; run the certs phase first"
  done
  # www-data must traverse /home/ubuntu for bayes' /pm-analysis/ alias; the EC2 box has 751 there.
  act chmod o+x /home/ubuntu
  act install -d -m 755 "$WEBROOT"
  act install -m 644 "$API_DIR/infra/nginx/oracle.conf" /etc/nginx/sites-available/oracle
  act install -m 644 "$API_DIR/infra/nginx/bayes.conf" /etc/nginx/sites-available/bayes
  act ln -sfn /etc/nginx/sites-available/oracle /etc/nginx/sites-enabled/oracle
  act ln -sfn /etc/nginx/sites-available/bayes /etc/nginx/sites-enabled/bayes
  act rm -f "$NGINX_DIR/sites-enabled/zz-acme"
  act nginx -t -q
  act systemctl enable --quiet nginx
  act systemctl reload-or-restart nginx
  log "nginx serves oracle. and bayes. here (502 while oracle-api is stopped)"
}

# The batch tree at origin/main, its venv, and truthmachine.service with its drop-ins, not started.
# Called only by phase_batch, after the marker check.
install_batch_unit() {
  local f n=0
  [[ -d $TM/.git ]] || die "$TM is not a git checkout"
  sync_tree
  act as_ubuntu git -C "$TM" config user.email pipeline@truthmachine
  act as_ubuntu git -C "$TM" config user.name "TruthMachine GCE"
  act as_ubuntu "$UV" sync --frozen --quiet --project "$TM/pipeline"
  if [[ $DRY -eq 0 ]]; then
    as_ubuntu "$UV" pip check --python "$TM/pipeline/.venv/bin/python" >/dev/null || die "uv pip check (pipeline)"
  fi
  act install -m 644 "$TM/infra/truthmachine.service" "$UNIT_DIR/truthmachine.service"
  act install -d -m 755 "$TM_DROPIN_DIR"
  for f in "$TM"/infra/truthmachine.service.d/*.conf; do
    [[ -e "$f" ]] || continue
    act install -m 644 "$f" "$TM_DROPIN_DIR/${f##*/}"
    n=$((n + 1))
  done
  act install -m 644 "$TM/infra/gce/truthmachine.service.d/zz-gce-adc.conf" "$TM_DROPIN_DIR/zz-gce-adc.conf"
  act systemctl daemon-reload
  [[ $DRY -eq 1 || $n -gt 0 ]] || die "no committed drop-in in $TM/infra/truthmachine.service.d; the loop would run on code defaults"
  log "batch tree at $(as_ubuntu git -C "$TM" rev-parse --short HEAD); truthmachine.service, $n committed drop-ins and zz-gce-adc.conf installed"
}


phase_restore() {
  local key kep lep xep aside d
  [[ -e $MARKER ]] && die "$MARKER exists: this box is already the live one; restore would replace live state"
  systemctl is-active --quiet oracle-api && die "oracle-api is running here; stop it first (it writes data/)"
  systemctl is-active --quiet truthmachine && die "truthmachine is running here"
  local f
  key=$(newest_state_key)
  [[ -n "$key" ]] || die "no snapshots/state-*.tgz in $SNAPSHOT_STORE_URL (or this VM cannot list it)"
  kep=$(state_key_epoch "$key") || true
  [[ -n "$kep" ]] || die "cannot read a time from $key"
  lep=$(latest_tgz_epoch) || die "cannot read $SNAPSHOT_STORE_URL/latest.tgz"
  [[ $kep -ge $AFTER_EPOCH ]] || die "newest state snapshot $key is older than --after $AFTER; take the old box's final snapshot first"
  [[ $lep -ge $AFTER_EPOCH ]] || die "latest.tgz ($(date -u -d "@$lep" '+%FT%TZ')) is older than --after $AFTER"
  if [[ $SKIP_EXTRA -eq 0 ]]; then
    xep=$(key_epoch "$EXTRA_KEY") || die "no $SNAPSHOT_STORE_URL/$EXTRA_KEY; upload it from the old box (runbook W3) or pass --skip-extra (a rebuild has none)"
    [[ $xep -ge $AFTER_EPOCH ]] || die "$EXTRA_KEY ($(date -u -d "@$xep" '+%FT%TZ')) is older than --after $AFTER"
  fi
  log "restoring from $key and latest.tgz ($(date -u -d "@$lep" '+%FT%TZ')), both after $AFTER"

  # Tracked data/ first: the tree is days old (the loop has never run here), and the old box has
  # stopped pushing by now.
  sync_tree
  [[ $DRY -eq 1 ]] || log "batch tree at $(as_ubuntu git -C "$TM" rev-parse --short HEAD) = origin/main"
  aside="/home/ubuntu/cutover-aside-$(date -u +%Y%m%dT%H%M%SZ)"
  act install -d -o ubuntu -g ubuntu -m 750 "$aside"
  aside_untracked "$TM" "$aside"
  for f in oracle_log.txt pipeline_log.txt; do
    if [[ -e $TM/$f ]]; then act mv "$TM/$f" "$aside/$f"; fi
  done
  if [[ -e $SERIES_DIR ]]; then act mv "$SERIES_DIR" "$aside/oracle-series"; fi

  # The restore scripts read the store the checks above read: sudo drops the caller's environment,
  # so it is passed explicitly.
  act as_ubuntu env WORKDIR="$TM" DATA_DIR="$TM/data" SNAPSHOT_STORE_URL="$SNAPSHOT_STORE_URL" bash "$API_DIR/infra/restore_atlas.sh"
  act as_ubuntu env WORKDIR="$TM" DATA_DIR="$TM/data" SERIES_DIR="$SERIES_DIR" SNAPSHOT_STORE_URL="$SNAPSHOT_STORE_URL" bash "$API_DIR/infra/restore_state.sh"
  if [[ $SKIP_EXTRA -eq 0 ]]; then
    act restore_extra "$EXTRA_KEY" "$TM/data"
  else
    log "WARN: --skip-extra: no ${EXTRA_DIRS[*]}; the loop will fetch every cell's articles again"
  fi
  [[ $DRY -eq 1 ]] && { log "dry-run: restore not verified"; return 0; }

  # restore_*.sh exit 0 on any failure, so check the result here. settlement_verdict_cache is
  # in the archive only from retro#1163 on: its presence also proves the final snapshot had it.
  [[ -n "$(find "$TM/data/atlas" -name 'entry_*.json' -print -quit 2>/dev/null)" ]] || die "no atlas entries after restore"
  for f in data/polymarket_paper/trades.jsonl data/resolution_feedback.jsonl \
           data/settlement_pin_ledger.jsonl data/settlement_verdict_cache/cache.db; do
    [[ -s $TM/$f ]] || die "$f missing after restore"
  done
  [[ -s $SERIES_DIR/nodes.jsonl ]] || die "$SERIES_DIR/nodes.jsonl missing after restore"
  if [[ $SKIP_EXTRA -eq 0 ]]; then
    for d in "${EXTRA_DIRS[@]}"; do
      [[ -d $TM/data/$d ]] || die "data/$d missing after unpacking $EXTRA_KEY"
    done
  fi
  log "restored: $(find "$TM/data/atlas" -name 'entry_*.json' | wc -l) atlas entries," \
      "$(wc -l < "$TM/data/polymarket_paper/trades.jsonl") paper trades," \
      "$(wc -l < "$TM/data/resolution_feedback.jsonl") feedback rows; rehearsal state in $aside"
}

phase_activate() {
  local rc=0
  [[ -s $TM/data/settlement_verdict_cache/cache.db ]] || die "state not restored here (no settlement_verdict_cache); run restore first"
  [[ -e /etc/nginx/sites-enabled/oracle ]] || die "nginx vhosts not installed; run the web phase first"
  act install -d -m 755 "${MARKER%/*}"
  act touch "$MARKER"
  log "marker $MARKER created: this box is now the live Oracul (deploy-oracle-gce.yml deploys it for real)"
  act systemctl enable --quiet oracle-api
  act systemctl restart oracle-api
  [[ $DRY -eq 1 ]] && return 0
  wait_health || die "/health not 200 after 120 s; see $TM/oracle_log.txt"
  log "/health 200"
  no_wif_env oracle-api
  as_ubuntu bash "$API_DIR/infra/deploy_oracle.sh" --probe-only || rc=$?
  case $rc in
    0) log "functional probe passed" ;;
    2) log "WARN: functional probe inconclusive; re-run it before the DNS flip" ;;
    *) die "functional probe failed (exit $rc)" ;;
  esac
  log "next: one /forecast through the API, then the DNS flip (runbook W6), then: batch"
}

phase_batch() {
  [[ -e $MARKER ]] || die "no $MARKER: the batch loop, timers and cron run only on the live box (activate first)"
  push_ok || die "the batch tree cannot push to origin/main; set up its credential first (runbook P4)"
  log "batch tree can push"
  if [[ $DRY -eq 0 ]]; then
    store_write_ok || die "this VM cannot write the snapshot store, so the loop's snapshots would fail quietly (on GCS: vm-oracul needs roles/storage.objectUser on the bucket, Daatan/platform gcp/storage.tf)"
    log "this VM can write $SNAPSHOT_STORE_URL"
  fi
  install_batch_unit
  act systemctl enable --quiet truthmachine
  act systemctl restart truthmachine
  if [[ $DRY -eq 0 ]]; then
    sleep 5
    systemctl is-active --quiet truthmachine || die "truthmachine did not stay up"
    no_wif_env truthmachine
  fi
  act bash "$API_DIR/infra/install_polymarket_paper_timer.sh"
  act bash "$API_DIR/infra/install_metaculus_timer.sh"
  act bash "$API_DIR/infra/install_manifold_paper_timer.sh"
  [[ $DRY -eq 1 || -s $TM/.env.polymarket-paper ]] \
    || log "WARN: $TM/.env.polymarket-paper is missing, so the Polymarket paper bot will be skipped"
  act bash "$TM/infra/install_oracle_series_cron.sh"
  log "batch loop, timers and oracle-series cron running. Watch: tail -f $TM/pipeline_log.txt"
}

# `bash -s` reads this script from stdin, and so could any child that reads stdin, eating the rest of
# it. Everything therefore runs inside main(), which bash parses whole before running any of it.
main() {
  local phase="${1:-}" yes=0 vm
  # as_ubuntu inherits the caller's working directory. Over IAP that is the operator's home, which
  # ubuntu cannot read, and `uv` then fails looking for a uv.toml there (platform#72, W7).
  cd / || exit 1
  AFTER="" AFTER_EPOCH=""
  [[ -n "$phase" ]] || { echo "usage: gce_cutover.sh check|certs [--webroot]|web|restore|activate|batch [--dry-run]" >&2; exit 2; }
  shift
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) DRY=1; shift ;;
      --skip-extra) SKIP_EXTRA=1; shift ;;
      --webroot) WEBROOT_FLAG=1; shift ;;
      --after) AFTER="${2:-}"; shift 2 || { echo "--after needs a value" >&2; exit 2; } ;;
      --yes-cut-over) yes=1; shift ;;
      *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
  done
  case "$phase" in
    check|web|batch) ;;
    certs) ;;
    restore)
      [[ "$AFTER" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] \
        || { echo "restore needs --after <YYYY-MM-DDTHH:MM:SSZ>, the end of the old box's final snapshot" >&2; exit 2; }
      AFTER_EPOCH=$(date -u -d "$AFTER" +%s) || { echo "--after: not a time: $AFTER" >&2; exit 2; } ;;
    activate)
      [[ $yes -eq 1 ]] || { echo "activate makes this box the live Oracul; pass --yes-cut-over" >&2; exit 2; } ;;
    *) echo "unknown phase: $phase" >&2; exit 2 ;;
  esac
  [[ $WEBROOT_FLAG -eq 0 || $phase == certs ]] || { echo "--webroot is for the certs phase only" >&2; exit 2; }

  [[ $EUID -eq 0 ]] || die "run as root"
  vm=$(curl -s -m 3 -H 'Metadata-Flavor: Google' \
         http://metadata.google.internal/computeMetadata/v1/instance/name 2>/dev/null || true)
  [[ "$vm" == "$EXPECT_VM" ]] \
    || die "not the GCE VM '$EXPECT_VM' (metadata: '${vm:-no answer}'); this script must never run on the EC2 box"
  [[ $DRY -eq 1 ]] && log "DRY RUN: nothing will change"
  log "phase $phase"
  case "$phase" in check|restore|batch) use_store ;; esac
  "phase_$phase"
}

# Tests source this file with GCE_CUTOVER_LIB=1 to reach the helpers without running a phase.
if [[ "${GCE_CUTOVER_LIB:-0}" != 1 ]]; then
  main "$@" < /dev/null
fi
