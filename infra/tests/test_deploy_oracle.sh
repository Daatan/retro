#!/bin/bash
# Behavioural tests for infra/deploy_oracle.sh (retro#1110).
#
# On 2026-11-26 a deploy's `uv sync` died halfway on two root-owned files, after
# it had already removed litellm and fastapi from the live venv. The next worker
# recycle took the API down, and re-running the deploy did nothing because HEAD
# was already at the target. These tests drive the real script against a
# throwaway git origin, with fake uv / systemctl / curl, and pin each of those
# behaviours:
#   - a failed sync or `uv pip check` rolls the checkout and the venv back and
#     does not reload the service; a failed rollback leaves no marker behind;
#   - a dist-info dir with no METADATA (a half-done uninstall) is removed;
#   - "nothing to do" means the target is the last *healthy* deploy, not HEAD;
#   - the marker is written only after the health check passes.
# And the functional probe (retro#1115), a canned POST /relevance after the health
# gate: one failed attempt never rolls back; only all attempts failing (5xx / no
# response) does, through the same rollback, then a reload; 401/403/429/no key are
# inconclusive and keep the deploy; the key never reaches argv or the log.
# And the drop-in drift warning (retro#1118): names each committed/installed difference,
# never content, never installs or reloads, and cannot fail or roll back a deploy.
# And the GCE standby guard (Daatan/platform#72): on GCE without the active marker the sidecar
# timers are never installed, in a deploy or a rollback; anywhere else nothing changes.
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY="$DIR/deploy_oracle.sh"

pass=0; fail=0
ok()   { echo "  ok: $1"; pass=$((pass+1)); }
bad()  { echo "  FAIL: $1"; fail=$((fail+1)); }
check(){ if eval "$2"; then ok "$1"; else bad "$1"; fi; }

W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
git init -q --bare "$W/origin.git"
git -C "$W/origin.git" symbolic-ref HEAD refs/heads/main
git clone -q "$W/origin.git" "$W/seed" 2>/dev/null
git -C "$W/seed" checkout -q -b main
mkdir -p "$W/seed/api/src/forecast_api"   # the script writes _build_info.json here
touch "$W/seed/api/src/forecast_api/__init__.py"

commit() {  # commit <n>: a new api/uv.lock revision on origin/main; prints its SHA
  echo "lock $1" > "$W/seed/api/uv.lock"
  git -C "$W/seed" add -A && git -C "$W/seed" commit -q -m "c$1" && git -C "$W/seed" push -q origin main
  git -C "$W/seed" rev-parse HEAD
}

C1=$(commit 1)
git clone -q "$W/origin.git" "$W/box"
API="$W/box"

