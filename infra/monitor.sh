#!/bin/bash
# TruthMachine Monitor — full status dashboard of the live Oracul (the GCE VM `oracul`, over IAP)
# Usage: bash infra/monitor.sh

# shellcheck source=infra/oracul_remote.sh
source "$(dirname "$0")/oracul_remote.sh"

WORKDIR="/home/ubuntu/truthmachine"

clear
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  TruthMachine Monitor  $(date '+%Y-%m-%d %H:%M:%S')"
echo "  VM: $ORACUL_VM ($ORACUL_PROJECT, $ORACUL_ZONE)"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Run the on-box stats script (one command, no quoting issues)
run_remote "bash $WORKDIR/infra/remote_stats.sh 2>/dev/null" | \
  sed 's/^=== /\n  /; s/ ===//'

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  bash infra/logs.sh [tail [N] | warn | progress | grep <pat>]"
echo "  bash infra/logs.sh settlement [YYYY-MM-DD]   # shadow gates vs verifier"
echo "  bash infra/check_keys.sh"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
