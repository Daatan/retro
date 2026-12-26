#!/bin/bash
# Guards for infra/gce_cutover.sh (Daatan/platform#72). Its phases run only as root on the GCE VM,
# so no test here runs a phase as it would there. These checks pin the interlocks (only `activate`
# makes the box live, only `batch` starts the loop, and only with the marker), the no-secrets rule,
# and the helpers that decide what `restore` moves aside, which are run on a scratch git repo.
# Section 7c runs `check`, `restore --dry-run` and the snapshot-store helpers against fake
# gcloud/aws CLIs (retro#1264).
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

# 1b. certbot runs only once the names resolve here.
cbody=$(body certs)
if awk '/certbot certonly/{exit} {print}' <<<"$cbody" | grep -q -F '[[ "$got" == "$ip" ]] || die'; then
  pass "certs checks DNS before certbot"
else bad "certs runs certbot without checking DNS"; fi
if body batch | grep -q -E 'systemctl\s+restart\s+truthmachine' && body batch | grep -q 'install_oracle_series_cron.sh'; then
  pass "batch starts the loop and installs the cron"
else bad "batch does not start the loop or install the cron"; fi

# 1b. Bugs the window's first real `batch` run hit (platform#72, W7), and the snapshot store.
# restore's checks read the store use_store resolved, and sudo drops the caller's environment, so
# both restore scripts must be handed that same store explicitly (retro#1264).
if [[ $(grep -c -E 'SNAPSHOT_STORE_URL="\$SNAPSHOT_STORE_URL" bash "\$API_DIR/infra/restore_(atlas|state)\.sh"' <<<"$code") -eq 2 ]]; then
  pass "restore reads both archives from the store it checked"
else bad "a restore script is called without SNAPSHOT_STORE_URL=\$SNAPSHOT_STORE_URL"; fi
# The store's CLI is named only in infra/snapshot_store.sh: no aws or gcloud call here.
if grep -q -E '(^|[^[:alnum:]_.-])(aws|gcloud)([[:space:]]|$)' <<<"$code"; then
  bad "the script calls aws or gcloud itself: $(grep -E '(^|[^[:alnum:]_.-])(aws|gcloud)([[:space:]]|$)' <<<"$code" | head -n1)"
else pass "no direct aws or gcloud call: every snapshot step goes through snapshot_store.sh"; fi
if awk '/^main\(\) \{/{on=1} on' "$SCRIPT" | grep -q -E '^\s*case "\$phase" in check\|restore\|batch\) use_store ;; esac$'; then
  pass "check, restore and batch resolve the store once, in main()"
else bad "main() does not call use_store for check, restore and batch"; fi
bbody=$(body batch)
pl=$(grep -n -F 'push_ok || die' <<<"$bbody" | cut -d: -f1)
wl=$(grep -n -F 'store_write_ok || die' <<<"$bbody" | cut -d: -f1)
il=$(grep -n -E '^\s*install_batch_unit$' <<<"$bbody" | cut -d: -f1)
if [[ -n "$pl" && -n "$wl" && -n "$il" && $pl -lt $wl && $wl -lt $il ]]; then
  pass "batch probes a store write after push access and before installing the loop"
else bad "batch's store write probe is missing or out of place (push $pl, probe $wl, install $il)"; fi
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
  pass "certs installs the hook, first thing"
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

