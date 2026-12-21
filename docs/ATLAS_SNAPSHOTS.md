# Atlas Snapshots — Backup & Restore

The pipeline holds ~14 MB of expensive-to-regenerate state on the Oracul box (the GCE VM `oracul` since 2026-12-05; the EC2 box before) that isn't in git:

- `data/atlas/` — per-cell `entry_*.json` + `cell_signal.json` (the aggregated LLM output per event × source).
- `data/vault2/` — raw articles + their extracted predictions (what the LLM calls actually produced).

Losing it would cost ~$0.05–$0.15 in re-run LLM fees (measured on Bedrock) plus ~a day of wall time to re-ingest and re-extract from scratch, *if* GNews/Brave quotas cooperate. This document describes the backup that makes that loss recoverable.

What is **not** backed up:

- `data/raw_ingest/` — re-fetchable from GNews/DDG. Cheap to regenerate.
- `data/pages/` — local scrape cache, disposable.
- `data/events/`, `data/sources/`, `data/progress.json` — tracked in git; always authoritative there.

## Where the snapshots live

Google Cloud Storage bucket `gs://oracul-atlas-snapshots-654644841675` (project `daatan`, `europe-west3`), since retro#1264. It is defined in Daatan/platform `gcp/storage.tf`: `snapshots/` expires after 30 days, soft delete is off, and only the VM's own service account `vm-oracul` can read and write it (`roles/storage.objectUser`). The VM reaches it with its metadata credentials; no key file is involved.

[`infra/snapshot_store.sh`](../infra/snapshot_store.sh) is the only file that names a cloud CLI. The four scripts below source it and pass object keys, and [`infra/gce_cutover.sh`](../infra/gce_cutover.sh) runs its functions for `check`, `restore` and `batch`'s write probe (since 2026-12-21). It reads one setting, `SNAPSHOT_STORE_URL` (`gs://…` or `s3://…`, default the GCS bucket above).

Until retro#1264 the store was S3 `truthmachine-atlas-snapshots-272007598366` (eu-central-1), written through the AWS bridge role. Its snapshots stay readable with `SNAPSHOT_STORE_URL=s3://truthmachine-atlas-snapshots-272007598366` until that bucket is deleted (Daatan/platform#76). The old setting `ATLAS_SNAPSHOT_BUCKET=<name>` still works and means `s3://<name>`.

## Topology

```
Oracul box (truthmachine.service; the GCE VM since 2026-12-05)
  ├── data/atlas/       ─┐
  └── data/vault2/      ─┴→ snapshot_atlas.sh  →  gs://oracul-atlas-snapshots-654644841675/
                                                    ├── latest.tgz                  (overwritten each cycle)
                                                    └── snapshots/<iso-ts>.tgz      (30d lifecycle expiry)
                                                                     ▲
  gce_cutover.sh restore (ec2_bootstrap.sh)  ←  restore_atlas.sh   ──┘
```

