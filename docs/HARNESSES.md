# Harnesses: what to run after changing what

One row per piece of the system: the command that checks a change to it, what the
run costs, and what data it needs. "Free" means no model call and no network.

| You changed | Run | Cost | Data |
|---|---|---|---|
| A pool setting (recency half-life or floor, relevance floor, logit clamp, settlement rules, cluster or event-key discounts) | `cd api && uv run python scripts/pool_whatif.py run --set NAME=VALUE` | Free, about 1 s | The frozen pool corpus, in the repo |
| Pool arithmetic (`aggregation.py`, the weight formula in `forecaster.py`) | `cd api && uv run pytest tests/test_pool_corpus.py tests/test_aggregation_matrix.py tests/test_pool_kwargs_parity.py` | Free, seconds | The corpus and the pinned cases, in the repo |
| Pool arithmetic or a pool setting, against the cases people complained about | `cd api && uv run python scripts/pool_whatif.py run --corpus tests/fixtures/pool_corpus/reference_cases.jsonl.gz --set NAME=VALUE` (see "The reference cases" below) | Free, about 1 s | Four real pools frozen at the moment of the complaint, in the repo |
| Anything that should leave published numbers where they are | `cd api && uv run python scripts/scan_outlier_estimates.py score dump.jsonl` ([`OUTLIER_SCAN.md`](./OUTLIER_SCAN.md)) | Free, minutes | A fresh production dump |
| The extractor prompt or model | `pipeline/scripts/ab_extractor_prompt.py` ([`AB_HARNESS.md`](./AB_HARNESS.md)) | Paid model calls | The fixed case sample in `pipeline/scripts/ab_cases/` |
| The code after the extractor: a guard in `tm/extractor.py`, the chain in `tm/guards.py` | `cd pipeline && uv run python scripts/extractor_replay.py run --steps` (below) | Free, seconds | 700 recorded responses, in the repo |
| Where `settled` is decided | `api/scripts/ab_settled_decision.py` ([`SETTLED_DECISION_AB.md`](./SETTLED_DECISION_AB.md)) | Paid model calls | Labelled settlement pairs |
| A settlement gate written as code | `api/scripts/backtest_settlement_semantic.py` | Free | A settlement export (`api/scripts/settlement_backtest_export.sql`) |
| The settlement verifier (the model gate on a pin) | `api/scripts/replay_settlement_verifier.py` (production's model and settings, majority of three) | Paid model calls | Stored pins |
| The source-strata balance | `api/scripts/measure_source_strata_782.py` | Free | A production dump |
| The gatekeeper prompt or model | `pipeline/eval_gatekeeper.py` | Paid model calls | Cases in the script |
| The extractor's stability or its adjacent-event behaviour | `pipeline/eval_extractor_stability.py`, `pipeline/eval_extractor_adjacent_events.py` | Paid model calls | Cases in the script |
| The offline numeric-threshold lane (`tm/numeric_lane.py`, [`NUMERIC_LANE.md`](./NUMERIC_LANE.md)) | `cd pipeline && uv run pytest tests/test_numeric_lane.py` | Free, seconds | Synthetic series |
| Whether the first pass could be the relevance judge | `cd api && python3 scripts/measure_first_pass_relevance.py export.jsonl` | Free, seconds | An export Mark's side makes (the script's header) |
| Source scoring (Brier, ELO) | `pipeline/src/tm/backtest.py` ([`../pipeline/BACKTEST.md`](../pipeline/BACKTEST.md)) | Free | The atlas data in `data/` |

