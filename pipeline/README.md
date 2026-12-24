# TruthMachine Pipeline

Python pipeline for retroactive media prediction elicitation and scoring.

## Structure

```
pipeline/
  src/tm/
    config.py              # settings via pydantic-settings (models, API keys, paths)
    models.py              # pydantic schemas (Prediction, ExtractionOutput, CellSignal, etc.)
    progress.py            # matrix state tracker + rich terminal visualizer

    # Ingest
    gnews_ingest.py        # GNews RSS → URL resolution → trafilatura + Wayback fallback
    gdelt_ingest.py        # GDELT Doc 2.0 API batch ingestor (sequential, rate-limited)
    site_search.py         # Direct site-search scraper (no API key, high reliability)
    web_search.py          # Multi-provider search: news-indexer → (GDELT BQ, historical only) → SerpAPI → Brave → Exa → Tavily → Newsdata.io → BrightData → Nimbleway → DDG → trusted-sites → GDELT Doc → GDELT BQ
    polymarket.py          # Polymarket Gamma API: fetch market history per event

    # Elicitation
    gatekeeper.py          # LLM stage 1: graded topic/evidence-relevance gate (emits relevance_score; passes indirect evidence, not just explicit predictions)
    extractor.py           # LLM stage 2: elicit structured predictions from article
    runner.py              # Orchestrates gatekeeper → extractor per article
    aggregator.py          # Cell-level: collapse all predictions → CellSignal
    reaggregate.py         # Post-processing: re-run aggregation on high-variance cells

    # Scoring & Output
    orchestrator.py        # Batch runner: events × sources → vault → atlas
    dedup.py               # SimHash near-duplicate detection (64-bit, Hamming ≤8) — deduplicates syndicated rewrites at ingest
    scorer.py              # Brier score + ELO + OpenSkill + calibration + per-category scoring
    backtest.py            # LightGBM backtest vs Polymarket (see BACKTEST.md)
    render_atlas.py        # Renders factum_atlas.html from atlas/ data
    generate_pages.py      # Generates per-event/source static HTML pages
    sync_atlas.py          # Parses event table and syncs atlas entry JSON files

    # One-off scripts
    create_real_samples.py   # Create real sample data for testing
    create_sample_data.py    # Create synthetic sample data for testing

  scripts/
    improve_keywords.py    # One-time: LLM-generate search keywords for events
    audit_event_criteria.py  # Lint llm_referee_criteria fields for weak/missing anchors
  tests/
    test_models.py
  smoke_test.py            # 3 hardcoded articles through full pipeline
  test_run.py              # Manual test runner
  eval_gatekeeper.py       # Calibration harness (paid model calls) guarding the gatekeeper coarse-gate prompt (recall on indirect evidence vs precision on off-domain noise); run after any gate prompt/model change
  BACKTEST.md              # backtest design rationale and usage
```

## Fetching external URLs

Never fetch an external or user-influenced URL with a raw `httpx`/`requests`
client. All outbound article fetches go through `tm.net_guard.safe_get` /
`safe_get_async`, which reject non-http(s) schemes and any host that resolves to
a private/loopback/link-local address (including the cloud metadata IP
`169.254.169.254`) and **re-validate every redirect hop** — a validated public
host can still 30x-redirect to an internal one. URLs here come from third-party
search results, GDELT/GNews JSON, and scraped result pages, so they are all
attacker-influenceable; treat a raw client as an SSRF hole.

Give `safe_get` / `safe_get_async` a `tm.net_guard.GuardedClient` /
`GuardedAsyncClient` (drop-in `httpx` clients; `safe_get` opens one itself when
given no client). Their transport resolves the host once per connection, checks
every address, and dials a checked one, while TLS and the `Host` header keep the
URL's hostname. Both wrappers read the body themselves and raise
`ResponseTooLargeError` (an `httpx.HTTPError`) past `max_bytes` decoded bytes,
10 MiB by default.

## Setup

