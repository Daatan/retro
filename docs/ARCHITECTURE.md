# TruthMachine — System Architecture

## Overview

TruthMachine (Factum Atlas) is a retroactive media analysis pipeline that:
1. Collects news articles published **before** known past events
2. Extracts and quantifies forward-looking predictions from each article
3. Scores each prediction against the actual outcome (Brier score)
4. Renders an interactive coverage matrix at **daatan.github.io/retro**

---

## Repository Structure

```
retro/
├── api/                         # Oracle API — FastAPI microservice (oracle.daatan.com)
│   ├── src/forecast_api/
│   │   ├── main.py              # FastAPI app + lifespan
│   │   ├── forecaster.py        # Core: search → extract → weight → aggregate
│   │   ├── leaderboard.py       # Load/cache leaderboard.json for credibility weights
│   │   ├── models.py            # Pydantic request/response schemas
│   │   ├── config.py            # Settings (extends tm.config pattern)
│   │   ├── settings_groups.py   # Grouped read-only views over ApiSettings — new/touched code reads these (retro#947)
│   │   ├── settings_deprecations.py # Startup report: event=deprecated_env / unrecognized_env (report-only)
│   │   ├── batch_heartbeat.py   # Reads data/heartbeat.json for /health.batch_loop (retro#996)
│   │   ├── extraction_memo_store.py # Raw-extraction memo, 24 h diskcache (retro#895)
│   │   ├── extractor_shadow.py  # Candidate-extractor shadow, log-only, off unless extractor_shadow_model is set (retro#921)
│   │   ├── pm_paper.py / manifold_paper.py # Public /pm/paper and /manifold/paper scorecards
│   │   ├── aggregation.py       # Pool aggregation (Stage 4), shared with /pool/aggregate
│   │   ├── stages.py            # Registry of shadow-then-promote stages → event=stage_modes (retro#866)
│   │   ├── jev_shadow.py        # Jev shadow extraction + skip-gate pass 1 (retro#840/#850/#849)
│   │   ├── jev_class.py         # Jev evidence_class corrector (retro#851)
│   │   ├── jev_alt.py           # Second Jev-API provider, log-only, e.g. Gemini Decision 1 (retro#1188)
│   │   ├── jev_dates.py         # Date candidates for the Jev event_date shadow (retro#873)
│   │   ├── auth.py              # x-api-key dependency (hmac.compare_digest)
│   │   └── limiter.py           # slowapi rate limiting  (SSRF guard: imported from tm.net_guard)
│   └── pyproject.toml
├── pipeline/                    # Python pipeline (uv project)
│   ├── src/tm/
│   │   ├── config.py            # Settings (models, API keys via .env)
│   │   ├── models.py            # Pydantic models (Prediction, ExtractionOutput, CellSignal, etc.)
│   │   ├── progress.py          # progress.json read/write helpers + rich terminal visualizer
│   │   ├── net_guard.py         # SSRF guard: safe_get/safe_get_async/is_safe_url + Guarded(Async)Client (dial the checked address), re-checks redirect hops, 10 MiB body cap
│   │   │
│   │   ├── # --- Ingest ---
│   │   ├── gnews_ingest.py      # GNews RSS → URL resolution → trafilatura + Wayback fallback
│   │   ├── gdelt_ingest.py      # GDELT Doc 2.0 API batch ingestor (sequential, rate-limited)
│   │   ├── site_search.py       # Direct site-search scraper (no API key, high reliability)
│   │   ├── web_search.py        # Multi-provider news search: news-indexer → (GDELT BQ, historical only) → SerpAPI → Brave → Exa → Tavily → Newsdata.io → BrightData → Nimbleway → DDG → trusted-sites → GDELT Doc → GDELT BQ
│   │   ├── polymarket.py        # Polymarket Gamma API: fetch market history per event
│   │   │
│   │   ├── # --- Extraction ---
│   │   ├── gatekeeper.py        # LLM stage 1: topic-relevance filter (is article on-topic for event?)
│   │   ├── extractor.py         # LLM stage 2: extract up to 5 structured predictions per article
│   │   ├── archetype.py         # Is a number what decides this event? Batch extractor routing only
│   │   │                        # (retro#688, off by default). NOT daatan's claim_archetype — the
│   │   │                        # batch lane has none; see the module docstring.
│   │   ├── runner.py            # Orchestrates gatekeeper → extractor → article-aggregator per article
│   │   ├── aggregator.py        # Stage 2b (LLM, article-level): collapse high-spread predictions
│   │   │                        # within one article. Stage 3 (no LLM, cell-level): collapse all
│   │   │                        # article predictions for (event, source) → CellSignal.
│   │   ├── reaggregate.py       # Post-processing: re-run article-level aggregation on existing data
│   │   │
│   │   ├── # --- Scoring & Output ---
│   │   ├── orchestrator.py      # Batch runner: events × sources → vault → atlas
│   │   ├── scorer.py            # Brier score + calibration utilities + per-category scoring
│   │   ├── backtest.py          # LightGBM backtest + Polymarket comparison
│   │   ├── render_atlas.py      # Renders factum_atlas.html from atlas/ data
│   │   ├── generate_pages.py    # Generates per-event/source static HTML pages
│   │   ├── sync_atlas.py        # Parses event table and syncs atlas entry JSON files
│   │   │
│   │   ├── # --- One-off scripts ---
│   │   ├── create_real_samples.py  # Create real sample data for testing
│   │   └── create_sample_data.py   # Create synthetic sample data for testing
│   ├── scripts/
│   │   └── improve_keywords.py  # One-time: LLM-generate search keywords for events
│   ├── tests/                   # pytest test suite
│   ├── smoke_test.py            # 3 hardcoded articles through full pipeline
│   ├── test_run.py              # Manual test runner
│   ├── docker-compose.yml       # Local pipeline stack
│   ├── models.yaml              # Model registry: each role's model id, one role per call site (retro#1102)
│   ├── pyproject.toml
│   └── Dockerfile
├── data/                        # Runtime caches (atlas/, vault2/, raw_ingest/, pages/, …) gitignored; events/, sources/, progress.json, leaderboard.json, … tracked
│   ├── events/                  # Event definitions (TRACKED IN GIT)
│   ├── sources/                 # Source definitions (TRACKED IN GIT)
│   ├── raw_ingest/              # Scraped articles (regeneratable, not in git)
│   ├── vault2/
│   │   ├── articles/            # Deduplicated article cache by SHA-256 hash
│   │   └── extractions/         # LLM extraction cache: {hash}_{event_id}_{EXTRACTION_PROMPT_VERSION}.json (currently v5)
│   ├── atlas/                   # Atlas link files: atlas/{event_id}/{source_id}/entry_*.json
│   └── progress.json            # Cell status: done/pending/no_predictions/failed (+ failed_attempts; parked after 3, retro#959)
├── infra/
│   ├── ec2_bootstrap.sh         # One-time EC2 setup script (incl. restore_atlas before service start)
│   ├── ec2_run.sh               # Continuous pipeline loop (runs on EC2; snapshots atlas at tail of cycle)
│   ├── tests/                   # shell tests run in CI: ec2_run guards (retro#557), the three sidecar timers,
│   │                            # oracle-series cron, settlement_report, state snapshot
│   ├── logrotate/truthmachine   # logrotate rule for pipeline_log.txt (installed by hand, see file header)
│   ├── snapshot_atlas.sh        # Tar data/atlas + data/vault2 → GCS (per-cycle + latest.tgz)
│   ├── restore_atlas.sh         # Pull latest.tgz from GCS if data/atlas/ is empty (fresh boot only)
│   ├── snapshot_store.sh        # The snapshot store: gs:// (default since retro#1264) or s3://
│   ├── snapshot_state.sh / restore_state.sh  # Back up / restore the small non-rebuildable box state (ledgers, series) to the snapshot store (PR#1015)
│   ├── install_oracle_series_cron.sh + oracle-series.crontab  # bayesoracle node-series cron (retro#577, #896)
│   ├── deploy_oracle.sh         # Zero-downtime API deploy: fetch → reset → uv sync → reload, then a
│   │                            # consecutive-200 health gate that escalates to a full restart if the
│   │                            # reload isn't healthy, then a canned POST /relevance probe that rolls
│   │                            # back only if every attempt fails (retro#1115; docs/ORACLE_DEPLOY.md).
│   │                            # Fails red on failure.
│   ├── monitor.sh               # Local monitoring script (the GCE VM `oracul`, over IAP)
│   ├── logs.sh                  # Tail the Oracul's pipeline/oracle logs over IAP
│   ├── oracul_remote.sh         # Sourced by both: run one command on the VM as ubuntu
│   ├── settlement_report.py     # Runs ON the Oracul box: settlement shadow gates vs verifier
│   ├── check_keys.sh            # Legacy: key health over SSM on the EC2 box, which is destroyed (2026-12-13); nothing reads the SSM copies since Daatan/platform#108
│   ├── remote_stats.sh          # Runs ON the Oracul box: pipeline progress stats for monitor.sh
│   ├── oracle-api.service       # systemd unit for the Oracle API (gunicorn + uvicorn workers)
│   ├── truthmachine.service     # systemd unit for the pipeline batch process
│   ├── oracle-api.service.d/    # systemd drop-ins (Environment= flag overrides), hand-synced — see docs/ORACLE_DEPLOY.md
│   ├── metaculus-sync.{service,timer} + install_metaculus_timer.sh             # sidecar timer (re-installed by deploy_oracle.sh)
│   ├── polymarket-paper.{service,timer} + install_polymarket_paper_timer.sh    # sidecar timer (re-installed by deploy_oracle.sh)
│   ├── manifold-paper.{service,timer} + install_manifold_paper_timer.sh        # retired sidecar (retro#918): the installer now disables the timer
│   ├── iam/                     # IAM policy templates (GH Actions OIDC, S3 snapshots) — see infra/iam/README.md
│   └── nginx/                   # Nginx configs (oracle.daatan.com + bayes.daatan.com vhosts, base/SSL configs)
├── bayesoracle/                 # BayesOracle (bayes.daatan.com) + GitHub Pages viewers
├── metaculus/                   # Metaculus tournament sync bot (see metaculus/README.md)
├── polymarket_paper/            # Polymarket paper-trading scoreboard (retro#620)
├── manifold_paper/              # Manifold paper bot: read-only calibration scorecard (retro#918)
├── studies/                     # Retro case studies, published to GitHub Pages
├── terraform/                   # Cognito, Bedrock alarms (state key retro/); the EC2 box, EIP and Route53 records left it in Daatan/platform#76
├── docs/                        # Architecture, Oracul API/deploy/MCP/variables references
├── case-studies/                # Interactive case study pages
├── .github/workflows/
│   ├── deploy-atlas.yml         # Deploy the root HTML pages, bayesoracle/, studies/ and decks/ to GitHub Pages
│   ├── deploy-oracle-gce.yml    # On push to main affecting api/, pipeline/, metaculus/, polymarket_paper/, manifold_paper/ or their infra units, redeploy the Oracul VM over IAP (WIF, no static keys)
│   ├── oracle-watchdog.yml      # Hourly Jev + /relevance checks on the VM over IAP, Telegram on change
│   ├── tests.yml                # pytest (6 uv projects), ruff + mypy, infra shell tests; `ci-gate` is the required check (also the deploy gate)
│   ├── changelog.yml            # Require a CHANGELOG line on api/** / pipeline/src/** PRs
│   ├── release.yml              # v* tag → GitHub release from CHANGELOG
│   ├── terraform-validate.yml   # fmt + validate on terraform/** PRs
│   ├── metaculus-sync.yml       # Manual Metaculus sync (the schedule is the systemd timer)
│   └── pm_analysis_refresh.yml  # bayesoracle/ PM-analysis data refresh — schedule OFF since retro#937, manual dispatch only (commits to main, see CLAUDE.md)
│   (.github/dependabot.yml      # weekly uv / github-actions / docker version-update PRs, retro#994)
├── factum_atlas.html            # Generated atlas (committed by the batch loop after each cycle)
├── oracle-test.html             # Oracul API test console (deployed to GitHub Pages)
├── oracle-v2-test.html          # Oracle 2.0 playground (key-based)
├── oracle-mcp-test.html         # Oracul MCP test console (Cognito OAuth)
```

