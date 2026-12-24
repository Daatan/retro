# IAM templates

Templates for AWS IAM policies referenced by the infra. They are not applied automatically; a human runs the setup commands (see each section) once, edits the placeholders, and wires any resulting ARN into the workflow / config as called out.

> **Everything here is history: it was for the EC2 box `i-00ac444b94c5ff9b2`, destroyed on
> 2026-12-13 (Daatan/platform#76).** Since the step-3 cutover (2026-12-05, Daatan/platform#72) the
> live Oracul is the GCE VM `oracul`. It does not run under `truthmachine-ec2-role`: it reaches AWS
> through its bridge role (`docs/ORACLE_DEPLOY.md`), its keys come from Secret Manager `oracul-env`,
> and its deploy (`deploy-oracle-gce.yml`) uses no AWS. There is no EC2 rollback.

## 1. GitHub Actions → AWS (OIDC, used by `deploy-oracle.yml`, the EC2 deploy workflow, deleted with the box)

The setup steps are in [the old deploy page](https://github.com/Daatan/retro/blob/4042cf354e/docs/ORACLE_DEPLOY.md#one-time-iam-setup). Set the resulting role ARN as the `AWS_DEPLOY_ROLE_ARN` repo variable.

| File | Purpose |
|------|---------|
| `gha-deploy-oracle-trust.json` | Who can assume the role — scoped to GitHub Actions runs from this repo on `main` (a manual `workflow_dispatch` works only when dispatched from `main`). |
| `gha-deploy-oracle-policy.json` | What the role can do — `ssm:SendCommand` scoped to the one oracle instance *and* only the `AWS-RunShellScript` document, plus read-only `ssm:Get*/List*Command*` for polling results. See "Why `SendCommand` is two separate statements" below. |

## 2. TruthMachine EC2 → S3 (snapshot/restore atlas state)

Inline policy for the existing `truthmachine-ec2-role` (attached to the batch-pipeline EC2 instance). Grants Get/Put/Delete on the snapshot bucket only. See setup in [`docs/ATLAS_SNAPSHOTS.md`](../../docs/ATLAS_SNAPSHOTS.md#2-one-time-iam-setup).

| File | Purpose |
|------|---------|
| `truthmachine-ec2-s3-snapshots-policy.json` | Read/write access to `truthmachine-atlas-snapshots-<ACCOUNT_ID>` only. Lists the bucket, and gets/puts/deletes objects (including versioned deletes so the per-cycle `snapshots/` lifecycle rule works). |

## 3. TruthMachine EC2 → Secrets Manager (legacy `daatan/*` secrets)

Inline policy for the existing `truthmachine-ec2-role`. Grants read-only access to the `daatan/*`, `openclaw/*` and `metaculus/*` secret namespaces.

**Search-provider keys moved off this namespace to SSM Parameter Store per docs#122** — see
`/retro/prod/secrets/*` in section 4 below and `docs/ARCHITECTURE.md`'s Required Secrets
table. The last two entries under `daatan/*`, `openrouter-api-key` and `github-pat`, no longer exist (retro#1093).
`daatan/oracle-api-key` was a dead reference (the live secret was `openclaw/oracle-api-key`)
— `pipeline/src/tm/duel_report.py` then read the unified `/daatan/shared/secrets/ORACLE_API_KEY`
SSM parameter instead (docs#122 group 3; see section 4's SSM resource list). Since
Daatan/platform#108 (retro#1195) it reads `ORACLE_API_KEY` from the env, like every other key.

| File | Purpose |
|------|---------|
| `truthmachine-ec2-secrets-policy.json` | `secretsmanager:GetSecretValue` on `arn:aws:secretsmanager:eu-central-1:<ACCOUNT_ID>:secret:daatan/*`, `secret:openclaw/*` and `secret:metaculus/*` (the Metaculus bot keys, retro#725). No write, no list. |

**Apply:**
```bash
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
sed "s/<ACCOUNT_ID>/$ACCOUNT_ID/g" infra/iam/truthmachine-ec2-secrets-policy.json > /tmp/secrets-policy.json
aws iam put-role-policy \
  --role-name truthmachine-ec2-role \
  --policy-name daatan-secrets-read \
  --policy-document file:///tmp/secrets-policy.json
```

New search-provider keys do **not** go here: `web_search.py`'s `_secret()` reads the env only
since Daatan/platform#108 (retro#1195). On the GCE VM a new key goes into Secret Manager
`oracul-env`, from which the VM's `.env` is written, then a restart (`CLAUDE.md`, "Secrets come
from the env only").

**After applying, reload oracle and restart the pipeline** to pick up the new keys (history: the
EC2 box only).

```bash
# On the EC2 box, via SSM (the box is destroyed):
sudo systemctl reload oracle-api
sudo systemctl restart truthmachine
```

## 4. TruthMachine EC2 → Bedrock (LLM invocation, `truthmachine-pipeline-policy`)

Inline policy for the existing `truthmachine-ec2-role` — the source of truth for
which Bedrock models the EC2 box could invoke. (The GCE VM's Bedrock calls go through its bridge
role instead. No live role on the VM calls Bedrock since 2026-12-13, when `/forecast`'s live gate
left Nova Micro for Gemini 3.5 Flash-Lite and daatan dropped its Nova Pro `/llm` leg (Daatan/docs
`models.md`); what still names a Bedrock id is offline or off (`JEV_GATE_AB_MODEL`,
`CALIBRATE_EDGES_MODEL`, a caller's own `/llm` model). Every Claude role runs on Vertex AI since
2026-12-03, Daatan/platform#69.) Nova (gatekeeper)
plus Claude Haiku 5.5 (extractor since retro#921) and Haiku 4.5 (the `aggregator_model` /
`judge_model` stages, retro#911) — both the cross-region inference profiles and
the underlying foundation-model ARN, which cross-region routing requires in every member
region — hence the `*` region — and Claude Sonnet 4.5 and 5.5 (`us.` profile only) for daatan's
`evidence-second-opinion` re-reads (`EVIDENCE_SECOND_OPINION_MODEL`, daatan#1636) — it was
missing until retro#904, so that detector silently produced nothing from 08-27 to 10-05.
Adding a new extractor model — **including a shadow-only one** (retro#921: Haiku 5.5 shadow
failed 100% until its ARNs were added) = add its ARNs here and
re-apply, or the host gets `AccessDenied` and every extraction fails (`reason:
extraction_errors`, discovered 2026-07-12).

| File | Purpose |
|------|---------|
| `truthmachine-ec2-pipeline-policy.json` | Bedrock `InvokeModel` on the allow-listed models + read of the `openclaw/*` secret namespace (legacy name — see the openclaw rename note in `CLAUDE.md`) + `ssm:GetParameter`/`ssm:GetParameters` on `/retro/prod/secrets/*` (docs#122 — the search-provider keys `web_search.py` read until Daatan/platform#108) and `/daatan/shared/secrets/*` (docs#122 group 3 — `ORACLE_API_KEY`, the one parameter `duel_report.py` read until Daatan/platform#108, and daatan's app) + `kms:Decrypt` scoped via `kms:ViaService` to `ssm.eu-central-1.amazonaws.com`. |

**Apply:**
```bash
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
sed "s/<ACCOUNT_ID>/$ACCOUNT_ID/g" infra/iam/truthmachine-ec2-pipeline-policy.json > /tmp/pipeline-policy.json
aws iam put-role-policy \
  --role-name truthmachine-ec2-role \
  --policy-name truthmachine-pipeline-policy \
  --policy-document file:///tmp/pipeline-policy.json
```

> **Since 2026-12-03 the Bedrock pin below is a no-op.** `vertex-claude-extractor.conf` sorts after
> `extractor-model.conf` and wins on the live lane, and `infra/truthmachine.service.d/vertex-claude-batch.conf`
> sets the batch lane's extractor (both Gemini 3.8 Flash on Vertex AI since 2026-12-13, retro#1180;
> Claude Haiku 5.5 on Vertex AI before). An `EXTRACTOR_MODEL` line in
> `~/truthmachine/.env` would override both (`docs/EXTRACTOR_MODEL_SURVEY.md`, "The knobs").

**Related host config (not IAM):** the extractor model override is committed at
[`infra/oracle-api.service.d/extractor-model.conf`](../oracle-api.service.d/extractor-model.conf)
— sets `Environment=EXTRACTOR_MODEL=bedrock/us.anthropic.claude-haiku-5-5` (Haiku 4.5 until
retro#921), scoped to `oracle-api.service`. Since retro#778 (2026-09-08) `tm/config.py`'s
`extractor_model` default was the same Haiku ID as the drop-in (until retro#1102 step 5, when the default became the same model on Vertex AI), so the batch `truthmachine.service`
(no override, no `.env` entry needed) picks it up too — Mark's decision was to converge
both lanes onto one model/prompt once the cost gap (batch is ~2-3% of live's call
volume) was measured as immaterial. The drop-in above is now redundant with the shared
default but stays as an explicit pin for the live service, independent of any future
default change. `infra/deploy_oracle.sh` does not sync drop-in files automatically (see
`extractor-model.conf`'s header, or `docs/ORACLE_DEPLOY.md` § systemd drop-ins, for the manual apply command). Rollback (live only) = delete the
drop-in on the host, `daemon-reload`, restart `oracle-api`; rolling back the shared
default is a `tm/config.py` revert.

## Placeholders to replace

Before applying:

| Placeholder | Where | What to put |
|-------------|-------|-------------|
| `<ACCOUNT_ID>` | all files | Your 12-digit AWS account ID (`aws sts get-caller-identity --query Account --output text`) |
| `<REGION>` | `gha-deploy-oracle-policy.json` | The region the oracle instance lives in (currently `eu-central-1`) |
| `<INSTANCE_ID>` | `gha-deploy-oracle-policy.json` | The EC2 oracle instance ID (`i-00ac444b94c5ff9b2`, destroyed 2026-12-13) |

## Scope rationale

- **Trust**: `token.actions.githubusercontent.com` pinned to this repo by its immutable `repository_id` (`1184236342`, stable across org transfer / rename) plus `sub` = `repo:Daatan/retro:ref:refs/heads/main` (StringEquals; the former `environment:*` arm was dropped in retro#1078 — any branch job naming an environment would have matched it) — so only workflow runs on `main` (including a `workflow_dispatch` dispatched from `main`; one dispatched from another branch carries that branch's `sub` and is refused) can assume the role. A PR branch cannot. This matches our deploy trigger.
- **Permissions**: `ssm:SendCommand` is the sharp tool — anyone with it can run arbitrary shell as root on the target instance. We scope it two ways: the instance ARN is restricted to the one oracle box, and the document ARN is restricted to `AWS-RunShellScript` (blocks e.g. `AWS-RunPowerShellScript` or custom documents). `ssm:GetCommandInvocation` / `ssm:ListCommandInvocations` / `ssm:ListCommands` use `Resource: "*"` — not per-command (the command-id is only known after `SendCommand` returns).

### Why `SendCommand` is two separate statements

`ssm:SendCommand` is a [multi-resource action](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonsystemsmanager.html#amazonsystemsmanager-actions-as-permissions): IAM evaluates it against the **instance** ARN *and* the **document** ARN at the same time, and both must match an `Allow`. We need to express "instance X AND document Y", not "instance X OR document Y".

A single statement with both ARNs in the `Resource` array expresses OR (the semantics of IAM `Resource` lists), which fails the two-resource check. The earlier form of this template did exactly that:

```json
// DO NOT — denied with "no identity-based policy allows the ssm:SendCommand action on resource: instance/..."
"Resource": [
  "arn:aws:ec2:...:instance/<INSTANCE_ID>",
  "arn:aws:ssm:...::document/AWS-RunShellScript"
],
"Condition": { "StringEquals": { "ssm:DocumentName": "AWS-RunShellScript" } }
```

Splitting into two statements (one per resource) gives the evaluator an independent `Allow` for each check, which is the form AWS documents. The `ssm:DocumentName` condition was redundant belt-and-suspenders in the broken form and isn't needed now that the document ARN is scoped directly.

Diagnosed live during the first smoke test of the Tier 4 workflow; see PR #49 comments for context.
