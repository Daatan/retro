#!/bin/bash
# Guards for infra/gce_cutover.sh (Daatan/platform#72). Its phases run only as root on the GCE VM,
# so no test here runs one. These checks pin the interlocks (only `activate` makes the box live,
# only `batch` starts the loop, and only with the marker), the no-secrets rule, and the helpers
# that decide what `restore` moves aside, which are run on a scratch git repo.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SCRIPT="$ROOT/infra/gce_cutover.sh"
TM_DROPIN="$ROOT/infra/gce/truthmachine.service.d/zz-gce-adc.conf"
fail=0
pass() { echo "ok   $*"; }
bad() { echo "FAIL $*"; fail=1; }

# The body of one phase function, comments dropped.
body() { awk -v f="phase_$1() {" '$0 == f {on=1; next} on && /^}/ {exit} on' "$SCRIPT" | grep -v -E '^\s*#'; }
code=$(grep -v -E '^\s*#' "$SCRIPT")

# 1. Only `batch` installs or starts the batch loop, a sidecar timer or the cron.
for p in check certs web restore activate; do
  if body "$p" | grep -q -E 'systemctl\s+(enable|start|restart|reload-or-restart)\s+(--quiet\s+)?truthmachine|install_[a-z_]+(timer|cron)\.sh|crontab|install_batch_unit|truthmachine\.service'; then
    bad "phase $p installs or starts truthmachine, a timer or the cron"
  else pass "phase $p installs and starts no batch loop, timer or cron"; fi
done
callers=$(grep -v -E '^\s*#' "$SCRIPT" | { grep -c 'install_batch_unit$' || true; })
bline=$(body batch | { grep -n -E '^\s*install_batch_unit$' || true; } | cut -d: -f1)
mline=$(body batch | { grep -n -F '[[ -e $MARKER ]] || die' || true; } | cut -d: -f1)
if [[ $callers -eq 1 && -n "$bline" && -n "$mline" && $mline -lt $bline ]]; then
  pass "the batch unit is installed only from batch, after its marker check"
else bad "install_batch_unit called $callers times, or not after batch's marker check"; fi
if grep -q -E 'UNIT_DIR/truthmachine\.service' <<<"$(awk '/^install_batch_unit\(\) \{/{on=1} on; on && /^}/{exit}' "$SCRIPT")"; then
  pass "truthmachine.service is written only by install_batch_unit"
else bad "install_batch_unit does not write truthmachine.service"; fi
if [[ $(grep -v -E '^\s*#' "$SCRIPT" | grep -c 'UNIT_DIR/truthmachine\.service"') -eq 1 ]]; then
  pass "and nowhere else"
else bad "truthmachine.service is written outside install_batch_unit"; fi

# 1b. HTTP-01 renewal only once the names resolve here.
cbody=$(body certs)
if awk '/certbot reconfigure/{exit} {print}' <<<"$cbody" | grep -q -F '[[ "$got" == "$ip" ]] || die'; then
  pass "certs --webroot checks DNS before reconfiguring"
else bad "certs --webroot reconfigures without checking DNS"; fi
if body batch | grep -q -E 'systemctl\s+restart\s+truthmachine' && body batch | grep -q 'install_oracle_series_cron.sh'; then
  pass "batch starts the loop and installs the cron"
else bad "batch does not start the loop or install the cron"; fi

# 1b. Bugs the window's first real `batch` run hit (platform#72, W7).
# restore checks S3, so both restore scripts must be told to read S3 too (retro#1264)
if [[ $(grep -c -E 'SNAPSHOT_STORE_URL="s3://\$BUCKET" bash "\$API_DIR/infra/restore_(atlas|state)\.sh"' <<<"$code") -eq 2 ]]; then
  pass "restore reads both archives from the S3 bucket it checked"