- **State archive** (`snapshots/state-<iso-ts>.tgz`, platform#42 item B): the small irreplaceable files — paper-bot ledgers (`data/polymarket_paper/` = the retro#620 scoreboard, `data/manifold_paper/`), `data/jev_values/`, the daatan-pushed resolution feedback / settlement-pin ledgers + their dedup caches, `data/*leaderboard*.json`, `data/resolution_tags.json`, `~/oracle-series/nodes.jsonl`, and the API's diskcaches (`settlement_verdict_cache`, whose loss would re-decide verdicts against daatan's one-way `settled` latch; `event_decomposition_cache`; `subject_card_cache`; `gatekeeper_shadow`; `extraction_memo`) plus `ec2_run.sh`'s rotation counters `ingest_offset` and `oracle_fill_turn` (Daatan/platform#72: the move to the GCE box restores from this archive). A few MB per cycle. Written by [`infra/snapshot_state.sh`](../infra/snapshot_state.sh) right after the atlas snapshot; SQLite diskcache files are copied with the sqlite3 backup API (WAL-safe). No latest pointer — [`infra/restore_state.sh`](../infra/restore_state.sh) takes the newest `state-*` key and restores only items missing locally. **Never put `.env*` or any secret in this bucket.**
- **Per-cycle archive** (`snapshots/<iso-ts>.tgz`): written on every successful extraction cycle, expires after 30 days. Purpose: point-in-time recovery (e.g. "restore state as of two days ago because today's batch was poisoned").
- **Latest pointer** (`latest.tgz`): overwritten each cycle, with no older versions kept. Every upload also lands as a `snapshots/<iso-ts>.tgz` first, so a corrupt `latest.tgz` is recovered from the newest good per-cycle archive. Purpose: one-object restore on boot.

Round-trip test, run in CI: `infra/tests/test_state_snapshot.sh`. A fake `aws` and a fake `gcloud` map both stores to local directories, so the real scripts run unmodified.

## Wiring

- **Backup** ([`infra/snapshot_atlas.sh`](../infra/snapshot_atlas.sh)) — called at the tail of `run_pipeline()` in [`infra/ec2_run.sh`](../infra/ec2_run.sh) on every cycle. Runs unconditionally after extraction; exits 0 non-fatally on any failure so a broken store never stalls the pipeline.
- **Restore** ([`infra/restore_atlas.sh`](../infra/restore_atlas.sh)) — called between data-dir creation (step 6) and service start (step 7) in [`infra/ec2_bootstrap.sh`](../infra/ec2_bootstrap.sh). Only restores if `data/atlas/` is empty (never clobbers a populated box). Exits 0 non-fatally if no snapshot exists (an empty store starts empty). That is the EC2 path. On the GCE VM the `restore` phase of [`infra/gce_cutover.sh`](../infra/gce_cutover.sh) runs it with `restore_state.sh` (Daatan/platform#72), against the store this page describes. Before it changes anything, it refuses unless the newest snapshots are newer than its `--after` time, and afterwards it checks that the ledgers and the verdict cache arrived, which the two scripts alone never report (they exit 0 on any failure). A rebuilt VM restores this way, with `--skip-extra` (`docs/ORACLE_DEPLOY.md`, "The cutover"). Running the two scripts by hand also works (Manual restore below).

## Setup

The bucket and its one IAM binding are Terraform in Daatan/platform `gcp/storage.tf`; there is nothing to create by hand. `gcloud` is the snap on the VM (`/snap/bin`); `snapshot_store.sh` adds `/snap/bin` to `PATH` because a systemd unit's `PATH` may not have it.

The first backup lands on the next pipeline cycle. To verify the path eagerly, run it once on the box over IAP:

```bash
gcloud compute ssh oracul --project daatan --zone europe-west3-a --tunnel-through-iap \
  --command 'sudo -u ubuntu HOME=/home/ubuntu bash /home/ubuntu/truthmachine/infra/snapshot_atlas.sh'
gcloud storage ls -l gs://oracul-atlas-snapshots-654644841675/
# expect: latest.tgz  snapshots/
```

## Operations

### Manual restore (e.g. to a new box)

```bash
# On a box whose service account can read the bucket
bash /home/ubuntu/truthmachine/infra/restore_atlas.sh
bash /home/ubuntu/truthmachine/infra/restore_state.sh
```

Both scripts are idempotent — neither overwrites what is already there, so you can run them defensively.

### Rollback to a specific point-in-time snapshot (or recover from a corrupt `latest.tgz`)

```bash
gcloud storage ls gs://oracul-atlas-snapshots-654644841675/snapshots/ | grep -v state- | sort | tail
# pick a timestamp, e.g. 2026-12-21T15-30-00Z
gcloud storage cp gs://oracul-atlas-snapshots-654644841675/snapshots/2026-12-21T15-30-00Z.tgz \
  /home/ubuntu/restore.tgz

# on the live box (the GCE VM `oracul`, over IAP):
# stop the service, wipe runtime state, extract, restart
sudo systemctl stop truthmachine
rm -rf /home/ubuntu/truthmachine/data/atlas /home/ubuntu/truthmachine/data/vault2
cd /home/ubuntu/truthmachine/data && tar -xzf /home/ubuntu/restore.tgz
sudo systemctl start truthmachine
```

## Cost

~22–31 MB (atlas) + a few MB (state) compressed per cycle, ~70 cycles/day, 30-day retention → ~50–70 GB steady state, ≈ $1.2–1.6/month at GCS Standard prices, paid from the GCP credit.

The S3 bucket was versioned, so `Expiration` alone never freed anything there (it grew to ~457 GB before platform#42 added `NoncurrentVersionExpiration` on 2026-10-24). The GCS bucket has no versioning and no soft delete, so its lifecycle rule frees the space the day an object expires.

## Known limitations

- **No encryption at rest beyond Google's default.** The atlas data is derived from public news articles, so this is acceptable; add a CMEK if the pipeline ever ingests private/restricted sources.
- **Single-region.** The bucket is in `europe-west3`, with the VM. Cross-region replication would add redundancy but also cost and complexity; skipped for now.
- **Snapshot is not atomic with git push.** If the pipeline commits `factum_atlas.html` at time T and then snapshots at T+δ with new extractions that landed in between, on restore we'd have cell entries that aren't reflected in `factum_atlas.html` yet. Safe — the next cycle's `render_atlas` run will pick them up.
