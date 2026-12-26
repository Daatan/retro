# Numeric-threshold lane: offline prototype (retro#849)

`pipeline/src/tm/numeric_lane.py` answers "will X be above N by date D" from dated figures
already stored, with a random walk: the current value, the size of a usual day's move, and
the days left. The module's docstring has the formula and the constants. Nothing on the live
path imports it, and no setting turns it on.

## What it reads

| Need | Stored field |
|---|---|
| The figure and its unit | `claims_detail[].quantity.value` / `.unit` on daatan's evidence-pool row (retro#683) |
| Stated level, not a bound | `quantity.comparator == "="` |
| Stated level, not a movement | `claims_detail[].report_kind == "level"` (retro#686) |
| The day | `quantity.as_of`, else the row's published date |
| The article (to count confirmations) | the row's URL |
| The bar | `question_quantity`. daatan does not store it: it re-derives it from the question text (`question-quantity.ts`), and only for `threshold` claims |
| The deadline and first day | the forecast's claim deadline and creation date |

## What is missing

1. **What the figure measures.** `quantity` has a unit and no subject. "percent" covers a
   poll share, an interest rate and a price change; "USD per barrel" covers Brent and WTI.
   The unit check cannot tell them apart, and `event_actors` / `event_target` describe the
   claim's fact, not the metric. This is the main gap: a pool can mix two series and the
   lane will not know. The lone-jump hold catches only a wild newest figure.
2. **What "by D" means.** "Reaches N at any time before D" and "is above N on D" give very
   different answers. The caller must say which; no stored field does.
3. **Scale.** `thousand seats` and `seats` do not match, on purpose. daatan's parser keeps
   magnitudes in the unit for the same reason.
4. **A real series.** News figures are sparse, rounded and repeated. A market or statistics
   series would be better, and none is stored.

## Comparison with the normal pool

Not possible on the frozen corpus (`api/tests/fixtures/pool_corpus/pools.jsonl.gz`). Of its
229 pools, 35 have the `threshold` archetype (8 of them resolved). The corpus stores numbers,
dates and site names per row, and no claim text or `quantity`, so **0 of the 35 can be
replayed by the lane**. Nothing here says whether the lane is better or worse than the pool.

A comparison needs an export of pool rows for threshold forecasts with `url`,
`published_date` and `claims_detail`, plus each forecast's question, deadline, creation date
and outcome. `observations_from_rows` reads the rows.

The constants (4 days, 30 days stale, 4 standard deviations, 2 confirming articles, the
0.02 to 0.98 range) are choices for the prototype. None is fitted.
