#!/bin/bash
# Standby setup of the Oracul API on the GCE VM `oracul` (Daatan/platform#72). API only.
#
# Idempotent; safe to re-run. In order:
#   1. checks that it runs as root on the GCE VM `oracul`, never on the EC2 box;
#   2. puts /home/ubuntu/oracle-api at a git ref and syncs its venv (uv sync --frozen + uv pip check);
#   3. writes /home/ubuntu/truthmachine/.env byte for byte from Secret Manager `oracul-env`
#      (temp file + mv, ubuntu 600, never printed; the VM SA is its only reader);
#   4. installs oracle-api.service, every committed oracle-api drop-in except the PARKED ones, and the
#      GCE-only infra/gce/oracle-api.service.d/zz-gce-adc.conf, then daemon-reload;
#   5. with --start: (re)starts oracle-api WITHOUT enabling it, waits for /health, and checks that
#      GOOGLE_APPLICATION_CREDENTIALS is absent from the service's processes.
#
# What it never touches. Each of these runs on exactly one box, and until the cutover that box is EC2:
#   - truthmachine.service: the batch loop pushes to main, and two loops overwrite each other;
#   - the sidecar timers (metaculus-sync, polymarket-paper, manifold-paper);
#   - the oracle-series cron;
#   - nginx and certbot;
#   - `systemctl enable`.
# Before the cutover, never run infra/deploy_oracle.sh on this box except with --probe-only. Its
# sidecar step runs `systemctl enable --now` on the timers.
#
# Usage, from a workstation. The script is read from stdin, so an unmerged branch can be rehearsed:
#   gcloud compute ssh oracul --project daatan --zone europe-west3-a --tunnel-through-iap \
#     --command 'sudo bash -s -- --ref <branch|sha> --start' < infra/gce_bootstrap.sh
# Then, on the box:
#   sudo -u ubuntu bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh --probe-only
#   sudo systemctl stop oracle-api     # back to standby
set -euo pipefail

PROJECT="${GCE_PROJECT:-daatan}"
SECRET="${GCE_ENV_SECRET:-oracul-env}"
EXPECT_VM="${GCE_EXPECT_VM:-oracul}"
API_DIR=/home/ubuntu/oracle-api
ENV_FILE=/home/ubuntu/truthmachine/.env
UNIT_DIR=/etc/systemd/system
DROPIN_DIR="$UNIT_DIR/oracle-api.service.d"
HEALTH_URL=http://127.0.0.1:8001/health
UV=/home/ubuntu/.local/bin/uv
AS_UBUNTU=(sudo -u ubuntu HOME=/home/ubuntu)
# These drop-ins are committed but deliberately not installed. See the "systemd drop-ins" table in
# docs/ORACLE_DEPLOY.md.
#   jev-shadow-enabled.conf: parked since 2026-11-23 (Mark's call, cost).
# relevance-cache.conf (retro#1099) left this list after the platform#72 cutover: Mark's call
# 2026-12-05 was to turn it on, on the GCE VM only. Its rollback rule is in the file; a rollback puts
# it back here.
#   jev-alt-enabled.conf (retro#1188): ran on the VM from 2026-12-09 07:49 UTC until the switch to
#   gemini-decision, whose shadow it was; parked since, as its default alternative is now live.
#   gatekeeper-shadow-vertex.conf (Daatan/platform#69): ran from 2026-12-04 10:21 UTC until
#   2026-12-13 19:12 UTC, when /forecast's live gate moved to the model it shadowed
#   (gatekeeper-vertex-forecast.conf). Installed again it would compare the live model with itself
#   and store third-party article text for nothing.
# Keep this list equal to the live VM's not-installed set.
PARKED=(jev-shadow-enabled.conf jev-alt-enabled.conf gatekeeper-shadow-vertex.conf)

# `bash -s` reads this script from stdin, and so could any child that reads stdin, eating the rest of
# it. Everything therefore runs inside main(), which bash parses whole before running any of it.
main() {
REF=origin/main
START=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref) REF="${2:?--ref needs a value}"; shift 2 ;;
    --start) START=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

log() { echo "[gce_bootstrap $(date -u '+%H:%M:%S')] $*"; }
die() { log "FAIL: $*"; exit 1; }