No harness exists yet for the premise verifier, the subject card, query distill or
event decomposition. Model responses are recorded for the extractor only (below);
for the other stages every check of the code after the model is a paid run
(retro#1218, "Also found").

## The recorded extractor responses and `extractor_replay.py`

`pipeline/tests/fixtures/extractor_responses/responses.jsonl.gz` holds what the live
extractor (Gemini 3.8 Flash at `low`, prompt v20) answered on the 63 cases of
`pipeline/scripts/ab_cases/` on 2026-12-22: 700 responses, 1,024 claims. Beside each
claim is what the guard chain changed in it when the file was last stamped.

```bash
cd pipeline
uv run python scripts/extractor_replay.py run --steps            # today's code against the stamp
uv run python scripts/extractor_replay.py run --responses X.json # any A/B results file, kept outside git
uv run python scripts/extractor_replay.py rebaseline             # after an intended change; put the output in the PR
```

`run` also counts the responses that meet the case's expected answer, as the model gave
them and after the chain. The A/B harness scores only the first, so a guard that spoils a
right answer is visible here and not there. On 2026-12-25 both numbers were 637 of 700.
Of the other 63, 60 returned no claim at all (six cases, all ten responses each: an office
title used in passing, a headline with no news of the question). That is no vote, not a
wrong one, but `expect` counts it as unmet.
`tests/test_extractor_replay.py` fails when a claim moves or a case's text is edited.

Limits:

- **It cannot test a prompt or a model.** A changed prompt needs new answers, which is a
  paid run. The recording checks what the code makes of the answers already given.
- **Five guards change something here**: the precursor, decider-intent and
  interested-party stance caps, anchor provenance and the settlement event date
  (`--steps` lists them). The other steps are held by their unit tests only.
- **The cases have no URL, claim direction, archetype or creation date.** The guards that
  read them do nothing, `enforce_deadline_arithmetic` among them.
- **The recording is the parsed answer, not the raw text**, so the JSON repair and the
  retries in `tm/llm.py` are not replayed.
- **It stops after the chain**: no Jev class correction, subject gate or pool.

To record again after a prompt or model change: run every case file with
`ab_extractor_prompt.py run`, then `extractor_replay.py build <results files>
--prompt-version vNN --recorded YYYY-MM-DD`. `build` takes the committed cases only, so no
article text can reach this public repo.

The settlement verifier is left without a recording on purpose. The code after its answer
is a majority vote and the removal of a pin, which `tests/test_settlement_verifier.py` and
`tests/test_settlement_row_verifier.py` already hold; its errors are the model's own, and
a recording cannot show those.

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

## The reference cases

`api/tests/fixtures/pool_corpus/reference_cases.jsonl.gz` holds reference cases of the
plan in retro#1198 as real pools, each frozen at the moment someone complained about its
number. It has the corpus's format, so `pool_whatif.py run --corpus …` and
`rebaseline --corpus …` read it, and `tests/test_reference_cases.py` fails when a case moves.

| Case | Moment (UTC) | Pool number stored then | Rebuilt pool gives | Rows (used then) | Wanted | From |
|---|---|---|---|---|---|---|
| `speaker-majority-filed` | 2026-11-11 10:40 | 65 | 65.9 | 99 (93) | higher | retro#1063 |
| `unity-offer-stuck` | 2026-12-06 08:36 | 46 | 46.2 | 537 (537) | higher | retro#1177 |
| `rotation-offer` | 2026-11-29 09:28 | 48 | 48.2 | 285 (285) | lower | retro#1114 |
| `government-change-eve` | 2026-12-09 01:50 | 35 | 34.5 | 2,396 (2,396) | lower | retro#1198, row 4 |

What to know before reading a result:

- **The pinned number is today's, not a target.** No target number has been agreed for
  these cases. `wanted` is only the direction the complaint asked for. For
  `rotation-offer` it is not the outcome's: that forecast later resolved YES.
- **"Stored then" is the pool number, not the number on the site.** daatan applied its
  time step after the pool, so the published number could differ.
- **A past pool is rebuilt, not read back.** Production keeps the article roster only on
  a forecast's newest snapshot. A case is rebuilt from the article table: every row added
  by the moment and not superseded at it, less the rows excluded or failed today. Rows
  whose record changed after the moment are kept or dropped, whichever gives the row
  count production used then (dropped for `rotation-offer`: 285 of 301). A rebuilt pool
  is kept only if it gives the stored pool number within 1.5 points.
- **`speaker-majority-filed` is the weakest rebuild.** All of its rows changed after the
  moment and it has 99 rows where production used 93; it still gives 65.9 against 65.
- **`baseline` moves, `rebuilt_percent` does not.** `rebaseline` restamps `baseline`
  after an intended change; the check against the stored number reads `rebuilt_percent`.
- **Four entries are named in the file's header as not held**, each with its reason: the
  false 97 pin of 2026-07-14 (its 7 articles have changed; the survivors give 48
  unpinned; written cases of the class are `aggregation_matrix` B7, B19 and B21), the
  night of the government change (rebuilt, it pins NO, because rows carry settled flags
  set later, so that week is held at its eve only), a quiet forecast with no new
  articles (daatan's time step; `scripts/replay-glide.ts` there), and a five-article
  pool (small real pools are already in `pools.jsonl.gz`, and the replay pins the
  percent, not the interval the plan's row 7 is about).
- **The limits of the corpus replay apply** (above): no settlement match gate, frozen
  text thresholds.

Rebuild: `uv run python scripts/reference_cases.py sql` prints the read-only export,
`… build asof.jsonl` rewrites the file. The export holds article text; keep it out of git.
