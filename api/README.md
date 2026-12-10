# Oracul API (`forecast_api`)

FastAPI microservice that turns a binary question into a calibrated probability
by searching current articles, extracting predictions, and weighting each source
by its historical accuracy (from `leaderboard.json`). Live at **`oracle.daatan.com`**.

This README is the developer entry point. For the full request/response contract
see the [Oracle API contract](https://github.com/Daatan/docs/blob/main/oracle-api.md);
for deploy/rollback see [`docs/ORACLE_DEPLOY.md`](../docs/ORACLE_DEPLOY.md).

## Layout (`src/forecast_api/`)

| File | Role |
|---|---|
| `main.py` | FastAPI app, routes, CORS, rate limiter wiring |
| `forecaster.py` | Core: search → fetch → gatekeep → extract → weight → aggregate → distribution |
| `searcher.py` | `/search` + `/search/health` handlers |
| `leaderboard.py` | Load/cache `leaderboard.json`; credibility weight per source |
| `bayesoracle.py` | `/bayes/nodes` — node probabilities for the BayesOracle viewers |
| `models.py` | Pydantic request/response schemas |
| `config.py` | Settings (env-driven; reuses the `tm` pipeline package) |
| `auth.py` | `x-api-key` dependency (constant-time compare via `hmac.compare_digest`) |
| `limiter.py` / `cache.py` | slowapi rate limiting; forecast + search caches |
| `mcp_server.py` / `mcp_auth.py` | MCP server at `/mcp` (agent tools) + Cognito OAuth Resource-Server auth — see [`../docs/ORACLE_MCP.md`](../docs/ORACLE_MCP.md) |
| `article_fetch.py` / `polymarket_live.py` | `/fetch-url` extraction (shared with the MCP `fetch_article` tool); live Polymarket lookup for `polymarket_edge` |
| `stages.py` | Registry of every shadow-then-promote stage (`*_enabled` / `*_enforce` pairs); logged once per worker as `event=stage_modes` |
| `jev_shadow.py` / `jev_class.py` / `jev_dates.py` | Jev (TypeSafe System One) stages on `/forecast`: shadow extraction + skip-gate pass 1, the `evidence_class` corrector, the settled-claim `event_date` shadow — see [`../docs/ORACLE_VARIABLES.md`](../docs/ORACLE_VARIABLES.md) |
| `pm_paper.py` / `manifold_paper.py` | `/pm/paper` and `/manifold/paper` scorecards, rebuilt from the `polymarket_paper` / `manifold_paper` ledgers |
| `settings_groups.py` / `settings_deprecations.py` | Grouped read-only views over `ApiSettings` (new or touched code reads these, retro#947); startup `event=deprecated_env` / `unrecognized_env` report |
| `batch_heartbeat.py` | Reads the batch loop's `data/heartbeat.json` for `/health`'s `batch_loop` field (retro#996) |
| `extraction_memo_store.py` / `extractor_shadow.py` | 24 h raw-extraction memo (retro#895); candidate-extractor shadow, log-only, off unless `extractor_shadow_model` is set (retro#921) |

It imports `tm.gatekeeper`, `tm.extractor`, `tm.web_search`, and `tm.net_guard`
from the `pipeline/` package (a path dependency) — no code is duplicated.

**CORS.** Allowed origins are `https://daatan.github.io` and
`https://bayes.daatan.com`; localhost dev origins (`http://localhost` /
`http://127.0.0.1`, any port) are matched via `allow_origin_regex` because
Starlette's `allow_origins` list requires exact matches (wildcard ports don't
work there).

**Fetching external URLs.** Never fetch a caller- or search-supplied URL with a
raw `httpx` client. Use `tm.net_guard.safe_get`, which rejects
non-http(s) schemes and hosts that resolve to private/loopback/link-local
addresses (including the cloud metadata IP `169.254.169.254`) and re-validates
every redirect hop — a validated public host can still 30x-redirect to an
internal one. Called without a client it opens a `GuardedClient`, whose
connections go to the address that passed the check, and it refuses a body over
10 MiB decoded (`max_bytes`). This is what backs the public `/fetch-url` proxy.

## Run locally

```bash
cd api
uv sync --extra dev
export ORACLE_API_KEY=dev-key            # required — settings validate at import
uv run uvicorn forecast_api.main:app --reload --port 8001
# probe:
curl -s localhost:8001/health
curl -s -X POST localhost:8001/forecast -H 'x-api-key: dev-key' \
  -H 'content-type: application/json' \
  -d '{"question":"Will X happen by 2026-12-31?","deadline":"2026-12-31"}'
```

Production runs the same app under gunicorn with uvicorn workers — see
`infra/oracle-api.service` for the exact command.

> A forecast hits live search + Bedrock, so it needs AWS/search credentials in
> the environment. `/health`, `/search/health`, and unit tests need none.

## Test

```bash
cd api && uv run pytest        # no network/secrets needed
```

`tests/conftest.py` sets a dummy `ORACLE_API_KEY` so the suite runs without a real
secret. CI runs this on every PR, together with `ruff` and `mypy` (`uv run mypy`, after
`uv sync --extra dev`), behind the required `ci-gate` check, and the same suite **gates the deploy** (see `.github/workflows/`).

`tests/test_model_request_goldens.py` (retro#1102) snapshots every outgoing LLM request per role
(model id and call kwargs; prompt text is pinned elsewhere) into `tests/fixtures/model_requests/`.
The `/relevance` model id is a test constant mirroring its prod drop-in
(`PROD_RELEVANCE_MODEL`); every other role runs on its code default, the role's model in
`pipeline/models.yaml` (the model registry, retro#1102), so a changed registry model or call
parameter fails it. If the change is
intended, regenerate with
`UPDATE_GOLDENS=1 uv run pytest tests/test_model_request_goldens.py` and show the golden diff in
the PR. The module docstring lists what is and is not covered.

## Endpoints (summary)

`POST /forecast`, `POST /search`, `GET /search/health`, `POST /llm`,
`POST /fetch-url`, `POST /pool/aggregate`, `POST /relevance`,
`GET /bayes/nodes`, `GET /leaderboard`, `POST /leaderboard/ingest`,
`DELETE /leaderboard/ingest/{prediction_id}` (undo an ingest for a reverted resolution, daatan#2077),
`GET /leaderboard/resolution-shadow`, `GET /leaderboard/author-shadow`,
`GET /leaderboard/author-shadow/resolutions` (per-resolution experts probability, daatan#2266),
`GET /leaderboard/settlement-pin-report`,
`GET /health`, `GET /version`, `GET /pm/paper`, `GET /manifold/paper`, `POST /v2/forecast` + `GET /v2/jobs/{id}`
(the Oracle 2.0 playground, retro#595 — traced query-path runs behind
`oracle-v2-test.html`). All require the `x-api-key`
header **except** `/health`, `/version`, the read-only scorecards `/pm/paper`
(paper trading, retro#620) and `/manifold/paper` (paper calibration, retro#918), and the
deliberately-public
`/fetch-url` (which is rate-limited and SSRF-guarded — http(s) only, no
private/loopback/link-local hosts). Full details in the
[Oracle API contract](https://github.com/Daatan/docs/blob/main/oracle-api.md).

Error-contract notes: `/search` returns **422** (not 500) on malformed date
params rather than an opaque 500.

`/health` also carries `batch_loop`: the batch pipeline's last-cycle heartbeat (timestamps, the
sha it ran on, cell counts), or `null` when the file is missing. daatan's evidence-health cron
reads liveness from there (see `docs/ARCHITECTURE.md`, retro#996).
