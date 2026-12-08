# retro/terraform

> **The EC2 box is fenced.** Since the step-3 cutover (2026-12-05, Daatan/platform#72) the live
> Oracul is the GCE VM `oracul` (project `daatan`). `oracle.` and `bayes.daatan.com` point at it
> (`eip.tf`). This stack still describes the EC2 box, which is kept only for a rollback, and the
> AWS resources around it. Its Bedrock-keyed pieces predate the extractor's move to Vertex AI
> (2026-12-03, Daatan/platform#69): see `docs/ORACLE_VARIABLES.md`, the 2026-12-03 entry.

Infrastructure-as-code for the **Oracul / TruthMachine EC2 box** (`i-00ac444b94c5ff9b2`)
— the EC2 instance that served `oracle.daatan.com` (Oracle FastAPI), `bayes.daatan.com`
(BayesOracle), and ran the `truthmachine.service` batch pipeline until the cutover.

This box was hand-provisioned and operated out-of-band (via `infra/*.sh` over SSM).
It was load-bearing for daatan (the forecast path calls it through `ORACLE_URL`), so it
was brought under terraform here to make it auditable and rebuildable.

## State
- Backend: S3 `daatan-terraform-state`, key `retro/terraform.tfstate`, region `eu-central-1`.
- Locking: S3-native (`use_lockfile`). No DynamoDB table needed.
- Isolated from the daatan app states (`prod/`, `staging/` keys) and news-indexer.

## What's managed
- `aws_instance.oracle` — imported, not recreated. `lifecycle.prevent_destroy = true`
  guards the box against accidental replacement.
- The security group `sg-0c9c7cee5ebcf853d` ("openclaw-sg") is **referenced by id**, not
  managed here — it predates this stack.
- `eip.tf` — the Elastic IP, which stays on the fenced box for a rollback, and the Route53 A records
  for `oracle.` and `bayes.daatan.com`. Since the cutover the records point at the GCE VM's
  static address, not at the EIP; pointing them back at the EIP is the DNS half of a rollback.
- `cognito.tf` — the Oracul MCP Cognito user pool, domain, resource server, Google IdP and
  the `claude` / `m2m` app clients (see `docs/ORACLE_MCP.md`). Reads the Google OAuth client
  from SSM `/retro/prod/secrets/COGNITO_GOOGLE_OAUTH`; `plan` fails if that parameter is missing.
- `monitoring.tf` — the Bedrock extractor CloudWatch alarms
  (`extractor_invocation_client_errors`, `extractor_invocations_zero`), notifying an existing
  SNS topic looked up by name. Both key on `var.extractor_model_id` (`variables.tf`), which has to
  follow every extractor model switch. It names Haiku 5.5 (`us.anthropic.claude-haiku-5-5`)
  since retro#1010, applied 2026-10-21 (retro#1008).
- `backup.tf` — daily DLM snapshots of the box (03:00 UTC, keep 7) plus the DLM execution
  role (Daatan/platform#42). Targets the **instance** by its `Name = truthmachine-pipeline`
  tag, because the root volume carries no tags — keep that tag on any rebuild.

## Usage
```bash
terraform init
terraform plan     # expect: No changes. Infrastructure matches configuration.
```
Never run `apply` for a change you have not reviewed in `plan`. Use `-target` for
surgical changes; never a blanket apply.

## Elastic IP (done 2026-08-27)
The box previously had only an **ephemeral** public IP (`3.120.185.111`), so a stop/start
would break `oracle`/`bayes` DNS. `eip.tf` now manages:
- `aws_eip.oracle` + `aws_eip_association.oracle` — address is now `3.122.48.104`
  (`eipalloc-05a6e2750d63d416e`), stable across stop/start
- `aws_route53_record.oracle` / `.bayes` — **imported**, not created, then repointed at the
  EIP. TTL lowered 300 → 60 first so the one-time address change drained in under a minute.

This unblocks any window that needs a stop, notably the retro#436 encrypted-root-volume swap.
