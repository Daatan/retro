import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from slowapi.errors import RateLimitExceeded

from ._build import build_info
from .batch_heartbeat import read_batch_heartbeat
from .auth import MIN_API_KEY_LENGTH, ApiKeyClient, short_key_clients, verify_api_key
from .bayesoracle import compute_nodes, parse_node_observations
from .cache import forecast_cache
from . import config as _api_config
from .config import settings
from .effective_config import log_effective_config
from .forecaster import (
    GATEKEEPER_SCHEMA_HASH,
    RELEVANCE_GATEKEEPER_PROMPT_HASH,
    RELEVANCE_GATEKEEPER_PROMPT_VERSION,
    RELEVANCE_SHORT_FORM_CACHED_PROMPT_HASH,
    RELEVANCE_SHORT_FORM_CACHED_PROMPT_VERSION,
    resolve_request_model,
    run_forecast,
    run_pool_aggregate,
)
from .leaderboard import (
    background_refresh_loop,
    get_leaderboard_data,
    leaderboard_size,
    leaderboard_snapshot_date,
    refresh_cache,
    refresh_shadow_cache,
    shadow_refresh_loop,
)
from .resolution_feedback import forget_resolution, ingest_resolution, record_tags, remove_tags
from .resolution_scorer import (
    load_expert_resolutions,
    load_shadow_leaderboard,
    load_tag_board,
    rescore_authors_from_disk,
    rescore_from_disk,
)
from .settings_deprecations import deprecated_env, unrecognized_env
from .settings_groups import grouped
from .settlement_pin_ledger import forget_settlement_pin, load_ledger, record_settlement_pin
from .stages import describe_stages
from .pm_paper import build_report as build_pm_paper_report, render_markdown as render_pm_paper_markdown
from .manifold_paper import build_report as build_manifold_paper_report, render_markdown as render_manifold_paper_markdown
from tm import config as _pipeline_config
from tm.config import settings as _pipeline_settings
from tm.gatekeeper import check_is_prediction, check_relevance_short_form, relevance_short_form_cache
from tm.llm import complete_text_once_with_usage, log_flex_stats
from tm.model_roles import API_ROLES, model_config_lines, role_params, role_timeout_s
from .article_fetch import ArticleFetchError, fetch_and_extract
from .limiter import limiter
from .model_allowlist import check_request_model
from .mcp_auth import SCOPE_FORECAST, SCOPE_READ
from .mcp_server import build_mcp
from .models import ForecastRequest, ForecastResponse, FetchUrlRequest, FetchUrlResponse, IngestResolutionRequest, IngestResolutionResponse, LeaderboardMatrixResponse, UningestResolutionResponse, LlmRequest, LlmResponse, PoolAggregateRequest, PoolAggregateResponse, RelevanceRequest, RelevanceResponse, SearchRequest, SearchResponse, SearchHealthResponse, SettlementPinReportResponse, TokenUsage, VersionResponse
from .searcher import run_search, run_search_health
from .v2_playground import V2ForecastRequest, V2JobCreated, get_job, start_job

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")
logger = logging.getLogger(__name__)


# MCP server (None when Cognito OAuth isn't configured — then /mcp is not mounted
# and the REST API runs unaffected). Built once at import; its stateless-HTTP
# session manager is driven by the lifespan below.
_mcp = build_mcp()