# ── 1. Where am I ────────────────────────────────────────────────────────────
[[ $EUID -eq 0 ]] || die "run as root"
vm=$(curl -s -m 3 -H 'Metadata-Flavor: Google' \
       http://metadata.google.internal/computeMetadata/v1/instance/name 2>/dev/null || true)
[[ "$vm" == "$EXPECT_VM" ]] \
  || die "not the GCE VM '$EXPECT_VM' (metadata: '${vm:-no answer}'); this script must never run on the EC2 box"
if [[ ! "$REF" =~ ^[A-Za-z0-9._/-]+$ || "$REF" == -* || "$REF" == *..* ]]; then
  die "ref must be a branch, tag or commit SHA ([A-Za-z0-9._/-], no leading '-', no '..')"
fi
[[ -d "$API_DIR/.git" ]] || die "$API_DIR is not a git checkout; see docs/ORACLE_DEPLOY.md, \"GCE standby\""
for unit in truthmachine.service metaculus-sync.timer polymarket-paper.timer manifold-paper.timer; do
  if systemctl is-active --quiet "$unit" 2>/dev/null; then
    log "WARN: $unit is active on this box; this script does not manage it"
  fi
done

# ── 2. Checkout + venv ───────────────────────────────────────────────────────
# Everything under the checkout belongs to ubuntu (retro#1110: one root-owned file breaks uv sync).
foreign=$( { find "$API_DIR" -xdev ! -user ubuntu 2>/dev/null || true; } | wc -l)
if [[ "$foreign" -gt 0 ]]; then
  log "ownership: $foreign entries under $API_DIR not owned by ubuntu; chown -R"
  chown -R ubuntu:ubuntu "$API_DIR"
fi
cd "$API_DIR"
"${AS_UBUNTU[@]}" git fetch --quiet origin "${REF#origin/}" || die "git fetch origin ${REF#origin/}"
"${AS_UBUNTU[@]}" git reset --hard --quiet FETCH_HEAD
log "checkout at $("${AS_UBUNTU[@]}" git rev-parse --short HEAD) ($REF): $("${AS_UBUNTU[@]}" git log -1 --pretty=%s)"
cd "$API_DIR/api"
"${AS_UBUNTU[@]}" "$UV" sync --frozen --quiet || die "uv sync --frozen"
"${AS_UBUNTU[@]}" "$UV" pip check --python "$API_DIR/api/.venv/bin/python" >/dev/null || die "uv pip check"
log "venv synced and consistent"

# ── 3. .env from Secret Manager ──────────────────────────────────────────────
# Byte for byte: no re-quoting, no edits. The value never reaches stdout or a command line.
umask 077
tmp=$(mktemp "${ENV_FILE}.new.XXXXXX")
trap 'rm -f "$tmp"' EXIT
gcloud secrets versions access latest --secret "$SECRET" --project "$PROJECT" > "$tmp" \
  || die "could not read Secret Manager '$SECRET' in '$PROJECT' (the VM SA needs secretAccessor on it)"
[[ -s "$tmp" ]] || die "'$SECRET' is empty"
grep -qE '^ORACLE_API_KEY=' "$tmp" || die "'$SECRET' has no ORACLE_API_KEY line; is it the Oracul's dotenv bundle?"
chown ubuntu:ubuntu "$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$ENV_FILE"
trap - EXIT
log "wrote $ENV_FILE from $SECRET: $(wc -c < "$ENV_FILE") bytes, $(grep -cE '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE") keys"

# ── 4. Unit + drop-ins ───────────────────────────────────────────────────────
is_parked() { local p; for p in "${PARKED[@]}"; do [[ "$1" == "$p" ]] && return 0; done; return 1; }
install -m 644 "$API_DIR/infra/oracle-api.service" "$UNIT_DIR/oracle-api.service"
install -d -m 755 "$DROPIN_DIR"
n=0
for f in "$API_DIR"/infra/oracle-api.service.d/*.conf; do
  name=${f##*/}
  if is_parked "$name"; then
    [[ -e "$DROPIN_DIR/$name" ]] && log "WARN: parked drop-in $name is installed here; left alone"
    continue
  fi
  install -m 644 "$f" "$DROPIN_DIR/$name"
  n=$((n + 1))
done
install -m 644 "$API_DIR/infra/gce/oracle-api.service.d/zz-gce-adc.conf" "$DROPIN_DIR/zz-gce-adc.conf"
for f in "$DROPIN_DIR"/*.conf; do
  name=${f##*/}
  [[ "$name" == zz-gce-adc.conf || -e "$API_DIR/infra/oracle-api.service.d/$name" ]] \
    || log "WARN: $name is installed but not committed; left alone"
done
systemctl daemon-reload
log "installed oracle-api.service, $n committed drop-ins and zz-gce-adc.conf (parked: ${PARKED[*]}); not enabled"

[[ $START -eq 1 ]] || { log "done (standby; --start to run it)"; exit 0; }

# ── 5. Start + check ─────────────────────────────────────────────────────────
systemctl restart oracle-api
ok=0
for _ in $(seq 1 60); do
  if curl -fs -o /dev/null -m 2 "$HEALTH_URL" 2>/dev/null; then ok=1; break; fi
  sleep 2
done
[[ $ok -eq 1 ]] || die "/health not 200 after 120 s; see /home/ubuntu/truthmachine/oracle_log.txt"
log "/health 200"
main=$(systemctl show -p MainPID --value oracle-api)
pids="$main $(pgrep -P "$main" || true) $(pgrep -f 'forecast_api.main:app' || true)"
rss=0
for pid in $(tr ' ' '\n' <<<"$pids" | sort -un); do
  [[ -r /proc/$pid/environ ]] || continue
  if tr '\0' '\n' < "/proc/$pid/environ" | grep -q '^GOOGLE_APPLICATION_CREDENTIALS='; then
    die "GOOGLE_APPLICATION_CREDENTIALS is set in pid $pid: zz-gce-adc.conf did not take effect"
  fi
  rss=$((rss + $(awk '/^VmRSS:/ {print $2}' "/proc/$pid/status")))
done
log "GOOGLE_APPLICATION_CREDENTIALS absent from every oracle-api process (ADC = the VM's own SA)"
log "oracle-api RSS: $((rss / 1024)) MB in total; box: $(free -m | awk '/^Mem:/ {print $3 " MB used of " $2}')"
log "running, NOT enabled. Next: sudo -u ubuntu bash $API_DIR/infra/deploy_oracle.sh --probe-only; then sudo systemctl stop oracle-api"
}

main "$@" < /dev/null