# 7c. The snapshot store (retro#1264). check, restore and batch's write probe call
# infra/snapshot_store.sh's functions as ubuntu, against the one store use_store resolved. Fake
# gcloud, aws and systemctl map gs:// and s3:// to local dirs. AS_UBUNTU is `env -i`, which drops
# the caller's environment the way sudo does, so a store call that is not handed its URL fails here.
# The real gcloud on a workstation may reach the prod bucket: the section stops unless the fakes
# come first on PATH, and every URL below is a fake one.
F="$T/fake"
mkdir -p "$F/bin"
cat > "$F/bin/gcloud" <<'EOF'
#!/bin/bash
# fake `gcloud storage`: cp (to and from "-" too), ls <pattern>, objects describe, rm. gs://ro refuses writes.
echo "gcloud $*" >> "$FAKE_ROOT/calls"
fmt=; args=()
for a in "$@"; do case "$a" in --no-user-output-enabled) ;; --format=*) fmt=${a#--format=} ;; *) args+=("$a") ;; esac; done
p() { echo "$FAKE_ROOT/gs/${1#gs://}"; }
[[ ${args[0]} == storage ]] || exit 2
case "${args[1]}" in
  cp) src=${args[2]} dst=${args[3]}
      if [[ $dst == gs://* ]]; then
        [[ $dst == gs://ro/* ]] && { echo "ERROR: (gcloud.storage.cp) HTTPError 403: vm-oracul does not have storage.objects.create access" >&2; exit 1; }
        d=$(p "$dst"); mkdir -p "$(dirname "$d")"; cat "$src" > "$d"
      else
        s=$(p "$src"); [[ -e $s ]] || { echo "ERROR: $src not found: 404." >&2; exit 1; }
        if [[ $dst == - ]]; then cat "$s"; else cp "$s" "$dst"; fi
        # what the real CLI does when the streamed bytes fail its hash check: all data out, then rc 1
        if [[ -n ${FAKE_BAD_HASH:-} ]]; then echo "ERROR: (gcloud.storage.cp) Source hash does not match destination hash" >&2; exit 1; fi
      fi ;;
  ls) rc=1; for f in $(p "${args[2]}"); do [[ -e $f ]] && { echo "gs://${f#"$FAKE_ROOT"/gs/}"; rc=0; }; done; exit $rc ;;
  objects) f=$(p "${args[3]}"); [[ -e $f ]] || { echo "ERROR: ${args[3]} not found: 404." >&2; exit 1; }
      [[ -n ${FAKE_DESCRIBE_EMPTY:-} ]] && exit 0
      t=$(date -u -r "$f" '+%Y-%m-%dT%H:%M:%S+0000')   # the real CLI's format (gcloud 596)
      if [[ $fmt == 'value(update_time)' ]]; then echo "$t"; else printf 'creation_time: %s\nupdate_time: %s\n' "$t" "$t"; fi ;;
  rm) f=$(p "${args[2]}"); [[ -e $f ]] || exit 1; rm -f "$f" ;;
  *) exit 2 ;;
esac
EOF
cat > "$F/bin/aws" <<'EOF'
#!/bin/bash
# fake aws: s3 cp (to and from "-" too), s3 ls, s3 rm, s3api head-object --query LastModified.
echo "aws $*" >> "$FAKE_ROOT/calls"
args=(); skip=
for a in "$@"; do
  if [[ -n $skip ]]; then skip=; continue; fi
  case "$a" in --region) skip=1 ;; --only-show-errors) ;; *) args+=("$a") ;; esac
