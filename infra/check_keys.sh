#!/bin/bash
# TruthMachine API key health check
# Tests all external API keys and AWS Bedrock access
# Usage: bash infra/check_keys.sh

INSTANCE="i-00ac444b94c5ff9b2"
REGION="eu-central-1"

ok()   { echo "  ✓  $1"; }
fail() { echo "  ✗  $1"; }
warn() { echo "  ⚠  $1"; }

run_remote() {
  local CMD_ID
  CMD_ID=$(aws ssm send-command \
    --region "$REGION" \
    --instance-ids "$INSTANCE" \
    --document-name "AWS-RunShellScript" \
    --parameters "commands=[\"$1\"]" \
    --query "Command.CommandId" --output text 2>/dev/null)
  sleep 6
  aws ssm get-command-invocation \
    --region "$REGION" \
    --command-id "$CMD_ID" \
    --instance-id "$INSTANCE" \
    --query "StandardOutputContent" --output text 2>/dev/null
}

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  TruthMachine Key Check  $(date '+%Y-%m-%d %H:%M:%S')"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# ── The legacy SSM copies of the keys web_search.py reads ──────────────
#
# Since Daatan/platform#108 no code reads SSM: `_secret()` reads the process env only,
# which on the live GCE VM is the .env written from Secret Manager `oracul-env`. These
# /retro/prod/secrets/* copies matter only for an EC2 rollback. For the VM, check the
# key names in its .env and grep oracle_log.txt for `event=search_secret_missing` after
# a restart (docs/ARCHITECTURE.md "Required Secrets").
#
# Keep this list equal to the _secret() names in web_search.py.
echo ""
echo "  LEGACY SSM COPIES (EC2 rollback only; the live VM reads .env, platform#108)"
MISSING=0
for S in SERPAPI_API_KEY BRAVE_API_KEY BRIGHTDATA_API_KEY \
         NIMBLEWAY_API_KEY NEWSDATA_API_KEY TAVILY_API_KEY EXA_API_KEY \
         NEWS_INDEXER_URL NEWS_INDEXER_API_KEY GCP_SA_KEY_JSON; do
  if aws ssm get-parameter --name "/retro/prod/secrets/$S" --with-decryption --region "$REGION" \
       --query Parameter.Value --output text >/dev/null 2>&1; then
    ok "/retro/prod/secrets/$S"
  else
    fail "/retro/prod/secrets/$S — MISSING; an EC2 rollback would skip this provider"
    MISSING=$((MISSING + 1))
  fi
done
[[ "$MISSING" -gt 0 ]] && warn "$MISSING legacy SSM cop(ies) missing — matters only for an EC2 rollback"

echo ""
echo "  SEARCH KEYS (the SSM copy; the VM's own copy is in oracul-env)"

# ── Brave ───────────────────────────────────────────────
BRAVE_KEY=$(aws ssm get-parameter \
  --name /retro/prod/secrets/BRAVE_API_KEY \
  --with-decryption --region "$REGION" \
  --query Parameter.Value --output text 2>/dev/null)
if [[ -n "$BRAVE_KEY" ]]; then
  STATUS=$(curl -s -o /dev/null -w "%{http_code}" \
    "https://api.search.brave.com/res/v1/web/search?q=test&count=1" \
    -H "Accept: application/json" \
    -H "X-Subscription-Token: $BRAVE_KEY" 2>/dev/null)
  if [[ "$STATUS" == "200" ]]; then
    ok "Brave Search (HTTP $STATUS)"
  elif [[ "$STATUS" == "402" ]]; then
    fail "Brave Search — quota exhausted (402)"
  else
    warn "Brave Search (HTTP $STATUS)"
  fi
else
  warn "Brave Search — key not found in SSM"
fi

# ── AWS Bedrock (from EC2 via IAM role) ─────────────────
echo ""
echo "  AI / BEDROCK (tested from EC2)"
BEDROCK_OUT=$(run_remote "cd /home/ubuntu/truthmachine && export PATH=\$HOME/.local/bin:\$PATH && uv run --project pipeline python3 -c \"import boto3; c=boto3.client('bedrock-runtime',region_name='us-east-1'); r=c.invoke_model(modelId='amazon.nova-micro-v1:0',body='{\\\"messages\\\":[{\\\"role\\\":\\\"user\\\",\\\"content\\\":[{\\\"text\\\":\\\"hi\\\"}]}]}',contentType='application/json'); print('OK')\" 2>&1 | tail -1")
if echo "$BEDROCK_OUT" | grep -q "^OK"; then
  ok "Bedrock Nova Micro (us-east-1)"
else
  fail "Bedrock Nova Micro — $BEDROCK_OUT"
fi

# ── GitHub PAT ──────────────────────────────────────────
echo ""
echo "  GIT / GITHUB"
GH_TOKEN=$(aws secretsmanager get-secret-value \
  --secret-id daatan/github-pat \
  --region "$REGION" \
  --query SecretString --output text 2>/dev/null)
if [[ -n "$GH_TOKEN" ]]; then
  STATUS=$(curl -s -o /dev/null -w "%{http_code}" \
    -H "Authorization: token $GH_TOKEN" \
    "https://api.github.com/user" 2>/dev/null)
  if [[ "$STATUS" == "200" ]]; then
    ok "GitHub PAT (HTTP $STATUS)"
  else
    fail "GitHub PAT (HTTP $STATUS)"
  fi
else
  warn "GitHub PAT — key not found in Secrets Manager"
fi

# ── EC2 .env contents ───────────────────────────────────
echo ""
echo "  EC2 .env (keys present)"
run_remote "grep -E '^[A-Z_]+=.' /home/ubuntu/truthmachine/.env | sed 's/=.*/=<set>/' | sed 's/^/    /'"

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