# retro#1099: this worker's explicit context cache for /relevance's short_form prompt. Built at
# startup only when RELEVANCE_CACHE_ENABLED is on and the relevance model is on Vertex AI; None
# means every call takes the ordinary path, exactly as with the flag off.
_relevance_cache = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    path = settings.resolved_leaderboard_path
    await refresh_cache(path)
    logger.info("Oracul API starting — leaderboard: %d sources, port: %d", leaderboard_size(), settings.port)
    # retro#1082: a short key is reported by client name only, and never stops the service.
    try:
        for name in short_key_clients():
            logger.warning("event=short_api_key client=%s min_length=%d", name, MIN_API_KEY_LENGTH)
    except Exception:  # noqa: BLE001 - report-only startup log, fail-open
        logger.exception("API key check failed")
    # One line stating every shadow-then-promote stage's mode (retro#866). Deliberately
    # here and not on /health, which is unauthenticated: this is the rollout state of
    # the gates, and the log is where the daily audit already looks.
    logger.info(
        "event=stage_modes %s",
        " ".join(f"{name}={mode}" for name, mode in sorted(describe_stages(settings).items())),
    )
    # retro#1102: one line per model role this process calls, with its source (env or the
    # pipeline/models.yaml registry). Report only: it must never stop startup.
    try:
        for line in model_config_lines(
            API_ROLES,
            {"tm": _pipeline_settings, "api": settings},
            {"tm": _pipeline_config.SET_AT_START, "api": _api_config.SET_AT_START},
        ):
            logger.info(line)
    except Exception:  # noqa: BLE001 - report-only startup log, fail-open
        logger.exception("model config log failed")
    # retro#1098: the /relevance model and billing tier, so the live state is one grep away.
    _evidence = grouped(settings).evidence
    _relevance_model = (
        _evidence.relevance_model or _pipeline_settings.gatekeeper_model
    )
    global _relevance_cache
    _relevance_cache = None
    if _evidence.relevance_cache_enabled and _relevance_model.startswith("vertex_ai/"):
        _relevance_cache = relevance_short_form_cache(
            _relevance_model, ttl_seconds=_evidence.relevance_cache_ttl_seconds,
        )
    logger.info(
        "event=relevance_config model=%s flex=%s flex_timeout=%ds cache=%s",
        _relevance_model, _evidence.relevance_flex_enabled,
        _evidence.relevance_flex_timeout_seconds,
        # "ignored": the flag is on but the model has no explicit-cache support here.
        "on" if _relevance_cache else ("ignored" if _evidence.relevance_cache_enabled else "off"),
    )
    if _relevance_cache is not None:
        # Create it now, so whether this worker's identity may create caches is answered by
        # `event=relevance_cache_created` / `_create_failed` at startup, not at the first call.
        # Never blocks startup: a failure is logged and every call takes the ordinary path.
        try:
            await _relevance_cache.handle()
        except Exception:  # noqa: BLE001 - startup warm-up only, fail-open
            logger.exception("relevance cache warm-up failed")
    # extra="ignore" swallows a misspelled or removed flag silently (retro#947). Report only;
    # this must never stop the service from starting. The shared `tm.config` settings read the
    # same environment (EXTRACTOR_MODEL is one of theirs), so their fields count as known.
    try:
        for name, hint in deprecated_env(os.environ):
            logger.warning("event=deprecated_env name=%s hint=%s", name, hint)
        for name in unrecognized_env(
            os.environ, [*type(settings).model_fields, *type(_pipeline_settings).model_fields]
        ):
            logger.warning("event=unrecognized_env name=%s (no matching ApiSettings field; ignored)", name)
    except Exception:  # noqa: BLE001
        logger.exception("env check failed")
    # retro#1118: one line per setting off its default, with its source (env, drop-in, ...).
    # Secrets by name only. Report only, separately wrapped: it must never stop startup.
    try:
        log_effective_config(logger, [("api", settings), ("tm", _pipeline_settings)])
    except Exception:  # noqa: BLE001 - report-only startup log, fail-open
        logger.exception("effective config log failed")
    # The resolution-shadow board only feeds credibility when the cutover flag
    # is on, so skip the extra disk reads entirely when it isn't.
    refresh_tasks = [asyncio.create_task(background_refresh_loop(path, settings.leaderboard_refresh_seconds))]
    if settings.resolution_shadow_credibility_enabled:
        shadow_board = settings.resolved_resolution_leaderboard_path
        shadow_feedback = settings.resolved_resolution_feedback_path
        try:
            await refresh_shadow_cache(shadow_board, shadow_feedback)
        except Exception:  # noqa: BLE001 - logged, fail-open
            # A worker must not fail to boot over an unreadable board: gunicorn halts the whole
            # service when a worker exits during boot. Until the loop below reads the board (within
            # a minute), the empty cache is under the global gate, so every source gets 1.0.
            logger.exception("Resolution-shadow refresh failed at startup")
        # Every worker re-reads the board within a minute of an ingest in another worker,
        # instead of at the next daily refresh (retro#1263).
        refresh_tasks.append(asyncio.create_task(shadow_refresh_loop(shadow_board, shadow_feedback)))
    try:
        if _mcp is not None:
            # StreamableHTTPSessionManager must be running for the mounted /mcp
            # app to serve requests.
            async with _mcp.session_manager.run():
                yield
        else:
            yield
    finally:
        # Shutdown
        for task in refresh_tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if _relevance_cache is not None:
            await _relevance_cache.aclose()
        # gunicorn recycles a worker every ~500 requests: flush its last Flex window (retro#1098).
        log_flex_stats()
        logger.info("Oracul API shut down")


