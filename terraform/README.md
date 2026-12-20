# retro/terraform

> **The EC2 box is gone from this stack (Daatan/platform#76).** The live Oracul is the GCE VM
> `oracul` (project `daatan`) since 2026-12-05 (Daatan/platform#72). `aws_instance.oracle`, its
> Elastic IP and the DLM snapshot policy were removed from the code; the sections below that
> describe them are history. What this stack still manages: the Route53 records for `oracle.` and
> `bayes.daatan.com` (`eip.tf`), the Cognito pool of the MCP server (`cognito.tf`) and one
> Bedrock extractor alarm (`monitoring.tf`).
>
> - **The Route53 records no longer answer.** Since the name-server switch on 2026-12-14
>   (Daatan/platform#75) Cloud DNS serves `daatan.com`, and its `oracle` and `bayes` records are
>   in Daatan/platform `gcp/dns.tf`. The Route53 zone is kept unchanged for an NS rollback until at least
>   2026-12-21; a change made only there has no effect.
> - **The Bedrock alarm watches nothing.** The extractor left Bedrock on 2026-12-03
>   (Daatan/platform#69) and runs Gemini 3.8 Flash on Vertex AI since 2026-12-13 (retro#1180), so
>   `retro-extractor-invocation-client-errors` cannot fire on a prod call. Its sibling, the
>   zero-invocations alarm, sat in ALARM for that reason and was destroyed on 2026-12-20
>   (Daatan/platform#76). The live extractor-silence alert is Daatan/platform `gcp/monitoring.tf`
>   `oracul-extractor-vertex-invocations-zero`.

## State
- Backend: S3 `daatan-terraform-state`, key `retro/terraform.tfstate`, region `eu-central-1`.
- Locking: S3-native (`use_lockfile`). No DynamoDB table needed.
- Isolated from the daatan app states (`prod/`, `staging/` keys) and news-indexer.

## What's managed
- `aws_instance.oracle` — imported, not recreated. `lifecycle.prevent_destroy = true`
  guards the box against accidental replacement.
- The security group `sg-0c9c7cee5ebcf853d` ("openclaw-sg") is **referenced by id**, not
  managed here — it predates this stack.
- `eip.tf` — the Route53 A records for `oracle.` and `bayes.daatan.com`, pointing at the GCE VM's
  static address since the cutover. Until Daatan/platform#76 it also held the box's Elastic IP,
  and pointing the records back at it was the DNS half of a rollback. Since 2026-12-14 Cloud DNS
  answers for the zone, so these records are kept only for an NS rollback (see the note at the
  top).
- `cognito.tf` — the Oracul MCP Cognito user pool, domain, resource server, Google IdP and
  the `claude` / `m2m` app clients (see `docs/ORACLE_MCP.md`). Reads the Google OAuth client
  from SSM `/retro/prod/secrets/COGNITO_GOOGLE_OAUTH`; `plan` fails if that parameter is missing.
- `monitoring.tf` — the Bedrock extractor CloudWatch alarm `extractor_invocation_client_errors`,
  notifying an existing SNS topic looked up by name (its sibling `extractor_invocations_zero` was
  destroyed on 2026-12-20, Daatan/platform#76). It keys on `var.extractor_model_id` (`variables.tf`), which
  names Haiku 5.5 on Bedrock (`us.anthropic.claude-haiku-5-5`) since retro#1010, applied
  2026-10-21 (retro#1008). No extractor call has gone to Bedrock since 2026-12-03, so there is no
  Bedrock model id left to follow: see the note at the top.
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