done
p() { echo "$FAKE_ROOT/s3/${1#s3://}"; }
case "${args[0]} ${args[1]}" in
  "s3 cp") src=${args[2]} dst=${args[3]}
      if [[ $dst == s3://* ]]; then d=$(p "$dst"); mkdir -p "$(dirname "$d")"; cat "$src" > "$d"
      else s=$(p "$src"); [[ -e $s ]] || exit 1; if [[ $dst == - ]]; then cat "$s"; else cp "$s" "$dst"; fi; fi ;;
  "s3 ls") pre=$(p "${args[2]}"); d=$(dirname "$pre"); b=$(basename "$pre"); [[ -d $d ]] || exit 1
      for f in "$d"/"$b"*; do [[ -e $f ]] && echo "2026-12-01 00:00:00 1 $(basename "$f")"; done ;;
  "s3 rm") f=$(p "${args[2]}"); [[ -e $f ]] || exit 1; rm -f "$f" ;;
  "s3api head-object") set -- "${args[@]:2}"; b= k= q=
      while [[ $# -gt 0 ]]; do case $1 in --bucket) b=$2; shift 2 ;; --key) k=$2; shift 2 ;; --query) q=$2; shift 2 ;; *) shift ;; esac; done
      f="$FAKE_ROOT/s3/$b/$k"
      [[ -e $f ]] || { echo "An error occurred (404) when calling the HeadObject operation: Not Found" >&2; exit 254; }
      [[ $q == LastModified ]] && date -u -r "$f" '+%Y-%m-%dT%H:%M:%S+00:00' ;;
  *) exit 2 ;;
esac
EOF
printf '#!/bin/sh\ncase "$1" in is-active) [ "$2" = --quiet ] || echo inactive; exit 3 ;; is-enabled) echo disabled; exit 1 ;; esac\nexit 0\n' > "$F/bin/systemctl"
chmod +x "$F/bin/gcloud" "$F/bin/aws" "$F/bin/systemctl"

# Fixtures: two state archives, a per-cycle atlas archive (not a state key), latest.tgz and the
# one-off extra, with the store times set by mtime.
mkdir -p "$F/src/state/data/polymarket_paper" "$F/src/state/data/settlement_verdict_cache" \
         "$F/src/state/oracle-series" "$F/src/atlas/atlas/c1" "$F/src/atlas/vault2/extractions" \
         "$F/src/extra/raw_ingest" "$F/src/extra/v2_playground_jobs" "$F/gs/g/snapshots" "$F/gs/g/cutover"
echo t > "$F/src/state/data/polymarket_paper/trades.jsonl"
echo n > "$F/src/state/oracle-series/nodes.jsonl"
echo '{}' > "$F/src/atlas/atlas/c1/entry_1.json"; echo '{}' > "$F/src/atlas/vault2/extractions/x.json"
echo theirs > "$F/src/extra/raw_ingest/a.json"; echo j > "$F/src/extra/v2_playground_jobs/j.json"
tar -czf "$F/gs/g/snapshots/state-2026-12-20T20-42-26Z.tgz" -C "$F/src/state" data oracle-series
tar -czf "$F/gs/g/snapshots/state-2026-12-21T08-47-16Z.tgz" -C "$F/src/state" data oracle-series
tar -czf "$F/gs/g/snapshots/2026-12-21T09-30-00Z.tgz" -C "$F/src/atlas" atlas vault2
cp "$F/gs/g/snapshots/2026-12-21T09-30-00Z.tgz" "$F/gs/g/latest.tgz"
tar -czf "$F/gs/g/cutover/extra.tgz" -C "$F/src/extra" raw_ingest v2_playground_jobs
touch -d 2026-12-21T08:47:13Z "$F/gs/g/latest.tgz"
touch -d 2026-12-21T09:00:00Z "$F/gs/g/cutover/extra.tgz"
mkdir -p "$F/s3/b/snapshots"
cp "$F/gs/g/latest.tgz" "$F/s3/b/latest.tgz"; touch -d 2026-12-01T10:00:00Z "$F/s3/b/latest.tgz"
cp "$F/gs/g/snapshots/state-2026-12-20T20-42-26Z.tgz" "$F/s3/b/snapshots/state-2026-12-01T10-00-00Z.tgz"
git init -q "$F/tm"
(
  set +e
  export FAKE_ROOT="$F" PATH="$F/bin:$PATH"
  unset SNAPSHOT_STORE_URL ATLAS_SNAPSHOT_BUCKET
  # shellcheck source=../gce_cutover.sh
  GCE_CUTOVER_LIB=1 source "$SCRIPT"
  ok() { echo "ok   $*"; }
  no() { echo "FAIL $*"; }
  if [[ "$(command -v gcloud)" != "$F/bin/gcloud" || "$(command -v aws)" != "$F/bin/aws" ]]; then
    no "the fake gcloud/aws are not first on PATH; store tests not run"; exit 1
  fi
  API_DIR="$ROOT"; STORE_LIB="$ROOT/infra/snapshot_store.sh"
  AS_UBUNTU=(env -i "PATH=$PATH" "FAKE_ROOT=$F")
  TM="$F/tm"; SERIES_DIR="$F/series"; MARKER="$F/no-marker"; RENEW_HOOK="$F/no-hook"

  # Which store: the default, the old setting, a malformed URL.
  [[ "$(unset SNAPSHOT_STORE_URL ATLAS_SNAPSHOT_BUCKET; use_store >/dev/null; echo "$SNAPSHOT_STORE_URL")" == gs://oracul-atlas-snapshots-654644841675 ]] \
    && ok "use_store: GCS by default" || no "use_store default"
  [[ "$(unset SNAPSHOT_STORE_URL; ATLAS_SNAPSHOT_BUCKET=b; use_store >/dev/null; echo "$SNAPSHOT_STORE_URL")" == s3://b ]] \
    && ok "use_store: ATLAS_SNAPSHOT_BUCKET still means s3://<bucket>" || no "use_store ATLAS_SNAPSHOT_BUCKET"
  (SNAPSHOT_STORE_URL=ftp://x; use_store >/dev/null 2>&1); [[ $? -eq 2 ]] \
    && ok "use_store: a malformed URL exits 2" || no "use_store accepted ftp://"

  SNAPSHOT_STORE_URL=gs://g
  out=$(use_store); [[ "$out" == *"snapshot store: gs://g" ]] && ok "use_store logs the store" || no "use_store log: $out"
  [[ "$(newest_state_key)" == state-2026-12-21T08-47-16Z.tgz ]] \
    && ok "newest_state_key: the newest state-*.tgz, other snapshots ignored" || no "newest_state_key: $(newest_state_key)"
  [[ "$(key_epoch latest.tgz)" == "$(date -u -d 2026-12-21T08:47:13Z +%s)" ]] \
    && ok "key_epoch: the object's write time" || no "key_epoch latest.tgz: $(key_epoch latest.tgz)"
  out=$(key_epoch nope.tgz 2>&1); rc=$?
  [[ $rc -ne 0 && -z "$out" ]] && ok "key_epoch: a missing object fails, printing nothing" || no "key_epoch missing: rc=$rc out=$out"
  out=$(AS_UBUNTU+=(FAKE_DESCRIBE_EMPTY=1); key_epoch latest.tgz 2>&1); rc=$?
  [[ $rc -ne 0 && -z "$out" ]] && ok "key_epoch: an empty answer fails (date -d '' would be today)" || no "key_epoch empty: rc=$rc out=$out"

  d="$F/restored"; mkdir -p "$d/raw_ingest"; echo mine > "$d/raw_ingest/a.json"
  restore_extra cutover/extra.tgz "$d"; rc=$?
  [[ $rc -eq 0 && -s "$d/v2_playground_jobs/j.json" && "$(cat "$d/raw_ingest/a.json")" == mine ]] \
    && ok "restore_extra: unpacks the archive and keeps files already there" || no "restore_extra: rc=$rc"
  restore_extra cutover/none.tgz "$d" 2>/dev/null; rc=$?
  [[ $rc -ne 0 ]] && ok "restore_extra: a failed download fails the call" || no "restore_extra passed on a missing key"
  mkdir -p "$F/restored-bad"
  (AS_UBUNTU+=(FAKE_BAD_HASH=1); restore_extra cutover/extra.tgz "$F/restored-bad" 2>/dev/null); rc=$?
  [[ $rc -ne 0 && -s "$F/restored-bad/v2_playground_jobs/j.json" ]] && ok "restore_extra: a download that fails after streaming everything fails the call (pipefail)" \
    || no "restore_extra passed although the download failed its hash check"

  : > "$F/calls"
  out=$(store_write_ok 2>&1); rc=$?
  [[ $rc -eq 0 && ! -e "$F/gs/g/snapshots/.gce-write-probe" ]] && grep -q 'storage cp .* gs://g/snapshots/.gce-write-probe' "$F/calls" \
    && grep -q 'storage rm .*gs://g/snapshots/.gce-write-probe' "$F/calls" \
    && ok "store_write_ok: writes the probe, deletes it, leaves nothing" || no "store_write_ok: rc=$rc out=$out"
  out=$(SNAPSHOT_STORE_URL=gs://ro; store_write_ok 2>&1); rc=$?
  [[ $rc -eq 1 && "$out" == *"cannot write gs://ro/snapshots/.gce-write-probe"*"403"* ]] \
    && ok "store_write_ok: a refused write fails with the CLI's error" || no "store_write_ok on gs://ro: rc=$rc out=$out"

  # The old store still works through the same helpers.
  (
    SNAPSHOT_STORE_URL=s3://b
    [[ "$(newest_state_key)" == state-2026-12-01T10-00-00Z.tgz && "$(key_epoch latest.tgz)" == "$(date -u -d 2026-12-01T10:00:00Z +%s)" ]] \
      && ok "s3: newest_state_key and key_epoch" || no "s3 reads: $(newest_state_key) $(key_epoch latest.tgz)"
    store_write_ok >/dev/null 2>&1 && [[ ! -e "$F/s3/b/snapshots/.gce-write-probe" ]] \
      && ok "s3: store_write_ok writes and deletes the probe" || no "s3 store_write_ok"
  )

  # check, the way main() calls it: use_store first. Not ready here (no certs, no push access).
  out=$( (use_store; phase_check) 2>&1 ); rc=$?
  [[ $rc -eq 1 && "$out" == *"newest state snapshot: state-2026-12-21T08-47-16Z.tgz"* \
     && "$out" == *"latest.tgz: 2026-12-21T08:47:13Z"* && "$out" == *"cutover/extra.tgz: 2026-12-21T09:00:00Z"* \
     && "$out" != *AWS* && "$out" != *"MISSING: readable"* ]] \
    && ok "check reports the store's snapshot times" || no "check: rc=$rc out=$out"

  # restore --dry-run: the freshness refusals, and the commands it would run.
  rs() {  # <after> [skip-extra]; runs phase_restore under --dry-run, prints its log
    AFTER=$1; AFTER_EPOCH=$(date -u -d "$1" +%s); SKIP_EXTRA=${2:-0}; DRY=1
    (use_store >/dev/null; phase_restore) 2>&1
  }
  out=$(rs 2026-12-21T08:00:00Z); rc=$?
  [[ $rc -eq 0 && "$out" == *"would run: as_ubuntu env WORKDIR=$TM DATA_DIR=$TM/data SNAPSHOT_STORE_URL=gs://g bash $ROOT/infra/restore_atlas.sh"* \
     && "$out" == *"SERIES_DIR=$SERIES_DIR SNAPSHOT_STORE_URL=gs://g bash $ROOT/infra/restore_state.sh"* \
     && "$out" == *"would run: restore_extra cutover/extra.tgz $TM/data"* ]] \
    && ok "restore --dry-run: both restore scripts and the extra from the store it checked" || no "restore dry-run: rc=$rc out=$out"
  [[ ! -e "$SERIES_DIR" && -z "$(ls "$TM/data" 2>/dev/null)" ]] && ok "restore --dry-run changes nothing" || no "restore --dry-run wrote"
  out=$(rs 2026-12-21T08:47:15Z); rc=$?
  [[ $rc -eq 1 && "$out" == *"latest.tgz ("*"is older than --after"* ]] && ok "restore refuses a stale latest.tgz" || no "stale latest: rc=$rc out=$out"
  out=$(rs 2026-12-21T09:30:00Z); rc=$?
  [[ $rc -eq 1 && "$out" == *"newest state snapshot state-2026-12-21T08-47-16Z.tgz is older than --after"* ]] \
    && ok "restore refuses a stale state snapshot" || no "stale state: rc=$rc out=$out"
  mv "$F/gs/g/cutover/extra.tgz" "$F/extra.tgz"
  out=$(rs 2026-12-21T08:00:00Z); rc=$?
  [[ $rc -eq 1 && "$out" == *"no gs://g/cutover/extra.tgz"*"--skip-extra"* ]] && ok "restore refuses without the extra" || no "no extra: rc=$rc out=$out"
  out=$(rs 2026-12-21T08:00:00Z 1); rc=$?
  [[ $rc -eq 0 && "$out" == *"WARN: --skip-extra"* && "$out" != *restore_extra* ]] \
    && ok "restore --skip-extra (a rebuild) goes ahead without it" || no "skip-extra: rc=$rc out=$out"
  out=$( (use_store >/dev/null; phase_check) 2>&1 )
  [[ "$out" == *"cutover/extra.tgz: not in the store"* ]] && ok "check: says when the extra is not in the store" || no "check without extra: $out"
  mv "$F/extra.tgz" "$F/gs/g/cutover/extra.tgz"
) | tee "$T/store.out"
grep -q '^FAIL' "$T/store.out" && fail=1
if grep -q -E '^(gcloud|aws) .*(oracul-atlas-snapshots|truthmachine-atlas-snapshots)' "$F/calls" 2>/dev/null; then
  bad "a store test reached a real bucket name"; fi

# 7d. certs and web, run under --dry-run with the metadata server and DNS stubbed (platform#125).
certs_run() {  # <name that bayes resolves to> <enabled vhosts...>; prints the phase's log, returns its rc
  local d bayes=$1 v; shift
  d=$(mktemp -d "$T/nginx.XXXX"); mkdir -p "$d/sites-enabled"
  for v in "$@"; do : > "$d/sites-enabled/$v"; done
  (
    GCE_CUTOVER_LIB=1 source "$SCRIPT"
    API_DIR="$ROOT"; NGINX_DIR="$d"; DRY=1
    vm_ip() { echo 34.107.45.59; }
    getent() { if [[ $2 == bayes.* ]]; then echo "$bayes STREAM $2"; else echo "34.107.45.59 STREAM $2"; fi; }
    phase_certs
  ) 2>&1
}
line() { { grep -n -m1 -F -- "$2" <<<"$1" || true; } | cut -d: -f1; }

set +e; out=$(certs_run 52.0.0.1); rc=$?; set -e
if [[ $rc -eq 1 && "$out" == *"bayes.daatan.com resolves to 52.0.0.1, not this VM"* \
      && "$out" != *"certbot certonly"* && "$out" != *"systemctl"* && "$out" != *acme-http.conf* ]]; then
  pass "certs: a name pointing elsewhere refuses before any certbot run or nginx change"
else bad "certs with DNS elsewhere: rc=$rc out=$out"; fi

out=$(certs_run 34.107.45.59)
a=$(line "$out" acme-http.conf); t=$(line "$out" "nginx -t"); r=$(line "$out" "reload-or-restart nginx")
c=$(line "$out" "certbot certonly --webroot")
if [[ -n "$a" && -n "$t" && -n "$r" && -n "$c" && $a -lt $t && $t -lt $r && $r -lt $c \
      && $(grep -c -- "certbot certonly --webroot .*--keep-until-expiring" <<<"$out") -eq 2 && "$out" != *route53* ]]; then
  pass "certs on a rebuilt VM: the temporary site serves the challenge, then certbot by webroot for both names"
else bad "certs on a rebuilt VM: $out"; fi

out=$(certs_run 34.107.45.59 oracle bayes)
if [[ $(grep -c -- "certbot certonly --webroot .*--keep-until-expiring" <<<"$out") -eq 2 && "$out" != *sites-* \
      && "$out" != *acme-http.conf* ]] && ! grep -q -E 'systemctl (stop|restart|reload)' <<<"$out"; then
  pass "certs on a live VM: nginx's config is left alone, nothing is stopped or reloaded"
else bad "certs on a live VM: $out"; fi

out=$( (GCE_CUTOVER_LIB=1 source "$SCRIPT"; API_DIR="$ROOT"; DRY=1; phase_web) 2>&1 )
rm_at=$(line "$out" "rm -f /etc/nginx/sites-enabled/zz-acme"); t=$(line "$out" "nginx -t")
if [[ -n "$rm_at" && -n "$t" && $rm_at -lt $t ]]; then pass "web removes the temporary site before it tests the config"
else bad "web does not remove the temporary site: $out"; fi

acme="$ROOT/infra/nginx/acme-http.conf"
if grep -q -F 'server_name oracle.daatan.com bayes.daatan.com;' "$acme" \
   && grep -q -F 'location /.well-known/acme-challenge/' "$acme" && grep -q -F 'root /var/www/certbot;' "$acme" \
   && ! grep -q -E 'listen 443|ssl_certificate|proxy_pass' "$acme"; then
  pass "the temporary site is HTTP only, for both names"
else bad "acme-http.conf is not an HTTP-only challenge site"; fi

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