mkdir -p "$W/bin"
cat > "$W/bin/uv" <<'EOF'
#!/bin/bash
head=$(git -C "$FAKE_API" rev-parse HEAD)
echo "$1 $head" >> "$FAKE_LOG/uv.log"
[[ $1 == sync && " ${FAKE_UV_FAIL_AT:-} " == *" $head "* ]] && { echo "error: failed to remove file: Permission denied" >&2; exit 2; }
[[ $1 == pip && " ${FAKE_CHECK_FAIL_AT:-} " == *" $head "* ]] && { echo "forecast-api is missing requirement fastapi" >&2; exit 1; }
exit 0
EOF
cat > "$W/bin/systemctl" <<'EOF'
#!/bin/bash
echo "$*" >> "$FAKE_LOG/systemctl.log"
EOF
cat > "$W/bin/sudo" <<'EOF'
#!/bin/bash
echo "$*" >> "$FAKE_LOG/sudo.log"
EOF
# Health checks answer FAKE_HEALTH. Calls to */relevance (the probe) answer the next
# code from FAKE_PROBE (space-separated, the last one repeats); 000 = a timeout.
cat > "$W/bin/curl" <<'EOF'
#!/bin/bash
url="${*: -1}"
if [[ "$url" != */relevance ]]; then printf '%s' "${FAKE_HEALTH:-200}"; exit 0; fi
printf '%s\n' "$*" >> "$FAKE_LOG/probe_argv.log"
{ cat; echo; } >> "$FAKE_LOG/probe_stdin.log"
n=$(wc -l < "$FAKE_LOG/probe_argv.log")
read -r -a codes <<<"${FAKE_PROBE:-200}"
code=${codes[n-1]:-${codes[${#codes[@]}-1]}}
case "$code" in
  000) printf '\n000'; exit 28 ;;
  200) printf '{"is_prediction":true,"relevance_score":0.7}\n200' ;;
  *)   printf '{"detail":"Relevance check failed: x"}\n%s' "$code" ;;
esac
EOF
cat > "$W/bin/sleep" <<'EOF'
#!/bin/bash
echo "$1" >> "$FAKE_LOG/sleep.log"
EOF
chmod +x "$W/bin/"*
touch "$W/uv.log" "$W/systemctl.log" "$W/sudo.log" "$W/sleep.log"
mkdir -p "$W/dropins"   # the "installed" drop-in dir; tests never read /etc
KEY="dummy-probe-key-7f3a"
# The unit's EnvironmentFile; ORACLE_API_KEYS shares the prefix and must not be read.
printf 'ORACLE_API_KEYS={"relay":{"key":"not-this-one"}}\nORACLE_API_KEY="%s"\n' "$KEY" > "$W/box.env"
printf 'DATA_DIR=/x\n' > "$W/nokey.env"
# The DMI product name: the EC2 box's by default, so no case depends on the runner's hardware.
printf 't4g.small\n' > "$W/product_ec2"
printf 'Google Compute Engine\n' > "$W/product_gce"

run_deploy() {  # per-run logs: out.log, probe_argv.log, probe_stdin.log, sleep.log
  : > "$W/probe_argv.log"; : > "$W/probe_stdin.log"; : > "$W/sleep.log"
  FAKE_API="$API" FAKE_LOG="$W" PATH="$W/bin:$PATH" \
  DEPLOY_API_DIR="$API" DEPLOY_OWNER="${FAKE_OWNER:-$(id -un)}" DEPLOY_SUDO="$W/bin/sudo" \
  DEPLOY_AS_UBUNTU="" DEPLOY_UV="$W/bin/uv" DEPLOY_SYSTEMCTL="$W/bin/systemctl" \
  DEPLOY_HEALTH_URL="http://test.invalid/health" DEPLOY_HEALTH_SLEEP=0 DEPLOY_GRACEFUL_DRAIN=0 \
  DEPLOY_PROBE_URL="http://test.invalid/relevance" DEPLOY_ENV_FILE="${FAKE_ENV:-$W/box.env}" \
  DEPLOY_PROBE_BODY_FILE="$DIR/deploy_probe_relevance.json" \
  DEPLOY_DROPIN_DIR="${FAKE_DROPIN_DIR:-$W/dropins}" \
  DEPLOY_PRODUCT_NAME_FILE="${FAKE_PRODUCT:-$W/product_ec2}" DEPLOY_ACTIVE_MARKER="${FAKE_MARKER:-$W/no-marker}" \
    bash "$DEPLOY" "$@" > "$W/out.log" 2>&1
}
probes()  { lines "$W/probe_argv.log"; }
built()   { sed -n 's/.*"git_sha":"\([0-9a-f]*\)".*/\1/p' "$API/api/src/forecast_api/_build_info.json"; }
build_no(){ sed -n 's/.*"build":\([0-9]*\).*/\1/p' "$API/api/src/forecast_api/_build_info.json"; }
head_of() { git -C "$API" rev-parse HEAD; }
marker()  { cat "$API/.deployed_sha" 2>/dev/null || echo none; }
lines()   { wc -l < "$1"; }

echo "== deploy_oracle.sh =="

# --- 1. A normal deploy syncs, reloads and records the commit ----------------
# A committer date with a non-UTC offset: the build number is that instant in UTC
# (retro#1116), the same value tm.build_info.build_from_commit_time gives.
C2=$(GIT_COMMITTER_DATE="2026-11-29T16:56:09+02:00" commit 2)
run_deploy; rc=$?
check "first deploy exits 0"                        "[[ $rc -eq 0 ]]"
check "first deploy records the deployed commit"    "[[ \$(marker) == '$C2' ]]"
check "first deploy syncs at the new commit"        "grep -q '^sync $C2' '$W/uv.log'"
check "first deploy reloads the service"            "grep -q '^reload-or-restart oracle-api' '$W/systemctl.log'"
check "build number is the commit's UTC committer time" "[[ \$(build_no) == 20261129145609 ]]"

# --- 2. Re-running with nothing new does nothing -----------------------------
uv_before=$(lines "$W/uv.log"); sc_before=$(lines "$W/systemctl.log")
run_deploy; rc=$?
check "no-op run exits 0"                           "[[ $rc -eq 0 ]]"
check "no-op run says so"                           "grep -q 'no change' '$W/out.log'"
check "no-op run neither syncs nor reloads"         "[[ \$(lines '$W/uv.log') -eq $uv_before && \$(lines '$W/systemctl.log') -eq $sc_before ]]"
check "a tree owned by the owner is left alone"     "[[ \$(lines '$W/sudo.log') -eq 0 ]]"

# --- 2b. Files not owned by ubuntu are handed back before git runs -----------
# Pretend the checkout belongs to someone else: every entry is then "foreign".
FAKE_OWNER=nobody run_deploy; rc=$?
own_at=$(grep -n 'ownership:' "$W/out.log" | head -n 1 | cut -d: -f1)
fetch_at=$(grep -n 'fetching origin/main' "$W/out.log" | head -n 1 | cut -d: -f1)
check "foreign files trigger a sudo chown -R"       "grep -qx 'chown -R nobody:nobody $API' '$W/sudo.log'"
check "the chown happens before the fetch"          "[[ -n '$own_at' && -n '$fetch_at' && $own_at -lt $fetch_at ]]"

# --- 3. A failed sync rolls back and leaves the service alone ----------------
C3=$(commit 3)
sc_before=$(lines "$W/systemctl.log")
FAKE_UV_FAIL_AT="$C3" run_deploy; rc=$?
check "failed sync exits non-zero"                  "[[ $rc -ne 0 ]]"
check "failed sync resets the checkout back"        "[[ \$(head_of) == '$C2' ]]"
check "failed sync re-syncs the old commit's lock"  "[[ \$(tail -n 2 '$W/uv.log' | head -n 1) == 'sync $C2' ]]"
check "failed sync does not reload the service"     "[[ \$(lines '$W/systemctl.log') -eq $sc_before ]]"
check "failed sync keeps the marker"                "[[ \$(marker) == '$C2' ]]"
check "failed sync says it rolled back"             "grep -q 'rolled back' '$W/out.log'"

# --- 4. The retry after a failure really deploys -----------------------------
run_deploy; rc=$?
check "retry after a failed sync deploys"           "[[ $rc -eq 0 && \$(marker) == '$C3' && \$(head_of) == '$C3' ]]"

# --- 5. HEAD already at the target is not "nothing to do" --------------------
# The 2026-11-26 trap: the old script reset HEAD before its sync died, and the
# re-run compared HEAD with HEAD and skipped.
C4=$(commit 4)
git -C "$API" fetch -q origin main && git -C "$API" reset -q --hard "$C4"
run_deploy; rc=$?
check "HEAD at target but not deployed: syncs"      "grep -q '^sync $C4' '$W/uv.log'"
check "HEAD at target but not deployed: records"    "[[ $rc -eq 0 && \$(marker) == '$C4' ]]"

# --- 6. A sync that exits 0 but leaves a broken venv also rolls back ----------
C5=$(commit 5)
sc_before=$(lines "$W/systemctl.log")
FAKE_CHECK_FAIL_AT="$C5" run_deploy; rc=$?
check "failed pip check exits non-zero"             "[[ $rc -ne 0 ]]"
check "failed pip check resets to the last deploy"  "[[ \$(head_of) == '$C4' ]]"
check "failed pip check does not reload"            "[[ \$(lines '$W/systemctl.log') -eq $sc_before ]]"

# --- 7. Unhealthy after reload and restart: no marker ------------------------
C6=$(commit 6)
FAKE_HEALTH=000 run_deploy; rc=$?
check "unhealthy deploy exits non-zero"             "[[ $rc -ne 0 ]]"
check "unhealthy deploy escalates to a restart"     "grep -q '^restart oracle-api' '$W/systemctl.log'"
check "unhealthy deploy is not recorded"            "[[ \$(marker) == '$C4' ]]"
run_deploy; rc=$?
check "the retry of an unhealthy deploy re-runs it" "[[ $rc -eq 0 && \$(marker) == '$C6' ]]"

# --- 8. A rollback that fails too drops the marker ---------------------------
# Otherwise HEAD (back at the last good commit) equals the marker, and re-running
# that ref would print "no change" over a broken venv.
C7=$(commit 7)
FAKE_UV_FAIL_AT="$C7 $C6" run_deploy; rc=$?
check "failed rollback exits non-zero"              "[[ $rc -ne 0 ]]"
check "failed rollback says so"                     "grep -q 'ROLLBACK FAILED' '$W/out.log'"
check "failed rollback removes the marker"          "[[ \$(marker) == none && \$(head_of) == '$C6' ]]"
syncs_before=$(grep -c "^sync $C6" "$W/uv.log")
run_deploy "$C6"; rc=$?
check "re-running the last good ref syncs again"    "[[ $rc -eq 0 && \$(grep -c '^sync $C6' '$W/uv.log') -gt $syncs_before && \$(marker) == '$C6' ]]"

# --- 9. A dist-info dir without METADATA is removed before the sync -----------
SP="$API/api/.venv/lib/python3.12/site-packages"
mkdir -p "$SP/litellm-1.109.1.dist-info/licenses" "$SP/fastapi-0.165.0.dist-info"
touch "$SP/fastapi-0.165.0.dist-info/METADATA"
C8=$(commit 8)
run_deploy; rc=$?
check "the METADATA-less dist-info is removed"      "[[ $rc -eq 0 && ! -e '$SP/litellm-1.109.1.dist-info' ]]"
check "a valid dist-info is kept"                   "[[ -e '$SP/fastapi-0.165.0.dist-info/METADATA' ]]"
check "the removal is logged"                       "grep -q 'litellm-1.109.1.dist-info' '$W/out.log'"

# --- 10. The marker never gets committed --------------------------------------
check ".deployed_sha is git-ignored"                "grep -qx '/.deployed_sha' '$DIR/../.gitignore'"

# --- 11. The functional probe passes: one call, the key on stdin only ---------
C9=$(commit 9)
run_deploy; rc=$?
health_at=$(grep -n 'healthy after SIGHUP reload' "$W/out.log" | head -n 1 | cut -d: -f1)
probe_at=$(grep -n 'functional probe 1/' "$W/out.log" | head -n 1 | cut -d: -f1)
check "a passing probe records the deploy"          "[[ $rc -eq 0 && \$(marker) == '$C9' ]]"
check "a passing probe is called once"              "[[ \$(probes) -eq 1 ]]"
check "the probe runs after the health gate"        "[[ -n '$health_at' && -n '$probe_at' && $health_at -lt $probe_at ]]"
check "the probe posts the committed body"          "grep -q -- '--data-binary @$DIR/deploy_probe_relevance.json' '$W/probe_argv.log'"
check "the probe sends ORACLE_API_KEY on stdin"     "grep -qx 'x-api-key: $KEY' '$W/probe_stdin.log'"
check "the probe never sends ORACLE_API_KEYS"       "! grep -q 'not-this-one' '$W/probe_stdin.log'"
check "the key is not on curl's command line"       "! grep -q '$KEY' '$W/probe_argv.log'"
check "the key is not in the deploy log"            "! grep -q '$KEY' '$W/out.log'"

# --- 12. One failed attempt, then a pass: no rollback --------------------------
C10=$(commit 10)
FAKE_PROBE="502 200" run_deploy; rc=$?
check "502 then 200: the deploy is kept"            "[[ $rc -eq 0 && \$(marker) == '$C10' && \$(head_of) == '$C10' ]]"
check "502 then 200: two calls"                     "[[ \$(probes) -eq 2 ]]"
check "502 then 200: no rollback"                   "! grep -q 'rolling back' '$W/out.log'"

# --- 13. Two failed attempts (timeout, 503), then a pass: still kept -----------
C11=$(commit 11)
FAKE_PROBE="000 503 200" run_deploy; rc=$?
check "000, 503, 200: the deploy is kept"           "[[ $rc -eq 0 && \$(marker) == '$C11' && \$(probes) -eq 3 ]]"
check "the default backoff is 15 s, then 30 s"      "[[ \$(grep -vx 0 '$W/sleep.log' | tr '\n' ' ') == '15 30 ' ]]"

# --- 14. Every attempt fails: the same rollback, then a reload ----------------
# From C12 on, the checkout carries a sidecar installer, so its re-run is visible.
mkdir -p "$W/seed/infra" && echo 'exit 0' > "$W/seed/infra/install_metaculus_timer.sh"
C12=$(commit 12)
run_deploy
C13=$(commit 13)
sc_before=$(lines "$W/systemctl.log"); inst_before=$(grep -c install_metaculus_timer "$W/sudo.log")
FAKE_PROBE="502 502 502 200" run_deploy; rc=$?
check "all attempts fail: exits non-zero"           "[[ $rc -ne 0 ]]"
check "all attempts fail: checkout back at the last deploy" "[[ \$(head_of) == '$C12' ]]"
check "all attempts fail: the marker is unchanged"  "[[ \$(marker) == '$C12' ]]"
check "all attempts fail: the old lock is re-synced" "[[ \$(grep '^sync ' '$W/uv.log' | tail -n 1) == 'sync $C12' ]]"
check "all attempts fail: reloaded again after the rollback" "[[ \$(( \$(lines '$W/systemctl.log') - $sc_before )) -eq 2 && \$(tail -n 1 '$W/systemctl.log') == 'reload-or-restart oracle-api' ]]"
check "all attempts fail: build info names the old commit" "[[ \$(built) == '$C12' ]]"
check "all attempts fail: sidecars re-installed at the old commit" "[[ \$(( \$(grep -c install_metaculus_timer '$W/sudo.log') - $inst_before )) -eq 2 ]]"
check "all attempts fail: 3 calls + 1 after the rollback" "[[ \$(probes) -eq 4 ]]"
check "all attempts fail: the old build passing is logged" "grep -q 'passes the probe' '$W/out.log'"
check "the key is not in the log of a rollback"     "! grep -q '$KEY' '$W/out.log'"

# --- 15. The old build fails the probe too: the log points at the provider ----
C14=$(commit 14)
FAKE_PROBE="502" run_deploy; rc=$?
check "old build fails too: rolled back"            "[[ $rc -ne 0 && \$(head_of) == '$C12' && \$(marker) == '$C12' ]]"
check "old build fails too: says likely the provider" "grep -q 'likely the provider' '$W/out.log'"

# --- 16. Failures mixed with an inconclusive answer never roll back -----------
C15=$(commit 15)
FAKE_PROBE="502 429 502" run_deploy; rc=$?
check "502, 429, 502: the deploy is kept"           "[[ $rc -eq 0 && \$(marker) == '$C15' && \$(head_of) == '$C15' ]]"
check "an inconclusive probe warns in the Actions log" "grep -q '^::warning::' '$W/out.log'"

# --- 17. A refused key stops the probe at once and keeps the deploy -----------
C16=$(commit 16)
FAKE_PROBE="401" run_deploy; rc=$?
check "401: the deploy is kept after one call"      "[[ $rc -eq 0 && \$(marker) == '$C16' && \$(probes) -eq 1 ]]"

# --- 18. No ORACLE_API_KEY in the EnvironmentFile: no call, deploy kept -------
C17=$(commit 17)
FAKE_ENV="$W/nokey.env" FAKE_PROBE="502" run_deploy; rc=$?
check "no key: no call, the deploy is kept"         "[[ $rc -eq 0 && \$(marker) == '$C17' && \$(probes) -eq 0 ]]"
check "no key: says the probe cannot run"           "grep -q 'cannot run' '$W/out.log'"

# --- 19. DEPLOY_SKIP_PROBE=1 deploys without calling /relevance ---------------
C18=$(commit 18)
DEPLOY_SKIP_PROBE=1 FAKE_PROBE="502" run_deploy; rc=$?
check "DEPLOY_SKIP_PROBE=1: no call, deploy kept"   "[[ $rc -eq 0 && \$(marker) == '$C18' && \$(probes) -eq 0 ]]"

# --- 20. A probe rollback whose old venv fails drops the marker, no reload ----
C19=$(commit 19)
sc_before=$(lines "$W/systemctl.log")
FAKE_PROBE="502" FAKE_UV_FAIL_AT="$C18" run_deploy; rc=$?
check "probe rollback, broken old venv: ROLLBACK FAILED" "[[ $rc -ne 0 ]] && grep -q 'ROLLBACK FAILED' '$W/out.log'"
check "probe rollback, broken old venv: no marker"  "[[ \$(marker) == none ]]"
check "probe rollback, broken old venv: no second reload" "[[ \$(( \$(lines '$W/systemctl.log') - $sc_before )) -eq 1 ]]"

# --- 21. Nothing to roll back to: fail, stay, record nothing ------------------
# HEAD is C18 and there is no marker, so the last good deploy is HEAD itself.
sc_before=$(lines "$W/systemctl.log")
FAKE_PROBE="502" run_deploy "$C18"; rc=$?
check "no earlier deploy: fails, records nothing"   "[[ $rc -ne 0 && \$(marker) == none && \$(head_of) == '$C18' ]]"
check "no earlier deploy: says so, no second reload" "grep -q 'no earlier deploy' '$W/out.log' && [[ \$(( \$(lines '$W/systemctl.log') - $sc_before )) -eq 1 ]]"
run_deploy "$C18"; rc=$?
check "then a passing probe records it"             "[[ $rc -eq 0 && \$(marker) == '$C18' ]]"

# --- 22. --probe-only calls /relevance and changes nothing --------------------
uv_before=$(lines "$W/uv.log"); sc_before=$(lines "$W/systemctl.log")
run_deploy --probe-only; rc_pass=$?
FAKE_PROBE="502" run_deploy --probe-only; rc_fail=$?
FAKE_PROBE="429" run_deploy --probe-only; rc_inc=$?
check "--probe-only exits 0 / 1 / 2: pass / fail / inconclusive" "[[ $rc_pass -eq 0 && $rc_fail -eq 1 && $rc_inc -eq 2 ]]"
check "--probe-only neither fetches, syncs nor reloads" "! grep -q 'fetching' '$W/out.log' && [[ \$(lines '$W/uv.log') -eq $uv_before && \$(lines '$W/systemctl.log') -eq $sc_before && \$(marker) == '$C18' ]]"

# --- 23. No drop-ins on either side: no drift output at all -----------------
C20=$(commit 20)
run_deploy; rc=$?
check "no drop-ins: deploy kept, drift check silent" "[[ $rc -eq 0 && \$(marker) == '$C20' ]] && ! grep -q 'drop-in drift' '$W/out.log'"

# --- 24. Drift is named, file by file, and changes nothing --------------------
# a.conf matches; b.conf differs (its installed copy holds a value that must not reach
# the log); c.conf is committed only (parked); d.conf is installed only.
SRC="$W/seed/infra/oracle-api.service.d"
mkdir -p "$SRC"
printf '[Service]\nEnvironment=A=1\n' > "$SRC/a.conf"
printf '[Service]\nEnvironment=B=committed\n' > "$SRC/b.conf"
printf '[Service]\nEnvironment=C=1\n' > "$SRC/c.conf"
cp "$SRC/a.conf" "$W/dropins/a.conf"
printf '[Service]\nEnvironment=B=dropin-secret-value-5e1f\n' > "$W/dropins/b.conf"
printf '[Service]\nEnvironment=D=1\n' > "$W/dropins/d.conf"
installed_before=$(cd "$W/dropins" && ls -l --time-style=+%s . && cat ./*.conf)
sudo_before=$(lines "$W/sudo.log"); sc_before=$(lines "$W/systemctl.log")
C24=$(commit 24)
run_deploy; rc=$?
check "drift: the deploy is kept"                   "[[ $rc -eq 0 && \$(marker) == '$C24' && \$(head_of) == '$C24' ]]"
check "drift: b.conf differs"                       "grep -q 'WARN: drop-in drift: b.conf differs from the committed copy' '$W/out.log'"
check "drift: c.conf committed but not installed"   "grep -q 'WARN: drop-in drift: c.conf is committed but not installed' '$W/out.log'"
check "drift: d.conf installed but not committed"   "grep -q 'WARN: drop-in drift: d.conf is installed but not committed' '$W/out.log'"
check "drift: a matching drop-in is not named"      "! grep -q 'drop-in drift: a.conf' '$W/out.log'"
check "drift: a summary with the count"             "grep -q 'WARN: drop-in drift: 3 difference(s)' '$W/out.log'"
check "drift: no drop-in content in the log"        "! grep -q -e 'dropin-secret-value' -e 'Environment=' '$W/out.log'"
check "drift: not an Actions warning"               "! grep -q '^::warning::' '$W/out.log'"
check "drift: installed drop-ins are untouched"     "[[ \"\$(cd '$W/dropins' && ls -l --time-style=+%s . && cat ./*.conf)\" == \"\$installed_before\" ]]"
# sudo.log gains only the sidecar installer the earlier cases committed; systemctl only the reload.
check "drift: nothing installed, no daemon-reload"  "! tail -n +\$(( $sudo_before + 1 )) '$W/sudo.log' | grep -v -q 'install_metaculus_timer.sh' && ! grep -q daemon-reload '$W/systemctl.log' && [[ \$(( \$(lines '$W/systemctl.log') - $sc_before )) -eq 1 ]]"

# --- 25. A drift check that dies mid-way cannot fail or roll back the deploy --
# A cmp that kills its caller: the drift subshell dies on its first comparison.
cat > "$W/bin/cmp" <<'EOF'
#!/bin/bash
kill -9 "$PPID"
EOF
chmod +x "$W/bin/cmp"
C25=$(commit 25)
run_deploy; rc=$?
rm -f "$W/bin/cmp"
check "crashed drift check: the deploy is kept"     "[[ $rc -eq 0 && \$(marker) == '$C25' && \$(head_of) == '$C25' ]]"
check "crashed drift check: logged and ignored"     "grep -q 'drop-in drift check failed (ignored)' '$W/out.log'"
check "crashed drift check: no rollback"            "! grep -q -i 'rolling back' '$W/out.log'"

# --- 26. An unreadable installed dir is reported once, deploy kept ------------
C26=$(commit 26)
printf 'not a dir\n' > "$W/dropins-file"
FAKE_DROPIN_DIR="$W/dropins-file" run_deploy; rc=$?
check "unreadable drop-in dir: the deploy is kept"  "[[ $rc -eq 0 && \$(marker) == '$C26' ]]"
check "unreadable drop-in dir: one line, no guesses" "grep -q 'could not read' '$W/out.log' && ! grep -q 'committed but not installed' '$W/out.log'"

# --- 27. Once the box matches the repo, nothing is printed --------------------
rm -f "$W/dropins/d.conf"
cp "$SRC/b.conf" "$SRC/c.conf" "$W/dropins/"
C27=$(commit 27)
run_deploy; rc=$?
check "in sync: the deploy is kept, no drift output" "[[ $rc -eq 0 && \$(marker) == '$C27' ]] && ! grep -q 'drop-in drift' '$W/out.log'"

# --- 28. GCE standby: no marker, no sidecar timers --------------------------
# The checkout has carried install_metaculus_timer.sh since C12.
installs() { grep -c install_metaculus_timer "$W/sudo.log"; }
C28=$(commit 28)
i0=$(installs)
FAKE_PRODUCT="$W/product_gce" run_deploy; rc=$?
check "GCE standby: the deploy is kept"             "[[ $rc -eq 0 && \$(marker) == '$C28' ]]"
check "GCE standby: no sidecar installer runs"      "[[ \$(installs) -eq $i0 ]]"
check "GCE standby: says why"                       "grep -q 'GCE standby (no .*): sidecar timers not installed' '$W/out.log'"

# --- 29. GCE standby, every probe fails: the rollback installs nothing either -
C29=$(commit 29)
i0=$(installs)
FAKE_PRODUCT="$W/product_gce" FAKE_PROBE="502 502 502 200" run_deploy; rc=$?
check "GCE standby rollback: rolled back"           "[[ $rc -ne 0 && \$(head_of) == '$C28' && \$(marker) == '$C28' ]]"
check "GCE standby rollback: no sidecar installer"  "[[ \$(installs) -eq $i0 ]]"

# --- 30. GCE after the cutover: the marker exists, the timers are installed ---
touch "$W/active-marker"
C30=$(commit 30)
i0=$(installs)
FAKE_PRODUCT="$W/product_gce" FAKE_MARKER="$W/active-marker" run_deploy; rc=$?
check "GCE active: the deploy is kept"              "[[ $rc -eq 0 && \$(marker) == '$C30' ]]"
check "GCE active: the sidecar installer runs"      "[[ \$(installs) -eq \$(( $i0 + 1 )) ]] && ! grep -q 'GCE standby' '$W/out.log'"

# --- 31. An unreadable product name changes nothing --------------------------
C31=$(commit 31)
i0=$(installs)
FAKE_PRODUCT="$W/no-such-file" run_deploy; rc=$?
check "no product name: the deploy is kept"         "[[ $rc -eq 0 && \$(marker) == '$C31' ]]"
check "no product name: the sidecar installer runs" "[[ \$(installs) -eq \$(( $i0 + 1 )) ]]"

# --- 32. EC2 (the default product name) with a stray marker: unchanged --------
C32=$(commit 32)
i0=$(installs)
FAKE_MARKER="$W/active-marker" run_deploy; rc=$?
check "EC2: the sidecar installer runs, marker or not" "[[ $rc -eq 0 && \$(installs) -eq \$(( $i0 + 1 )) ]]"

echo "== $pass passed, $fail failed =="
[[ $fail -eq 0 ]]
