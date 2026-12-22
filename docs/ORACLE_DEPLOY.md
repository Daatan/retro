# Oracul API — Deploy

Zero-downtime deploy flow for the Oracul API. Since the step-3 cutover (2026-12-05,
Daatan/platform#72) the box is the GCE VM `oracul`. Before that it was the retro EC2 box.

> **The EC2 box was destroyed on 2026-12-13 (Daatan/platform#76).** Its Terraform resources
> (instance, Elastic IP, daily snapshots) and its deploy workflow `deploy-oracle.yml` are deleted
> from this repo. There is no EC2 rollback any more. Every passage below about the fenced box,
> `deploy-oracle.yml`, `confirm=EC2-ROLLBACK` or a rollback to EC2 is history, kept until the doc
> sweep in retro#1175 and retro#1183.

## Topology

One box (the GCE VM `oracul`; the EC2 box before 2026-12-05), **two independent checkouts** of this repo:

| Path | Role | Git lifecycle |
|------|------|---------------|
| `/home/ubuntu/truthmachine/` | Pipeline worktree — ingest loop, orchestrator, atlas render | `ec2_run.sh` commits `data/progress.json` + `factum_atlas.html`, rebases on `origin/main`, pushes. May accumulate unpushed commits when rebase fails. |
| `/home/ubuntu/oracle-api/`   | Oracle API worktree — FastAPI service under `oracle-api.service` | Deploys `reset --hard` to `origin/main`. Never diverges. |

Both checkouts read the same `data/` directory — it lives in the pipeline's tree, and the API's `.env` points `DATA_DIR=/home/ubuntu/truthmachine/data` at it. Data is shared, **code is not**. This is what lets auto-deploy stay trivial: the deploy script never has to reason about the pipeline's work-in-progress commits because it only touches the API checkout.

## Sidecar timers on the box

Three systemd oneshots share the Oracul box and are (re)installed by `deploy_oracle.sh` on every
deploy, each gated on a `ConditionPathExists=` credentials file, so a box without the key simply
never runs them. `metaculus-sync` waits for `/home/ubuntu/truthmachine/.env.metaculus` (never
provisioned — retro#619 is blocked, so that timer fires and skips). `polymarket-paper` waits for
`.env.polymarket-paper`, which its installer derives from the box's `ORACLE_API_KEYS` map, so it
runs as soon as the deploy lands; `manifold-paper` (retro#918) does the same with `.env.manifold-paper`
(entry `manifold-paper`, then `polymarket-paper`, then `metaculus`):

| Unit | Cadence | What | Docs |
|---|---|---|---|
| `metaculus-sync` | every 20 min (:00/:20/:40) | Submits Oracul forecasts to a Metaculus tournament | [`../metaculus/README.md`](../metaculus/README.md) |
| `polymarket-paper` | 00:30/06:30/12:30/18:30 UTC | **Paper** scoreboard on the Knesset-election Polymarket cluster; ledger under `data/polymarket_paper/`, served by `GET /pm/paper` (retro#620) | [`../polymarket_paper/README.md`](../polymarket_paper/README.md) |
| `manifold-paper` | **retired** (retro#918; ran 00:45/06:45/12:45/18:45 UTC) | **Paper** calibration scorecard on liquid Manifold binary markets (read-only, no account/key). Stopped after its pre-registered 150-market checkpoint did not meet its bar; its installer now only disables the timer. The ledger under `data/manifold_paper/` and `GET /manifold/paper` stay as the record | [`../manifold_paper/README.md`](../manifold_paper/README.md) |

Kill switch for any of them: `sudo systemctl disable --now <unit>.timer` on the box. That lasts only
until the next deploy, which re-runs the installer and re-enables the timer. To keep a timer off, make
its installer disable it, as `install_manifold_paper_timer.sh` does since retro#918. The installer runs
from the freshly reset checkout, so the deploy that ships the change applies it. Removing the
installer call from `deploy_oracle.sh` instead takes effect one deploy late, because each deploy runs
the copy of that script already on the box.

## systemd drop-ins (not synced by deploy)

Feature flags that differ from the `config.py` defaults are set on the live service by drop-ins
committed under `infra/oracle-api.service.d/`. `deploy_oracle.sh` does **not** copy them (nor the
`infra/oracle-api.service` unit itself) to `/etc/systemd/system/` — a committed drop-in is what
*should* be live, applied by hand:

```bash
sudo cp /home/ubuntu/oracle-api/infra/oracle-api.service.d/<file>.conf /etc/systemd/system/oracle-api.service.d/
sudo systemctl daemon-reload && sudo systemctl restart oracle-api
```

Each deploy compares the two sets and names every difference in its log (retro#1118, step 3
below): `WARN: drop-in drift: <file> differs from the committed copy`, `… is committed but not
installed`, `… is installed but not committed`, then a count. File names only, never content: the
deploy log is the public Actions log. It is a warning, never a sync, and it is expected while a
drop-in is parked on purpose or not applied yet (see the table's notes).

The check warns both ways (`infra/deploy_oracle.sh`, `dropin_drift`): once for every committed
file that is not installed, and once for every installed file that is not committed. So on the
GCE VM every deploy prints these expected warnings:
- `zz-gce-adc.conf is installed but not committed`. It is committed, but in
  `infra/gce/oracle-api.service.d/`, which the check does not read.
- `… is committed but not installed` for each file in the `PARKED` list of
  `infra/gce_bootstrap.sh`, which is kept equal to the VM's not-installed set. Today that is
  `jev-shadow-enabled.conf` (parked since 2026-11-23), `jev-alt-enabled.conf` (since 2026-12-09)
  and `gatekeeper-shadow-vertex.conf` (since 2026-12-13). See the table for each.

The parked files are uninstalled on purpose: never "fix" their warnings by installing one. Each
is a re-enable decision of its own, and the table says what it would do (the gatekeeper shadow,
for one, would compare the live gate's model with itself and store third-party article text for
nothing).

Until 2026-12-06 `relevance-cache.conf is committed but not installed` was expected too:
retro#1099's drop-in was installed by hand on the VM at 09:26 UTC that day (see the table). Any
warning not listed above is real drift, and so is a `PARKED` list the VM does not match.

Rollback: delete the file on the host, daemon-reload, restart. What is actually running is the
`event=stage_modes` line each worker logs at startup (`docs/ORACLE_VARIABLES.md`, retro#866).
`/relevance`'s model and Flex tier are not stages, so they are not on that line: they are in the
`event=relevance_config model=… flex=… flex_timeout=…` startup line (retro#1098).

Every setting, not just the stages: since retro#1118 each worker also logs
`event=effective_config scope=api|tm name=… source=… value=…`, one line per `ApiSettings` and
`tm.config` field that is off its code default or set explicitly, then an
`event=effective_config_summary` line per scope (`forecast_api/effective_config.py`). `source` is
`dropin:<file>` when the process holds the value the installed drop-in in
`/etc/systemd/system/oracle-api.service.d/` assigns; `env` when it comes from the environment with
no drop-in for it (from `/home/ubuntu/truthmachine/.env`, the unit's `EnvironmentFile`); `env
dropin_overridden=<file>` when a drop-in assigns a different value, because the `EnvironmentFile`
outranks a drop-in's `Environment=`, so that drop-in is not what runs. A key, token, secret,
password or credential field logs `secret=1` instead of a value; any secret value is masked out of
the other values, and so are URL userinfo and query values. The log is report-only and fail-open.

```bash
grep 'event=effective_config ' /home/ubuntu/truthmachine/oracle_log.txt | tail -n 60
```

| Drop-in | Sets | Issue |
|---|---|---|
| `extractor-model.conf` | `EXTRACTOR_MODEL` = Haiku 5.5 on Bedrock. An explicit pin; the shared default is the same model on Vertex AI since retro#1102 step 5, and `vertex-claude-extractor.conf` overrides this file. Haiku 4.5 until retro#921; the rollback line is in the file. | retro#921 |
| `precursor-match-enabled.conf` | `PRECURSOR_MATCH_ENABLED=true` | retro#608 |
| `retry-relaxed-search-enabled.conf` | `RETRY_RELAXED_SEARCH_ENABLED=true` | retro#621 |
| `jev-shadow-enabled.conf` | `JEV_SHADOW_ENABLED=true`. **Parked, not live:** off on the box since 2026-11-23 10:35 UTC (Mark's call 2026-11-19, cost). The file sits in `/etc/systemd/system/oracle-api.service.d.parked/` as `jev-shadow-enabled.conf.off-20261119`; `stage_modes` reads `jev_shadow=off`. Only pass 2 stopped: the skip-gate's pass 1 and the `evidence_class` corrector keep running. To re-enable, move the file back, daemon-reload, restart. Rows already logged stay (retro#942). | retro#840, retro#849 |
| `jev-gate-enabled.conf` | `JEV_GATE_ENABLED=true` (shadow; not `JEV_GATE_ENFORCE`) | retro#850 |
| `jev-gate-enforce.conf` | `JEV_GATE_ENFORCE=true`, `JEV_GATE_THRESHOLD=0.15`: Gemini Decision 1's scale since retro#1188 (it was 0.07, Jev's, before the switch; a switch back to Jev sets 0.07 again). A question with "not", "no", "never", "cannot" or "n't" never skips an article | retro#850, retro#1188, retro#1213 |
| `jev-openrouter.conf` | Jev URL/model = OpenRouter for the legacy path only, so inert while `JEV_PROVIDER` is set (it is, in `oracul-env`). Since Daatan/platform#108 that path's only key is `TYPESAFE_API_KEY`: to reach OpenRouter set `JEV_PROVIDER=openrouter` instead | retro#901, platform#108 |
| `jev-class-enabled.conf` | `JEV_CLASS_ENABLED=true`, `JEV_CLASS_ENFORCE=true` | retro#851 |
| `jev-alt-enabled.conf` | `JEV_ALT_ENABLED=true`: the gate's pass 1 and the class corrector's requests also go to `JEV_ALT_PROVIDER` (default `gemini-decision`), log-only (`event=jev_gate_alt`, `event=jev_class_alt`). Needs `GEMINI_DECISION_API_KEY` in the environment (`oracul-env` version 4 on). **Parked, not live:** it ran on the GCE VM from 2026-12-09 07:49 UTC until the switch to `gemini-decision` the same morning ("Switching the Jev provider" below), whose shadow it was, and it is back in `gce_bootstrap.sh`'s `PARKED` list. Installed now it sends nothing while `JEV_ALT_PROVIDER` names the live provider; to compare Jev against the live Decision 1, set `JEV_ALT_PROVIDER=openrouter` beside it (the file's header). What runs is the `event=stage_modes` line (`jev_alt=`). | retro#1188 |
| `jev-segment-v2.conf` | `JEV_SEGMENT_V2=true` | retro#943 |
| `pool-shadow-a.conf` | `POOL_SHADOW_A_ENABLED=true` (log-only Jev-weighted pool shadow; live since 2026-10-17) | retro#955 |
| `relevance-model-vertex.conf` | `RELEVANCE_MODEL` = Gemini 3.5 Flash-Lite on Vertex + `VERTEXAI_PROJECT`/`VERTEXAI_LOCATION`/`GOOGLE_APPLICATION_CREDENTIALS` (WIF config, no key). `/relevance` only. **Live since 2026-10-30 11:15 UTC.** WIF config at `/home/ubuntu/.config/gcloud/oracul-wif.json` (the EC2 box). On the GCE VM, `zz-gce-adc.conf` unsets that path, so Vertex calls use the VM's own service account ("GCE standby" below). | retro#1038 |
| `relevance-flex.conf` | `RELEVANCE_FLEX_ENABLED=true` + `RELEVANCE_FLEX_TIMEOUT_SECONDS=25`: `/relevance`'s Vertex calls on `short_form` requests go to Flex PayGo (half price, ~7–10 s), falling back to one standard call on any Flex failure; other `/relevance` requests keep the standard tier. Needs `relevance-model-vertex.conf`. **Applied 2026-12-04 11:55 UTC**, after news-indexer's lane concurrency (ni#547) went live (retro#1100). | retro#1098 |
| `relevance-cache.conf` | `RELEVANCE_CACHE_ENABLED=true`: `/relevance`'s `short_form` calls cite a Vertex AI explicit context cache holding the fixed ~4.2k tokens of prompt **v4-sf2** (one cache per worker, billed at a tenth of the input price); only the post and claim go per call. A prompt change as well as a billing one: verdicts report `v4-sf2`. Any cache failure answers through the ordinary `v3-r1` call. Needs `relevance-model-vertex.conf`; independent of `relevance-flex.conf`. **GCE VM only, applied by hand after the platform#72 cutover** (Mark's call 2026-12-05). **Applied 2026-12-06 09:26 UTC** (retro#1099). Not in `gce_bootstrap.sh`'s `PARKED` list; the file holds the IAP one-liner, the checks and the rollback rule. | retro#1099 |
| `vertex-claude-sonnet.conf` | `REQUEST_MODEL_MAP` = daatan's Bedrock Sonnet 5.5 id → `vertex_ai/claude-sonnet-5-5@default`, + `CLAUDE_VERTEX_LOCATION`/`VERTEXAI_PROJECT`/`GOOGLE_APPLICATION_CREDENTIALS`. Moves daatan's evidence second opinion (a `/forecast` body `model`) to Vertex AI. **Applied 2026-12-03 14:12 UTC** (Daatan/platform#69). **Since 2026-12-14 the target is `vertex_ai/gemini-3.1-pro-preview`** (Daatan/daatan#2542): re-copy the file and restart. | Daatan/platform#69, Daatan/daatan#2542 |
| `vertex-claude-extractor.conf` | `EXTRACTOR_MODEL=vertex_ai/gemini-3.8-flash` + the same three Vertex variables. Sorts after `extractor-model.conf`, so it wins over the Bedrock pin. **Live since 2026-12-03 14:39 UTC** (Daatan/platform#69) with `vertex_ai/claude-haiku-5-5@default`; **Gemini 3.8 Flash since 2026-12-13** (retro#1180, plan Daatan/platform#112), at thinking level `low` (`extractor_reasoning_effort`) and `extractor_max_tokens` 32000, both from `pipeline/models.yaml`. The file name is historical. **Rolling back to a Haiku: also set `SUBJECT_GATE_ENFORCE_ALL=true`** in `~/truthmachine/.env`, next to `SUBJECT_GATE_ENFORCE`, before the restart. The narrower subject gate was measured on Gemini only (retro#1250). | Daatan/platform#69, retro#1180 |
| `vertex-claude-judge.conf` | `JUDGE_MODEL=vertex_ai/claude-haiku-4-5@20251001` + the same three Vertex variables. **Applied 2026-12-03 23:46 UTC**, last (fail-open judges: see its header). The judge-keyed stores alias this id to the Bedrock one (`cache_model_id.py`), so cached verdicts carry over. | Daatan/platform#69 |
| `verifiers-gemini.conf` | `SETTLEMENT_VERIFIER_MODEL` and `PREMISE_VERIFIER_MODEL` = `vertex_ai/gemini-3.8-flash`, each with `*_MAX_TOKENS=2000` and `*_REASONING_EFFORT=low`; `SETTLEMENT_VERDICT_CARRYOVER_MODEL` and `SUBJECT_GATE_MODEL` = `vertex_ai/claude-haiku-4-5@20251001`. Moves the settlement verifier (**enforce**) and the premise verifier (shadow) off Haiku 4.5. The carry-over keeps the verdicts Haiku 4.5 remembered (the store keys on the model, and a flipped veto pins for good); the subject card stays on Haiku 4.5, which it would otherwise leave with the verifier. Needs `relevance-model-vertex.conf` and `vertex-claude-judge.conf`. **Live since 2026-12-14 13:34 UTC** (Mark's go; Daatan/docs `models.md`). The file holds the `.env` precheck, apply, verify and rollback steps. | retro#1225, Daatan/platform#112 |
| `query-distill-vertex.conf` | `QUERY_DISTILL_MODEL=vertex_ai/gemini-3.5-flash-lite`: `/forecast`'s search-keyword distillation moves off Nova Micro to `/relevance`'s model. The model only; needs `relevance-model-vertex.conf` for the Vertex variables. The live gatekeeper (`GATEKEEPER_MODEL`) is not touched. **Applied 2026-12-04 08:41 UTC.** | Daatan/platform#69 |
| `gatekeeper-shadow-vertex.conf` | `GATEKEEPER_SHADOW_MODEL=vertex_ai/gemini-3.5-flash-lite`: a log-only second verdict on every article `/forecast`'s live gate judges itself (`event=gatekeeper_shadow`; disagreements stored under `data_dir/gatekeeper_shadow` for labelling). The model only; needs `relevance-model-vertex.conf`. Live 2026-12-04 10:21 UTC to 2026-12-13; **removed from the host when the live gate moved** (a shadow on the live model compares it with itself). | Daatan/platform#69 |
| `gatekeeper-vertex-forecast.conf` | `GATEKEEPER_MODEL=vertex_ai/gemini-3.5-flash-lite`: `/forecast`'s live gatekeeper moves off Nova Micro to `/relevance`'s model. The model only; needs `relevance-model-vertex.conf`. Measured first on eight days of live shadow (4,379 pairs, 94.3% agreement) and blind labels on the 255 disagreements (mistakes: Nova 169, Flash-Lite 86). **Live since 2026-12-13** (Mark's go). Rollback: delete the file, daemon-reload, restart. | Daatan/platform#69 |
| `resolution-shadow-credibility.conf` | `RESOLUTION_SHADOW_CREDIBILITY_ENABLED=true`: per-source credibility from the resolution board (shrunk Brier over real resolutions) instead of the frozen vault (ORACLE_VARIABLES.md §9). Mark's decision 2026-12-21. Needs retro#1270 and retro#1271 live and the VM's board replayed with retro#1271 (check in the file's header). Applied by hand on Mark's go; the time is in retro#1263. Turning it off stops new weights only. | retro#1263 |

## Claude on Vertex AI (Daatan/platform#69)

The three `vertex-claude-*.conf` drop-ins above move one Claude role each from Bedrock to the same
model on Vertex AI, with the keyless WIF credential `relevance-model-vertex.conf` already uses. None
sets `VERTEXAI_LOCATION` (that would move `/relevance`'s Gemini too); they set
`CLAUDE_VERTEX_LOCATION`, which applies to `vertex_ai/claude-*` calls only
(`docs/ORACLE_VARIABLES.md`, 2026-12-03). It is one value for the whole process, so all Claude
roles on Vertex share one location, and the three files must carry identical Vertex variables (a
test enforces it; change all three together). Each file's header has its apply, verify and
rollback steps. Before any of them:

1. The model is enabled for the project in Vertex AI Model Garden. Until it is, every call fails.
2. `api/scripts/smoke_claude_vertex.py` passes for that role on the box, as ubuntu, with that drop-in
   loaded (`--dropin`). It makes real calls through the production code path and writes nothing.

Apply them one at a time, each only after the previous one has run cleanly:

1. `vertex-claude-sonnet.conf`: a single daatan caller (the evidence second opinion), and the
   caches it re-fills are keyed on its own model, so no other request is affected.
2. `vertex-claude-extractor.conf`: the live extractor. Watch `token_usage.cache_read_tokens` and
   extraction errors on `/forecast` responses.
3. The batch lane (`truthmachine.service`), **applied 2026-12-03 23:38 UTC**: `infra/truthmachine.service.d/vertex-claude-batch.conf`
   set `EXTRACTOR_MODEL=vertex_ai/claude-haiku-5-5@default` then, and `vertex_ai/gemini-3.8-flash`
   since 2026-12-13 (retro#1180, the same switch as the live lane),
   `AGGREGATOR_MODEL=vertex_ai/claude-haiku-4-5@20251001` and the same three Vertex variables
   (a test keeps them equal to the oracle-api files). It is a drop-in on the batch unit, not lines
   in `/home/ubuntu/truthmachine/.env`. `ec2_run.sh` runs `set -a; source .env`, which overrides
   only what `.env` sets, so a unit variable survives whenever `.env` does not set it. That keeps
   the secrets file unedited. It also leaves `oracle-api` alone: `.env` is its `EnvironmentFile`
   too and outranks every oracle-api drop-in. Install it from the truthmachine checkout,
   `/etc/systemd/system/truthmachine.service.d/`, `daemon-reload`, then restart `truthmachine`
   **between two cycles** (`pipeline_log.txt` ends with `Cycle done. Sleeping 300s`). Before
   that, `.env` must set none of its five variables, and the smoke script must pass with the batch
   lane's own interpreter: `pipeline/.venv/bin/python api/scripts/smoke_claude_vertex.py --dropin
   infra/truthmachine.service.d/vertex-claude-batch.conf --roles extractor,aggregator`. The file
   header has the exact commands, verification and the one-time cost: every negative marker
   (`gate_rejected` and `no_predictions`) stamped with the Bedrock id re-runs once, gatekeeper
   first, then the extractor for those that pass.
4. `vertex-claude-judge.conf`, last, **applied 2026-12-03 23:46 UTC**. The settlement verifier and subject card fail open, so watch
   `event=settlement_verifier_error` / `event=subject_card_error` after the restart. The settlement
   verdict, subject card and event decomposition stores hash the model id into their keys;
   `api/src/forecast_api/cache_model_id.py` maps the Vertex id of Haiku 4.5 to the Bedrock one for
   the key only, so the switch keeps every cached verdict instead of re-deciding it against
   daatan's one-way `settled` latch (Mark's choice on Daatan/platform#69, 2026-12-03). Install it
   only after that alias is deployed. A cache hit shows as `cached=` on the
   `event=settlement_verifier` line.

Rollback of the extractor step is deleting that drop-in, `daemon-reload` and a restart of
`oracle-api`: `extractor-model.conf` names the Bedrock id. For the judge and the batch steps,
set the model line in the drop-in to the Bedrock id instead (the lines are in each file's
rollback note), then `daemon-reload` and a restart (`truthmachine`: between two cycles). Since
retro#1102 step 5 the defaults are the Vertex ids, so deleting those two files no longer
returns to Bedrock. No step edits `.env`.

### The Nova stages (Daatan/platform#69, 2026-12-04)

Two Nova Micro stages move to Gemini 3.5 Flash-Lite, the model `/relevance` runs, each with its own
drop-in so each rolls back alone. The smoke script has a role for each (`--roles distill`,
`--roles gatekeeper`); the file headers have the exact commands.

1. `/forecast`'s query distillation: `infra/oracle-api.service.d/query-distill-vertex.conf` sets
   `QUERY_DISTILL_MODEL` only. Unset, it follows `GATEKEEPER_MODEL`. On the 30 most recent
   questions both models answered every call; Flash-Lite kept to 4–6 words where Nova ran to 9.
2. The batch lane's gatekeeper, **applied 2026-12-04 10:21 UTC**: `infra/truthmachine.service.d/gatekeeper-vertex-batch.conf` sets
   `GATEKEEPER_MODEL` and `VERTEXAI_LOCATION=global` (Flash-Lite is served from `global` only),
   plus the project and credential `vertex-claude-batch.conf` carries. On 303 batch vault
   articles, judged against blind Claude Sonnet 5.5 labels from the same prompt: Nova Micro 15
   false rejects and 55 false passes as recorded, Flash-Lite 13 and 15. Negative markers are keyed
   on `gatekeeper_model`, so every Nova-stamped one re-runs once on the switch (and on a rollback).
   Gemini's context window is 1,048,576 tokens; an article over it is recorded as unprocessable
   (`no_predictions`, not `failed`), as Nova's overflow already was (retro#1152).

`/forecast`'s live gatekeeper (oracle-api `GATEKEEPER_MODEL`, for articles whose caller supplies
no verdict) moved to Flash-Lite on 2026-12-13 (`infra/oracle-api.service.d/gatekeeper-vertex-forecast.conf`),
after a log-only shadow judged the same inputs on both models from 2026-12-04
(`gatekeeper-shadow-vertex.conf`, `GATEKEEPER_SHADOW_MODEL`, `event=gatekeeper_shadow`;
`docs/ORACLE_VARIABLES.md`). Still on Nova: the Jev gate A/B
rewrite (`JEV_GATE_AB_MODEL`). Also on Bedrock: a caller's own `/llm` model (daatan's Nova Pro leg until daatan dropped it
on 2026-12-13, Daatan/daatan#2550) and `CALIBRATE_EDGES_MODEL` (offline, env per run).

## Switching the Jev provider (retro#901)

Jev-API calls (skip-gate, shadow, `evidence_class` corrector) go to the preset `JEV_PROVIDER`
names. Each process reads it from its environment once (`resolve_provider()` in
`api/src/forecast_api/jev_shadow.py`). Since Daatan/platform#108 there is no SSM parameter and no
60 s re-read, and `infra/jev-provider.sh`, which wrote that parameter, is gone. On the GCE VM
`oracul` the `.env`, written from Secret Manager `oracul-env`, sets `JEV_PROVIDER`
(`gemini-decision` since the retro#1188 switch, `openrouter` before).

Switching on the VM therefore means three steps:
1. a new `oracul-env` version with the new `JEV_PROVIDER` line, and the provider's key if that
   version does not carry it yet;
2. the VM's `.env` rewritten from it;
3. a restart of `oracle-api` (restart, not reload: an environment change needs a restart).

If the new provider is `typesafe`, the same version must carry `TYPESAFE_API_KEY`. Never leave
that key set next to another provider (the key precedence hazard below; Daatan/platform#81).

`infra/gce_bootstrap.sh` writes `.env` from `oracul-env`. On 2026-12-05 a standby dispatch of
`deploy-oracle-gce.yml` ran it. On the active VM that workflow runs `deploy_oracle.sh` instead,
which does not re-read `oracul-env`. A procedure for step 2 on the active VM is still to be
written (retro#1183).

| Name | Endpoint | Model | Key (env var) | Calibrated |
|---|---|---|---|---|
| `typesafe` | api.typesafe.ai | `jev-1.13.0` | `TYPESAFE_API_KEY` | yes |
| `openrouter` | openrouter.ai `/api/v1/systemone` | `typesafe/jev-1.13` | `OPENROUTER_JEV_API_KEY` | yes |
| `clef-flash` / `clef` | Cloudflare Workers AI | `clef-flash` / `clef` | `CLOUDFLARE_AI_API_TOKEN` (+ `CLOUDFLARE_ACCOUNT_ID`) | **no** |
| `gemini-decision` | generativelanguage.googleapis.com `/v1beta/decisions` | `gemini-decision-1` | `GEMINI_DECISION_API_KEY` | yes, since 2026-12-09 (gate threshold 0.15) |

An uncalibrated provider runs **log-only**: the gate logs `enforce=False` and the class corrector
only logs, whatever the flags say. Each calibrated provider has its own threshold scale: 0.07 for
Jev 1.13, 0.15 for Gemini Decision 1, which scores higher on the same article. `JEV_GATE_THRESHOLD`
(`jev-gate-enforce.conf`) therefore changes with `JEV_PROVIDER`, in the same restart. Each process
logs `event=jev_provider name=… source=…` once, when it first resolves the provider; served versions
stay in `event=jev_model`. Without `JEV_PROVIDER`, the explicit `JEV_SHADOW_API_URL` / `JEV_MODEL`
apply, with the `TYPESAFE_API_KEY` key. Presets live in `api/src/forecast_api/jev_shadow.py`
`PROVIDERS`.

**A second provider, log-only (retro#1188).** To measure a provider on live traffic without
switching, leave `JEV_PROVIDER` alone and set `JEV_ALT_ENABLED=true` (drop-in
`jev-alt-enabled.conf`), with `JEV_ALT_PROVIDER` naming a preset (default `gemini-decision`).
The gate's pass 1 and the class corrector's requests then also go to that provider from a
background task. `event=jev_gate_alt` logs its `max_noul` beside the live one and Haiku's `n_preds`;
`event=jev_class_alt` logs its class per claim. A content-filter refusal logs `status=blocked` /
`blocked_n`, not an error. The alternative's key comes from its own env var; on the GCE VM that
means a `GEMINI_DECISION_API_KEY` line in `.env` (the three steps above).
`gemini-decision` speaks Google's wire format: `_post` sends the state as a JSON string in
`input`, renames noul criteria to `true_description`/`false_description`, and reads
`usage.total_input_tokens`. Only the gate and the class requests are adapted, not pass 2.
When `JEV_ALT_PROVIDER` names the live provider, nothing is sent: the same request would be paid
for twice.

**The switch to Gemini Decision 1 (retro#1188).** Decided by Mark on 2026-12-09. On the VM, one
restart applies all of it:
1. a new `oracul-env` version with `JEV_PROVIDER=gemini-decision`; it already carries
   `GEMINI_DECISION_API_KEY` (version 4 on);
2. the same line in the VM's `.env`;
3. `jev-gate-enforce.conf` with `JEV_GATE_THRESHOLD=0.15`;
4. `jev-alt-enabled.conf` removed, since its default alternative is now the live provider. It is
   back in `gce_bootstrap.sh`'s `PARKED` list.

Then check `event=jev_provider name=gemini-decision source=env calibrated=True`, and `event=jev_gate`
lines with `threshold=0.15 enforce=True`. A content-filter refusal on the live gate fails open,
like any error: Haiku extracts the article and the line says `status=blocked`. The watchdog counts
those as neither ok nor error. Decision 1 refused 8 of 55 Hebrew political articles on the offline
bench, and none in the first live hour. Rollback: `JEV_PROVIDER=openrouter` in both places,
`JEV_GATE_THRESHOLD=0.07`, restart. The OpenRouter key stays in `oracul-env` for that.

**Key precedence hazard.** `forecaster.py` passes `settings.typesafe_api_key` to every Jev call,
and a non-empty value wins over the active provider's own key. Setting `TYPESAFE_API_KEY` in the
service environment would therefore send the TypeSafe key to whichever provider is live
(OpenRouter, Cloudflare). Prod leaves it unset, so each provider reads its own key from the
environment (on the GCE VM, `oracul-env`; Daatan/platform#81, #108).

## GCE standby (Daatan/platform#72)

Since the step-3 cutover on 2026-12-05 (AWS exit, Daatan/platform#68), the Oracul runs on the GCE
VM `oracul` (project `daatan`, zone `europe-west3-a`). `oracle.` and `bayes.daatan.com` point at it,
and only it runs the batch loop, the sidecar timers and the oracle-series cron. Merges deploy it
(`deploy-oracle-gce.yml`). The EC2 box was fenced at the cutover and destroyed on 2026-12-13
(Daatan/platform#76).

The rest of this section describes how the VM was brought up as a standby. The "Until the cutover"
rules apply again to any new standby, such as a rebuilt VM.

`infra/gce_bootstrap.sh` makes the VM a standby for the API only. It does five things:

- syncs the checkout and the venv;
- writes `/home/ubuntu/truthmachine/.env` from Secret Manager `oracul-env`, a byte copy of the EC2
  box's file that only the VM's own service account can read;
- installs `oracle-api.service`;
- installs the committed drop-ins, minus the parked ones (`PARKED` in the script);
- installs `infra/gce/oracle-api.service.d/zz-gce-adc.conf`.

That last drop-in unsets `GOOGLE_APPLICATION_CREDENTIALS`, so Vertex calls use the VM's service
account rather than the EC2 box's WIF file. The bootstrap enables nothing. With `--start`, it starts
the API and checks `/health` and the environment of the running processes. Usage is in the
script's header. `infra/tests/test_gce_bootstrap.sh` pins what the script must never do.

Until the cutover, on the VM:

- Never install or start `truthmachine.service`, a sidecar timer or the oracle-series cron. The batch
  loop pushes to `main`, and the timers write the same ledgers. Two copies of either overwrite each
  other.
- Run `deploy_oracle.sh` only with `--probe-only`. A real deploy starts the API. Before the guard
  below, it also re-ran the sidecar installers, which `enable --now` the timers.
- Deploy the VM with `deploy-oracle-gce.yml`. Dispatch it by hand from `main`; the `ref` input picks
  the commit. It connects over IAP with OS Login as `gha-retro@daatan`, through the same Workload
  Identity provider daatan's GCP deploy uses, so no SSH port and no AWS are involved. It reads the
  VM's mode first. On a standby (no `/etc/oracul/active`), it runs `gce_bootstrap.sh` at the ref
  without `--start`: checkout, venv, `.env`, unit and drop-ins are synced, and nothing starts. Once
  the cutover has created the marker, it sends the command `deploy-oracle.yml` sends over SSM. Nothing
  creates the marker except the cutover. Until the cutover's fence step, `deploy-oracle.yml` deploys the EC2
  box on every merge; see "The EC2 fence" below.
- Expect every key from `.env` alone. Since Daatan/platform#108 the code reads secrets from the
  environment only, so a key missing from `oracul-env` is missing everywhere. Like any missing
  secret it fails open: the provider is skipped, with an `event=search_secret_missing` line.
  BigQuery needs no key on a GCE VM: it uses the VM's own credentials. (Before #108 `_secret()`
  fell back to SSM Parameter Store, which a standby could not read; Daatan/platform#81 moved the
  Oracul's keys into `oracul-env` on 2026-12-05.)

The rehearsal of 2026-12-05 shows what that means in practice. `/health` and the `--probe-only`
probe (`/relevance` on Gemini via the VM's service account) passed. One `/forecast` returned 200 in
30 s with 7 of 10 articles used. The extractor ran (Claude on Vertex), and so did the live gate
(Bedrock, through the bridge). Search came from Brave alone; nine SSM-backed keys were missing
(search providers, news-indexer, the BigQuery credential). Jev's gate and corrector ran with `status=no_key`, failing open. Total RSS was 636 MB at
start and 785 MB after the forecast, out of 1960 MB.

`deploy_oracle.sh` also guards the timers itself (step 2a). On GCE (DMI product name
`Google Compute Engine`) without `/etc/oracul/active`, it installs no sidecar timer, in a deploy or
in a rollback, and logs `GCE standby (no /etc/oracul/active): sidecar timers not installed`. On the
EC2 box, and wherever the product name cannot be read, nothing changes. This is a safety net for a
by-hand run, and the `--probe-only` rule above stands: a real deploy would still start the API. As
with any change to the script, each box runs the copy already in its checkout, so the guard
protects the VM only once its checkout holds it. `gce_bootstrap.sh` syncs that checkout.

### The cutover (`infra/gce_cutover.sh`)

`infra/gce_cutover.sh` makes the VM the live Oracul, one phase per call. The runbook on
Daatan/platform#72 says when each phase runs and what happens on the EC2 box and in DNS in between.
Every phase refuses to run anywhere but the VM `oracul`. Each one is idempotent, and `--dry-run`
prints what it would do and changes nothing.

| Phase | What it does |
|---|---|
| `check` | Read-only. Reports what the window still needs: certs, push access for the batch tree, and how fresh the snapshots in the snapshot store are (`latest.tgz`, the newest `state-*.tgz`, `cutover/extra.tgz`). |
| `certs` | Gets Let's Encrypt certs for `oracle.` and `bayes.` by DNS-01 through Route 53, so they exist before the names point at the VM. The bridge role may write only those two `_acme-challenge` TXT records. Done 2026-12-05; they expire 2027-03-05. |
| `certs --webroot` | Run after the DNS flip. Switches renewal to HTTP-01 through nginx's `/var/www/certbot`, which needs no DNS provider and no cloud credential, so the certs no longer depend on Route 53 or the bridge. Refuses while a name does not resolve to the VM. Done 2026-12-06 (W9); `certbot renew --dry-run` passes for both certs. Both forms of `certs` also install the deploy hook that reloads nginx after a renewal (see below). |
| `web` | Installs the committed nginx vhosts from the API checkout and starts nginx. Safe before the window, because nothing points at the VM yet. |
| `restore --after <UTC>` | Resets the batch tree's tracked files to `origin/main`. Moves the VM's rehearsal state to `/home/ubuntu/cutover-aside-<ts>/` (nothing is deleted). Restores atlas/vault2, the state archive and `cutover/extra.tgz` from the snapshot store, then checks the result. Refuses on a live box, while the API runs, and unless all three objects are newer than `<UTC>`, the end of the old box's final snapshot. In a rebuild, `<UTC>` is a time just before the snapshot times `check` prints, and `--skip-extra` is needed (below). |
| `activate --yes-cut-over` | Creates `/etc/oracul/active` and starts `oracle-api`. Checks `/health`, the process environment and the functional probe. |
| `batch` | Refuses without the marker, without push access, and unless the VM can write the snapshot store: it writes and deletes `snapshots/.gce-write-probe` as `ubuntu`, because the loop's snapshot scripts only log a failed upload. Resets the batch tree, syncs its venv, and installs `truthmachine.service` with the committed drop-ins plus `infra/gce/truthmachine.service.d/zz-gce-adc.conf`. Then starts it, the sidecar timers and the oracle-series cron. This is how a rebuilt VM gets the batch loop. |

**Cert renewal on the VM.** `certbot.timer` renews by HTTP-01 through `/var/www/certbot`.
- **Why a hook:** the certs came from `certbot certonly`, which has no installer, so certbot itself
  never reloads nginx, and nginx keeps serving the old cert from memory. The EC2 box's
  `certbot --nginx` installer did the reload.
- **The hook:** `infra/gce/certbot-deploy-reload-nginx.sh`, installed by both forms of `certs` as
  `/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh`.
  - certbot runs it once for each cert it actually renewed.
  - It tests the nginx config and then reloads nginx. With a broken config it leaves nginx as it
    is and exits non-zero, which certbot logs.
  - While nginx is not running (a standby before `web`), it does nothing.
- **Installing it on a VM that already has its certs:** re-run `certs --webroot` (idempotent).
  `check` reports a missing hook.
- **Testing it end to end without a real renewal:** `sudo certbot renew --dry-run --run-deploy-hooks`.
- **Dates:** the certs expire on 2027-03-05, and the timer renews them about 30 days earlier,
  around 2027-02-03.
- **Which cert is being served:**
  `openssl s_client -connect oracle.daatan.com:443 -servername oracle.daatan.com </dev/null | openssl x509 -noout -enddate`.

**The snapshot store.** `check`, `restore` and `batch`'s write probe use the store the batch loop
writes: `infra/snapshot_store.sh`, GCS `oracul-atlas-snapshots-654644841675` since retro#1264
(`docs/ATLAS_SNAPSHOTS.md`). The script resolves the store once per run and hands it to every store
call and to both restore scripts, so `restore` restores from the store it checked. Every store call
runs as `ubuntu`, the identity the loop writes with. To read another store, pass it through sudo:
`sudo env SNAPSHOT_STORE_URL=s3://<bucket> bash /home/ubuntu/oracle-api/infra/gce_cutover.sh check`.
Until 2026-12-21 these three steps read and wrote S3 through the AWS bridge.

`cutover/extra.tgz` was a one-off upload from the EC2 box in the 2026-12-05 window, to S3. It holds
`data/raw_ingest`, the downloaded articles. That folder is too big for the per-cycle state snapshot,
and without it the loop fetches every cell's articles again. It also holds
`data/v2_playground_jobs`. The GCS store has no `cutover/extra.tgz`, and nothing writes one: a
planned move to a new VM uploads it from the old one first, and a rebuild after a lost VM runs
`restore --skip-extra`.

The interlocks are pinned by `infra/tests/test_gce_cutover.sh`:

- only `activate` creates the marker;
- only `batch` installs or starts the loop, a timer or the cron, and only with the marker, so `truthmachine.service` never exists on a standby;
- `certs --webroot` checks DNS first;
- `restore` refuses before it changes anything;
- the script reads or writes no secret.

The batch tree's push credential is set up by hand beforehand. `check` and `batch` only test it, with a
dry-run push of `origin/main` onto itself. That push authenticates, but it sends nothing, so the
`main-ci-gate` ruleset never sees it. The credential's identity must be one of the ruleset's bypass
actors, or the loop's real pushes are refused, with only a warning in `pipeline_log.txt`.

### The watchdog (`oracle-watchdog.yml`)

`.github/workflows/oracle-watchdog.yml` sends a Telegram message when Jev calls fail, or when
`POST /relevance` fails or goes quiet. It replaced daatan's `oracle-jev-watchdog.yml`, which
reached the EC2 box over SSM (Daatan/daatan#2467). It runs hourly and is edge-triggered. It reaches
the VM the same way `deploy-oracle-gce.yml` does: Workload Identity Federation as `gha-retro`, then
`gcloud compute ssh --tunnel-through-iap`. It sends `infra/watchdog/on_box.sh` and the two check
scripts over stdin.

`on_box.sh` reads the cutover marker. On a **standby** the run skips. For the first three whole hours
after `activate` (**warmup**) the run also skips. A first, stateless check looks back two hours,
and any hour before the DNS flip reads as quiet, which would page a false alarm. After that the VM
is **active**, and the checks run with their state in `/var/lib/daatan-{jev,relevance}-watchdog/`.

- **Telegram leg:** dispatch with `test_message` to test it at any time. Off active, the checks then
  use a throwaway state.
- **Drill:** `break_log` points both checks at a missing log; the run must go red.
- **Secrets:** it needs the repository secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CLEAN_CHAT_ID`.
  Once the VM is active, every run fails red while either is missing.
  - Both were set on 2026-12-06, with the same values daatan uses. The source is GCP Secret Manager
    `daatan-env-prod`.
  - A `test_message=recovered` run that day delivered both messages. The notify steps use
    `curl -sf`, so a bad token or a wrong chat id turns the step red.
  - To rotate the token, change it in each place it lives: the daatan bundle, daatan's Actions
    secrets and this repository's.
- **When the VM is down:** the IAP session fails and the run goes red (`IAP session to oracul
  failed`). It sends **no** Telegram message, so a dead VM shows only as red runs.
  Daatan/daatan#2468 adds a 5-minute `/health` page from daatan's `watchdog.yml`.
- **Tests:** `infra/tests/test_oracle_watchdog.py`.

## Deploy flow

`infra/deploy_oracle.sh` runs on the box (as `ubuntu` from the workflow; on the EC2 box a by-hand SSM run ran it as root) and does:

0. **Ownership (retro#1110):** hand every entry under `/home/ubuntu/oracle-api` not owned by `ubuntu` back to it (`sudo chown -R`). A root-owned file in a venv makes `uv sync`, which runs as `ubuntu`, fail halfway, after it has already removed packages. The scan takes ~5 s (~45k entries on the box).
1. `git fetch origin main` in `/home/ubuntu/oracle-api`
2. If `<ref>` is the last deploy that came up healthy (`.deployed_sha`, written in step 5) and HEAD is already there, exit with "no change". Otherwise `git reset --hard <ref>` (defaults to `origin/main`, override with a SHA to pin)
3. Sync the venv in `api/`: remove `*.dist-info` dirs that have no `METADATA` (the residue of an interrupted uninstall, which uv otherwise counts as installed), `uv sync --frozen`, then `uv pip check`. **If the sync or the check fails, the script resets the checkout to the last good deploy, syncs and checks that venv the same way, and exits 1 without reloading the service.** If that rollback fails too, it deletes `.deployed_sha`, so the next run syncs instead of reporting "no change", and the log says to fix the venv by hand. Then re-run `infra/install_metaculus_timer.sh` + `infra/install_polymarket_paper_timer.sh` + `infra/install_manifold_paper_timer.sh` (the sidecar timers above; the Manifold one now only disables its retired timer), and write `api/src/forecast_api/_build_info.json` (git SHA / build number read by `/version` and `/health`). Then **drop-in drift (retro#1118):** compare `infra/oracle-api.service.d/*.conf` with `/etc/systemd/system/oracle-api.service.d/*.conf` (`cmp`) and log a `WARN: drop-in drift: …` line per file that differs, is committed only, or is installed only, plus a count; silent when they match. It installs, removes and reloads nothing, prints no content, and runs in a subshell under `||`, so an error in it (even a crash) is logged as `drop-in drift check failed (ignored)` and the deploy carries on. Like any change to this script, it first runs on the deploy after the one that ships it.
4. `sudo systemctl reload-or-restart oracle-api` — gunicorn SIGHUPs its workers, new code is imported into fresh workers, old workers drain gracefully. The listening socket on `:8001` is never closed, so there's no 502 window.
5. **Health gate (hardened 2026-06-02):** poll `/health` and require **5 consecutive** 200s over a window that spans the graceful-drain. If the reload is not durably healthy, **escalate to a full `systemctl restart`** and re-verify; only if *that* also fails does the script `exit 1` (deploy goes red). Only a deploy that is healthy and does not fail step 6 writes its SHA to `.deployed_sha` (untracked, git-ignored).
6. **Functional probe (retro#1115):** `/health` makes no LLM call, so it stayed green through 41 h of 502s on `/relevance` (retro#1090). After the health gate the script POSTs the canned pair in `infra/deploy_probe_relevance.json` to `http://127.0.0.1:8001/relevance`: one real LLM call through `tm.llm` → litellm, with the live model and drop-ins (`short_form: false`, so standard tier, not Flex). The key is `ORACLE_API_KEY` from the unit's `EnvironmentFile` (`/home/ubuntu/truthmachine/.env`), sent to curl on stdin and never logged; only HTTP codes are logged, because the deploy output lands in the public Actions log.
   - Per attempt: **pass** = 200 with `relevance_score`; **fail** = 5xx or no response (refused, or past the 45 s cap); anything else (422, 429, …) is **inconclusive**.
   - 3 attempts, 15 s then 30 s apart. The deploy is **rolled back only if all 3 fail**. The 45 s cap outlasts `tm.llm`'s first 30 s rate-limit backoff, so one provider error or throttle never reverts a deploy.
   - Rollback is the step-3 rollback (checkout + venv back to `.deployed_sha`), then the sidecar installers, build info and the step-4/5 reload + health gate again at the old commit. One more probe call is logged to tell a build fault ("passes the probe") from a provider outage ("fails the probe too"). The run exits 1 (deploy red).
   - **Worst case:** a provider outage longer than the attempts (~50 s of fast 5xx, up to ~3 min of timeouts) rolls back a good build, i.e. re-deploys the previous one. Re-run the deploy once `/relevance` recovers.
   - Inconclusive, no key, or 401/403: the deploy is kept and recorded, with a `WARN` line and an Actions `::warning::`.

**Probe override.** Each deploy runs the copy of `deploy_oracle.sh` already on the box, so a probe that wrongly fails would roll back the commit that fixes it. For that, or to ship during a known provider outage, deploy by hand without it, and check the probe on its own (changes nothing; exit 0 pass / 1 fail / 2 inconclusive):

```bash
sudo -u ubuntu DEPLOY_SKIP_PROBE=1 bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh <sha>
sudo -u ubuntu bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh --probe-only
```

No-op fast-path: when `<ref>` is the last healthy deploy and HEAD is already there, the script skips `uv sync` and the reload entirely. Until retro#1110 it compared with HEAD instead, so a re-run after a failed sync found HEAD already at the target and skipped the sync it needed. The first run of the new script finds no `.deployed_sha`, so it syncs and reloads even when the code has not changed.

> **Why the rollback and the marker (incident 2026-11-26, retro#1110).** Two
> root-owned `__pycache__` files in the venv's litellm package, left by a diagnostic
> run as root on 2026-11-18, made a Dependabot deploy's `uv sync` fail halfway: it
> had already removed fastapi and litellm. The script exited, the running workers
> kept serving, and the next worker recycle failed to boot (`No module named
> 'fastapi'`). gunicorn exited and systemd restarted it, ~33 s down. Re-running the deploy did
> nothing, because HEAD already matched. A local reproduction with uv 0.11.2 (the
> box's version) also showed that rolling back with a plain re-sync is not enough:
> it exits 0 with litellm's files still missing, because the emptied dist-info dir
> makes uv count the old version as installed. Hence the stub purge and the
> `uv pip check` gate.

> **Why the consecutive-200 gate + restart escalation (incident 2026-06-02).** A
> dependency upgrade took the live API down: every request returned `400 "Invalid
> HTTP request received."` SIGHUP does **not** replace the long-lived gunicorn
> master — it forks new workers that load an upgraded native extension (e.g.
> `httptools`) from disk while inheriting the *old* `uvicorn` already imported in
> the master → ABI mismatch → garbage HTTP parsing. The old health check exited on
> the **first** 200, which a still-draining *old* (good) worker happily served, so
> the deploy reported success while real traffic was broken. The hardened gate
> requires sustained health (so a draining good worker can't mask broken new ones)
> and, when a reload can't serve, does a full restart that brings up a fresh master
> with the whole upgraded stack imported consistently. Net: native-dependency
> upgrades self-heal, and a genuinely broken deploy fails **red** instead of
> silently breaking production.

### Invocation

> **The EC2 fence (step-3 cutover, Daatan/platform#72), history.** At window step W1, `deploy-oracle.yml` lost its
> push trigger, and its manual run refused unless the `confirm` input was exactly `EC2-ROLLBACK`.
> A deploy ends with `systemctl restart oracle-api` and re-runs the sidecar timer installers, so any
> deploy to the fenced EC2 box would have started a second writer of the VM's ledgers. The workflow
> and the box are gone since 2026-12-13 (Daatan/platform#76). The live box is the GCE VM; deploy it
> with `deploy-oracle-gce.yml` ("The cutover" above). Paths 1 and 2 below describe the EC2 box as it
> ran before the fence, kept as the record.
>
> **Rollback before the DNS flip (W6), while the box existed:** start EC2's services, then dispatch
> this workflow with `confirm=EC2-ROLLBACK`.

> **Normal operation since the cutover: merge to `main`; `deploy-oracle-gce.yml` deploys.** It runs on
> every push to `main` that touches the paths path 1 lists, with its own file in place of
> `deploy-oracle.yml`. It runs `tests.yml` first and reads the VM's mode. On the active VM it runs
> `sudo -u ubuntu bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh <sha>` over IAP, the deploy
> flow below. For a manual run (a rollback, or a redeploy of the same SHA), use **Actions → Deploy
> Oracle API to GCE → Run workflow** from `main`; `ref` pins the commit. The push trigger moved here
> only after a watched manual dispatch had exercised the active path.

Before the fence there were two supported ways to deploy the EC2 box, and normal operation was path 1.
**Both targeted the EC2 box only, and neither exists any more** (the workflow and the instance were
removed in Daatan/platform#76). On GCE, normal operation is the note above: merge to `main`, and
`deploy-oracle-gce.yml` deploys.

#### 1. Automatic: merge to `main`

`.github/workflows/deploy-oracle.yml` runs on every push to `main` that touches `api/**`,
`pipeline/**`, `metaculus/**`, `infra/deploy_oracle.sh`, `infra/oracle-api.service`,
`infra/metaculus-sync.service`, `infra/metaculus-sync.timer`, `infra/install_metaculus_timer.sh`,
`polymarket_paper/**`, `infra/polymarket-paper.service`, `infra/polymarket-paper.timer`,
`infra/install_polymarket_paper_timer.sh` (retro#620), `manifold_paper/**`, `infra/manifold-paper.service`, `infra/manifold-paper.timer`, `infra/install_manifold_paper_timer.sh` (retro#918), or the workflow file itself **[CORRECTED 2026-09-07 — the metaculus paths were added later and
this list had gone stale]**. It authenticates to AWS via OIDC, calls `aws ssm send-command`
against the box, waits for completion, and prints the deploy script's stdout/stderr into the
Actions log. A `no-op` fast-path in `deploy_oracle.sh` makes the workflow cheap when the resolved
ref is already the last healthy deploy on the box.

The workflow's `test` job runs first. It calls the whole `tests.yml` (pytest, ruff, mypy, infra shell tests). The `deploy` job `needs` it, so any red job blocks the deploy.

Manual trigger (for rollbacks or redeploying the same SHA): **Actions → Deploy Oracle API → Run workflow**, optionally pinning `ref` to a prior commit. Leave "Use workflow from" on `main`: since retro#1078 the deploy role trusts only runs on `main` (`infra/iam/README.md`), so a run dispatched from another branch fails at the AWS login. The `ref` input still picks what is deployed. Since retro#995 the `ref` input reaches the shell only through an env var. It must match `[A-Za-z0-9._/-]+`, with no leading `-` and no `..`; anything else fails the job before AWS is touched. The SSM `commands` parameter is built with `jq`.

#### 2. Ad-hoc via SSM

> **EC2 box only, history:** the instance was destroyed on 2026-12-13 (Daatan/platform#76). While
> it was fenced, this was never to be sent while the GCE VM was live: a deploy restarts
> `oracle-api` and re-installs the sidecar timers, which would have started a second writer of the
> VM's ledgers ("The EC2 fence" above). The GCE equivalent is a manual run of
> `deploy-oracle-gce.yml` (see "Rollback" below).

When you want to deploy from a laptop with AWS creds:

```bash
aws ssm send-command \
  --region eu-central-1 \
  --instance-ids i-00ac444b94c5ff9b2 \
  --document-name AWS-RunShellScript \
  --comment "manual deploy" \
  --parameters 'commands=["sudo -u ubuntu bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh"]' \
  --output text --query 'Command.CommandId'
# then:
aws ssm get-command-invocation --region eu-central-1 \
  --instance-id i-00ac444b94c5ff9b2 --command-id <CMD_ID>
```

This is exactly what the GH Actions workflow does internally; it's the canonical way to reach the box.

For an interactive shell on the box, use `aws ssm start-session --region eu-central-1 --target i-00ac444b94c5ff9b2`. There is no SSH path: the instance has no key pair, and access is SSM only (workspace rule).

## Why the split?

Before this split, a single checkout at `/home/ubuntu/truthmachine/` served both roles. The pipeline's continuous `git commit` / `git rebase` / `git push` loop for atlas data meant:

- The working tree was never in sync with `origin/main` — there were always a few local WIP commits.
- Any `git pull --rebase` during deploy could fail, block, or (worse) interleave with an in-flight pipeline commit.
- A `git reset --hard` would silently nuke unpushed atlas/progress data the pipeline had just produced.

Separating the two checkouts removes the class of problem. The pipeline's messy branch state is now irrelevant to deploys.

## One-time migration (historical)

Completed on 2026-04-17 via SSM on `i-00ac444b94c5ff9b2`: `/home/ubuntu/oracle-api/` checkout created, `uv sync --frozen` completed, unit file swapped, service restarted, `/health` green. Old unit backed up to `/etc/systemd/system/oracle-api.service.pre-migration.bak`. If the box is ever rebuilt from scratch, the commands are below. They are for an EC2 box over SSM only: never send them to the fenced box while the GCE VM is live, since the last steps restart `oracle-api`. A rebuilt GCE VM is set up with `infra/gce_bootstrap.sh` ("GCE standby" above).

<details>
<summary>Migration runbook (re-run only on a fresh box)</summary>

```bash
# Run locally with AWS creds loaded:
aws ssm send-command --region eu-central-1 --instance-ids i-00ac444b94c5ff9b2 \
  --document-name AWS-RunShellScript --comment "oracle-api initial setup" \
  --parameters 'commands=[
    "set -eu",
    "sudo -u ubuntu git clone https://github.com/Daatan/retro.git /home/ubuntu/oracle-api",
    "cd /home/ubuntu/oracle-api/api && sudo -u ubuntu /home/ubuntu/.local/bin/uv sync --frozen",
    "sudo cp /home/ubuntu/oracle-api/infra/oracle-api.service /etc/systemd/system/oracle-api.service",
    "sudo systemctl daemon-reload",
    "sudo systemctl restart oracle-api",
    "sleep 3 && curl -s http://127.0.0.1:8001/health"
  ]'
```

</details>

## Rollback

Three options, in order of preference:

1. **Via GH Actions**: Actions → **Deploy Oracle API to GCE** (`deploy-oracle-gce.yml`) → Run workflow from `main` → set `ref` to the last known-good SHA. On the active VM it runs `deploy_oracle.sh <sha>` over IAP, the same path as a normal deploy.
2. **By hand on the VM, over IAP**: the same remote command the workflow's active step runs,
   `gcloud compute ssh oracul --project daatan --zone europe-west3-a --tunnel-through-iap --command 'sudo -u ubuntu bash /home/ubuntu/oracle-api/infra/deploy_oracle.sh <prev-sha>'`.
   > **Historical (AWS era):** this option used to be an `aws ssm send-command` of the same script
   > to the EC2 box, which was destroyed on 2026-12-13 (Daatan/platform#76).
3. **Hard-reset on the box** (the GCE VM, over IAP): `sudo systemctl restart oracle-api` (2-5s 502 window) — the escape hatch when the service is wedged. Note the deploy script already auto-escalates to a full restart when a reload isn't durably healthy (see the health gate above), so this is rarely needed by hand.

A deploy that fails the functional probe on every attempt rolls itself back (deploy flow, step 6); one that fails `/health` does not, it stays red for a by-hand rollback.

## GitHub Actions → AWS auth

> **History: the EC2 path.** This section is the auth of `deploy-oracle.yml`, which was
> dispatch-only after the cutover and was deleted with the EC2 box on 2026-12-13
> (Daatan/platform#76). The live deploy, `deploy-oracle-gce.yml`, uses Workload Identity
> Federation to Google Cloud as `gha-retro` and involves no AWS ("GCE standby" above).

The `deploy-oracle.yml` workflow used OIDC, not static AWS keys. It read three repository variables (not secrets; these aren't sensitive):

| Name | Purpose | Default |
|------|---------|---------|
| `AWS_DEPLOY_ROLE_ARN` | IAM role the workflow assumes | **required, no default** |
| `AWS_REGION` | Region for SSM calls | `eu-central-1` |
| `ORACLE_INSTANCE_ID` | EC2 instance ID to target | `i-00ac444b94c5ff9b2` |

### One-time IAM setup

The IAM role must have a trust policy that allows GitHub's OIDC provider to assume it from this repo's `main` branch, and a permissions policy that allows `ssm:SendCommand` on the target instance (with the `AWS-RunShellScript` document) plus `ssm:GetCommandInvocation` / `ssm:ListCommandInvocations` / `ssm:ListCommands` (on `Resource: "*"` — a command id is only known after `SendCommand` returns). A minimal setup:

```bash
# 1. Register GitHub's OIDC provider (once per AWS account; skip if already present).
aws iam create-open-id-connect-provider \
  --url https://token.actions.githubusercontent.com \
  --client-id-list sts.amazonaws.com \
  --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1

# 2. Create the role with a scoped trust policy (see infra/iam/gha-deploy-oracle-trust.json).
aws iam create-role --role-name gha-deploy-oracle \
  --assume-role-policy-document file://infra/iam/gha-deploy-oracle-trust.json

# 3. Attach an inline policy allowing only SSM calls against the oracle instance.
aws iam put-role-policy --role-name gha-deploy-oracle \
  --policy-name ssm-deploy --policy-document file://infra/iam/gha-deploy-oracle-policy.json

# 4. Add the ARN as a repo variable.
gh variable set AWS_DEPLOY_ROLE_ARN --body "arn:aws:iam::<account-id>:role/gha-deploy-oracle"
```

Example policy documents live under `infra/iam/`.

## Cutting a release

Deploys are merge-driven (above); a **release is a label on what is already deployed**, plus its
notes. Versions follow the generation scheme in [`CHANGELOG.md`](../CHANGELOG.md) (retro#742):
`1.4.x` is the live v1 engine, `1.5.x` / `2.x` are reserved and flip only on an explicit decision.

1. Bump `version` in `api/pyproject.toml` (and `pipeline/pyproject.toml` — one product). The
   pre-release check in `release.yml` refuses a tag that disagrees with it.
2. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] — YYYY-MM-DD`, add a fresh empty
   `## [Unreleased]` above it, and update the compare links at the bottom.
3. Merge that PR; wait for **Deploy Oracle API to GCE** (`deploy-oracle-gce.yml`); confirm on the VM:
   ```bash
   curl -s localhost:8001/version   # base_version == X.Y.Z, git_sha == the merge commit
   ```
4. Tag the merge commit and push the tag — `release.yml` builds the GitHub release from the
   `## [X.Y.Z]` section:
   ```bash
   git tag vX.Y.Z <merge-sha> && git push origin vX.Y.Z
   ```

Between releases every PR touching `api/**` or `pipeline/src/**` adds its line under
`## [Unreleased]` (the `Changelog` check enforces it; the `no-changelog` label opts out).
