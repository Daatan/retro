"""
Pipeline runner: orchestrates gatekeeper → extraction for one article.
"""

from dataclasses import dataclass
from typing import Optional

from rich.console import Console

from .gatekeeper import check_is_prediction, is_short_form
from .extractor import extract_predictions
from .guards import GuardContext, Lane, apply_guard_chain
from .config import settings
from .models import ExtractionOutput, CellStatus
from .progress import update_cell

console = Console()


@dataclass
class ArticleInput:
    text: str
    source_id: str
    source_name: str
    article_date: str
    event_id: str
    event_name: str
    event_description: str
    journalist: Optional[str] = None
    article_url: Optional[str] = None


@dataclass
class PipelineResult:
    article: ArticleInput
    is_prediction: bool
    gatekeeper_reason: str
    extraction: Optional[ExtractionOutput] = None
    error: Optional[str] = None
    # The extractor model this article was actually run against (retro#688). Set on
    # every return path, including the failure ones, because the caller writes it as
    # per-row provenance and previously wrote `settings.extractor_model` — a global
    # that stops being the truth the moment any row is routed elsewhere. A caller
    # that reads provenance to decide whether a cached row is stale (orchestrator's
    # `_negative_marker_is_current`) gets the wrong answer forever if this lies.
    extractor_model: str = ""


async def run_article(
    article: ArticleInput,
    extractor_model: Optional[str] = None,
) -> PipelineResult:
    """Gatekeeper → extraction for one article.

    ``extractor_model`` (retro#688) overrides the configured extractor for this article
    only, exactly as ``extract_predictions``' own ``model`` parameter does — None keeps
    ``settings.extractor_model``. The choice is made by the caller
    (``archetype.select_extractor_model``, from the event); nothing here decides policy.
    The gatekeeper is not routed: it is a cheap binary is-this-a-prediction call, and
    retro#664's numeric failures were all in extraction.
    """
    update_cell(article.event_id, article.source_id, CellStatus.in_progress)
    effective_model = extractor_model or settings.extractor_model

    # Short-form sources are judged on content, not length (retro#297/#542): without this the
    # batch pipeline judges terse posts on the long-form prompts, whose ~200-word floor rejects
    # (or confabulates on) exactly that class. Host list lives in `gatekeeper` so this path and
    # the live /forecast one cannot drift apart again — they already had, on INN.
    # Forward-only: cached extractions keep their pre-fix results — see the issue's cache caveat.
    short_form = is_short_form(article.article_url)

    try:
        # Stage 1: Gatekeeper
        gate, _ = await check_is_prediction(
            article_text=article.text,
            source_name=article.source_name,
            article_date=article.article_date,
            event_name=article.event_name,
            short_form=short_form,
            role="gatekeeper_batch",  # pipeline/models.yaml
        )

        if not gate.is_prediction:
            update_cell(article.event_id, article.source_id, CellStatus.no_predictions)
            return PipelineResult(
                article=article,
                is_prediction=False,
                gatekeeper_reason=gate.reason,
                extractor_model=effective_model,
            )

        # Stage 2: Extraction
        extraction, _ = await extract_predictions(
            article_text=article.text,
            source_name=article.source_name,
            article_date=article.article_date,
            event_name=article.event_name,
            event_description=article.event_description,
            journalist=article.journalist or "unknown",
            short_form=short_form,
            model=extractor_model,
        )

        # The enforce_*/audit_*/flag_* chain, shared with the live /forecast lane (retro#428,
        # retro#1118). Batch feeds calibration, Brier/ELO scoring and the public atlas, and a bad
        # extraction is cached indefinitely by (article_hash, event_id, prompt_version), so
        # skipping these here let already-fixed bugs (24.4% of precursor rows, 30.3% of
        # interested-party rows over-cap) back into the vault permanently. Which steps this lane
        # skips, and why, is tm.guards.LANE_EXCLUSIONS[Lane.BATCH]: the batch per-event schema
        # has no claim deadline, direction, archetype or creation date.
        extraction.predictions = apply_guard_chain(
            extraction.predictions,
            GuardContext(
                article_date=article.article_date,
                event_name=article.event_name,
                event_description=article.event_description,
                url=article.article_url,
                text=article.text,
            ),
            lane=Lane.BATCH,
        )

        update_cell(
            article.event_id,
            article.source_id,
            CellStatus.done,
            prediction_count=len(extraction.predictions),
        )

        return PipelineResult(
            article=article,
            is_prediction=True,
            gatekeeper_reason=gate.reason,
            extraction=extraction,
            extractor_model=effective_model,
        )

    except Exception as e:  # noqa: BLE001 - error recorded in the result, fail-open
        error_msg = str(e)
        update_cell(article.event_id, article.source_id, CellStatus.failed, error=error_msg)
        return PipelineResult(
            article=article,
            is_prediction=False,
            gatekeeper_reason="",
            error=error_msg,
            extractor_model=effective_model,
        )