---

## Data Model

### Event (`data/events/{id}.json`)
```json
{
  "id": "C09",
  "name": "Assad regime falls in Syria",
  "outcome": true,
  "outcome_date": "2024-12-08",
  "predictive_window_days": 14,
  "search_keywords": ["נפילת אסד סוריה", "מרד סוריה דמשק", "Assad regime collapse Syria", ...],
  "llm_referee_criteria": "The Assad government loses effective control of Damascus.",
  "category": ["Regional Geopolitics"],
  "tags": ["Assad", "Syria", "regime collapse", "rebels"]
}
```

**`category`** — multi-label list from the taxonomy:
`Israeli Politics`, `Gaza War`, `Regional Geopolitics`, `Israeli Economy`, `Israeli Society`, `AI & Tech`, `Israeli Tech`, `Energy`, `Global`.
Used to compute per-category source accuracy scores for the forecasting model.

**`tags`** — free-form keywords for fine-grained topic matching at inference time.

### Source (`data/sources/{id}.json`)
```json
{
  "id": "toi",
  "name": "Times of Israel",
  "url": "https://www.timesofisrael.com",
  "language": "en"
}
```

### Atlas Entry (`data/atlas/{event_id}/{source_id}/entry_{hash[:8]}.json`)
```json
{
  "article_hash": "...",
  "extraction_id": "...",
  "headline": "...",
  "article_url": "https://...",
  "author": "...",
  "article_date": "2024-04-13",
  "event_date": "2024-04-14",
  "extractor_model": "bedrock/us.anthropic.claude-haiku-5-5",
  "gatekeeper_model": "bedrock/us.amazon.nova-micro-v1:0",
  "gatekeeper_reason": "Article directly predicts an imminent Iranian missile strike on Israel.",
  "predictions": [...]
}
```

### Vault Extraction (`data/vault2/extractions/{hash}_{event}_v1.json`)
```json
{
  "status": "done",
  "extraction": { "predictions": [...] },
  "prompt_version": "v1",
  "extractor_model": "bedrock/us.anthropic.claude-haiku-5-5",
  "gatekeeper_model": "bedrock/us.amazon.nova-micro-v1:0",
  "gatekeeper_reason": "...",
  "run_date": "2026-04-14T12:00:00"
}
```