else bad "a restore script is called without SNAPSHOT_STORE_URL=s3://\$BUCKET"; fi
if grep -v -E '^\s*#' "$SCRIPT" | grep -q -E -- '--body\s+/dev/null'; then bad "an aws upload uses --body /dev/null (aws-cli v2 rejects it)"
else pass "no aws upload reads its body from /dev/null"; fi
if awk '/^main\(\) \{/{on=1} on' "$SCRIPT" | grep -q -E '^\s*cd /( |$)'; then pass "main() leaves the caller's working directory"
else bad "main() runs in the caller's working directory (as_ubuntu cannot read an IAP user's home)"; fi

# 2. `batch` checks the marker before anything else.
first=$(body batch | grep -v -E '^\s*$' | head -n1)
if [[ "$first" == *'[[ -e $MARKER ]] || die'* ]]; then pass "batch refuses without the marker, first thing"
else bad "batch's first line is not the marker check: $first"; fi

# 3. Only `activate` creates the marker, and nothing removes it.
creators=$(for p in check certs install restore activate batch; do
             if body "$p" | grep -q -E 'touch\s+"\$MARKER"'; then echo "$p"; fi; done)
if [[ "$creators" == "activate" ]]; then pass "only activate creates the marker"
else bad "marker created by: ${creators:-nothing}"; fi
if grep -q -E 'rm\s.*MARKER|rm\s.*/etc/oracul' <<<"$code"; then bad "the script removes the marker"
else pass "the marker is never removed"; fi

# 4. `restore` refuses on a live box and while the API writes, before it changes anything.
rbody=$(body restore)
pre=$(awk '/act |sync_tree|aside_untracked/{exit} {print}' <<<"$rbody")
if grep -q 'MARKER ]] && die' <<<"$pre" && grep -q 'is-active --quiet oracle-api && die' <<<"$pre" \
   && grep -q 'kep -ge \$AFTER_EPOCH' <<<"$pre" && grep -q 'lep -ge \$AFTER_EPOCH' <<<"$pre" \
   && grep -q 'xep -ge \$AFTER_EPOCH' <<<"$pre"; then
  pass "restore checks the marker, oracle-api and all three objects' freshness before any change"
else bad "restore changes something before its refusals"; fi

# 5. No secret handling: the push credential and .env are set up elsewhere.
if grep -q -E 'gcloud\s+secrets|secretsmanager|ssm\s+get-parameter|>\s*"?\$TM/\.env|ORACLE_API_KEY=' <<<"$code"; then
  bad "the script reads or writes a secret"
else pass "no secret is read or written"; fi
if grep -q -E 'git\s+.*(remote\s+set-url|credential)' <<<"$code"; then bad "the script edits the git credential"
else pass "the git credential is not touched"; fi

# 6. The batch lane's GCE drop-in is GCE-only and unsets the WIF path.
if [[ -f "$TM_DROPIN" && ! -e "$ROOT/infra/truthmachine.service.d/zz-gce-adc.conf" ]]; then
  pass "truthmachine zz-gce-adc.conf is GCE-only"
else bad "truthmachine zz-gce-adc.conf missing, or also in infra/truthmachine.service.d/"; fi
if grep -q -x 'UnsetEnvironment=GOOGLE_APPLICATION_CREDENTIALS' "$TM_DROPIN"; then
  pass "it unsets GOOGLE_APPLICATION_CREDENTIALS"
else bad "it does not unset GOOGLE_APPLICATION_CREDENTIALS"; fi

