# Harnesses: what to run after changing what

One row per piece of the system: the command that checks a change to it, what the
run costs, and what data it needs. "Free" means no model call and no network.

| You changed | Run | Cost | Data |
|---|---|---|---|
| A pool setting (recency half-life or floor, relevance floor, logit clamp, settlement rules, cluster or event-key discounts) | `cd api && uv run python scripts/pool_whatif.py run --set NAME=VALUE` | Free, about 1 s | The frozen pool corpus, in the repo |
| Pool arithmetic (`aggregation.py`, the weight formula in `forecaster.py`) | `cd api && uv run pytest tests/test_pool_corpus.py tests/test_aggregation_matrix.py tests/test_pool_kwargs_parity.py` | Free, seconds | The corpus and the pinned cases, in the repo |
| Anything that should leave published numbers where they are | `cd api && uv run python scripts/scan_outlier_estimates.py score dump.jsonl` ([`OUTLIER_SCAN.md`](./OUTLIER_SCAN.md)) | Free, minutes | A fresh production dump |
| The extractor prompt or model | `pipeline/scripts/ab_extractor_prompt.py` ([`AB_HARNESS.md`](./AB_HARNESS.md)) | Paid model calls | The fixed case sample in `pipeline/scripts/ab_cases/` |
| Where `settled` is decided | `api/scripts/ab_settled_decision.py` ([`SETTLED_DECISION_AB.md`](./SETTLED_DECISION_AB.md)) | Paid model calls | Labelled settlement pairs |
| A settlement gate written as code | `api/scripts/backtest_settlement_semantic.py` | Free | A settlement export (`api/scripts/settlement_backtest_export.sql`) |
| The settlement verifier (the model gate on a pin) | `api/scripts/replay_settlement_verifier.py` | Paid model calls | Stored pins |
| The source-strata balance | `api/scripts/measure_source_strata_782.py` | Free | A production dump |
| The gatekeeper prompt or model | `pipeline/eval_gatekeeper.py` | Paid model calls | Cases in the script |
| The extractor's stability or its adjacent-event behaviour | `pipeline/eval_extractor_stability.py`, `pipeline/eval_extractor_adjacent_events.py` | Paid model calls | Cases in the script |
| Source scoring (Brier, ELO) | `pipeline/src/tm/backtest.py` ([`../pipeline/BACKTEST.md`](../pipeline/BACKTEST.md)) | Free | The atlas data in `data/` |

No harness exists yet for the premise verifier, the subject card, query distill or
event decomposition, and no model response is recorded anywhere, so every prompt
check is a paid run (retro#1218, "Also found").

## The pool corpus and `pool_whatif.py`

`api/tests/fixtures/pool_corpus/pools.jsonl.gz` is a frozen sample of real pools:
every public, published forecast whose newest evidence snapshot had a usable roster
on the dump date (229 forecasts and 47,136 rows on 2026-12-13, 0.7 MB). Each row
holds the numbers and dates the pool arithmetic reads, plus the article's site.
It holds no claim text, no URL and no internal id: a forecast is named by its
public slug.

```bash
cd api

# What moves if the recency half-life is 5 days and the floor is 0.05?
uv run python scripts/pool_whatif.py run --set recency_half_life_days=5 --set recency_floor=0.05

# Every forecast's before and after, as JSON
uv run python scripts/pool_whatif.py run --set logit_clamp=0.02 --out whatif.json

# How the corpus compares with the numbers production stored for the same pools
uv run python scripts/pool_whatif.py check
```

`--set` takes any `ApiSettings` field by name. When nothing moves, the run says
that the replay may not read that setting at all (see the limits below).

### What it replays, and what it cannot

The replay calls the functions `/pool/aggregate` calls (`pool_row_arrays`,
`pool_kwargs_for_ids`, `aggregate_pool`), on each pool's own date: recency and
every deadline check are measured from the snapshot's date, not from today.
`tests/test_pool_corpus.py` holds the replay equal to `run_pool_aggregate` on
pools that have text.

Five limits:

- **Text thresholds are frozen.** The syndication dedup and the cluster and
  event-key ids are computed from claim text when the corpus is built, by the
  estimator's own functions, and stored as their result. So
  `syndication_title_similarity`, `cluster_jaccard_threshold` and
  `cluster_shingle_size` cannot be varied offline; `--set` refuses them. Changing
  one of them in code fails the corpus test until the corpus is rebuilt.
- **No settlement match gate.** That gate is the one step of `/pool/aggregate`
  that can call a model. The replay stops before it, so a pool that reaches a pin
  is replayed as pinned even where production's gate vetoed the pin. `check` counts
  every pool whose pin differs from the stored one as `pin_differs` (2 of 229 on
  2026-12-13; since retro#1223 one of the two is Brent ≥ $130, which production
  stored as pinned and the event-date rule no longer pins).
- **The pooled number, not the published one.** daatan applies the evidence-age
  glide on top (daatan's `scripts/replay-glide.ts` replays that step).
- **Extraction-time weights are already inside the numbers.** The evidence-class
  weights and source credibility are applied when an article is extracted and
  stored as `evidence_weight` and `credibility_weight`. Overriding their settings
  moves nothing.
- **Source settings act per row.** daatan sends no `source_id`, so
  `max_source_share`, the harmonic discount and the strata balance treat each row
  as a source of its own, in production and here alike. A what-if on them shows
  what production would do with today's payload, not a per-outlet rule.

On 2026-12-13 the replay gave the whole percent production had stored for 221 of
229 pools, and was within one point for 2 more. Three are 2 to 3 points off (their
snapshots date from August; the cause was not investigated), 2 differ on the pin
and 1 abstains. `test_corpus_still_matches_what_production_stored` holds these
counts.

### When the corpus test fails

`test_every_pool_replays_to_its_baseline` fails when a change moves the number of
any real pool, and lists the forecasts. If the move is intended:

```bash
uv run python scripts/pool_whatif.py rebaseline   # prints what moved; put it in the PR
```

### Refreshing the corpus

By hand, in its own PR, when the row format changes, a text threshold changes, or
the sample has aged. It needs production read access:

```bash
uv run python scripts/scan_outlier_estimates.py sql    # prints the dump command and query
uv run python scripts/pool_whatif.py build dump.jsonl.gz
```

The dump holds article text and stays outside git.
