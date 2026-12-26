# Test coverage

A report, never a gate: nothing fails on a low number (retro#1220).

```bash
cd api && uv run pytest -q --cov=forecast_api --cov-branch --cov-report=term
cd pipeline && uv run pytest -q --cov=tm --cov-branch --cov-report=term
```

CI prints the same table in the run summary of the `api` and `pipeline` test jobs
(`.github/workflows/tests.yml`). On one machine, measuring added about 27 s to the `api` suite
and 11 s to the `pipeline` suite.

## On 2026-12-26

Lines and branches together.

| Package | Total |
|---|---|
| `api` (`forecast_api`) | 93% |
| `pipeline` (`tm`) | 71% |

Least covered:

| Module | Covered | What it is |
|---|---|---|
| `tm/backtest.py` | 21% | offline source scoring |
| `tm/gnews_ingest.py` | 24% | batch ingest |
| `tm/gdelt_bq_ingest.py` | 35% | batch ingest |
| `tm/polymarket.py` | 41% | batch harvest |
| `tm/web_search_ingest.py` | 44% | batch ingest |
| `tm/progress.py` | 49% | batch cell state |
| `tm/web_search.py` | 62% | the search chain (live path) |
| `forecast_api/searcher.py`, `polymarket_live.py` | 63% | live path |

`tm/create_real_samples.py`, `create_sample_data.py`, `generate_pages.py` and `sync_atlas.py`
are one-off scripts with no test.

## Known failures held by a test

These are marked `xfail(strict=True)`: the test starts failing once the behaviour is fixed,
so the mark is removed with the fix.

| Test | Behaviour |
|---|---|
| `api/tests/test_pool_properties_production.py`, a copy never narrows the interval | A second report of the same event adds no weight but narrows the pooled interval |
| `pipeline/tests/test_crawler.py`, a time without seconds | A sitemap time such as `2026-05-03T10:20Z` raises `TypeError` and stops the crawl |
| `pipeline/tests/test_duel_report.py`, horizons with no event in common | The horizon sweep averages events that are not in every horizon |

What the pool does not promise, by design, is written at the top of
`api/tests/test_pool_properties_production.py`.