# 7. Helpers, sourced without running a phase.
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
(
  set +e
  # shellcheck source=../gce_cutover.sh
  GCE_CUTOVER_LIB=1 source "$SCRIPT"
  AS_UBUNTU=()
  ok() { echo "ok   $*"; }
  no() { echo "FAIL $*"; }

  [[ "$(state_key_epoch state-2026-12-05T12-30-00Z.tgz)" == "$(date -u -d 2026-12-05T12:30:00Z +%s)" ]] \
    && ok "state key time parsed" || no "state key time"
  [[ -z "$(state_key_epoch latest.tgz)" && -z "$(state_key_epoch state-2026-12-05.tgz)" ]] \
    && ok "other key names give no time" || no "junk key parsed"

  tree="$T/tm"; mkdir -p "$tree/data/events" "$tree/data/atlas" "$tree/data/extraction_memo"
  git -C "$tree" init -q && git -C "$tree" config user.email t@t && git -C "$tree" config user.name t
  echo '{}' > "$tree/data/events/A1.json"; echo '{}' > "$tree/data/leaderboard.json"
  echo 'data/atlas/' > "$tree/.gitignore"
  git -C "$tree" add -A && git -C "$tree" commit -q -m init
  echo x > "$tree/data/atlas/entry_1.json"          # ignored
  echo x > "$tree/data/extraction_memo/cache.db"    # untracked dir
  echo 7 > "$tree/data/ingest_offset"               # untracked file
  echo x > "$tree/data/.settlement_pin_ledger_dedup_cache"  # dotfile
  echo new > "$tree/data/events/B2.json"            # untracked file in a tracked dir: stays

  DRY=1 aside_untracked "$tree" "$T/aside" >/dev/null
  [[ ! -e "$T/aside" && -e "$tree/data/ingest_offset" ]] && ok "dry-run moves nothing" || no "dry-run moved something"
  DRY=0 aside_untracked "$tree" "$T/aside" >/dev/null
  for n in atlas extraction_memo ingest_offset .settlement_pin_ledger_dedup_cache; do
    [[ -e "$T/aside/data/$n" && ! -e "$tree/data/$n" ]] && ok "moved aside: $n" || no "not moved: $n"
  done
  for n in events leaderboard.json events/B2.json; do
    [[ -e "$tree/data/$n" ]] && ok "kept: $n" || no "moved a tracked entry: $n"
  done

  # push_ok from a tree behind the remote's branch (the usual state on the VM): must pass on a
  # writable remote. A scratch bare repo stands in for GitHub.
  br=main
  git init -q --bare "$T/remote.git"
  git clone -q "$T/remote.git" "$T/a" 2>/dev/null
  git -C "$T/a" config user.email t@t && git -C "$T/a" config user.name t
  git -C "$T/a" commit -q --allow-empty -m one && git -C "$T/a" push -q origin "HEAD:refs/heads/$br"
  git clone -q -b "$br" "$T/remote.git" "$T/stale"
  git -C "$T/a" commit -q --allow-empty -m two && git -C "$T/a" push -q origin "HEAD:refs/heads/$br"
  TM="$T/stale"
  push_ok >/dev/null && ok "push_ok passes from a tree behind the remote" || no "push_ok fails from a tree behind the remote"
  # An unreachable remote with a credential in its URL: fails, and the log hides the credential.
  git -C "$T/stale" remote set-url origin "https://u:s3cr3t-tok@127.0.0.1:9/x.git"
  out=$(push_ok 2>&1); rc=$?
  [[ $rc -ne 0 ]] && ok "push_ok fails on an unreachable remote" || no "push_ok passed on an unreachable remote"
  [[ "$out" != *s3cr3t-tok* && "$out" == *"git: "* ]] && ok "push_ok logs git's error without the URL credential" || no "credential leaked or no error: $out"

  # The certbot deploy hook lands executable, byte-identical to the committed file.
  API_DIR="$ROOT"; RENEW_HOOK="$T/le/renewal-hooks/deploy/reload-nginx.sh"
  DRY=1 install_renew_hook >/dev/null
  [[ ! -e "$RENEW_HOOK" ]] && ok "install_renew_hook: dry-run writes nothing" || no "install_renew_hook wrote under --dry-run"
  DRY=0 install_renew_hook >/dev/null
  [[ -x "$RENEW_HOOK" ]] && cmp -s "$RENEW_HOOK" "$ROOT/infra/gce/certbot-deploy-reload-nginx.sh" \
    && ok "install_renew_hook installs the hook executable and unchanged" || no "hook not installed, or not executable"

  DRY=1; out=$(act false 2>&1) && [[ "$out" == *"would run: false"* ]] && ok "act logs under --dry-run" || no "act dry-run"
  DRY=0; (act false >/dev/null 2>&1); [[ $? -eq 1 ]] && ok "act stops on a failure" || no "act did not stop"
) | tee "$T/lib.out"
grep -q '^FAIL' "$T/lib.out" && fail=1