_CORS_ORIGIN = "https://daatan.github.io"
_CORS_ORIGINS = {_CORS_ORIGIN, "https://bayes.daatan.com"}


def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    origin = request.headers.get("origin", "")
    headers = {}
    if origin in _CORS_ORIGINS or origin.startswith("http://localhost") or origin.startswith("http://127.0.0.1"):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Headers"] = "Content-Type, x-api-key"
        headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    # exc.detail is the limit that tripped, e.g. "30 per 1 minute" — routes range from 5 to 120/min,
    # so a fixed number here told callers the wrong budget (retro#1109).
    return JSONResponse({"detail": f"Rate limit exceeded — max {exc.detail}"}, status_code=429, headers=headers)


app = FastAPI(
    title="TruthMachine Oracle API",
    description="Calibrated probability estimates for binary questions, weighted by historical source accuracy.",
    version=build_info()["version"],  # single-sourced from pyproject [project].version
    lifespan=lifespan,
)

app.state.limiter = limiter
# Starlette types a handler's exception as the base Exception; slowapi's is narrower.
app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)  # type: ignore[arg-type]

# Allow oracle-test.html / oracle-mcp-test.html on GitHub Pages to call this API.
# "Authorization" is for oracle-mcp-test.html's browser-side /mcp calls (Bearer
# token from the Cognito PKCE flow) — REST endpoints still use x-api-key only.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://daatan.github.io",
        "https://bayes.daatan.com",
    ],
    # Starlette matches allow_origins exactly (wildcard ports don't work there),
    # so localhost dev origins need a regex.
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "x-api-key", "Authorization"],
)


@app.get("/", include_in_schema=False)
async def root():
    """Redirect to the interactive test console."""
    return RedirectResponse("https://daatan.github.io/retro/oracle-test.html")


