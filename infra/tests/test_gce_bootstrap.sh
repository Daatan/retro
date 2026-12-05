#!/bin/bash
# Guards for infra/gce_bootstrap.sh (Daatan/platform#72). The script only runs as root on the GCE
# VM, so no test here executes its main path. These checks pin what it must never do while the EC2
# box is still live: start the batch loop or a sidecar timer, or enable anything.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SCRIPT="$ROOT/infra/gce_bootstrap.sh"
GCE_DROPIN="$ROOT/infra/gce/oracle-api.service.d/zz-gce-adc.conf"
fail=0
pass() { echo "ok   $*"; }
bad() { echo "FAIL $*"; fail=1; }

code=$(grep -v -E '^\s*#' "$SCRIPT")

# 1. Nothing is enabled, and only oracle-api is started.
if grep -q -E 'systemctl\s+(enable|reenable|--now)|--now' <<<"$code"; then
  bad "the script enables a unit"
else pass "no systemctl enable / --now"; fi
starts=$(grep -o -E 'systemctl\s+(start|restart|reload-or-restart|try-restart)\s+\S+' <<<"$code" | awk '{print $3}' | sort -u)
if [[ "$starts" == "oracle-api" ]]; then pass "only oracle-api is (re)started"
else bad "(re)starts: ${starts:-nothing}, expected oracle-api only"; fi

# 2. The batch loop, sidecars and crons are never installed.
# (The script may name truthmachine.service to warn that it is active; it may not copy or start it.)
if grep -q -E '(install|cp|ln)\s.*(truthmachine|metaculus|polymarket|manifold)|systemctl\s+\S+\s+(truthmachine|metaculus|polymarket|manifold)|install_[a-z_]+\.sh|crontab|deploy_oracle\.sh\s+[^-]' <<<"$code"; then
  bad "the script installs truthmachine, a sidecar timer or a cron, or runs a real deploy"
else pass "no truthmachine.service, sidecar installer, crontab or deploy"; fi

# 3. Each parked name is a committed drop-in. A rename would otherwise install it without notice.
parked=$(sed -n -E 's/^PARKED=\((.*)\)$/\1/p' "$SCRIPT")
[[ -n "$parked" ]] || bad "PARKED=(...) not found"
for name in $parked; do
  if [[ -f "$ROOT/infra/oracle-api.service.d/$name" ]]; then pass "parked $name is committed"
  else bad "parked $name is not in infra/oracle-api.service.d/"; fi
done

# 4. The GCE-only drop-in lives outside the committed dir (EC2 never sees it) and unsets the WIF path.
if [[ -f "$GCE_DROPIN" && ! -e "$ROOT/infra/oracle-api.service.d/zz-gce-adc.conf" ]]; then
  pass "zz-gce-adc.conf is GCE-only"
else bad "zz-gce-adc.conf missing, or also in infra/oracle-api.service.d/"; fi
if grep -q -x 'UnsetEnvironment=GOOGLE_APPLICATION_CREDENTIALS' "$GCE_DROPIN"; then
  pass "zz-gce-adc.conf unsets GOOGLE_APPLICATION_CREDENTIALS"
else bad "zz-gce-adc.conf does not unset GOOGLE_APPLICATION_CREDENTIALS"; fi

# 5. Refusals that need no root.
set +e
out=$(bash "$SCRIPT" --bogus 2>&1); rc=$?
set -e
if [[ $rc -eq 2 ]]; then pass "unknown argument -> exit 2"; else bad "unknown argument -> exit $rc: $out"; fi
if [[ $EUID -ne 0 ]]; then
  set +e
  out=$(bash "$SCRIPT" 2>&1); rc=$?
  set -e
  if [[ $rc -eq 1 && "$out" == *"run as root"* ]]; then pass "non-root -> refused"
  else bad "non-root -> exit $rc: $out"; fi
fi

exit $fail