```bash
cd pipeline
cp .env.example .env   # configure API keys (see below)
uv sync
```

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `MODEL_API_KEY` | Yes* | API key for the LLM provider (AWS credentials or OpenRouter key) |
| `MODEL_API_BASE` | No | LiteLLM-compatible base URL (leave empty for AWS Bedrock default) |
| `AWS_REGION` | No | AWS region for Bedrock (default: `us-east-1`) |
| `OPENROUTER_API_KEY` | No | OpenRouter key — alternative LLM provider |
| `SERPAPI_API_KEY` | No | SerpAPI — news search |
| `EXA_API_KEY` | No | Exa — news search with published dates; free $10/month tier |
| `TAVILY_API_KEY` | No | Tavily — news search with date windowing; 1 credit/call |
| `BRAVE_API_KEY` | No | Brave News Search; also URL resolution fallback in gnews_ingest |
| `SERPERDEV_KEY` | No | Serper.dev — `gnews_ingest.py` URL resolution only, after Brave; not a `web_search.py` leg since retro#989 |
| `BRIGHTDATA_API_KEY` | No | BrightData SERP API |
| `NIMBLEWAY_API_KEY` | No | Nimbleway SERP API |
| `NEWSDATA_API_KEY` | No | Newsdata.io archive search |
| `NEWS_INDEXER_URL` / `NEWS_INDEXER_API_KEY` | No | news-indexer (first in the chain) |
| `GCP_SA_KEY_JSON` | No | GCP service account JSON — enables GDELT BigQuery for historical queries (>90 days). On a GCE VM it is not needed: with no key, BigQuery goes through ADC, the VM's own service account (Daatan/platform#81) |
| `ORACLE_URL` / `ORACLE_API_KEY` | For `api` mode | Oracul `/search` endpoint (default `https://oracle.daatan.com`) and its key |
| `DATA_DIR` | No | Path to data directory (code default `/app/data`; `.env.example` sets `../data`) |
| `VAULT_DIR` | No | Path to vault directory (default: `$DATA_DIR/vault2`) |