@app.get("/bayes/nodes", tags=["BayesOracle"])
async def bayes_nodes(
    observations: str = Query(
        default="",
        description=(
            "Comma-separated node=probability overrides, e.g. "
            "'ELECTIONS=0.95,TRUMP=0.70'. "
            "Overrides are clamped to [0, 1]. Unlisted nodes are computed from the DAG."
        ),
    ),
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Return BayesOracle probabilities for the Israeli-politics DAG.

    Each node has a prior; children are computed from their parents via a
    fitted-intercept logistic CPT (exact enumeration over parent states), so
    baseline reproduces the priors and mutually-exclusive outcome groups stay on
    the probability simplex.  The graph lives in ``bayesoracle/graph_political.json``.
    Supply ``observations`` to lock specific nodes and see how the rest shifts.
    """
    obs = parse_node_observations(observations)
    return {"nodes": compute_nodes(obs or None)}


@app.post("/v2/forecast", response_model=V2JobCreated, status_code=202, tags=["V2"])
@limiter.limit("5/minute")
async def v2_forecast(request: Request, body: V2ForecastRequest, client: ApiKeyClient = Depends(verify_api_key)):  # request: required by slowapi
    """Oracle 2.0 playground (retro#595): start a traced query-path run and
    return its job id. Poll ``GET /v2/jobs/{id}`` for the growing trace."""
    check_request_model(body.decompose_model, route="v2_forecast", client=client)
    job = start_job(body)
    return V2JobCreated(job_id=job["id"], status=job["status"])


@app.get("/v2/jobs/{job_id}", tags=["V2"])
async def v2_job(job_id: str, _: ApiKeyClient = Depends(verify_api_key)):
    """The full trace of a playground run: nodes, edges, every prompt and
    response, the log, and the result once done. 404 for unknown ids."""
    job = get_job(job_id)
    if job is None:
        return JSONResponse(status_code=404, content={"detail": "unknown job"})
    return job


@app.get("/leaderboard", tags=["Meta"])
async def leaderboard(_: ApiKeyClient = Depends(verify_api_key)):
    """
    Return the source credibility leaderboard, sorted by skill conservative score (μ − 3σ).

    A FROZEN snapshot (see `snapshot_date`) — the legacy vault, kept only as
    the credibility fallback. Watched for manual rewrites every N seconds, but
    nothing has regenerated it since 2026-03-28. See GET /leaderboard/resolution-shadow
    for the newer, resolution-informed board (small sample size).
    """
    return {
        "sources": get_leaderboard_data(),
        "count": leaderboard_size(),
        "snapshot_date": leaderboard_snapshot_date(),
    }


@app.post("/leaderboard/ingest", response_model=IngestResolutionResponse, tags=["Meta"])
@limiter.limit("60/minute")
async def leaderboard_ingest(
    request: Request,  # required by slowapi
    body: IngestResolutionRequest,
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Credibility feedback loop, steps 1+3 (docs/ORACLE_VARIABLES.md §9).
    Ingest one resolved forecast's per-source stances, then (if it's new,
    not a duplicate) replay the full accumulated history through OpenSkill
    to refresh the resolution-informed shadow score — see
    GET /leaderboard/resolution-shadow.

    Storage/shadow only while resolution_shadow_credibility_enabled is off
    (the default) — the rescored board is then read by nothing but
    GET /leaderboard/resolution-shadow, and leaderboard.json is untouched
    either way. Idempotent on prediction_id: re-sending the same
    prediction_id is a no-op (already_ingested=true), safe for a
    fire-and-forget retry on the caller's side.

    Also feeds the settlement-pin ledger (retro#361 Phase 1): when the
    payload carries a ``settlement_snapshot``, records the pin's declared
    direction against ``outcome`` for GET /leaderboard/settlement-pin-report.
    Independent idempotency from the resolution-feedback store above — keyed
    on prediction_id in its own ledger file — so a retry that adds a
    snapshot the first push omitted can still land it.
    """
    result = await ingest_resolution(settings.resolved_resolution_feedback_path, body)
    await record_settlement_pin(settings.resolved_settlement_pin_ledger_path, body)
    tags_changed = await asyncio.to_thread(
        record_tags, settings.resolved_resolution_tags_path, body.prediction_id, body.tags
    )
    if not result.already_ingested or tags_changed:
        await _rescore_resolution_boards()
    return result


@app.delete("/leaderboard/ingest/{prediction_id}", response_model=UningestResolutionResponse, tags=["Meta"])
@limiter.limit("60/minute")
async def leaderboard_uningest(
    request: Request,  # required by slowapi
    prediction_id: str,
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Undo POST /leaderboard/ingest for a resolution an admin reverted (daatan#2077):
    drops the prediction from the feedback, settlement-pin and tags files, clears both
    dedup keys so a later re-resolution is accepted as new, and replays the boards.

    Idempotent. It always rescores, even with nothing to remove, so a retry after a
    crash between the removal and the replay still repairs the boards.
    """
    feedback_removed = await forget_resolution(settings.resolved_resolution_feedback_path, prediction_id)
    settlement_pins_removed = await forget_settlement_pin(settings.resolved_settlement_pin_ledger_path, prediction_id)
    tags_removed = await asyncio.to_thread(remove_tags, settings.resolved_resolution_tags_path, prediction_id)
    await _rescore_resolution_boards()
    return UningestResolutionResponse(
        feedback_removed=feedback_removed,
        settlement_pins_removed=settlement_pins_removed,
        tags_removed=tags_removed,
    )


async def _rescore_resolution_boards() -> None:
    await asyncio.to_thread(
        rescore_from_disk,
        settings.resolved_resolution_feedback_path,
        settings.resolved_resolution_leaderboard_path,
    )
    await asyncio.to_thread(
        rescore_authors_from_disk,
        settings.resolved_resolution_feedback_path,
        settings.resolved_resolution_author_leaderboard_path,
        settings.resolved_resolution_tags_path,
    )
    # Pick the freshly-scored board up immediately rather than waiting out
    # the daily refresh timer — otherwise live weights would lag a change in
    # resolutions by up to leaderboard_refresh_seconds.
    if settings.resolution_shadow_credibility_enabled:
        await refresh_shadow_cache(
            settings.resolved_resolution_leaderboard_path,
            settings.resolved_resolution_feedback_path,
        )


@app.get("/leaderboard/resolution-shadow", tags=["Meta"])
async def leaderboard_resolution_shadow(_: ApiKeyClient = Depends(verify_api_key)):
    """
    Credibility feedback loop, step 3 (docs/ORACLE_VARIABLES.md §9) — the
    resolution-informed shadow score, recomputed from scratch on every
    /leaderboard/ingest call. For comparing against the live /leaderboard
    (vault-curated) during the observation step (step 4). Does not affect
    get_credibility_weight() or /forecast.
    """
    data = await asyncio.to_thread(load_shadow_leaderboard, settings.resolved_resolution_leaderboard_path)
    return {"sources": data, "count": len(data)}


@app.get("/leaderboard/author-shadow", tags=["Meta"])
async def leaderboard_author_shadow(tag: str | None = None, _: ApiKeyClient = Depends(verify_api_key)):
    """
    Author-scoring lane shadow board (author-scoring redesign, Phase 1 step
    3): per-(byline author, outlet) resolution-time Brier + OpenSkill over
    the ingested author_signals, recomputed from scratch on every
    /leaderboard/ingest call. Shadow only — nothing reads this into
    /forecast weighting or get_credibility_weight().

    ``?tag=<slug>`` (retro#973) returns the same board scored over only the
    resolutions carrying that Daatan topic tag; an unknown tag yields an empty
    board. No param = the overall board.
    """
    if tag:
        data = await asyncio.to_thread(load_tag_board, settings.resolved_resolution_author_leaderboard_path, tag)
    else:
        data = await asyncio.to_thread(load_shadow_leaderboard, settings.resolved_resolution_author_leaderboard_path)
    return {"authors": data, "count": len(data)}


@app.get("/leaderboard/author-shadow/resolutions", tags=["Meta"])
async def leaderboard_author_shadow_resolutions(_: ApiKeyClient = Depends(verify_api_key)):
    """
    The author lane's scored resolutions, one row each (daatan#2266): ``prediction_id``,
    ``outcome``, ``experts_prob`` (each byline's mean lean as ``stance_to_prob``, the
    prediction the author board scores, averaged over the resolution's bylines) and
    ``bylines``. Written beside the author board on every rescore, so it always matches it.
    Lets daatan put "the experts" next to its users and the Oracul on the same forecasts.
    Shadow only.
    """
    data = await asyncio.to_thread(load_expert_resolutions, settings.resolved_resolution_author_leaderboard_path)
    return {"resolutions": data, "count": len(data)}


@app.get("/leaderboard/matrix", response_model=LeaderboardMatrixResponse, tags=["Meta"])
async def leaderboard_matrix(_: ApiKeyClient = Depends(verify_api_key)):
    """
    Per-source-column statistics over the reception matrix (Daatan/daatan#1644
    item 2.7). A null-safe stub: it returns no columns until Phase 3 (retro#678)
    computes them. It reads no ledger and nothing in the estimate reads it. The
    author lane keeps its own endpoint, GET /leaderboard/author-shadow.
    """
    return LeaderboardMatrixResponse()


@app.get("/leaderboard/settlement-pin-report", response_model=SettlementPinReportResponse, tags=["Meta"])
async def leaderboard_settlement_pin_report(
    include_confirmed: bool = Query(default=False, description="Include pins that agreed with their resolution too, not just contradicted ones"),
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Settlement-pin quality report (retro#361 Phase 1) — every settlement pin
    on record, compared against its eventual resolved outcome. Recomputed
    from the ledger on disk on every call, same as GET /leaderboard/*-shadow.

    Defaults to contradicted pins only — the direct answer to "which pins
    were wrong". Pass include_confirmed=true for the full ledger (both
    directions), e.g. to compute a denominator for pin precision.

    Deliberately does NOT classify *why* a contradicted pin was wrong
    (extraction error / question semantics / genuine miss / pin-correct) —
    that heuristic is the issue's Phase 2, scoped out here as follow-up work
    requiring its own review.
    """
    all_entries = await load_ledger(settings.resolved_settlement_pin_ledger_path)
    contradicted = [e for e in all_entries if e.contradicted]
    return SettlementPinReportResponse(
        entries=all_entries if include_confirmed else contradicted,
        contradicted_count=len(contradicted),
        total_settled_pins=len(all_entries),
    )


@app.get("/health", tags=["Meta"])
async def health():
    """Liveness probe — no auth required."""
    bi = build_info()
    return {
        "status": "ok",
        "version": bi["version"],
        "build": bi["build"],
        "git_sha": bi["git_sha"],
        "git_branch": bi["git_branch"],
        "built_at": bi["built_at"],
        "leaderboard_sources": leaderboard_size(),
        "cache": {
            "enabled": forecast_cache.enabled,
            **forecast_cache.stats().as_dict(),
        },
        # Batch-loop liveness for daatan's evidence-health cron (retro#996); null when
        # the heartbeat file is missing or unreadable.
        "batch_loop": read_batch_heartbeat(grouped(settings).caches.data_dir),
    }


@app.get("/version", response_model=VersionResponse, tags=["Meta"])
async def version():
    """Build provenance — version + deployed commit. No auth required."""
    return build_info()


@app.post("/forecast", response_model=ForecastResponse, tags=["Forecast"])
@limiter.limit("10/minute")
async def forecast(
    request: Request,  # required by slowapi
    body: ForecastRequest,
    client: ApiKeyClient = Depends(verify_api_key),
):
    """
    Given a binary question, return a calibrated probability distribution.

    The `mean` field is in stance space [-1, 1].
    Convert to probability [0, 1] with: `p = (mean + 1) / 2`
    """
    return await run_forecast(body, client=client)


@app.post("/pool/aggregate", response_model=PoolAggregateResponse, tags=["Forecast"])
# Compute-only (no search, no model call), so the limit guards against a runaway caller
# and nothing else. daatan's daily requote recomputes every open-ended forecast's pool
# in one pass (Daatan/daatan#2525), on top of the live article pushes.
@limiter.limit("300/minute")
async def pool_aggregate(
    request: Request,  # required by slowapi
    body: PoolAggregateRequest,
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Recompute a pooled estimate over an already-extracted evidence pool —
    no search and no extraction calls. Reuses the exact same pooling math
    `/forecast` uses live, so a recompute can never silently drift from a
    fresh run of the same evidence (retro docs/ORACLE_VARIABLES.md,
    recompute-over-pool).

    Not LLM-free: a pool that reaches a settlement pin runs the settlement
    verifier (up to `settlement_verifier_votes` calls) unless the verdict
    store hits (retro#388, retro#835). Replaying pools off-box should set
    `SETTLEMENT_VERIFIER_ENABLED=false`.

    The `mean` field is in stance space [-1, 1], same as `/forecast`.
    """
    return await run_pool_aggregate(body)


@app.post("/relevance", response_model=RelevanceResponse, tags=["Forecast"])
@limiter.limit("120/minute")
async def relevance(
    request: Request,  # required by slowapi
    body: RelevanceRequest,
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Judge one (claim, article) pair with the gatekeeper — the same claim-aware
    screener `/forecast` already runs on every article it aggregates
    (`tm.gatekeeper.check_is_prediction`). This endpoint exposes it standalone, so
    a caller can ask "does this article bear on this claim?" without paying for a
    whole `/forecast` run. Two differences from `/forecast`'s gatekeeper: the model
    is `relevance_model` (prod: Gemini 3.5 Flash-Lite on Vertex AI via the
    relevance-model-vertex.conf drop-in, retro#1038; unset, it falls back to the
    gatekeeper's Nova Micro), and the prompt adds the numeric-bar exception
    (`RELEVANCE_PROMPT_PREFIX`, retro#1054).

    Why it exists: news-indexer gates forecast↔article matching on embedding
    cosine, which *misranks* — a tangential article can outscore an on-topic one,
    so genuinely relevant coverage never reaches the Oracul at all. news-indexer
    calls this to give poorly-ranked candidates a second, claim-aware opinion.

    Stateless, and no search — one LLM call. It does not aggregate, does not
    touch the leaderboard, and does not affect `/forecast`'s behaviour.
    """
    evidence = grouped(settings).evidence
    flex = evidence.relevance_flex_enabled and body.short_form
    cached = False
    try:
        if body.short_form and _relevance_cache is not None:
            # retro#1099: the cached v4-sf2 prompt, answered by the ordinary call on any failure.
            out, usage, cached = await check_relevance_short_form(
                body.article_text, body.source_name, body.article_date, body.claim,
                cache=_relevance_cache, language=body.language,
                flex=flex, flex_timeout=evidence.relevance_flex_timeout_seconds,
            )
        else:
            out, usage = await check_is_prediction(
                article_text=body.article_text,
                source_name=body.source_name,
                article_date=body.article_date,
                event_name=body.claim,
                short_form=body.short_form,
                language=body.language,
                model=evidence.relevance_model,
                numeric_bar_exception=True,  # retro#1054
                # retro#1098: Vertex Flex PayGo, falling back to the standard tier on any failure.
                # short_form only (Mark, 2026-11-22): that lane is ~97% of the calls, while the
                # cosine lane is ~3% of calls but ~75% of deliveries, so it keeps the fast tier and
                # stays out of any Flex trouble.
                flex=flex,
                flex_timeout=evidence.relevance_flex_timeout_seconds,
                role="relevance",  # pipeline/models.yaml
            )
    except Exception as exc:  # noqa: BLE001 - logged, fail-open
        logger.warning("relevance check failed claim=%.60s err=%s", body.claim, exc)
        # The provider's error text names projects, models and routes: log only (retro#1082).
        return JSONResponse({"detail": "Relevance check failed"}, status_code=502)
    return RelevanceResponse(
        is_prediction=out.is_prediction,
        relevance_score=out.relevance_score,
        reason=out.reason,
        prediction_count_estimate=out.prediction_count_estimate,
        model=evidence.relevance_model or _pipeline_settings.gatekeeper_model,
        gatekeeper_prompt_version=(
            RELEVANCE_SHORT_FORM_CACHED_PROMPT_VERSION if cached else RELEVANCE_GATEKEEPER_PROMPT_VERSION
        ),
        gatekeeper_prompt_hash=(
            RELEVANCE_SHORT_FORM_CACHED_PROMPT_HASH if cached else RELEVANCE_GATEKEEPER_PROMPT_HASH
        ),
        gatekeeper_schema_hash=GATEKEEPER_SCHEMA_HASH,
        token_usage=TokenUsage.from_usages([usage]),
    )


@app.post("/search", response_model=SearchResponse, tags=["Search"])
@limiter.limit("60/minute")
async def search(
    request: Request,  # required by slowapi
    body: SearchRequest,
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Search for news articles using the provider fallback chain
    (news-indexer → SerpAPI → Brave → Exa → Tavily → … → DDG → trusted sites →
    GDELT Doc → GDELT BQ; see `tm/web_search.py`). First non-empty provider wins, unless
    `min_results` > 0 and news-indexer served fewer hits than that — then the paid legs run
    too and their new URLs are appended (dedup by URL, up to `limit`). That second pass is
    capped at `SEARCH_TOPUP_BUDGET_S` (15 s): on expiry the index hits come back alone and
    `provider_chain` ends in `topup_timeout`. A floor above `limit` counts as `limit`.
    """
    return await run_search(body)


@app.get("/search/health", response_model=SearchHealthResponse, tags=["Search"])
async def search_health(_: ApiKeyClient = Depends(verify_api_key)):
    """
    Per-provider search health: key configured, in-process quota flag, and live credit
    count where the provider exposes a credit API (SerpAPI).
    """
    return await run_search_health()


@app.post("/llm", response_model=LlmResponse, tags=["IBI"])
@limiter.limit("30/minute")
async def llm_proxy(
    request: Request,
    body: LlmRequest,
    client: ApiKeyClient = Depends(verify_api_key),
):
    """
    Proxy LLM calls to Bedrock (via tm.llm → litellm) using the server's AWS creds.
    Accepts model + messages, returns the assistant's text content. ``model`` is a
    litellm ID and defaults to the server's configured Bedrock model; callers may
    override it (e.g. bedrock/amazon.nova-micro-v1:0).

    Uses the non-retrying complete_text_once_with_usage: this is an interactive
    endpoint and daatan's caller times out at 60s, so we don't want the
    [30,60,120] backoff.

    retro#432: a ``max_articles``-capped key exists specifically to stop
    unmetered LLM spend (the staging-key-cutover incident, see auth.py). That
    cap has no natural meaning here — this route has no article concept to
    scale it against — so a capped client is denied the endpoint outright
    rather than partially metered; the whole point of the cap is that this
    key must not drive uncontrolled spend.
    """
    if client.max_articles is not None:
        logger.warning("event=llm_proxy_denied_capped_client client=%s", client.name)
        return JSONResponse(
            {"detail": "This API key is spend-capped and cannot use the raw /llm proxy"},
            status_code=403,
        )
    model = resolve_request_model(body.model, route="llm", client=client) or grouped(settings).extraction.judge_model
    messages = [{"role": m.role, "content": m.content} for m in body.messages]
    try:
        content, usage = await complete_text_once_with_usage(
            model,
            messages=messages,
            temperature=body.temperature,  # the caller's; max_tokens from pipeline/models.yaml
            timeout=role_timeout_s("llm_proxy"),
            **role_params("llm_proxy"),
            # Raw proxy: the caller picked the model and gets its default behaviour. The
            # Haiku 5.x thinking-off default (retro#1101) is for the fixed-cap internal judges.
            thinking=True,
        )
    except Exception as exc:  # noqa: BLE001 - logged, fail-open
        logger.warning("llm proxy failed model=%s err=%s", model, exc)
        return JSONResponse({"detail": "LLM call failed"}, status_code=502)  # see /relevance
    return LlmResponse(content=content, model=model, token_usage=TokenUsage.from_usages([usage]))


@app.post("/fetch-url", response_model=FetchUrlResponse, tags=["IBI"])
@limiter.limit("30/minute")
async def fetch_url(request: Request, body: FetchUrlRequest):
    """
    Fetch an article URL and extract its text, title, and publication date.
    Uses trafilatura. Intentionally public (no x-api-key) so the IBI tool works
    without a key, but rate-limited and SSRF-guarded: rejects non-http(s) schemes
    and hosts that resolve to non-public addresses.

    Extraction logic lives in article_fetch.fetch_and_extract, shared with the
    MCP `fetch_article` tool so the SSRF-sensitive path has one implementation.
    """
    caller = f"rest:{request.client.host if request.client else '-'}"
    try:
        return await fetch_and_extract(body.url, caller=caller)
    except ArticleFetchError as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)


@app.get("/pm/paper", tags=["Polymarket"])
@limiter.limit("30/minute")
async def pm_paper(
    request: Request,
    format: str = Query(default="json", pattern="^(json|md)$", description="json (default) or md for a Markdown scorecard"),
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Scorecard of the Polymarket **paper**-trading bot (retro#620): Oracle
    probability vs market price per tracked market, notional positions marked
    to the latest price, and Brier of Oracle vs market on resolved markets.
    Rebuilt from the on-box JSONL ledger on every call; no Polymarket call is
    made here. Read-only, and needs a key: it carries Polymarket prices.
    """
    report = await asyncio.to_thread(build_pm_paper_report, settings.resolved_polymarket_paper_ledger_dir)
    if format == "md":
        return PlainTextResponse(render_pm_paper_markdown(report), media_type="text/markdown; charset=utf-8")
    return JSONResponse(report)


@app.get("/manifold/paper", tags=["Manifold"])
@limiter.limit("30/minute")
async def manifold_paper(
    request: Request,
    format: str = Query(default="json", pattern="^(json|md)$", description="json (default) or md for a Markdown scorecard"),
    _: ApiKeyClient = Depends(verify_api_key),
):
    """
    Calibration scorecard of the Manifold **paper** bot (retro#918): Oracle
    probability vs Manifold price per tracked binary market, Brier and log-loss
    of both on resolved YES/NO markets (same snapshot), a bootstrap CI on the
    Brier difference, a reliability table, and the pre-registered pass bar.
    Rebuilt from the on-box JSONL ledger on every call; no Manifold call is made
    here. Read-only, and needs a key, like `/pm/paper`.
    """
    report = await asyncio.to_thread(build_manifold_paper_report, settings.resolved_manifold_paper_ledger_dir)
    if format == "md":
        return PlainTextResponse(render_manifold_paper_markdown(report), media_type="text/markdown; charset=utf-8")
    return JSONResponse(report)


# ── MCP server mount (only when Cognito OAuth is configured) ─────────────────
# The MCP protocol endpoint is mounted at /mcp. Its OAuth 2.0 protected-resource
# metadata (RFC 9728) must be served at the ORIGIN root so clients can discover
# the Authorization Server from the bare resource URL — mounting the whole
# sub-app would bury it under /mcp/.well-known/…, so the metadata routes are
# added to the main app directly while only the protocol endpoint is mounted.
if _mcp is not None:
    from typing import cast

    from mcp.server.auth.routes import create_protected_resource_routes
    from pydantic import AnyHttpUrl

    # Which authorization server the protected-resource metadata points clients
    # at. With the DCR façade configured (human Claude-connector login), the
    # Oracul origin advertises itself as the AS so it can inject a
    # registration_endpoint Cognito lacks (see mcp_dcr.py); otherwise the metadata
    # points straight at the Cognito issuer (the M2M path needs no registration).
    if settings.dcr_enabled:
        from .mcp_dcr import create_dcr_routes

        _authorization_servers = [settings.mcp_as_issuer]
        for _route in create_dcr_routes(settings):
            app.router.routes.append(_route)
        logger.info("MCP DCR façade enabled (AS metadata + /register at origin)")
    else:
        _authorization_servers = [settings.cognito_issuer]

    for _route in create_protected_resource_routes(
        # Plain strings, as before: the SDK validates them into AnyHttpUrl itself
        # (ProtectedResourceMetadata). The casts are for mypy only.
        resource_url=cast(AnyHttpUrl, settings.mcp_resource_url),
        authorization_servers=cast(list[AnyHttpUrl], _authorization_servers),
        scopes_supported=[SCOPE_READ, SCOPE_FORECAST],
    ):
        app.router.routes.append(_route)
    app.mount("/mcp", _mcp.streamable_http_app())
    logger.info("Mounted MCP server at /mcp (OAuth RS via Cognito)")
