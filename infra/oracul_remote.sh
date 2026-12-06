# shellcheck shell=bash
# Sourced by infra/logs.sh and infra/monitor.sh: run one shell command on the live Oracul.
#
# The live Oracul is the GCE VM `oracul` since 2026-12-05 (Daatan/platform#72). It has no SSM:
# reach it over IAP with OS Login (docs/ORACLE_DEPLOY.md). The EC2 box i-00ac444b94c5ff9b2 is
# fenced, so its logs stopped at the cutover; these helpers used to read those (retro#1175).
#
# The command runs as `ubuntu`, which owns /home/ubuntu/*. A root `uv run` once left root-owned
# files in a venv and broke the next deploy (retro#1110). Override the target with ORACUL_VM /
# ORACUL_PROJECT / ORACUL_ZONE.

ORACUL_VM="${ORACUL_VM:-oracul}"
ORACUL_PROJECT="${ORACUL_PROJECT:-daatan}"
ORACUL_ZONE="${ORACUL_ZONE:-europe-west3-a}"

run_remote() {
  # printf %q quotes the command once for the remote login shell, so `bash -c` receives it
  # verbatim: $VARS, pipes and quotes inside it are evaluated on the VM, not here.
  gcloud compute ssh "$ORACUL_VM" --project "$ORACUL_PROJECT" --zone "$ORACUL_ZONE" \
    --tunnel-through-iap --quiet \
    --command "sudo -u ubuntu HOME=/home/ubuntu bash -c $(printf '%q' "$1")"
}