Search-provider keys are read from the env only (`_secret()` in `web_search.py`; the SSM fallback was removed in Daatan/platform#108, retro#1195). A key that is not set skips its provider with a WARNING and an `event=search_secret_missing` line; nothing raises. The provider order is the `web_search.py` chain in the Structure block above.

\* AWS Bedrock (the default) uses the ambient AWS credentials (`~/.aws/credentials` or instance role), not `MODEL_API_KEY`. Set `MODEL_API_KEY` only when using an explicit key-based provider.

> **Note:** `vault/` may be root-owned if previously created inside Docker. Set `VAULT_DIR` to a
> user-writable path (e.g. `data/vault2/`) to avoid permission errors when running locally.

## Running the orchestrator

The orchestrator processes articles from `data/raw_ingest/` through the full LLM pipeline and
writes scored entries to `data/atlas/`.

```bash
# local_file mode — reads from data/raw_ingest/{source}/{event}/article_*.json
DATA_DIR=/path/to/data VAULT_DIR=/path/to/data/vault2 \
  uv run python -m tm.orchestrator local_file

# api mode — fetches articles via the Oracul /search endpoint (needs ORACLE_API_KEY)
DATA_DIR=/path/to/data VAULT_DIR=/path/to/data/vault2 \
  uv run python -m tm.orchestrator api
```

### Raw ingest article format

Articles go in `data/raw_ingest/{source_id}/{event_id}/article_*.json`:

```json
{
  "headline": "Article headline",
  "text": "Full article text...",
  "published_at": "YYYY-MM-DD",
  "author": "Reporter Name",
  "url": "https://..."
}
```

The `published_at` date must fall within the prediction window (3–30 days before the event's
`outcome_date`) or the article will be filtered out by the backtest.

## Running the backtest

After the orchestrator has populated `data/atlas/`, run (LightGBM is not a dependency,
retro#1277: add `--with lightgbm` after `uv run`; without it the weighted average runs):

```bash
# Specific events
DATA_DIR=/path/to/data \
  uv run python -m tm.backtest --events A01 A02 A04 A05 --output data/backtest/

# All resolved events
DATA_DIR=/path/to/data \
  uv run python -m tm.backtest --all-resolved --output data/backtest/

# Force weighted average (skip LightGBM)
DATA_DIR=/path/to/data \
  uv run python -m tm.backtest --all-resolved --no-lgbm
```

LightGBM requires at least 5 events with atlas entries; below that it falls back to weighted
average. See `BACKTEST.md` for full design rationale and output interpretation.

## Run smoke test

```bash
uv run python smoke_test.py
```

Runs 3 articles (1 English, 1 Hebrew, 1 non-prediction) through the full pipeline and renders the matrix progress grid.

## Matrix visualization

The progress grid shows all events × sources as a compact terminal table:

```
         YNT HAA N12 ...
  A01     ▓   ▓   ░
  A02     ░   ▒   ░
  B01     ✗   ▓   ·

░ pending  ▒ in_progress  ▓ done  ✗ failed  · no predictions
Progress: 3/250 (1.2%) | done: 2 | no_pred: 1 | failed: 0
```

## Pipeline stages

> These are the **batch/backfill** lane's stages. The live `/forecast` lane runs the same
> gatekeeper prompt and extractor (both gates run Gemini 3.5 Flash-Lite in prod, each through its
> own drop-in: the live gate since 2026-12-13; the code default is still Nova Micro) but a
> different orchestration and a different set of per-article outcome labels. Both lanes, plus everything upstream of them
> (discovery, cosine retrieval, the two rescue paths) and the complete drop taxonomy, are
> documented in [funnel.md](https://github.com/Daatan/docs/blob/main/funnel.md).

| Stage | File | Model | Purpose |
|---|---|---|---|
| 1 | `gatekeeper.py` | `vertex_ai/gemini-3.5-flash-lite` since 2026-12-04 (`infra/truthmachine.service.d/gatekeeper-vertex-batch.conf`; code default `bedrock/us.amazon.nova-micro-v1:0`) | graded topic/evidence-relevance gate (emits relevance_score; passes indirect evidence, not just explicit predictions) |
| 2 | `extractor.py` | `vertex_ai/gemini-3.8-flash` since 2026-12-13 (retro#1180; `infra/truthmachine.service.d/vertex-claude-batch.conf`, and the code default in `pipeline/models.yaml`), thinking level `low` (`extractor_reasoning_effort`), `extractor_max_tokens` 32000. Before that `vertex_ai/claude-haiku-5-5@default` from 2026-12-03 with adaptive thinking (Haiku 5.5 since retro#921; Haiku 4.5 from retro#778) | extract up to 5 predictions per article (requested fields include: quote, claim, stance, claim_strength (alias `certainty`), settled, quantitative_estimate, evidence_class, fact_signal, event_actors, event_target, is_occurrence, verified, event_date, event_date_reference — see `PredictionExtraction` in `pipeline/src/tm/models.py`) |
| 3 | `runner.py` | — | orchestrate stages 1+2 per article |
| 4 | `aggregator.py` | `aggregator_model`, Haiku 4.5 (`vertex_ai/claude-haiku-4-5@20251001` since 2026-12-03, `vertex-claude-batch.conf`). Its own knob since retro#911. Used only for the article-level collapse of high-spread predictions. | collapse article predictions → CellSignal |
| 5 | `orchestrator.py` | — | batch across all events × sources |
| 6 | `backtest.py` | LightGBM | compare predictions to Polymarket via Brier score |

## Scoring contract (invariants)

Two guarantees are enforced at the **scoring boundary** (`scorer.py`,
`render_atlas.py`, `backtest.py`) so they hold regardless of how an article
entered the atlas:

- **Anti-lookahead** — a prediction is scored only if its `article_date` is on or
  before the event's `outcome_date` (`utils.predates_outcome`). Post-outcome
  entries are dropped, never scored — they would leak future knowledge into
  `leaderboard.json` (and thus the live Oracul's credibility weights).
- **Loud field validation** — `stance` and `certainty` are required. A prediction
  missing either (corruption / schema regression) is **skipped with a warning**,
  never silently defaulted to neutral (`utils.split_scored_predictions`). A
  systemic regression therefore surfaces as warnings + a dropped-count summary,
  not as quietly-wrong scores.

Optional fields (`specificity`, `hedge_ratio`, …) are intentionally allowed to
default — they're `Optional` and were dropped from the extractor in PR #102.

## Known issues

- `data/vault/` created inside Docker is root-owned. Use `VAULT_DIR` env var to redirect writes
  to a user-writable path when running locally.
- `data/atlas/{event}/{source}/entry_*.json` files created inside Docker are root-owned and
  cannot be overwritten locally. New entries use a `_v2` suffix to avoid the conflict.