# 7b. The certbot deploy hook (platform#72, after W9). certonly has no installer, so nothing else
# reloads nginx after a renewal. Run with stub systemctl/nginx that record their calls.
HOOK="$ROOT/infra/gce/certbot-deploy-reload-nginx.sh"
if [[ "$(body certs | grep -v -E '^\s*$' | sed -n 2p)" =~ ^[[:space:]]*install_renew_hook$ ]]; then
  pass "both forms of certs install the hook, first thing"
else bad "phase certs does not start with install_renew_hook"; fi
hook_run() {  # <nginx active: 0|3> <nginx -t rc>; prints the calls, returns the hook's rc
  local d="$T/stub$1$2" rc
  mkdir -p "$d"
  printf '#!/bin/sh\necho "systemctl $*" >> "%s/calls"\n[ "$1" = is-active ] && exit %s\nexit 0\n' "$d" "$1" > "$d/systemctl"
  printf '#!/bin/sh\necho "nginx $*" >> "%s/calls"\nexit %s\n' "$d" "$2" > "$d/nginx"
  chmod +x "$d/systemctl" "$d/nginx"
  set +e; PATH="$d:$PATH" RENEWED_LINEAGE=/etc/letsencrypt/live/oracle.daatan.com sh "$HOOK" >/dev/null 2>&1; rc=$?; set -e
  cat "$d/calls"; return $rc
}
set +e; calls=$(hook_run 0 0); rc=$?; set -e
if [[ $rc -eq 0 && "$calls" == *"nginx -t -q"* && "$calls" == *"systemctl reload nginx"* ]]; then
  pass "hook: nginx running -> config test, then reload"
else bad "hook with nginx running: rc=$rc calls=$calls"; fi
set +e; calls=$(hook_run 3 0); rc=$?; set -e
if [[ $rc -eq 0 && "$calls" != *reload* && "$calls" != *"nginx -t"* ]]; then
  pass "hook: nginx not running -> no reload, exit 0 (safe on a standby)"
else bad "hook with nginx stopped: rc=$rc calls=$calls"; fi
set +e; calls=$(hook_run 0 1); rc=$?; set -e
if [[ $rc -ne 0 && "$calls" != *"systemctl reload"* ]]; then
  pass "hook: a failed config test -> no reload, non-zero exit"
else bad "hook with a bad config: rc=$rc calls=$calls"; fi

# 8. Refusals that need no root: argument checks come first and exit 2.
expect() {  # <rc> <what> <args...>
  local want=$1 what=$2 rc out; shift 2
  set +e; out=$(bash "$SCRIPT" "$@" 2>&1); rc=$?; set -e
  if [[ $rc -eq $want ]]; then pass "$what -> exit $want"; else bad "$what -> exit $rc: $out"; fi
}
expect 2 "no phase"
expect 2 "unknown phase" bogus
expect 2 "unknown argument" check --bogus
expect 2 "restore without --after" restore
expect 2 "restore with a non-ISO --after" restore --after yesterday
expect 2 "activate without --yes-cut-over" activate
expect 2 "the retired install phase" install
expect 2 "--webroot outside certs" web --webroot
if [[ $EUID -ne 0 ]]; then
  set +e; out=$(bash "$SCRIPT" check 2>&1); rc=$?; set -e
  if [[ $rc -eq 1 && "$out" == *"run as root"* ]]; then pass "non-root -> refused"
  else bad "non-root -> exit $rc: $out"; fi
fi

exit $fail