A **negative-result marker** (Daatan/docs#57 item 2) has the same shape with
`"status": "gate_rejected"`, `"no_predictions"` or `"input_too_long"` and `"extraction": null`.
It records that the article was already judged (gatekeeper rejected it, the gate passed
but nothing was extracted, or the article is longer than the model's context window) so
the 5-minute batch loop — which runs with `--retry-empty` — doesn't re-run the LLM on the
same article every cycle. A marker only suppresses re-extraction while `prompt_version`, `extractor_model`, and
`gatekeeper_model` all still match the current settings; a prompt or model change
invalidates it. Any other error writes no marker and stays retryable. Files written
before markers existed have no `status` field — they are positive extractions.
Consumers globbing `vault2/extractions/` must filter markers via
`tm.models.is_negative_marker` (orchestrator atlas-linking,
`duel_report` already do).

### Prediction (extracted by LLM)
Each prediction has: `quote`, `claim`, `stance` (−1 to +1, event probability), `claim_strength` (named `certainty` before Oracle 1.5 Phase 1, retro#680; the old name is still emitted as a wire alias), `settled` (bool — true when the source reports the outcome as an accomplished fact, not a prediction; the prompt explicitly excludes historical background such as a past removal/ban, see #244), and `quantitative_estimate` (optional [0,1] — an explicit modeled probability, poll number, or market price the source cites for the event itself; carries the quantitative-anchor weight premium).

Also requested, EXPERIMENTAL/shadow (Phase 2 of the author-scoring redesign — none of these fields pools, i.e. no aggregation step reads them; `fact_signal` and its facets are nonetheless consumed at EXTRACTION time, see below): `fact_signal` (−1 to +1, what the reported facts alone imply, un-fused from the author's framing), `event_actors` / `event_target` (the fact's actor-target dyad, for cross-checking against the claim), `is_occurrence` (is the reported fact the event itself, or only a precursor), `verified` (independently reported vs. merely claimed by an interested party), `event_date` / `event_date_reference` (resolved absolute date + the article's original relative expression), and — since Oracle 1.5 Phase 1 (retro#681) — `reader_confidence` `{level, trap}`, which is about the extractor rather than the article: how confident it is in its OWN reading of the span, as against `claim_strength`, which is the source's commitment to the claim. The two were one field until retro#680. Unlike `fact_signal`, `reader_confidence` is shadow in the strict sense — nothing reads it, at extraction time or after. Also requested and **live** (not shadow): `evidence_class` (reported_fact / cited_probability / cited_share / reporting / opinion — S2, see `docs/ORACLE_VARIABLES.md` §5), which keys the class weight in the Stage 3 pool weight; on `/forecast` Jev can replace it (`jev_class.py`, retro#851). Full field docs: `PredictionExtraction` in `pipeline/src/tm/models.py`.

**"Shadow" does not mean inert.** `fact_signal` was accepted as a **diagnostic/guardrail lane, not a
pricing lane in waiting** (retro#533, 2026-08-15 — corr(stance, fact_signal) 0.905 on precursor rows,
n=2,645; `Daatan/docs/decisions.md`). The estimator-cutover framing is retired, but the lane is load-
bearing inside the `enforce_*` chain that runs before fusion: `enforce_precursor_cap` clamps
|`fact_signal`| to `fact_signal_precursor_cap` (0.3) when `is_occurrence=false` (retro#367), and
`is_occurrence` + `facet` key `enforce_decider_intent_stance_cap`, which clamps **`stance` itself** —
a live-estimate effect (retro#518). `verified` likewise keys both interested-party clamps
(retro#368/#378). Per-field status and the re-opening bar live in `docs/ORACLE_VARIABLES.md`.

Older atlas entries also carry: `sentiment`, `specificity`, `hedge_ratio`, `conditionality`, `magnitude`, `time_horizon`, `prediction_type`, `source_authority` (these fields were dropped from the extractor prompt in PR #102 to reduce latency; retained as Optional for backward compatibility).

**stance** = how strongly the prediction implies the related event WILL occur.
- `+1.0` = author is certain the event will happen
- `−1.0` = author is certain the event will NOT happen
- `0.0`  = neutral / genuinely uncertain

**claim_strength** (called `certainty` until Oracle 1.5 Phase 1, retro#680 — the old
name is still emitted alongside it as a wire alias for one schema cycle) = how firmly
**the source** commits to this claim, independent of stance's direction or magnitude.
It answers "how hard did the source assert this," not "which way does it point" — and,
since the rename, not "how confident is the reader that it read the source correctly"
either: that second quantity is its own field (`reader_confidence`, retro#681). The two
were genuinely being conflated — retro#664's Kenya case scored an unhedged span 0.30
because the reader was unsure, not because the source hedged.
- `~1.0` = decisive/explicit ("they clinched it", "the vote failed")
- `~0.2` = hedged, vague, or only loosely connected ("pressure is mounting")

Stance and claim_strength are meant to be independent axes (a hedged claim can point
strongly in one direction with low claim_strength; a flatly-stated fact can carry high
claim_strength with only mild stance), but the extractor prompt (`pipeline/src/tm/extractor.py`)
only ever demonstrates them via correlated examples — it never states the distinction
as a rule. See "Known limitations" below.

### Conditional Claims (Phase 1 Capture, PR #504)

Starting 2026-08-09, the extractor records **conditional claims** — predictions that depend on an
antecedent event or condition — on shadow lane via 9 optional per-claim fields. The old `conditionality`
field (dropped in PR #102) is replaced by a richer model capturing the antecedent, its negation,
the causal relation, and (optionally) an explicit conditional probability.

**Full documentation:** [`CONDITIONAL_CAPTURE.md`](./CONDITIONAL_CAPTURE.md)

**Why conditionals matter:** A claim like "If the court rules X, then Y will happen" is evidence
only when the antecedent (court rules X) resolves. Divorcing this from the unconditional case
(treat as ordinary evidence regardless) inflates forecaster confidence in claims that rest on
unresolved preconditions. The plan (3 phases) is to:
1. **Phase 1 (DONE):** Capture conditionals on shadow lane (zero scoring impact yet)
2. **Phase 2 (in progress, retro#567):** Measure Brier delta; decide if attenuation is worth the complexity
3. **Phase 4 (retro#568): shadow-computed + logged, `enforce` pending the min-n Brier gate.**
   Seam is `reduce_article()`/`claim_weighted_stance()` in `api/src/forecast_api/forecaster.py`
   and `aggregation.py` — see `CONDITIONAL_CAPTURE.md`'s Phase 4 section for the coefficient
   table and config flags.

**Fields (all Optional, default None):**
- `is_conditional` — True when the claim is conditional on an antecedent; Phase 4 attenuation trigger (retro#568)
- `antecedent_text` — Verbatim "if"-clause from the article (original language)
- `antecedent_text_en` — English canonical form; the ONLY field used for antecedent→question embedding/linking (§3.4)
- `antecedent_polarity` — False if the antecedent is negated ("if NOT X")
- `relation` — How the antecedent relates to the consequence: `'raises'` / `'lowers'` (evidential), `'requires'` / `'precludes'` (logical), `'unclear'`
- `strength` — Linguistic likelihood of the conditional: `'certain'` / `'likely'` / `'possible'` / `'unlikely'`
- `stated_probability` — Explicit P(consequence|antecedent) when the source provides one
- `is_counterfactual` — True for counterfactual conditionals ("had X not happened, then Y")
- `speaker` — Attribution: the outlet or analyst making the conditional claim

**Extraction design (v1.1, single-call):**
The extractor uses a cheap lexical pre-filter (12 keywords: if, unless, should, provided, were, in the event, absent, barring, contingent, depends, assuming, so long as) to gate a ~4.2k-char conditional instruction block (`_CONDITIONAL_BLOCK`). When the lexicon matches, the LLM extracts the 9 fields; when it doesn't, the fields are expected to null. No second LLM round-trip — cost is ~0s for non-conditional articles.

**Safety:** The settlement-match gate (retro#388, which reads claim/quote/event_date/settled) is unaffected by the new conditional fields. Test `test_settlement_gate_unchanged_with_conditional_fields()` verifies this.

**Backward compatibility:** All fields are Optional and nullable; old articles missing them parse fine. Live scoring (`stance`/`fact_signal`) is unaffected while `conditional_attenuation_enforce=False` (current state) — Phase 4 ships shadow-only.

Full field docs: `PredictionExtraction` in `pipeline/src/tm/models.py`; `ClaimDetail` in `api/src/forecast_api/models.py`.

---

## Pipeline Flow

> For the **live** lane and for what happens before an article reaches this pipeline —
> discovery, retrieval, the gatekeeper rescue paths, and the per-stage drop taxonomy across
> news-indexer / retro / daatan — see [funnel.md](https://github.com/Daatan/docs/blob/main/funnel.md).

```
Ingest (choose one):
  gnews_ingest.py  — GNews RSS → URL resolution (Brave/SerpAPI/Serper/DDG) → trafilatura
                     If 0 articles: CDX/Wayback fallback
  gdelt_ingest.py  — GDELT Doc 2.0 API, sequential with rate-limiting
  site_search.py   — Direct site search scraper (no API key)
  All save to: data/raw_ingest/{source}/{event}/article_NN.json
  A cell with articles is skipped on re-run. gnews_ingest and web_search_ingest also
  remember a cell that came up EMPTY: `.empty` marker in the cell dir, honoured for
  EMPTY_CELL_TTL_DAYS (default 30), bypassed by --force, written only for a window
  closed ≥7 days ago and never on an errored run (retro#836). Not named *.json on
  purpose — ec2_run.sh and the orchestrator read every *.json there as an article.
  ▼
orchestrator.py  (local_file mode)
  │  For each (event, source) cell not yet done:
  │    runner.py → gatekeeper.py (LLM: topic-relevant for event?)
  │                extractor.py  (LLM: extract up to 5 structured predictions)
  │                aggregator.aggregate_article_predictions
  │                              (LLM: collapse to one signal if stance spread > 0.4;
  │                               the LLM synthesises only the 13 fields
  │                               AGGREGATOR_PROMPT's template names — every other
  │                               field is carried from the lead claim in code,
  │                               retro#721/#681)
  │    aggregator.aggregate_predictions → cell_signal.json (no LLM, weighted mean)
  │    Save extraction (or negative marker) to vault2/extractions/{hash}_{event}_v5.json
  │    Save atlas link to atlas/{event}/{source}/entry_{hash[:8]}.json
  │    Update progress.json → status: done | no_predictions | failed
  ▼
render_atlas.py
  │  Load all atlas/ entries + cell signals
  │  Compute competitive Brier scores (scorer.py)
  │  Render factum_atlas.html (interactive matrix)
  ▼
git push → GitHub Actions → GitHub Pages
  │
  └─ snapshot_atlas.sh: tar data/atlas + data/vault2 → GCS (latest.tgz + per-cycle snapshot)
```

---

## LLM Models

| Role | Model | Notes |
|---|---|---|
| Gatekeeper | `bedrock/us.amazon.nova-micro-v1:0` is the registry default only. In prod every gate runs `vertex_ai/gemini-3.5-flash-lite`: the batch gate since 2026-12-04 (`gatekeeper-vertex-batch.conf`), `/forecast`'s live gate since 2026-12-13 (`gatekeeper-vertex-forecast.conf`, Daatan/platform#69) | Topic-relevance filter: is this article on-topic for the event? Uses a directive coarse-gate prompt that passes INDIRECT evidence (rival collapse, coalition dynamics, etc.), not just explicit predictions; regression-guarded by `pipeline/eval_gatekeeper.py`. `/relevance` (news-indexer's judge) runs on `vertex_ai/gemini-3.5-flash-lite` since 2026-10-30 (retro#1038), with the same prompt plus a numeric-bar exception since retro#1054 (`RELEVANCE_PROMPT_PREFIX`, v3-r1; `/forecast` keeps the base prefix): on 400 prod pairs Nova Micro passed 148, mostly noise below the push bar, and Gemini 21. At ≥0.7 the counts were 6 for prod (3 of them noise) and 7 for Gemini. |
| Extractor | Gemini 3.8 Flash (`vertex_ai/gemini-3.8-flash`), thinking level `low` (`extractor_reasoning_effort`), `extractor_max_tokens` 32000, since 2026-12-13 (retro#1180). Before that: Claude Haiku 5.5 (`vertex_ai/claude-haiku-5-5@default`; the Bedrock id until retro#1102 step 5), adaptive thinking on (`extractor_thinking`), `extractor_max_tokens` 8000, from retro#921 (2026-10-19); then Haiku 4.5 from retro#778 (2026-09-08); batch was on Nova Lite. | Structured extraction of up to 5 predictions per article (14 requested fields — see "Prediction (extracted by LLM)" above) |
| Article Aggregator | `aggregator_model` = `vertex_ai/claude-haiku-4-5@20251001` (the registry id since retro#1102 step 5; `bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` before). Its own knob since retro#911, so the extractor can move alone. | Collapses high-spread (>0.4) predictions within a single article into one editorial signal |
| Keywords | `bedrock/us.amazon.nova-micro-v1:0` (`gatekeeper_model`) | One-time: generate search keywords per event (via `tm.llm`) |
| Jev skip-gate + shadow + `evidence_class` corrector (live lane only) | TypeSafe System One, Jev 1.13; or Google's Gemini Decision 1, which answers the same typed judgments. The requested model depends on the provider: `gemini-decision-1` under `gemini-decision` (prod since the retro#1188 switch), `typesafe/jev-1.13` under the `openrouter` preset (prod before it), `jev-1.13.0` under `typesafe`, and `jev_model` only on the legacy path (retro#863/#901/#1188; `api/src/forecast_api/jev_shadow.py`, not Bedrock, not LiteLLM) | Typed judgments, no generation: one `noul` per sentence. Shadow extraction next to Haiku (retro#840, `JEV_SHADOW_ENABLED`) and, since retro#850, a skip-gate in front of the extractor — `max_noul` predicts an empty Haiku extraction at AUC 0.93; `JEV_GATE_ENABLED` logs the verdict, `JEV_GATE_ENFORCE` skips the call when set (committed `jev-gate-enforce.conf`, threshold 0.15 on Decision 1's scale, 0.07 on Jev's; the live value is the `event=stage_modes` startup line); `JEV_GATE_AB_ENABLED` (retro#849) logs a second pass 1 on a core-event rewrite of the question. The shadow's pass 2 also logs Jev's `evidence_class` (retro#851) and, on Haiku-settled claims, an `event_date` picked from code-found candidates (`jev_dates.py`, retro#873). Since retro#851, `jev_class.py` re-reads each claim's quote with the whole article and picks its `evidence_class`: `JEV_CLASS_ENABLED` logs `event=jev_class`, `JEV_CLASS_ENFORCE` replaces Haiku's class before anchor provenance and the class weights (fail-open to Haiku's, `jev_class_timeout_seconds` 1.5). `JEV_ALT_ENABLED` (retro#1188, `jev_alt.py`) sends the gate's and the corrector's requests to a second provider too (default Gemini Decision 1), log-only. All default off; see the drop-ins in `docs/ORACLE_DEPLOY.md`. Provider and key: `JEV_PROVIDER` from the env, else the legacy `JEV_SHADOW_API_URL`/`JEV_MODEL` settings with `TYPESAFE_API_KEY`; each provider reads its key from its own env var only (Daatan/platform#108 removed the SSM fallback, retro#1195). Prod goes through Gemini Decision 1 (`GEMINI_DECISION_API_KEY`) since retro#1188, before that through OpenRouter (`OPENROUTER_JEV_API_KEY`), while `TYPESAFE_API_KEY` is the direct-TypeSafe key. A non-empty `TYPESAFE_API_KEY` env var outranks the provider's key and is sent to whichever provider is active (prod leaves it unset). See `docs/ORACLE_VARIABLES.md` 2026-09-22 onward. |

The code defaults are the roles of `pipeline/models.yaml` (the model registry, retro#1102; `tm/model_roles.py` names the setting each role is the default of). Since step 5 of retro#1102 the extractor, aggregator and judge roles hold the Vertex AI ids prod runs; the gatekeeper, `jev_gate_ab` and `calibrate_edges` roles are still AWS Bedrock ids. Prod still sets most of them with drop-ins (Daatan/platform#69, the AWS exit; `docs/ORACLE_DEPLOY.md`). Every Claude role (extractor, aggregator, judge, daatan's Sonnet second opinion) runs on Vertex AI since 2026-12-03. Since then the move to Google models (Daatan/platform#112) took the extractor to Gemini 3.8 Flash on 2026-12-13 (retro#1180), and on 2026-12-14 the settlement and premise verifiers to Gemini 3.8 Flash (`verifiers-gemini.conf`, retro#1225) and daatan's second opinion to Gemini 3.1 Pro preview (`REQUEST_MODEL_MAP` in `vertex-claude-sonnet.conf`, Daatan/daatan#2542). Query distillation and the batch gatekeeper run on Gemini 3.5 Flash-Lite since 2026-12-04, and `/forecast`'s live gatekeeper since 2026-12-13 (`gatekeeper-vertex-forecast.conf`, after a log-only shadow from 2026-12-04 whose drop-in is now parked); the gatekeeper role's registry default is still Nova Micro. `/relevance` has been on Vertex Gemini since 2026-10-30 (drop-in `relevance-model-vertex.conf`, retro#1038; a WIF credential on the EC2 box before 2026-12-05, the VM's own service account on GCE). Its `short_form` calls can be billed at Vertex Flex PayGo with a standard-tier fallback: `RELEVANCE_FLEX_ENABLED`, code default off, drop-in `relevance-flex.conf` (retro#1098). Those calls can also cite a Vertex explicit context cache holding the fixed part of their prompt (v4-sf2): `RELEVANCE_CACHE_ENABLED`, code default off, drop-in `relevance-cache.conf`, `tm/vertex_cache.py` (retro#1099). Override via env vars in `pipeline/src/tm/config.py`. The API-side judge stages are settlement verifier, subject gate, premise verifier, event decomposition, v2 and `/llm`. They fall back to `judge_model` (Haiku 4.5 on Vertex AI), not to the extractor (retro#911); in prod the two verifiers set their own model (Gemini 3.8 Flash, above) and the subject card is pinned to Haiku 4.5 (`SUBJECT_GATE_MODEL`, same drop-in). `/relevance` and query distillation have their own `RELEVANCE_MODEL` / `QUERY_DISTILL_MODEL`; unset, they use the gatekeeper's model. Each of these call sites, and the batch and `/forecast` gates, also has its own stage role in `models.yaml` under `judge` or `gatekeeper` (retro#1102 step 3a, `STAGE_PARENT` in `tm/model_roles.py`); nothing reads a stage role's model until step 7, so it equals its parent's. The call params (`max_tokens`, `temperature`, the `timeout`) of the judge and gatekeeper stages (for the gatekeeper's shared call line, its caller names the role: batch, `/forecast` or `/relevance`), the aggregator, the Jev gate A/B rewrite, calibrate_edges and the extractor are read from their roles' `params` and `timeout_ms` (step 3b, `PARAM_ROLES`; a `/relevance` Flex attempt keeps its own timeout setting); a value that has a setting (the stage timeouts, `extractor_max_tokens`) takes its default from the role, and the env still wins. `extractor_thinking` stays a setting: the registry has no thinking flag. The full list is in `docs/EXTRACTOR_MODEL_SURVEY.md` ("Model choices elsewhere"). The `model_api_base` and `model_api_key` settings allow routing through any LiteLLM-compatible provider (OpenRouter, etc.).

**[UPDATED 2026-09-08, retro#778] The Extractor row above is now the shared default for both
lanes.** `oracle-api.service` (the `/forecast` path most callers hit) additionally pins
`EXTRACTOR_MODEL` to the same Haiku ID via a committed systemd drop-in
(`infra/oracle-api.service.d/extractor-model.conf`, now redundant with the config default but
kept as an explicit pin) — the original 2026-07-12 quality-over-cost call after Nova Lite failed
an adjacent-event A/B. The batch `truthmachine.service` (no override) picked up Haiku directly
once the config default changed, after measuring batch's call volume at only ~2-3% of live's —
Mark's decision was to converge both lanes onto one model/prompt unless doing so was expensive,
and at that volume ratio it wasn't. See `retro/CLAUDE.md`'s infra cheat-sheet for the same note.
The other committed drop-ins in that directory switch on default-off shadow stages (Jev, precursor
match, retry-relaxed search) — listed in `docs/ORACLE_DEPLOY.md`.

> **Since 2026-12-03 (Daatan/platform#69)** both lanes run the extractor on Vertex AI:
> `vertex-claude-extractor.conf` on the live lane, `infra/truthmachine.service.d/vertex-claude-batch.conf`
> on the batch lane. The live one sorts after `extractor-model.conf` and wins, so that Bedrock pin
> is a no-op. An `EXTRACTOR_MODEL` line in `~/truthmachine/.env` would override both drop-ins
> (`docs/EXTRACTOR_MODEL_SURVEY.md`, "The knobs").

Before shipping ANY extractor prompt edit, run the A/B harness against a fixed case sample on the live model — see [`docs/AB_HARNESS.md`](./AB_HARNESS.md) (retro#470).

Alternative extraction designs (question-agnostic claim store, quote-first, tool-use output, self-consistency) are compared in [`docs/CLAIM_EXTRACTION_ALTERNATIVES.md`](./CLAIM_EXTRACTION_ALTERNATIVES.md) (retro#984). That is exploration only; nothing in it is live.

---

## Scoring

**Competitive Brier Score** — only predictions from time windows where ≥2 sources published are scored. Single-source windows are excluded.

```
p = (stance + 1.0) / 2.0      # normalize stance to [0, 1]
brier = (p - outcome)²         # outcome = 1.0 if event happened, 0.0 if not
```

Configured in `render_atlas.py`:
```python
SCORING_CONFIG = ScoringConfig(window_hours=48, min_per_window=2)
```

**Confidence-weighted Brier Score** (`scorer.py`) — predictions with higher `certainty` carry more weight:

```
weight          = 0.5 + 1.5 × certainty      # range [0.5, 2.0]
weighted_brier  = brier × weight
```

**Per-category scoring** — `scorer.py` computes `brier_score` and `weighted_brier_score` both globally and broken down by `category` (e.g. "Gaza War", "AI & Tech"). Stored in `leaderboard.json` under `by_category`. Used by the forecasting model to select trusted sources per topic.

**ELO** — zero-sum rating updated after each event: sources that predicted correctly gain points from those that predicted incorrectly. Global only (per-category ELO planned).

---

## Ingest Sources (27 defined, plus the `gdelt` and `web_search` pseudo-sources in `data/sources/`)

### Israeli — Hebrew
| Source | Domain |
|---|---|
| Haaretz | haaretz.co.il |
| Ynet | ynet.co.il |
| Israel Hayom | israelhayom.co.il |
| Walla News | news.walla.co.il |
| N12 (Mako) | n12.co.il |
| Maariv | maariv.co.il |
| Channel 13 | 13tv.co.il |
| Channel 14 (Now 14) | now14.co.il |
| Kan 11 | kan.org.il |
| Globes | globes.co.il |
| Calcalist | calcalist.co.il |
| The Marker | themarker.com |
| Uri Kurlianchik | kurlianchik.substack.com |

### Israeli — English
| Source | Domain |
|---|---|
| Times of Israel | timesofisrael.com |
| Jerusalem Post | jpost.com |

### International
| Source | Domain |
|---|---|
| Reuters | reuters.com |
| BBC News | bbc.com |
| CNN | cnn.com |
| Al Jazeera | aljazeera.com |
| Bloomberg | bloomberg.com |
| Wall Street Journal | wsj.com |
| The Guardian | theguardian.com |
| Axios | axios.com |
| Financial Times | ft.com |
| The New York Times | nytimes.com |
| The Washington Post | washingtonpost.com |

### Reference
| Source | Domain | Notes |
|---|---|---|
| Polymarket | polymarket.com | Ground truth pricing, not scored as a media source |

---

## Deployment

### Infrastructure

> **The live box has been the GCE VM `oracul` since 2026-12-05** (step-3 cutover, Daatan/platform#72).
> - **Machine:** `e2-small` (2 GiB RAM), 30 GB disk, project `daatan`, zone `europe-west3-a`, static
>   IP `34.107.45.59`. Defined in Daatan/platform `gcp/compute.tf`.
> - **Access:** IAP with OS Login: `gcloud compute ssh oracul --project daatan --zone europe-west3-a
>   --tunnel-through-iap`. There is no SSM and no open SSH port.
> - **Snapshots:** daily (`daatan-daily-snapshot`), 7 kept.
> - **Deploys:** `deploy-oracle-gce.yml` ([ORACLE_DEPLOY.md](./ORACLE_DEPLOY.md)).
>
> **History below.** The EC2 box described below was fenced at the cutover and destroyed on
> 2026-12-13 (Daatan/platform#76); its Terraform resources and the `deploy-oracle.yml` workflow
> were deleted from this repo. There is no EC2 rollback: a broken VM is rebuilt with
> `infra/gce_bootstrap.sh`.

- **EC2**: `t4g.small` (2 GiB RAM), Ubuntu, `eu-central-1` (Frankfurt)
- **Access**: AWS SSM Session Manager (no SSH key — instance has no key pair)
- **Instance name**: `truthmachine-pipeline` (`i-00ac444b94c5ff9b2`)
- **Public IP**: `3.122.48.104` — an **Elastic IP** (`eipalloc-05a6e2750d63d416e`), so it
  survived stop/start. It was ephemeral (`3.120.185.111`) until 2026-08-27; back then any
  stop handed the box a new address and broke `oracle`/`bayes` DNS until Route53 caught up.
- **Terraform**: imported and managed in [`terraform/`](../terraform/) (`aws_instance.oracle`,
  state key `retro/` in `daatan-terraform-state`) until Daatan/platform#76 removed it.
  `lifecycle.prevent_destroy = true` guarded the box; `ignore_changes = [ami, user_data]` meant
  the stack tracked the AWS-level resource only — it did not provision or enforce anything inside
  the OS (see the swap note below).
- **Swap**: 2 GiB swapfile at `/swapfile` (added 2026-07-16 via SSM, persisted in `/etc/fstab`).

> **Note (2026-07-16): `truthmachine.service` OOM-kill crash loop, swap added as a stopgap.**
> The box has no cgroup `MemoryMax` — the kernel OOM killer was reacting to genuine memory
> pressure on a 2 GiB instance running an LLM-orchestration + search pipeline. The journal
> showed repeated `oom-kill` restarts with wildly inconsistent run lengths before each kill
> (8 min to 7+ h), which points at specific memory-heavy inputs (e.g. large evidence
> batches) rather than a steady leak. Even a "stable" 17h run showed only ~280 Mi memory
> "available". The 2 GiB swapfile above converts a hard kill (which discards that cycle's
> in-progress work) into graceful degradation, but doesn't fix the underlying pressure. If
> OOM kills recur, the next step is resizing to `t4g.medium` — that requires a stop/start,
> and this box also serves `oracle-api.service`, so it's a real (if brief) outage window,
> not a quiet SSM tweak.
>
> **Verified (2026-07-16, ~18h after the swapfile was added):** zero `oom-kill` events
> since — the same `truthmachine.service` activation has run continuously across that
> whole window (previously it never survived more than ~7h). System swap usage was 421 Mi
> of the 2 GiB, and the service's own cgroup showed a swap peak of ~58 Mi — i.e. it is
> actually dipping into swap instead of getting killed, not just carrying an idle safety
> net. Memory is still tight (~414 Mi "available"), so this isn't headroom in any
> comfortable sense — but the mitigation is holding. Re-check after a longer window (a
> slower leak could still exhaust 2 GiB eventually, just much later than it exhausted 0);
> escalate to the `t4g.medium` resize above only if `oom-kill` reappears in the journal.

### Two checkouts on one box

The instance hosts two independent `git` worktrees with two systemd services:

| Path | Service | Git lifecycle |
|---|---|---|
| `/home/ubuntu/truthmachine/` | `truthmachine.service` (batch pipeline loop) | Commits `data/progress.json` + `factum_atlas.html`, rebases on `origin/main`, pushes. May accumulate WIP commits between rebases — `sync_to_main` treats an ahead-only tree as current (not stale) and tries to push them. At the top of every cycle the loop reaps a provably-abandoned `.git/index.lock` (retro#553) and `.git/rebase-merge`/`rebase-apply` (retro#838 — one of those blocked every atlas push 2026-08-23 → 09-19), and a failed cycle always sleeps a full interval. |
| `/home/ubuntu/oracle-api/`   | `oracle-api.service` (FastAPI under gunicorn) | `git reset --hard origin/main` on every deploy. Never diverges. |

Both checkouts read the same `data/` directory — the API's `.env` sets
`DATA_DIR=/home/ubuntu/truthmachine/data`. **Data is shared, code is not.** This
keeps API deploys trivial: they never have to reason about the pipeline's
unpushed atlas commits. See [`docs/ORACLE_DEPLOY.md`](ORACLE_DEPLOY.md).

**Batch-loop liveness (retro#996).** Atlas commits are not a liveness signal: since
retro#959 an idle loop with a drained queue commits nothing for hours. Instead every
cycle rewrites the untracked `data/heartbeat.json` (`last_cycle_at`,
`last_cycle_ok_at` — advances only on a cycle that did not fail, `head`,
`oldest_unpushed_at` — oldest local commit not on `origin/main`, cell counts), and
the API serves it as `batch_loop` on the unauthenticated `/health` (`null` when the
file is missing or unreadable). daatan's evidence-health cron reads it from there:
a stale `last_cycle_ok_at` means dead or refusing to sync; a stale
`oldest_unpushed_at` means running but not publishing (the retro#838 shape).

### Atlas durability (snapshots)

`data/atlas/` and `data/vault2/` (~14 MB of expensive-to-regenerate LLM output)
are not in git. `infra/snapshot_atlas.sh` tars them to
`gs://oracul-atlas-snapshots-654644841675/` (S3 until retro#1264) at the tail of
every pipeline cycle. `infra/restore_atlas.sh` runs from `ec2_bootstrap.sh` between data-dir
creation and service start, restoring `latest.tgz` if `data/atlas/` is empty.
30-day per-cycle retention gives point-in-time recovery. Full design in [`docs/ATLAS_SNAPSHOTS.md`](ATLAS_SNAPSHOTS.md).

### Required Secrets

**Every secret comes from the process environment** (Daatan/platform#108). On the GCE VM that is
`/home/ubuntu/truthmachine/.env`, written from Secret Manager `oracul-env` (Daatan/platform#81):
`oracle-api.service` reads it as its `EnvironmentFile` and `ec2_run.sh` sources it for the batch
loop. The code has no cloud secret-store fallback: `_secret()` (`web_search.py`), the Jev provider
and its keys (`jev_shadow.py`) and `duel_report.py` read env vars only. A new or rotated key goes
live when the `.env` is rewritten and the services restart (restart, not reload).

| Env var | Used by |
|---|---|
| `SERPAPI_API_KEY` | Web search — SerpAPI/Google News (optional) |
| `BRAVE_API_KEY` | Web search — Brave News Search (optional) |
| `BRIGHTDATA_API_KEY` | Web search — BrightData SERP API (optional) |
| `NIMBLEWAY_API_KEY` | Web search — Nimbleway SERP API (optional) |
| `NEWSDATA_API_KEY` | Web search — Newsdata.io (optional) |
| `TAVILY_API_KEY` | Web search — Tavily (optional) |
| `EXA_API_KEY` | Web search — Exa, news category (optional; free $10/month tier) |
| `GCP_SA_KEY_JSON` | GDELT BigQuery with a service-account key (optional). Leave it unset on a GCE VM: BigQuery uses ADC there, the VM's own SA (Daatan/platform#81), and the startup check does not count it as missing |
| `NEWS_INDEXER_URL` / `NEWS_INDEXER_API_KEY` | news-indexer provider (optional) |
| `JEV_PROVIDER` | Which Jev-API preset is live (`typesafe` / `openrouter` / `clef-flash` / `clef` / `gemini-decision`), read once per process — retro#901, `docs/ORACLE_DEPLOY.md` "Switching the Jev provider" |
| `GEMINI_DECISION_API_KEY` | Gemini Decision 1, the live Jev provider since retro#1188, and `JEV_ALT_PROVIDER`'s default |
| `OPENROUTER_JEV_API_KEY` | Jev via OpenRouter, the `openrouter` preset: retro#1188's rollback target |
| `TYPESAFE_API_KEY` | Jev direct (the `typesafe` preset and the legacy path). Prod leaves it unset: a non-empty value outranks the live preset's own key |
| `CLOUDFLARE_AI_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` | Cloudflare Workers AI (Clef), only when `JEV_PROVIDER` is a Clef model |
| `ORACLE_API_KEY` | The API's own key, and `duel_report.py`'s `x-api-key`. Must equal daatan's copy (daatan `docs/SECRETS.md`) |

> **The SSM copies (legacy).** `/retro/prod/secrets/*` (eu-central-1, docs#122) still
> holds the old copies of these keys, and `/daatan/shared/secrets/ORACLE_API_KEY` the shared one.
> No code reads them since Daatan/platform#108. The EC2 box took several keys from them at run
> time; it was destroyed on 2026-12-13 (Daatan/platform#76), and with it the EC2 rollback
> (`deploy-oracle.yml` is deleted). `/retro/prod/secrets/SERPER_API_KEY` is still read by
> `ec2_bootstrap.sh` (→ `SERPERDEV_KEY`, `gnews_ingest.py` URL resolution only), an EC2-only script.

Remaining secrets stay in AWS Secrets Manager (`eu-central-1`):

| Secret name | Used by |
|---|---|
| `daatan/openrouter-api-key` | No longer an LLM fallback: there is no OpenRouter LLM path in code (`tm.llm` calls go to Bedrock, plus `/relevance` on Vertex). `infra/ec2_bootstrap.sh` still requires it (exits without it) and writes it to `OPENROUTER_API_KEY`, which only sets litellm's global key — ignored for `bedrock/*` and `vertex_ai/*`. Jev's OpenRouter key is a separate env var, `OPENROUTER_JEV_API_KEY` (above). |
| `daatan/github-pat` | Push `factum_atlas.html` to repo |

> **Note (resolved 2026-07-14):** these entries were originally created under `openclaw/*` (a decommissioned stack's namespace). PR #198 pointed the *code* at `daatan/*`; the `daatan/*` Secrets Manager entries existed to match, and the `openclaw/*` copies were retained but read by nothing. Search-provider keys have since moved again, off `daatan/*` Secrets Manager and onto the `/retro/prod/secrets/*` SSM parameters above (docs#122).
>
> **A missing secret does not fail loudly here.** `_secret()` returns `None` on a miss and the provider is then treated as *not configured* and skipped — no exception, only a WARNING line (summarised by `_log_unresolved_secrets()`, one `event=search_secret_missing secret=…` line per key), so the search chain just gets quieter. After adding or renaming any provider secret, check its name in the VM's `.env` and grep `oracle_log.txt` for `event=search_secret_missing` after the restart. `infra/check_keys.sh` is legacy: it tests only the SSM copies, over SSM on the destroyed EC2 box.

### Bootstrap on an existing EC2 instance

> **EC2 only, and history: the EC2 box `i-00ac444b94c5ff9b2` was destroyed on 2026-12-13
> (Daatan/platform#76). Never run this on any machine while the GCE VM is live.**
> Its last step starts `truthmachine.service` (below), a second batch writer next to the VM's: two
> writers of the same ledgers overwrite each other. The live Oracul is the GCE VM `oracul` since
> 2026-12-05 (Daatan/platform#72). A rebuilt VM is set up with `infra/gce_bootstrap.sh` and
> `infra/gce_cutover.sh` (`docs/ORACLE_DEPLOY.md`, "GCE standby").

```bash
# On the instance (via SSM session):
curl -sSL https://raw.githubusercontent.com/Daatan/retro/main/infra/ec2_bootstrap.sh | bash
```

The bootstrap's last step installs, enables and starts `truthmachine.service`
(`infra/truthmachine.service`), which runs `infra/ec2_run.sh` as the pipeline loop and appends
its output to `~/truthmachine/pipeline_log.txt`. There is no separate start step.

Each cycle starts by handing back to `ubuntu` any entry under `~/truthmachine` it does not own
(`ensure_tree_ownership`, retro#1118, the same scan as `deploy_oracle.sh`'s step 0), so a file
left by a root SSM command cannot break the loop's own git or uv. If the `sudo -n chown -R` does
not take, the cycle is skipped (`ERROR: ownership: … skipping this cycle`) and the loop sleeps
its interval; it never exits. The heartbeat's `last_cycle_ok_at` stops advancing, as for a
refused sync. The check also runs once at startup, before `.env` is sourced.

### Monitor from Local Machine
```bash
bash infra/monitor.sh        # the GCE VM `oracul`, over IAP (needs gcloud + OS Login)
bash infra/logs.sh tail 50
```

### Stop / Restart
The loop runs under systemd with `Restart=always` (30 s), so a bare `kill` of `ec2_run.sh`
comes back on its own, and a hand-started `nohup` copy would run beside the service's.

```bash
# On the GCE VM `oracul` (over IAP: gcloud compute ssh oracul --project daatan --zone europe-west3-a --tunnel-through-iap):
sudo systemctl stop truthmachine

# Restart:
sudo systemctl restart truthmachine
```

---

## GitHub Actions

| Workflow | Trigger | Effect |
|---|---|---|
| `deploy-atlas.yml`  | push to `main` touching `factum_atlas.html`, `oracle-test.html`, `oracle-v2-test.html`, `oracle-mcp-test.html`, `bayesoracle/**`, `studies/**`, `decks/**` or the workflow itself; or manual `workflow_dispatch` | Deploys to **https://daatan.github.io/retro/** via GitHub Pages. The batch pipeline (on the GCE VM `oracul` since 2026-12-05) commits and pushes `factum_atlas.html` after each cycle, which triggers this. If the deploy step finds no artifact (upstream race, actions/deploy-pages#451), it retries once in the same run after 20 s. A re-run of a failed run cannot recover, because it adds a second artifact. Dispatch a fresh run instead. |
| `deploy-oracle-gce.yml` | push to `main` touching `api/**`, `pipeline/**`, `metaculus/**`, `polymarket_paper/**`, `manifold_paper/**`, `infra/deploy_oracle.sh`, `infra/oracle-api.service`, the three sidecars' `infra/` service/timer/installer files, or the workflow itself; or manual `workflow_dispatch` from `main` | Authenticates to Google Cloud by Workload Identity Federation as `gha-retro` (no static keys), reads the VM's mode over IAP, and on the active VM runs `infra/deploy_oracle.sh <sha>` as `ubuntu`; on a standby it only syncs with `gce_bootstrap.sh`. |
| `oracle-watchdog.yml` | hourly schedule (`:12`); or manual `workflow_dispatch` with `test_message` / `break_log` | Reaches the GCE VM `oracul` over IAP as `gha-retro` and runs `infra/watchdog/on_box.sh`: on the active box, the Jev and `POST /relevance` checks, with edge-triggered Telegram messages. It skips on a standby and for 3 h after the cutover (Daatan/daatan#2467, `docs/ORACLE_DEPLOY.md`). |

`deploy-oracle-gce.yml` involves no AWS. History: the EC2 deploy workflow `deploy-oracle.yml`
(OIDC to AWS, `aws ssm send-command` to the old box; dispatch-only and fenced after the
2026-12-05 cutover) was deleted with the box (Daatan/platform#76); never re-add it. Its OIDC auth
used an IAM role whose ARN was stored as the `AWS_DEPLOY_ROLE_ARN` repo variable, scoped to GH
runs from this repo on `main` and to `ssm:SendCommand` on the one oracle instance with the
`AWS-RunShellScript` document only. The templates are in `infra/iam/` — see
[`infra/iam/README.md`](../infra/iam/README.md).

---

## Forecasting System Design

> Documented 2026-04-14 based on design conversation.

### Goal

Use the historical prediction+accuracy data to build a **media-weighted forecaster**:
given a new binary question, search the web for relevant articles, weight each source's
prediction by its historical accuracy on that topic, and output a calibrated probability
distribution.

### Data Requirements Added

1. **Event categories/tags** — every event gets one or more topic tags (multi-label).
   Used to compute per-source accuracy scores per topic.
2. **Author-level tracking** — predictions should be linked to author when available,
   enabling author-level accuracy scores within a source.

### Taxonomy (v1)

| Category | Example events |
|---|---|
| `Israeli Politics` | Coalition formation, judicial reform, elections |
| `Gaza War` | Oct 7, ground invasion, hostage deals, Rafah |
| `Regional Geopolitics` | Iran attack, Saudi normalization, ICJ ruling |
| `AI & Tech` | ChatGPT, GPT-4, DeepSeek, EU AI Act, Nvidia $1T |
| `Global` | Everything else |

Events can have multiple tags (e.g. Iran attack → `["Gaza War", "Regional Geopolitics"]`).
New categories can be added freely — the taxonomy is not fixed.

### Scoring Design

- **Confidence-weighted**: high-certainty predictions that turn out correct score more;
  high-certainty wrong predictions score worse. Formula TBD (Brier score already computed).
- **Two accuracy levels**: source-level and author-level, both per topic.
- **Binary outcomes only** for now; architecture should support continuous later.

### Inference Pipeline (future)

```
New question arrives
  │
  ├─ Match to topic category
  ├─ Search all sources for relevant articles (web_search.py)
  ├─ Extract predictions from articles (extractor.py)
  ├─ Look up each source's historical accuracy on that topic
  ├─ Weight predictions by source/author accuracy score
  └─ Aggregate → probability distribution (mean + confidence interval)
```

### ML Model Candidates (ranked by recommendation)

| # | Approach | Notes |
|---|---|---|
| 1 | **Weighted Bayesian Aggregation** | No training needed; Brier-score weights; interpretable |
| 2 | **Isotonic Regression Calibration** | Calibrate #1 against historical outcomes; corrects systematic bias |
| 3 | **Logistic Regression** | Features: source accuracy, certainty, days-before, stance, hedge_ratio |
| 4 | **Gradient Boosting (XGBoost/LightGBM)** | Captures non-linear interactions; best classical ML option |
| 5 | **Fine-tuned LLM Forecaster** | Article text → calibrated probability; highest ceiling, most expensive |

**Recommended path**: Start with #1+#2 → move to #4 once dataset is large enough → #5 long-term.

---

## Forecasting Microservice

> Phases 1–5 complete and live at `oracle.daatan.com`. Wired into daatan v1.9.0
> via `oracle.ts` (context route + express guess route, with automatic fallback
> to the existing LLM `guessChances` path when the Oracul is unavailable).
> Auto-deploys on merge to `main` via `.github/workflows/deploy-oracle-gce.yml` (the GCE VM `oracul`). See
> the [Oracle API contract](https://github.com/Daatan/docs/blob/main/oracle-api.md) and [`docs/ORACLE_DEPLOY.md`](ORACLE_DEPLOY.md).

### Purpose

Given a binary question ("Will X happen by Y?"), return a calibrated probability distribution by searching current articles and weighting predictions by each source's historical accuracy on the relevant topic.

### Input / Output

```
POST /forecast
{
  "question": "Will Israel and Hamas reach a permanent ceasefire by June 2025?",
  "max_articles": 10      // optional
}

→ 200 OK
{
  "question": "Will Israel and Hamas reach a permanent ceasefire by June 2025?",
  "mean": -0.24,                  // credibility-weighted mean stance [-1, 1]; p = (mean+1)/2 ≈ 0.38
  "std": 0.28,
  "ci_low": -0.79,
  "ci_high": 0.31,
  "articles_used": 5,
  "sources": [
    {
      "source_id": "timesofisrael.com",
      "source_name": "Times of Israel",
      "url": "https://www.timesofisrael.com/...",
      "stance": -0.4,
      "certainty": 0.7,
      "credibility_weight": 1.12,
      "claims": ["Talks stalled over the question of a permanent end to the war."],
      "published_date": "2025-05-18",
      "recency_weight": 0.83,
      "relevance_score": 0.91
    }
  ],
  "placeholder": false,
  "insufficient_data": false,
  "reason": null,
  "articles_found": 7,
  "outcome_counts": { "ok": 5, "gate_rejected": 2 },
  "provider": "news_indexer",
  "provider_chain": ["news_indexer"],
  "distilled_query": null,
  "diagnostics": { "n_eff_event": null, "echo_ratio": null, "width_disagreement": null,
                   "width_strength": null, "shape": null, "movement": null },
  "provenance": {
    "schema_version": "1.7",
    "engine": "v1",
    "oracle": { "version": "1.4.x", "git_sha": "…", "built_at": "…" },
    "models": { "gatekeeper": "nova-micro", "extractor": "claude-haiku-5-5" },
    "method": "live",
    "chain": ["news_indexer"],
    "inputs": [],
    "upstream": []
  }
}
```

`provenance` (retro#593) is a replayability block carried on every `ForecastResponse` and
`PoolAggregateResponse`: which Oracul build, which LLM models, and which method (`live` |
`pool` | `propagated` | `logical`) produced the estimate — `chain` mirrors the top-level
`provider_chain`. `inputs`/`upstream` are v2-only and stay empty (`[]`) on the v1 engine
above. The MCP `forecast` tool trims this (and `sources[]`) out of its default response;
pass `verbose: true` to get the full `model_dump()` including `provenance` — see
[`docs/ORACLE_MCP.md`](ORACLE_MCP.md).

`diagnostics` (retro#1067, on every `/forecast` and `/pool/aggregate` response from
`provenance.schema_version` 1.7) is a reporting block whose fields all stay `null` until Oracle
1.5 Phase 3 computes them; no estimate reads it. See `docs/ORACLE_VARIABLES.md`.

When the pipeline can't compute a real estimate it returns `insufficient_data: true`
with a `reason` (e.g. `no_search_results`, `all_articles_off_topic`,
`no_usable_weight`, `no_decisive_signal`) instead of a forecast — see "Deferral / insufficient-data" below.

### Pipeline

**Stage 1 — Search & Fetch**
1. `web_search.search_articles(question, limit)` — news-indexer → (GDELT BQ, historical only) → SerpAPI → Brave → Exa → Tavily → Newsdata.io → BrightData → Nimbleway → DDG → trusted-sites → GDELT Doc → GDELT BQ fallback chain (news-indexer is first-in-chain: the local pgvector index is queried before any paid provider)
2. Per article: trafilatura full-text fetch (falls back to title+snippet). The GET, the extraction call and the paywall-stub check come from `tm.article_fetch`, shared with `/fetch-url`, the MCP `fetch_article` tool and the batch ingesters' extraction (retro#1119). Caller-supplied articles (`POST /forecast` with `articles[]`) skip the fetch when they carry `text`; **t.me URLs are never fetched at all** (retro#417 — the t.me web preview extracts to nothing, so Telegram evidence uses supplied `text` or title+snippet). t.me-host articles are also exempt from the 20-char fallback floor (a 5-char truly-empty floor remains) and are judged/extracted with the short-form prompt overrides; an optional per-article `language` field is appended to both prompts as a hint. **Degraded-domain hybrid fallback** (retro#520): major publishers (Reuters, NYT, Bloomberg, Le Monde, …, `settings.degraded_fetch_domains`) fail live re-fetch almost always in prod (paywalls/bot-challenges the crawler at ingest wasn't subject to) — measured to starve the extractor of full text on ~18% of fetches and drive confidence-score variance. For those domains the live fetch is skipped up front in favor of news-indexer's archived-S3-text lookup (`GET /articles/text`, news-indexer#277 — same text it crawled at ingest, never a second origin fetch), falling through to a normal live fetch on a miss. Every other domain keeps live-fetch-first, with the same archive lookup tried before giving up to title+snippet on failure. A live text under 3,000 characters is also compared with the archive, and an archived body at least twice as long replaces it, because the page may have served only a preview (retro#1135).

**Stage 2 — Gatekeeper + Extractor** (parallel per article)
1. `gatekeeper.check_is_prediction()` — LLM topic-relevance screen (graded `relevance_score`); the legacy method name predates the softening to a relevance filter. Content-free input never reaches the model: `gatekeeper.carries_proposition()` strips URLs/handles/hashtags and rejects text with no letters left (`is_prediction=false`, `relevance_score=0.0`, zero usage) — a model handed a bare URL confabulates rather than abstaining (retro#359).
2. `extractor.extract_predictions()` — LLM extraction: `stance`, `claim_strength`, `claim`, etc.

**Stage 3 — Weight by Source Credibility**
1. `leaderboard.get_credibility_weight(source_id)` — OpenSkill conservative score (μ − 3σ) from `leaderboard.json`. That vault is **legacy**: nothing in production has regenerated it since 2026-03-28, so it returns a neutral 1.0 for almost every live source. Setting `RESOLUTION_SHADOW_CREDIBILITY_ENABLED=true` switches this to a shrunk **Brier** score over real daatan resolutions (`resolution_leaderboard.json`) instead — off by default, on in production through the drop-in `resolution-shadow-credibility.conf` (retro#1263), see [ORACLE_VARIABLES.md](ORACLE_VARIABLES.md) §9 for why Brier and not the vault's μ − 3σ transform
2. `weight = credibility × class_weight[evidence_class] × recency × relevance_weight(relevance)` per prediction (S2 cutover; `class_weight` keyed by the extractor's `evidence_class` — `cited_probability` carries the old ×4 anchor premium, `reported_fact`/`cited_share`/`reporting`/`opinion` fill out the rest of the lookup table; unclassified claims fall back to their own `certainty`) (see [ORACLE_VARIABLES.md](ORACLE_VARIABLES.md) for the audit of these knobs). **`relevance_weight` is a band lookup, not an exponent (retro#394)**: the gatekeeper emits four band edge labels rather than a gradient — zero mass in (0.60, 0.70) across 84,254 judgments, and 51.9% of live voting rows at exactly 0.70 — so squaring it was arithmetic on a categorical value. `RELEVANCE_BAND_WEIGHTS` is initialised to `band²`, so the numbers are unchanged; the table is the place to change them once outcome data can justify it

**Stage 4 — Aggregate → Distribution** (`aggregation.aggregate_pool`, wrapping `pool_sources`)
1. Each source's stance is converted to a probability, clamped to `[0.01, 0.99]`, and the sources are pooled in **log-odds (logit) space** — a weighted *mean* of log-odds (a logarithmic opinion pool), using the Stage 3 weights. The result is converted back to `{ mean, std, ci_low, ci_high }` on the stance scale. The interval's standard error divides by Kish's **effective** sample size `(Σw)²/Σw²`, not the row count — equal weights give exactly `n`, a pool one row dominates gives `1`, so near-weightless rows cannot buy precision they do not contribute (F16, retro#365; measured median `n_eff/n` on live pools is 0.50). Because that interval measures between-source *disagreement* only, a unanimous pool would otherwise publish a zero-width band; `widen_ci_for_unresolved_dispersion` floors it at `1.96·pool_dispersion_floor/√min(n_eff, k)`, so the floor decays with corroboration and never narrows a band that already has real dispersion in it. The `k = Σ min(wᵢ, decisiveness_floor)/decisiveness_floor` term (retro#382) closes the gap Kish leaves open: `n_eff` is exactly the row count for *equal* weights, so N identical low-mass rows — the funnel's fan-out shape — would otherwise buy an N-row-tight floor on one row's worth of evidence mass.
2. Convert to probability: `p = (mean + 1) / 2`
3. **Settlement override** — when ≥ `settlement_min_sources` (2) independent sources report the outcome as an accomplished fact, the estimate is pinned to ±0.94 stance (97/3%) and the response carries `settled: true`. "Independent" is enforced literally since retro#372: the trigger counts distinct story clusters (retro#355's shingle-Jaccard assignment over `claims_detail` text), so N rows echoing one report count once; rows without claim text are singletons and count as themselves. Since #244 a source only counts as settlement-grade when its claim is decisive (`|stance| ≥ settlement_min_claim_stance` and `certainty ≥ settlement_min_claim_certainty`, both 0.9), settled claims skip the stance/certainty realignment step (no retro-fitted odds), and when the caller supplies `claim_direction`/`claim_deadline` an early settlement may only pin in the occurrence direction (arrival → YES, survival → NO) before the deadline. Both request fields are optional and fail-open. Upstream of all of this, a *positive* settlement claim must carry an `event_date` on/before the article's own date or it is demoted at extraction time (`enforce_settlement_event_date` — the Netanyahu false pin, where the sitting coalition "settled" a claim about the *next* election; see [ORACLE_VARIABLES.md](ORACLE_VARIABLES.md)). And the `event_date` both date guards consume is itself audited first: when the article spoke in relative terms ("on Friday"), the extractor also returns the verbatim expression (`event_date_reference`) and `enforce_relative_date_resolution` redoes the calendar arithmetic in Python, overriding a disagreeing model date — LLMs resolve weekdays wrong with confidence (the Knesset incident's "Friday" came back as a Saturday).
4. `aggregate_pool()` is every step of this stage extracted into one pure function, shared by the live pipeline above **and** `POST /pool/aggregate` — a recompute endpoint that reruns this exact math over a caller-supplied set of already-extracted per-source signals (no search, no LLM), so a recompute over an accumulated evidence pool (retro docs/ORACLE_VARIABLES.md, recompute-over-pool) can never silently drift from what a fresh `/forecast` run would produce. Recency is recomputed fresh against "now" for each source's `published_date`, exactly like the live pipeline. Settlement votes are **revalidated per vote** on every call (`settlement_vote_validity` — anchor date required, claim-window coherence, unanimity instead of majority; `SETTLEMENT_REVALIDATE=false` is the kill switch), so a stale stored `settled` bit can no longer pin an estimate — see ORACLE_VARIABLES.md § aggregation-time revalidation.

   The same importability is what lets an offline harness re-score the whole
   stored corpus without touching HTTP: `outlier_scan.py` recomputes every
   published estimate against its own frozen `oracle_snapshot.sources[]` roster
   in-process — see [`docs/OUTLIER_SCAN.md`](./OUTLIER_SCAN.md) (retro#526).
   A frozen sample of real pools lives in the repo, and `pool_whatif.py` replays it
   under changed settings — see [`docs/HARNESSES.md`](./HARNESSES.md) (retro#1218).

> **Why Oracul probabilities stay in ~20–80% (by design, not a clamp).** There is
> no hard cap on the output. `logit_clamp` (0.01) is applied in three places, all
> of them bounds rather than caps on the estimate: *per-source*, pinning each
> source's probability to `[0.01, 0.99]` so its log-odds stay finite; on the
> pooled **CI endpoints**, which can leave the range the pooled mean cannot; and,
> since F16 (retro#365), on the thin-evidence widening term, which previously
> clamped to `[0, 1]` and so was the only path by which the Oracul could publish
> a literal 0%–100% band. The settlement pin keeps its own separate bounds
> (`0.005`/`0.995`) — deliberately, since being allowed past the pooling clamp is
> what the override is for.
> The narrow aggregate range is **emergent**: because Stage 4 pools sources as a
> weighted *mean* of log-odds, the pooled probability can never be more extreme
> than its most confident member. Since news-extracted stances are typically
> moderate (rarely near ±1), the aggregate lands around 20–80%. This is
> deliberate — a logarithmic opinion pool is robust to off-topic/stale outliers
> (the original "73% on a decided series" overconfidence bug): a lone dissenter
> can't drag a confident consensus back to 0.5, and the estimate stays bounded by
> its members. The tradeoff is the flip side — the Oracul **also cannot express
> genuine near-certainty** even when warranted. To let it reach the extremes you
> would switch from a logit-*mean* (opinion pool) to a logit-*sum* (Bayesian
> evidence accumulation), which reintroduces the overconfidence risk this design
> removes. Near-certain numbers on daatan.com therefore come from the LLM-fallback
> path, not the Oracul.

### Known limitations

> **Correlated sources, not just single outliers.** The bounded-pool design above
> protects against a lone dissenter dragging a confident consensus back toward 0.5 —
> but it does nothing against the mirror case: many sources independently repeating
> the *same* narrow signal. Five match reports all framing a team as "favorite
> entering the next round" of a multi-stage tournament each add a source-level vote,
> even though none of them individually says anything about the full remaining
> bracket — the pooled estimate can end up more confident than any single article
> actually justifies (this was the root cause of a real Oracul/market divergence on
> a 2026 World Cup forecast). `extractor.py`'s prompt carries narrow, symptom-level
> patches for specific instances of this (numeric-threshold claims, multi-stage
> bracket events), but the pool itself still has no notion of *shared* narrative
> across sources. The root-cause fix — correlated-source downweighting — is gated
> future work; see "Stage C" in [`TEMPORAL_MODEL_PLAN.md`](TEMPORAL_MODEL_PLAN.md).

### Deferral / insufficient-data

Aggregation enforces three safety floors (`api/src/forecast_api/config.py`):

- **`relevance_weight_floor` (0.05)** — if the summed relevance mass
  (Σ `relevance_score²` over surviving articles) is below this, the whole set is
  treated as off-topic → `insufficient_data=true`, `reason="all_articles_off_topic"`.
- **`decisiveness_floor` (0.5)** — minimum total certainty-weighted evidence mass
  below which the pool is "thin." Measured on the **valve mass**
  (Σ `credibility·evidence_weight·recency·relevance²` with recency **un-floored**),
  not on the voting mass — see "Voting mass vs valve mass" below.
  By default (`defer_on_thin_evidence=False`) a thin-but-on-topic pool does **not**
  defer: it still returns a forecast, with the CI **widened** toward maximal
  uncertainty in proportion to the shortfall (`widen_ci_for_thin_evidence`,
  capped by `thin_evidence_ci_inflation`), so thin evidence reads as a
  low-confidence wide-band estimate rather than an abstention. Setting
  `defer_on_thin_evidence=True` restores the old behavior — a thin pool then
  returns `insufficient_data=true`, `reason="no_decisive_signal"` instead.
- **zero total weight** — if every surviving source weighs exactly nothing
  (blocked by credibility, zeroed by relevance, or both) the pool abstains with
  `reason="no_usable_weight"`, regardless of `defer_on_thin_evidence`. Pooling
  anyway would fall through `pool_sources`' zero-total guard, which replaces the
  weights with a flat 1.0 each — the answer would then come, unweighted, from
  exactly the rows the weighting judged worthless (lane-soundness F14, design
  rule R3). A pool with no weight at all is not thin evidence, it is no evidence.

**Voting mass vs valve mass** (retro#397, system-model §6.1). `recency_floor` (0.02)
exists so an old row's *voting* influence never reaches exactly zero. Reusing that
floored mass to decide whether we still know anything made the intended fade-out
impossible: 50 fully-decayed rows still sum to 1.0, so a large enough pool cleared
`decisiveness_floor` forever and an abandoned question kept publishing a
normal-width interval sourced entirely from stale coverage. The two masses are now
separate — `aggregate_pool` takes `valve_weights` (the same product with recency
un-floored) alongside the voting `weights`, and reports both as `evidence_mass`
(voting) and `valve_mass` (valves) — and `thin_evidence`, the CI widening deficit
and `no_decisive_signal` all read the valve mass. Voting, pooling, `n_eff` and the
settlement quality floor are untouched, so **the mean does not move**; only the
interval does. An **undated** row contributes `recency_floor` to voting and exactly
`0.0` to the valve mass: a row that will not say when it was written cannot testify
that the pool is fresh (the same R3 reading as F13, one step further). Omitting
`valve_weights` falls back to the voting mass, i.e. the pre-#397 behavior.

At the shipped `defer_on_thin_evidence=False` this **widens intervals rather than
abstaining** — §6.1's "eventually declares ignorance" end state additionally
requires that flag, which is a separate decision. One carve-out is already in
place for it: on a **glide-eligible** question (a `claim_deadline` that has not
passed) decayed mass widens the CI but never aborts an active glide into
abstention, because the glide is the deadline clock pricing the silence. Abstention
outranks a glide only in its §6.2 sense — relevance mass ≈ 0 — which is
`all_articles_off_topic` and is deliberately not suppressed.

**A valid settlement pin outranks all three** (retro#396). The publish-time
precedence is `settlement pin > impossibility pin > abstention > glide > pooled
estimate` (`Daatan/docs` system-model §6.2), so `aggregate_pool` takes the
settlement decision *before* these floors: a pool that trips one of them but
carries settling votes that pass revalidation, unanimity **and**
`settlement_quality_floor` publishes the pin, with `insufficient_data=false`.
A settled fact does not need a topically-dense pool to be true. Nothing is
pooled on that path — the pinned interval is a function of `settlement_stance`
and a sign — so F14's flat-weight hazard is not reintroduced, and
`settlement_quality_floor` (0.20) remains the check on whether the *votes* are
worth anything. In practice the two floors nest at the shipped config: clearing
0.20 from a pool whose whole relevance mass is under 0.05 needs the settling
rows to carry the ×4 `cited_probability` premium, which is why the inverted
ordering never produced an incident.

Design rule **R3 — missing data never increases influence** — governs the two
absences that feed those floors, so neither can buy influence:

- an article with **no usable date** decays to `recency_floor` rather than
  returning a neutral 1.0 (F13);
- a claim with **no `evidence_class`** still falls back to its own certainty, but
  capped at `evidence_class_weight_unclassified_cap` (0.25, the weakest class's
  weight), so an unlabelled claim can tie the weakest labelled one and never beat
  it (F10). The same cap applies on the recompute path to a persisted row with no
  stored `evidence_weight`.

Hedged/low-certainty articles are no longer dropped pre-aggregation — `certainty`
is purely a downweighting factor — through `evidence_class`'s weight, or its own capped value when
unclassified — in `weight = credibility · evidence_weight · recency · relevance_weight(relevance)`
(Stage 3 above), so a pool of only-speculative sources naturally falls
toward the `decisiveness_floor` case rather than being filtered out first.

When `relevance_weight_floor` isn't met, or `no_search_results`/`timeout`/no
usable extractions occurred, the API returns `insufficient_data=true` plus a
`reason` **instead of** a forecast. This is the deferral contract: the caller
keeps its own base rate rather than overwriting it with a ~50% coin-flip.

### Deployment (decided 2026-04-14)

**FastAPI microservice in `retro/api/`** — deployed as a second systemd service (`oracle-api.service`) on the retro EC2 alongside the batch pipeline.

- Imports `tm.gatekeeper`, `tm.extractor`, `tm.web_search` directly — no code ported
- Reads `leaderboard.json` from the same `data/` directory (refreshed daily; `leaderboard_refresh_seconds` default 86400)
- Auth: `x-api-key` header + AWS Security Group (daatan SG → port 8001 only)
- Subdomain: `oracle.daatan.com`
- Test console: https://daatan.github.io/retro/oracle-test.html
- Full docs: [Oracle API contract](https://github.com/Daatan/docs/blob/main/oracle-api.md)

**Decisions closed:**
- Source scores stay in `leaderboard.json` on the retro EC2 (no daatan DB sync needed)
- TypeScript port rejected — pipeline is ~2000 lines of Python ML, porting is months of work

---

## Cost Estimates (at scale)

| Scale | LLM cost | Search | News licenses |
|---|---|---|---|
| Current (70 events × 12 sources) | ~$2 | $0 | $0 |
| 100 events × 20 sources, 6 months | ~$2–4 | $0 | $0 |
| 100 events × 100 sources, 10 years | ~$300–500 | $0 | $0–54K |

LLM cost is negligible. The real cost at scale is licensed news archive access.
