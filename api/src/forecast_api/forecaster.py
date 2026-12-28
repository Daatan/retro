"""
Core forecast logic — Phase 2: live pipeline integration.

Flow:
  1. search_articles(question) — multi-provider chain (news-indexer first, then GDELT/Google-CSE/SerpAPI/…/DDG); see tm.web_search
  2. For each article (in parallel): gatekeeper → extractor
  3. Weight each source by credibility from leaderboard
  4. Aggregate: weighted mean stance + 95% CI → return ForecastResponse
"""
import asyncio
import enum
import hashlib
import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, NamedTuple, Optional, Sequence
from urllib.parse import urlparse

import httpx

# The `_`-prefixed prompt blocks are imported deliberately (retro#731). Renaming them
# public would be the tidier-looking option and the wrong one: they are private to the
# calling convention — nothing outside their own module may APPEND them — and a public
# name invites exactly that. What this module does with them is neither calling nor
# formatting, only hashing, so the privacy the underscore asks for is intact.
from tm.gatekeeper import (
    carries_proposition,
    check_is_prediction,
    has_no_article_page,
    is_short_form,
    PROMPT_PREFIX as _GATEKEEPER_PROMPT_PREFIX,
    RELEVANCE_PROMPT_PREFIX as _RELEVANCE_GATEKEEPER_PROMPT_PREFIX,
    PROMPT_SUFFIX as _GATEKEEPER_PROMPT_SUFFIX,
    _SHORT_FORM_OVERRIDE as _GATEKEEPER_SHORT_FORM_BLOCK,
    _LANGUAGE_HINT as _GATEKEEPER_LANGUAGE_HINT_BLOCK,
    RELEVANCE_SHORT_FORM_CACHED_TEXT as _RELEVANCE_SHORT_FORM_CACHED_TEXT,
    RELEVANCE_SHORT_FORM_SUFFIX as _RELEVANCE_SHORT_FORM_SUFFIX,
)
from tm.extractor import (
    extract_predictions,
    CacheWriteCoordinator,
    audit_author_lean_sign_mismatch,
    PROMPT_PREFIX as _EXTRACTOR_PROMPT_PREFIX,
    PROMPT_SUFFIX as _EXTRACTOR_PROMPT_SUFFIX,
    _CONDITIONAL_BLOCK as _EXTRACTOR_CONDITIONAL_BLOCK,
    _SHORT_FORM_OVERRIDE as _EXTRACTOR_SHORT_FORM_BLOCK,
    _LANGUAGE_HINT as _EXTRACTOR_LANGUAGE_HINT_BLOCK,
)
from tm.guards import GuardContext, Lane, apply_guard_chain
from tm.models import (
    ClaimActor as ElicitedClaimActor,
    ExtractionOutput,
    GatekeeperOutput,
    PredictionExtraction,
)
from tm.web_search import NEWS_INDEXER_API_KEY, NEWS_INDEXER_URL, SearchResult, search_capturing
from tm.config import settings as _pipeline_settings
from tm.llm import complete_text_once_with_usage, rendered_response_schema
from tm.model_roles import role_params, role_timeout_s
from tm.article_fetch import extract_article_text, fetch_article_page, is_paywall_stub
from tm.net_guard import UnsafeURLError
# Same URL-path date parser the batch ingest uses. Sharing it keeps the two paths'
# idea of "can we date this article" identical rather than growing a second dialect.
from tm.web_search_ingest import (
    _date_from_url,
    is_redirector_url,
    normalise_published_date,
)

# gatekeeper.py/extractor.py each split their PROMPT into a cacheable PROMPT_PREFIX
# (fixed instructions) + PROMPT_SUFFIX (article/variable fields) so llm.py can mark
# the prefix as a Bedrock/Anthropic cache breakpoint. These two reconstruct the full,
# unformatted prompt text — byte-identical to the pre-split PROMPT — purely for the
# debug/introspection fields below (ForecastDebug.gatekeeper_prompt/extractor_prompt);
# nothing here re-enters an actual LLM call.
GATEKEEPER_PROMPT = _GATEKEEPER_PROMPT_PREFIX + _GATEKEEPER_PROMPT_SUFFIX
EXTRACTOR_PROMPT = _EXTRACTOR_PROMPT_PREFIX + _EXTRACTOR_PROMPT_SUFFIX

# daatan#1604/retro#627: provenance for a caller (daatan) persisting extraction results,
# so a stored stance/certainty value can be traced back to the prompt that produced it.
# Bump the *_VERSION string by hand whenever either prompt changes materially — it's a
# human-readable label only, see docs/PROMPT_VERSIONS.md. The *_HASH is computed from the
# actual prompt text above, so it stays correct even if a version bump is forgotten.
GATEKEEPER_PROMPT_VERSION = "v3"
EXTRACTOR_PROMPT_VERSION = "v20"
GATEKEEPER_PROMPT_HASH = hashlib.sha256(GATEKEEPER_PROMPT.encode()).hexdigest()[:16]
EXTRACTOR_PROMPT_HASH = hashlib.sha256(EXTRACTOR_PROMPT.encode()).hexdigest()[:16]

# retro#1054: /relevance runs its own gatekeeper prefix (the numeric-bar exception, see
# tm.gatekeeper.RELEVANCE_PROMPT_PREFIX), so it gets its own label and hash — /forecast's
# GATEKEEPER_PROMPT_* above stay what /forecast actually sends. Same schema and tail blocks.
RELEVANCE_GATEKEEPER_PROMPT = _RELEVANCE_GATEKEEPER_PROMPT_PREFIX + _GATEKEEPER_PROMPT_SUFFIX
RELEVANCE_GATEKEEPER_PROMPT_VERSION = "v3-r1"
RELEVANCE_GATEKEEPER_PROMPT_HASH = hashlib.sha256(RELEVANCE_GATEKEEPER_PROMPT.encode()).hexdigest()[:16]

# retro#1099: /relevance's short_form calls with RELEVANCE_CACHE_ENABLED send a different prompt:
# the fixed part (prefix, short_form block, 24 worked examples, answer instruction) sits in a
# Vertex AI explicit context cache and only the post, source, date and claim go per call. It is a
# different text from v3-r1, so it has its own label and hash, and /relevance reports whichever
# prompt actually answered. Same schema (GATEKEEPER_SCHEMA_HASH) and the same language-hint block.
RELEVANCE_SHORT_FORM_CACHED_PROMPT = _RELEVANCE_SHORT_FORM_CACHED_TEXT + _RELEVANCE_SHORT_FORM_SUFFIX
RELEVANCE_SHORT_FORM_CACHED_PROMPT_VERSION = "v4-sf2"
RELEVANCE_SHORT_FORM_CACHED_PROMPT_HASH = hashlib.sha256(
    RELEVANCE_SHORT_FORM_CACHED_PROMPT.encode()
).hexdigest()[:16]

# retro#700: the hashes above cover the hand-written prompt only, and that is not all the
# text the model sees. Both calls are structured calls through instructor's MD_JSON mode,
# which serialises the response model's JSON schema into a system message — field
# descriptions, enum members and Pydantic docstrings included. On today's models that is
# **27% of the extractor's prompt text and 20% of the gatekeeper's**, and it could change
# arbitrarily with no hash movement, no lock diff and no version bump: a prompt-version
# lock that does not lock. It was found the expensive way — retro#681 shipped a 1,283-char
# docstring to the model on every call and the enforcement test stayed green throughout.
#
# Hashed SEPARATELY from the prose rather than folded in, so a lock diff says which half
# moved: "someone reworded the instructions" and "someone added a field" are different
# reviews. Both halves are pinned by docs/prompt_versions.lock.json, and the lock also
# records the rendered length — the failure mode here was not "the schema changed" but
# "the schema quietly grew", and only a number in the diff catches that.
GATEKEEPER_SCHEMA = rendered_response_schema(GatekeeperOutput)
EXTRACTOR_SCHEMA = rendered_response_schema(ExtractionOutput)
GATEKEEPER_SCHEMA_HASH = hashlib.sha256(GATEKEEPER_SCHEMA.encode()).hexdigest()[:16]
EXTRACTOR_SCHEMA_HASH = hashlib.sha256(EXTRACTOR_SCHEMA.encode()).hexdigest()[:16]

# retro#731: and a THIRD half. The two pairs above cover `PROMPT_PREFIX + PROMPT_SUFFIX`
# and the serialised schema — but neither call sends only that. Five instruction blocks
# are appended to `prompt` AFTER `PROMPT_SUFFIX.format(...)` returns (see the tails of
# extractor.extract_predictions and gatekeeper.check_is_prediction), so they are outside
# the reconstructed *_PROMPT above and were outside every hash in the lock. 6,576 chars of
# live prompt text that a lock diff could not see.
#
# `_CONDITIONAL_BLOCK` is 4,233 of those — LARGER than the whole gatekeeper prompt and its
# schema together — and carries three worked examples. retro#720 is what that costs when it
# goes unwatched: `## Multi-stage / bracket events`, a section inside the *hashed* prefix,
# suppressed Nova Lite on unrelated numeric-threshold claims (8/20 -> 18/20 when removed),
# and the cause was the uniform direction of its worked examples, not its length. That is
# retro#700's mechanism running forwards, and this block is the same shape of hazard with
# none of the protection.
#
# Worse than un-hashed: these blocks are CONDITIONALLY injected — a lexical pre-filter picks
# who gets the conditional block, a host allowlist picks who gets short-form. A regression in
# one lands on a subset of traffic, which reads as drift rather than as a change.
#
# ONE ENTRY PER BLOCK, not one folded hash over the concatenation. Folding would make the
# lock cheaper to write and useless to read: every failure would say "the tail moved". Five
# entries mean CI names the block, and the reviewer knows whether they are looking at a
# lexicon-gated instruction change or a Telegram-formatting tweak.
#
# `chars` alongside `hash` for the same reason `schema_chars` exists (retro#681): the failure
# mode is not "it changed" but "it quietly grew", and only a number in the diff catches that.
PROMPT_TAIL_BLOCKS: dict[str, str] = {
    "extractor.conditional": _EXTRACTOR_CONDITIONAL_BLOCK,
    "extractor.short_form": _EXTRACTOR_SHORT_FORM_BLOCK,
    "extractor.language_hint": _EXTRACTOR_LANGUAGE_HINT_BLOCK,
    "gatekeeper.short_form": _GATEKEEPER_SHORT_FORM_BLOCK,
    "gatekeeper.language_hint": _GATEKEEPER_LANGUAGE_HINT_BLOCK,
}
PROMPT_TAIL_BLOCK_HASHES: dict[str, str] = {
    name: hashlib.sha256(text.encode()).hexdigest()[:16]
    for name, text in PROMPT_TAIL_BLOCKS.items()
}

from ._build import build_provenance
from . import digest_shadow
from .auth import ApiKeyClient
from .model_allowlist import check_request_model
from .aggregation import (
    PoolAggregateResult,
    aggregate_pool,
    claim_event_predates_creation,
    claim_weighted_stance,
    conditional_attenuation_coefficient,
    event_date_state,
    evidence_class_weight,
    recency_weight,
    relevance_weight,
    resolve_stance_certainty,
    settlement_grade,
    settlement_vote_validity,
)
from .cache import forecast_cache, search_cache
from .antecedent import antecedent_keep_mask, filter_pool_by_antecedent
from .clustering import (
    cluster_by_event_key,
    cluster_text_for_claims,
    cluster_texts_with_stats,
    event_key_for_row,
)
from .confusion_flags import log_confusion_flags, question_threshold
from .dedup import dedupe_syndicated
from .leaderboard import credibility_key, current_source_weight, get_credibility_weight
from .models import (
    ArticleDebug,
    ClaimDetail,
    DebugInfo,
    ForecastRequest,
    ForecastResponse,
    PoolAggregateRequest,
    PoolAggregateResponse,
    PoolSourceInput,
    Grounds,
    SettlementReading,
    READER_CONFIDENCE_LEVELS,
    SourceSignal,
    TokenUsage,
    Voice,
)
from .config import settings
from .settings_groups import grouped
from .resolution_scorer import archetype_base_rate
from .extraction_memo_store import ExtractionMemoStore
from .jev_value_store import get_max_noul, put_max_noul
from .settlement_verdict_store import get_verdict, put_verdict, verdict_key
from .event_decomposition import decompose_event
from .event_decomposition_store import (
    decomposition_key,
    get_decomposition as get_cached_decomposition,
    put_decomposition,
)
from .settlement_semantic import (
    ALL_GATES,
    SettlementCandidate,
    apply_gates,
    claim_subject_from_question,
    pin_survives,
)
from .settlement_row_reader import (
    SETTLEMENT_ROW_READER_PROMPT_VERSION,
    RowAnswer,
    RowAnswerKind,
    RowArticle,
    build_row_prompt,
    read_settled_rows,
)
from .settlement_verifier import (
    SETTLEMENT_VERIFIER_PROMPT_VERSION,
    SettlementVote,
    Verdict,
    build_prompt,
    verify_settlement,
)
from .premise_verifier import (
    PREMISE_VERIFIER_PROMPT_VERSION,
    PremiseResult,
    premise_check_triggered,
    verify_premise,
)
from .extractor_shadow import fire_extractor_shadow
from .gatekeeper_shadow import fire_gatekeeper_shadow
from .jev_alt import fire_jev_class_alt, fire_jev_gate_alt
from .jev_class import apply_jev_classes, fire_jev_class_shadow, jev_evidence_classes
from .jev_shadow import (current_provider, evaluate_jev_gate, fire_jev_pass1, fire_jev_shadow, jev_pass1,
                         pass1_status, question_fingerprint, resolve_provider, score_scale,
                         script_of, simplify_question)
from .subject_card import (
    SUBJECT_CARD_PROMPT_VERSION,
    SubjectCard,
    derive_subject_card,
    evaluate_subject_gate,
    gate_enforced_here,
)
from .subject_card_store import get_subject_card, put_subject_card, subject_card_key


def _hazard_shadow_base_rate() -> Optional[float]:
    """Base rate the retro#356 shadow hazard drifts a `diffuse` claim toward,
    or None when the feature is off (the default).

    Returning None when disabled is what keeps this free: aggregation treats a
    None base rate as "no shadow opinion" and skips the hazard entirely, so the
    resolution-feedback file is never read on the forecast path unless someone
    has deliberately switched HAZARD_SHADOW_ENABLED on.
    """
    if not settings.hazard_shadow_enabled:
        return None
    rate, _n = archetype_base_rate(
        settings.resolved_resolution_feedback_path,
        "diffuse",
        prior_p=settings.hazard_shadow_prior_p,
        prior_n=settings.hazard_shadow_prior_n,
    )
    return rate

logger = logging.getLogger(__name__)

# In-flight deduplication: cache_key → asyncio.Event.
# When a second request arrives for a key that's already being processed,
# it waits on this event instead of launching a duplicate pipeline.
# Per-worker on purpose (unlike forecast_cache, which is shared — retro#405):
# coalescing across processes needs real distributed locking, and the shared
# cache already catches the expensive half — the duplicate's result is stored
# for every later caller on either worker.
_inflight: dict[str, asyncio.Event] = {}


def _question_hash(question: str) -> str:
    """Short, non-reversible question tag used to correlate log lines."""
    return hashlib.sha256(question.strip().casefold().encode("utf-8")).hexdigest()[:12]


def _log_phase(
    phase: str,
    duration_ms: float,
    *,
    question: str,
    **extra: object,
) -> None:
    """
    Emit a structured single-line log for one phase of a forecast call.

    The line is key=value formatted so it is readable by humans and greppable
    by log aggregators (``journalctl``/CloudWatch) without a dedicated parser.
    Correlate related phases with ``question_hash``.
    """
    fields = {
        "event": "forecast_phase",
        "phase": phase,
        "duration_ms": round(duration_ms, 1),
        "question_hash": _question_hash(question),
        **extra,
    }
    logger.info(" ".join(f"{k}={v}" for k, v in fields.items()))

# Domain → leaderboard source_id mapping (the legacy vault's keys). The resolution board's
# own same-outlet merge is source_identity.OUTLETS (retro#1263); a test keeps them in step.
_DOMAIN_MAP: dict[str, str] = {
    "timesofisrael.com": "toi",
    "haaretz.com": "haaretz",
    "haaretz.co.il": "haaretz",
    "jpost.com": "jpost",
    "ynetnews.com": "ynet",
    "ynet.co.il": "ynet",
    "israelhayom.com": "israel_hayom",
    "israelhayom.co.il": "israel_hayom",
    "globes.co.il": "globes",
    "en.globes.co.il": "globes",
    "maariv.co.il": "maariv",
    "calcalist.co.il": "calcalist",
    "walla.co.il": "walla",
    "news.walla.co.il": "walla",
    "mako.co.il": "mako",
    "kan.org.il": "kan",
    "13tv.co.il": "channel13",
    "reuters.com": "reuters",
    "bbc.com": "bbc",
    "aljazeera.com": "aljazeera",
    "cnn.com": "cnn",
    "bloomberg.com": "bloomberg",
    "wsj.com": "wsj",
    "ft.com": "ft",
    "apnews.com": "ap",
}


def _source_id_from_url(url: str) -> str:
    domain = re.sub(r"^www\.", "", urlparse(url).netloc)
    for key, sid in _DOMAIN_MAP.items():
        if domain == key or domain.endswith("." + key):
            return sid
    return domain  # fallback: raw domain as id


def _source_name_of(result) -> str:
    """The name a row is stored and scored under: the search result's own source, else the
    URL-derived id. It is `SourceSignal.source_name`; daatan stores it as the row's `source`,
    so the resolution ledger, and the board replayed from it, are keyed by it (retro#1263).
    """
    return result.source or _source_id_from_url(result.url)


def _load_source_strata() -> dict[str, str]:
    """source_id -> lineage stratum key ("country:language"), for
    `aggregation.source_lineage_stratum_factors` (retro#782). Generated,
    versioned data — see `api/scripts/generate_source_strata_782.py` — not
    hand-authored here, same "static lookup baked at import time" role
    `_DOMAIN_MAP` plays above, just sourced from a repo-root JSON file
    instead of inline in code. Missing file -> empty dict (every source_id
    falls back to its own singleton stratum), matching leaderboard.py's
    fail-open convention for a missing data file.
    """
    path = Path(__file__).resolve().parents[3] / "data" / "source_strata.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text()).get("strata", {})


_SOURCE_STRATA: dict[str, str] = _load_source_strata()


def build_claims_detail(predictions: list[PredictionExtraction]) -> list[ClaimDetail]:
    """Project this article's claims onto the wire's per-claim model (F1/F15,
    retro#364) — the layer the article's fused scalars are reduced from.

    Takes the POST-resolution claims (after the `enforce_*` chain and
    `resolve_stance_certainty()`), i.e. exactly the list the fusion below
    consumes, so `stance`/`certainty`/`evidence_weight`/`fact_signal` remain
    derivable from what is persisted. Persisting the extractor's raw output
    instead would create a second parallel truth that cannot reproduce the
    article's own vote.

    No filtering: unlike `SourceSignal.claims`, a claim with an empty summary
    is kept, because it still carried weight in the reduction.
    """
    return [
        ClaimDetail(
            claim=p.claim,
            quote=p.quote or None,
            stance=p.stance,
            certainty=p.claim_strength,
            claim_strength=p.claim_strength,
            specificity=p.specificity,
            prediction_type=p.prediction_type.value if p.prediction_type is not None else None,
            evidence_class=p.evidence_class,
            quantitative_estimate=p.quantitative_estimate,
            settled=p.settled,
            event_date=p.event_date,
            fact_signal=p.fact_signal,
            fact_signal_absent_reason=p.fact_signal_absent_reason,
            facet=p.facet,
            event_actors=p.event_actors,
            event_target=p.event_target,
            is_occurrence=p.is_occurrence,
            verified=p.verified,
            # retro#681. `model_dump()` rather than the tm object itself: ClaimDetail is the
            # wire contract and must not gain a pipeline-internal type, and the two models are
            # deliberately separate declarations (same reason `evidence_class`/`facet` are
            # spelled out on both sides). A dump keeps the shape the model answered in, which
            # is what daatan persists.
            reader_confidence=(
                p.reader_confidence.model_dump() if p.reader_confidence is not None else None
            ),
            # retro#686. Projected for the same reason as every shadow field above: the prompt
            # asks, so the wire must carry it or daatan stores nothing and the two-week
            # distribution #689 needs never accrues (the retro#566 failure, noted below).
            report_kind=p.report_kind,
            # retro#683. Same projection, same reason, and the same `model_dump()` as
            # reader_confidence above: the wire contract must not gain a pipeline-internal
            # type. Dropping it here is the retro#566 failure exactly — the prompt asks, the
            # model answers, and nothing is ever stored to measure.
            quantity=p.quantity.model_dump() if p.quantity is not None else None,
            # retro#684. Same projection, same retro#566 reason. `tone` is a bare enum so it
            # rides as-is; `voice` gets the `model_dump()` every nested shadow field above
            # gets, so the wire contract stays free of pipeline-internal types.
            tone=p.tone,
            voice=p.voice.model_dump() if p.voice is not None else None,
            # retro#774: the elicitation is withdrawn, so nothing new carries `grounds`.
            # The wire field stays (rows written 2026-08-31 → 09-02 have it, and dropping
            # the key would make them read as a schema change rather than as history), but
            # it is None on everything extracted from here on.
            grounds=None,
            # Phase 1 conditional capture (#504) — pre-resolution shadow fields.
            # Omitted here from 2026-08-09 to retro#566: the prompt asked, the
            # model answered, and this projection dropped all nine on the wire.
            is_conditional=p.is_conditional,
            antecedent_text=p.antecedent_text,
            antecedent_text_en=p.antecedent_text_en,
            antecedent_polarity=p.antecedent_polarity,
            relation=p.relation,
            strength=p.strength,
            stated_probability=p.stated_probability,
            is_counterfactual=p.is_counterfactual,
            speaker=p.speaker,
        )
        for p in predictions
    ]


@dataclass(frozen=True)
class ArticleReduction:
    """The article-level scalars, as reduced FROM the per-claim layer.

    Item 3 of F1 (retro#364): the fused scalars are *derived* from
    ``claims_detail``, not computed beside it. Before this they were computed
    over the in-memory extraction list and the claims were projected onto the
    wire separately — two computations from one source, which is a parallel
    truth waiting to drift the moment either side is edited. Reducing from the
    persisted layer makes derivability structural: whatever a stored row
    contains is, by construction, what produced that row's numbers.

    Same formulas, same order of operations, same floats as before — this is a
    refactor. Any implementation of it that MOVES a number has quietly imported
    R1 (claim-level weighting), which is Phase 2 and gated on the shadow pool.
    The one deliberate exception is `conditional_attenuation_enforce` (retro#568):
    when that flag is True, `stance`/`fact_signal` DO move for articles carrying
    a conditional claim — that is the point of flipping it, and it only happens
    after the min-n Brier gate in docs/CONDITIONAL_CAPTURE.md clears.
    """
    stance: float
    certainty: float
    evidence_weight: float
    evidence_class: Optional[Literal["reported_fact", "cited_probability", "cited_share", "reporting", "opinion"]]
    settled: bool
    settlement_demoted: int
    settlement_event_date: Optional[str]
    quantitative_estimate: Optional[float]
    claims: list[str]
    fact_signal: Optional[float]
    event_actors: Optional[str]
    event_target: Optional[str]
    is_occurrence: Optional[bool]
    verified: Optional[bool]
    fact_signal_absent_reason: Optional[Literal["no_fact_found", "contrary_below_anchor", "opinion"]]
    facet: Optional[Literal["announcement", "denial", "neither"]]
    tone: Optional[Literal["approve", "neutral", "alarm"]]
    voice: Optional[Voice]
    grounds: Optional[Grounds]
    reader_confidence_level: Optional[Literal["high", "medium", "low"]]
    reader_confidence_traps: Optional[list[str]]
    # retro#568 (Phase 4 of docs/CONDITIONAL_CAPTURE.md) — the attenuated
    # counterpart of `stance`/`fact_signal`, computed only when
    # `conditional_attenuation_enabled` and at least one claim in the
    # relevant subset is conditional. `None` in the (overwhelmingly common)
    # steady state: the flag is off, or the article has no conditional
    # claims. When `conditional_attenuation_enforce` is also True, `stance`/
    # `fact_signal` above already ARE these values — the shadow field then
    # duplicates the live one so the delta reads as zero, not as missing.
    stance_conditional_shadow: Optional[float] = None
    fact_signal_conditional_shadow: Optional[float] = None


def _reader_confidence_rollup(
    claims: list[ClaimDetail],
) -> tuple[Optional[Literal["high", "medium", "low"]], Optional[list[str]]]:
    """Roll one article's per-claim `reader_confidence` up to the article level.

    A sixth reduction, and deliberately not shaped like the other five (retro#681):

    - ``level`` is the WORST level any claim reported, not a mean and not the
      dominant claim's. An article is only as readable as its least readable
      claim, and the whole point of the field is to surface the row a reader
      wobbled on — a mean would average that row away against its confident
      siblings, which is the same defect `certainty` had before retro#680 split it.
    - ``traps`` are COLLECTED, not voted. Two claims tripping two different traps
      is two facts about this article; the most-common vote used for
      `evidence_class` and `fact_signal_absent_reason` would throw one away.
      First-seen order so the output is deterministic.

    Reduces over ALL claims, like `certainty`/`evidence_weight` and unlike
    `stance` — a claim the settlement subset excluded was still one the reader
    had to read.
    """
    levels = [c.reader_confidence.level for c in claims if c.reader_confidence is not None]
    level = next(
        (lv for lv in reversed(READER_CONFIDENCE_LEVELS) if lv in levels), None
    )
    traps: list[str] = []
    for c in claims:
        trap = c.reader_confidence.trap if c.reader_confidence is not None else None
        if trap is not None and trap not in traps:
            traps.append(trap)
    return level, (traps or None)


def reduce_article(
    claims: list[ClaimDetail],
    *,
    settlement_min_stance: float,
    settlement_min_certainty: float,
    class_weights: dict,
    class_weight_default: float,
    class_weight_unclassified_cap: float,
    conditional_attenuation_enabled: bool = False,
    conditional_attenuation_enforce: bool = False,
) -> ArticleReduction:
    """Collapse one article's claims into the scalars the pool consumes.

    Six reductions over different subsets, which is exactly why the per-claim
    layer had to survive:

    - ``stance``   — claim-weighted mean over the SETTLEMENT-GRADE claims if the
      article has any, else over all of them. A verdict must not be averaged
      down by the same article's colour quotes.
    - ``certainty`` / ``evidence_weight`` — means over ALL claims, including the
      ones the settlement subset excluded.
    - ``evidence_class`` — the most common non-null per-claim label, i.e. only
      the article's *representative* class; mixed-class articles are
      unattributable at this level by construction (which is what the
      per-claim field now records honestly).
    - ``fact_signal`` — claim-weighted mean over the same scored subset as
      ``stance``, but its qualifying facets ride from the single dominant
      (max |fact_signal|) claim so they stay internally coherent.
    - ``reader_confidence`` (retro#681) — a sixth, shaped like none of the
      others: worst level over all claims, traps collected rather than voted.
      See ``_reader_confidence_rollup`` for why neither a mean nor a vote works.

    ``conditional_attenuation_enabled``/``_enforce`` (retro#568): a claim
    asserted only *given* an antecedent (``is_conditional=True``) today votes
    into ``stance``/``fact_signal`` as if asserted flat. When ``enabled``, this
    function additionally computes the attenuated value (see
    :func:`conditional_attenuation_coefficient`) into
    ``stance_conditional_shadow``/``fact_signal_conditional_shadow`` — cost is
    near zero on an article with no conditional claims, the overwhelming
    common case. ``enforce`` decides whether the attenuated value becomes the
    live ``stance``/``fact_signal`` this function returns; both default False
    so a caller passing neither reproduces pre-#568 math exactly, which two
    existing test call sites rely on.

    Pure: takes claims and configuration, touches no globals, and is therefore
    replayable over persisted ``claims_detail`` rows — which is the whole point
    of keeping them (retroactive backtesting, R1 fitting, F3 attribution). The
    two new parameters keep this: they're passed in, never read off ``settings``.
    """
    # Settlement-grade gate: the extractor's own stated rule, enforced in code.
    # A settled claim that fails it is demoted to ordinary evidence — it still
    # votes, it just cannot pin the estimate.
    settled_claims = [
        c for c in claims
        if c.settled and settlement_grade(
            c.stance, c.certainty,
            min_stance=settlement_min_stance,
            min_certainty=settlement_min_certainty,
        )
    ]
    demoted = sum(1 for c in claims if c.settled) - len(settled_claims)
    scored = settled_claims or claims

    stance_unattenuated = claim_weighted_stance(
        [c.stance for c in scored],
        [c.certainty for c in scored],
        [c.specificity for c in scored],
    )
    stance_conditional_shadow = None
    if conditional_attenuation_enabled:
        stance_coefficients = [
            conditional_attenuation_coefficient(c.is_conditional, c.strength, c.stated_probability)
            for c in scored
        ]
        if any(cc is not None for cc in stance_coefficients):
            stance_conditional_shadow = claim_weighted_stance(
                [c.stance for c in scored],
                [c.certainty for c in scored],
                [c.specificity for c in scored],
                stance_coefficients,
            )
    stance = (
        stance_conditional_shadow
        if (conditional_attenuation_enforce and stance_conditional_shadow is not None)
        else stance_unattenuated
    )
    certainty = sum(c.certainty for c in claims) / len(claims)
    # S2 cutover: evidence-class weight replaces certainty as the linear factor
    # in the cross-article `weight`. Classified claims look up class_weight;
    # unclassified ones fall back to their own certainty, capped at the weakest
    # class (retro#366) — see evidence_class_weight().
    evidence_weight = sum(
        evidence_class_weight(
            c.evidence_class, c.certainty,
            weights=class_weights,
            default=class_weight_default,
            unclassified_cap=class_weight_unclassified_cap,
        )
        for c in claims
    ) / len(claims)

    # The credibility feedback loop (docs/ORACLE_VARIABLES.md §9) needs the
    # label, not just the resolved weight, to exclude opinion-class articles
    # from the resolution-outcome signal.
    labelled = [c.evidence_class for c in claims if c.evidence_class is not None]
    representative_class = Counter(labelled).most_common(1)[0][0] if labelled else None

    # fact_signal lane — SHADOW, parallel to stance, read by nothing in
    # aggregation. Mean-to-mean with stance so the offline fact-lane backtest
    # compares like with like; None when no scored claim carried a fact_signal.
    fact_claims = [c for c in scored if c.fact_signal is not None]
    fact_signals = [c.fact_signal for c in fact_claims if c.fact_signal is not None]
    if fact_claims:
        fact_signal_unattenuated = claim_weighted_stance(
            fact_signals,
            [c.certainty for c in fact_claims],
            [c.specificity for c in fact_claims],
        )
        fact_signal_conditional_shadow = None
        if conditional_attenuation_enabled:
            # Recomputed over fact_claims, not sliced from stance_coefficients above —
            # fact_claims is a different subset of scored (only claims that carry a
            # fact_signal), so its conditional coefficients must be their own list.
            fact_coefficients = [
                conditional_attenuation_coefficient(c.is_conditional, c.strength, c.stated_probability)
                for c in fact_claims
            ]
            if any(cc is not None for cc in fact_coefficients):
                fact_signal_conditional_shadow = claim_weighted_stance(
                    fact_signals,
                    [c.certainty for c in fact_claims],
                    [c.specificity for c in fact_claims],
                    fact_coefficients,
                )
        fact_signal = (
            fact_signal_conditional_shadow
            if (conditional_attenuation_enforce and fact_signal_conditional_shadow is not None)
            else fact_signal_unattenuated
        )
        # `dominant` stays keyed on the raw (unattenuated) fact_signal magnitude —
        # attenuation only softens the article-level MEAN, it deliberately does not
        # change which claim's facets (event_actors/event_target/tone/...) ride along.
        dominant = max(fact_claims, key=lambda c: abs(c.fact_signal or 0.0))
        event_actors, event_target = dominant.event_actors, dominant.event_target
        is_occurrence, verified = dominant.is_occurrence, dominant.verified
        facet = dominant.facet
        # retro#684 — same dominant claim, same reason as `facet` and `verified`: the
        # article-level grain Phase 3 S2 counts in is the source, not the outlet.
        tone, voice = dominant.tone, dominant.voice
        # retro#774 — the elicitation is withdrawn, so there is no dominant-claim ground
        # to roll up any more. Kept as an explicit None rather than deleted so the
        # article-level rollup decision stays visible if the field is ever re-asked.
        grounds = None
        # fact_signal is present on the dominant claim, so by
        # fact_signal_absent_reason's own contract (retro#471) it has none.
        fact_signal_absent_reason = None
    else:
        fact_signal = None
        fact_signal_conditional_shadow = None
        event_actors = event_target = None
        is_occurrence = verified = None
        facet = None
        tone = voice = grounds = None
        # No claim in `scored` carried a fact_signal here, so every one of
        # them should carry the reason why (retro#471's extractor contract).
        # Most-common vote across the subset, same tie-break as
        # `representative_class` above; defensively falls back to None if a
        # claim didn't comply with the contract.
        reasons = [c.fact_signal_absent_reason for c in scored if c.fact_signal_absent_reason is not None]
        fact_signal_absent_reason = Counter(reasons).most_common(1)[0][0] if reasons else None

    # reader_confidence lane — SHADOW (retro#681), over ALL claims, own reduction.
    reader_confidence_level, reader_confidence_traps = _reader_confidence_rollup(claims)

    return ArticleReduction(
        stance=stance,
        certainty=certainty,
        evidence_weight=evidence_weight,
        evidence_class=representative_class,
        settled=bool(settled_claims),
        settlement_demoted=demoted,
        settlement_event_date=derive_settlement_event_date(settled_claims, stance),
        quantitative_estimate=next(
            (c.quantitative_estimate for c in claims if c.quantitative_estimate is not None), None
        ),
        claims=[c.claim for c in claims if c.claim],
        fact_signal=fact_signal,
        event_actors=event_actors,
        event_target=event_target,
        is_occurrence=is_occurrence,
        verified=verified,
        fact_signal_absent_reason=fact_signal_absent_reason,
        facet=facet,
        tone=tone,
        voice=voice,
        grounds=grounds,
        reader_confidence_level=reader_confidence_level,
        reader_confidence_traps=reader_confidence_traps,
        stance_conditional_shadow=stance_conditional_shadow,
        fact_signal_conditional_shadow=fact_signal_conditional_shadow,
    )


def _settlement_vote_verified(claims_detail: Optional[list[ClaimDetail]]) -> Optional[bool]:
    """The `verified` flag off the specific claim that cleared the settlement
    gate for this source (retro#449 Stage A) — deliberately NOT
    ``SourceSignal.verified``/``ArticleReduction.verified``, which is a
    DIFFERENT rollup: the fact-lane's dominant-claim facet, `None` whenever
    no claim in the article carries a `fact_signal` at all, regardless of
    whether the settlement claim itself was independently verified. #449's
    own gap is specifically about `verified=null` settlement votes, so
    reusing the fact-lane field here would report `None` on the vast
    majority of settled rows for a reason unrelated to the question being
    asked, defeating the point of the measurement.
    """
    if not claims_detail:
        return None
    settlement_claim = next(
        (
            c for c in claims_detail
            if c.settled and settlement_grade(
                c.stance, c.certainty,
                min_stance=settings.settlement_min_claim_stance,
                min_certainty=settings.settlement_min_claim_certainty,
            )
        ),
        None,
    )
    return settlement_claim.verified if settlement_claim is not None else None


def unverified_only_pin_votes(
    agg: PoolAggregateResult,
    verified_for_index: Callable[[int], Optional[bool]],
) -> tuple[int, ...]:
    """The winning settlement votes when EVERY one of them is `verified=None`.

    retro#449 Stage B, and deliberately a detector rather than a guard. Stage
    A's prod measurement (2026-08-12, 987 settlement votes over 176 forecasts)
    found this shape zero times, and closed the threshold question in both
    directions: downweighting null votes moves 0 of 78 live pins (none sit
    near `settlement_quality_floor`), while excluding them outright removes 22
    of 78 — nearly all legitimate. So there is no threshold to calibrate, only
    an exposure to watch: `verified=None` is the ordinary state of ~53% of
    live settlement votes, not a fabrication signal, and the real fix is
    Phase 2 / R7 (settlement decided once at claim level). This fires on the
    first prod instance so the re-scope rests on continuing evidence rather
    than on one 1.8-day window. Fixture case B21 is the shape.

    Returns the offending indices (empty when there is no pin, when the pin is
    not carried exclusively by unverified votes, or when the legacy non-
    revalidation path left `settlement_vote_indices` unpopulated — this reads
    the recorded winning direction, it never re-derives one).
    """
    if not agg.settled or not agg.settlement_vote_indices:
        return ()
    votes = tuple(agg.settlement_vote_indices)
    if all(verified_for_index(i) is None for i in votes):
        return votes
    return ()


def derive_settlement_event_date(
    settled_preds: list[ClaimDetail],
    avg_stance: float,
) -> Optional[str]:
    """The article-level settlement anchor date, for SourceSignal.

    Among the article's settlement-grade claims, pick the ``event_date`` of the
    one that actually drives the article's settlement vote: same stance sign as
    the collapsed article stance (aggregate_pool reads the vote's direction from
    that sign), highest certainty first, earliest date on ties. None when no
    driving claim is dated — a positive settlement in that state has already
    been demoted by enforce_settlement_event_date, and a negative one may be
    legitimately undated (foreclosure by time expiring).
    """
    direction_positive = avg_stance >= 0
    dated = [
        p for p in settled_preds
        if p.event_date and (p.stance >= 0) == direction_positive
    ]
    if not dated:
        return None
    best = min(dated, key=lambda p: (-p.certainty, p.event_date))
    return best.event_date


def _cluster_text_of(s) -> Optional[str]:
    """The text one row is clustered on, from either a live ``SourceSignal`` or a
    caller-supplied ``PoolSourceInput`` — both carry ``claims_detail``, and both MUST
    resolve identically or a recompute would re-cluster what the live path already
    clustered (retro#404's band-table argument, applied to text).

    ``PoolSourceInput.title`` is deliberately not passed as the fallback: it would
    cluster and dedupe rows that vote at full weight today, and move published numbers."""
    return cluster_text_for_claims(getattr(s, "claims_detail", None))


def _event_key_of(s) -> Optional[str]:
    """The event key of one row, from either a live ``SourceSignal`` or a caller-supplied
    ``PoolSourceInput`` — both carry ``claims_detail`` and the row-level facets, and both
    MUST resolve identically, for the same reason :func:`_cluster_text_of` must
    (retro#404)."""
    return event_key_for_row(
        getattr(s, "claims_detail", None),
        event_actors=getattr(s, "event_actors", None),
        event_target=getattr(s, "event_target", None),
        settlement_event_date=getattr(s, "settlement_event_date", None),
        published_date=getattr(s, "published_date", None),
    )


def _cluster_ids(
    texts: list[Optional[str]],
    keys: list[Optional[str]],
    question_hash: str,
) -> Optional[tuple[int, ...]]:
    """Cluster a pool's rows and log the echo structure (retro#355).

    Runs even when the discount is inert — that is the point. The decision to enable it
    has to rest on how much correlated evidence live pools actually carry, and nothing
    was measuring that. Logging it costs one pass over already-in-memory text.

    **The line is emitted for EVERY pool, including pools with no echo at all.** It
    previously fired only when some cluster reached size ≥2, which made a zero
    unreadable: a pool too small to compare, a pool of text-less legacy rows, and a pool
    of genuinely independent reporting all wrote the same nothing. Measured 2026-08-05,
    that produced exactly one line — a synthetic probe — across 180 ``/pool/aggregate``
    and 374 ``/forecast`` requests, so "no echo observed" could not be told apart from
    "nothing was ever observable". ``echoed_rows=0`` is now the discriminator, and
    ``textful``/``pairs``/``max_jaccard``/``hist`` carry the denominators and the
    near-misses needed to tune ``cluster_jaccard_threshold`` downward if the echo is
    sitting just under it.

    Unlike the clusters themselves, this measurement accrues at TRAFFIC rate rather than
    at resolution rate — it observes pool structure, not forecast accuracy — so it does
    not wait on the resolved-forecast backlog that gates enabling the discount (#403).

    ``event_*`` (retro#682) reports the same pool under a second, paraphrase-invariant
    key — ``(actor, target, day)`` from the retro#313 facets — logged **beside** the
    Jaccard numbers rather than replacing them, so the two can be compared on identical
    pools before anything is switched over. The returned ids are still the Jaccard ones:
    the discount is unchanged and remains gated on #403.
    """
    ids, stats = cluster_texts_with_stats(
        texts,
        threshold=settings.cluster_jaccard_threshold,
        shingle_size=settings.cluster_shingle_size,
    )
    sizes: dict[int, int] = {}
    for cid in ids:
        sizes[cid] = sizes.get(cid, 0) + 1
    echoed = {c: k for c, k in sizes.items() if k > 1}
    _, ekstats = cluster_by_event_key(keys)
    logger.info(
        "event=evidence_clusters question=%s rows=%d textful=%d pairs=%d clusters=%d "
        "largest=%d echoed_rows=%d max_jaccard=%.3f threshold=%.2f exponent=%.2f hist=%s "
        "event_keyed=%d event_clusters=%d event_echoed_rows=%d event_largest=%d",
        question_hash, stats.rows, stats.textful, stats.pairs, len(sizes),
        max(sizes.values()) if sizes else 0, sum(echoed.values()),
        stats.max_jaccard, settings.cluster_jaccard_threshold,
        settings.cluster_downweight_exponent,
        ",".join(str(c) for c in stats.histogram),
        ekstats.keyed, ekstats.clusters, ekstats.echoed_rows, ekstats.largest,
    )
    # Below two rows there is nothing to group; returning None keeps the discount path
    # untouched, exactly as before — only the logging above is new.
    if len(texts) < 2:
        return None
    return ids


def _event_ids(keys: list[Optional[str]]) -> Optional[tuple[int, ...]]:
    """Event-key cluster ids for one pool's rows (retro#780, source-dependence
    Rule 1, umbrella #779) — the ids that actually feed `aggregate_pool`'s
    `event_key_ids` and its echo-collapse discount.

    `_cluster_ids` above already computes the same ids internally (as
    `ekstats`), but only for the comparative `event=evidence_clusters` log
    line — this is the caller-facing copy, kept as its own function so a
    change to the discount's inputs can never accidentally change what gets
    logged, or vice versa.
    """
    ids, _stats = cluster_by_event_key(keys)
    return ids


class _OmitToday(enum.Enum):
    """Marker for `build_pool_kwargs(today=...)`: leave `today` out of the kwargs."""

    TOKEN = "omit"


OMIT_TODAY = _OmitToday.TOKEN


def _round_or_none(value: Optional[float], digits: int = 2) -> Optional[float]:
    """`round` that passes `None` through — for optional reporting-only fields."""
    return None if value is None else round(value, digits)


def build_pool_kwargs(
    rows: Sequence[Any],
    *,
    question_hash: str,
    claim_direction: Optional[str],
    claim_deadline: Optional[str],
    claim_created_at: Optional[str],
    claim_archetype: Optional[str],
    today: Optional[str] | Literal[_OmitToday.TOKEN],
    settlement_event_dates: Sequence[Optional[str]],
    published_dates: Sequence[Optional[str]],
    valve_weights: Sequence[float],
    age_adjusted_weights: Sequence[float],
    source_ids: Sequence[Optional[str]],
) -> dict[str, Any]:
    """The keyword arguments `aggregate_pool` gets, for live `/forecast` and recompute
    `/pool/aggregate` alike (retro#1120). A recompute reproduces a live number only if both
    paths pool with the same arguments; this is the one place they are built.

    `rows` are the pool's rows in the order of the per-row arrays: live `SourceSignal`s or
    recompute `PoolSourceInput`s. `_cluster_text_of` and `_event_key_of` read either, and must
    (retro#404). Building `cluster_ids` logs one `event=evidence_clusters` line, tagged with
    `question_hash`.

    The paths still differ in one argument, on purpose: live passes `today=req.as_of`
    (retro#1077, `None` = wall clock), and recompute without an `as_of` passes `OMIT_TODAY`,
    which leaves `today` out so `aggregate_pool` keeps its default (`None`).
    `tests/test_pool_kwargs_parity.py` pins the result for both paths.
    """
    cluster_ids, event_key_ids = pool_group_ids(rows, question_hash)
    return pool_kwargs_for_ids(
        cluster_ids=cluster_ids,
        event_key_ids=event_key_ids,
        claim_direction=claim_direction,
        claim_deadline=claim_deadline,
        claim_created_at=claim_created_at,
        claim_archetype=claim_archetype,
        today=today,
        settlement_event_dates=settlement_event_dates,
        published_dates=published_dates,
        valve_weights=valve_weights,
        age_adjusted_weights=age_adjusted_weights,
        source_ids=source_ids,
    )


def pool_group_ids(
    rows: Sequence[Any], question_hash: str,
) -> tuple[Optional[tuple[int, ...]], Optional[tuple[int, ...]]]:
    """`(cluster_ids, event_key_ids)` for a pool's rows: the only two `aggregate_pool`
    arguments that are derived from claim text. Same clusterer and same text derivation on
    both paths: they must never disagree, or a recompute would re-weight rows `/forecast`
    already weighted (retro#355). Logs one `event=evidence_clusters` line.

    The frozen pool corpus (`pool_corpus.py`, retro#1218) stores what this returns, so a
    replay needs no text."""
    # Computed once and reused for both the Jaccard side-by-side logging
    # (`_cluster_ids`) and the live retro#780 discount (`_event_ids`) — the two
    # must see IDENTICAL per-row keys, or the log line would describe a
    # different pool than the one actually collapsed.
    event_keys = [_event_key_of(s) for s in rows]
    return (
        _cluster_ids([_cluster_text_of(s) for s in rows], event_keys, question_hash),
        _event_ids(event_keys),
    )


def pool_kwargs_for_ids(
    *,
    cluster_ids: Optional[Sequence[int]],
    event_key_ids: Optional[Sequence[int]],
    claim_direction: Optional[str],
    claim_deadline: Optional[str],
    claim_created_at: Optional[str],
    claim_archetype: Optional[str],
    today: Optional[str] | Literal[_OmitToday.TOKEN],
    settlement_event_dates: Sequence[Optional[str]],
    published_dates: Sequence[Optional[str]],
    valve_weights: Sequence[float],
    age_adjusted_weights: Sequence[float],
    source_ids: Sequence[Optional[str]],
) -> dict[str, Any]:
    """`build_pool_kwargs` with the two text-derived arguments already computed. Every pool
    setting `aggregate_pool` reads is named here and nowhere else."""
    grouped_settings = grouped(settings)
    evidence, settlement = grouped_settings.evidence, grouped_settings.settlement
    kwargs: dict[str, Any] = dict(
        relevance_weight_floor=evidence.relevance_weight_floor,
        decisiveness_floor=evidence.decisiveness_floor,
        thin_evidence_ci_inflation=evidence.thin_evidence_ci_inflation,
        defer_on_thin_evidence=evidence.defer_on_thin_evidence,
        settlement_min_sources=settlement.settlement_min_sources,
        settlement_stance=settlement.settlement_stance,
        logit_clamp=evidence.logit_clamp,
        pool_dispersion_floor=evidence.pool_dispersion_floor,
        claim_direction=claim_direction,
        claim_deadline=claim_deadline,
        settlement_event_dates=settlement_event_dates,
        published_dates=published_dates,
        claim_created_at=claim_created_at,
        claim_archetype=claim_archetype,
        # retro#356 shadow hazard — reporting-only, gated off by default.
        hazard_shadow_base_rate=_hazard_shadow_base_rate(),
        hazard_shadow_half_life_fraction=evidence.hazard_shadow_half_life_fraction,
        settlement_revalidate=settlement.settlement_revalidate,
        settlement_post_deadline_grace_days=settlement.settlement_post_deadline_grace_days,
        settlement_event_agreement_days=settlement.settlement_event_agreement_days,
        settlement_quality_floor=settlement.settlement_quality_floor,
        cluster_ids=cluster_ids,
        cluster_downweight_exponent=evidence.cluster_downweight_exponent,
        event_key_ids=event_key_ids,
        event_key_dependence_collapse=evidence.event_key_dependence_collapse,
        valve_weights=valve_weights,
        age_adjusted_weights=age_adjusted_weights,
        source_ids=source_ids,
        max_source_share=evidence.max_source_share,
        harmonic_source_discount=evidence.harmonic_source_discount,
        source_strata_map=_SOURCE_STRATA,
        min_stratum_share=evidence.min_stratum_share,
        source_lineage_stratum_balance=evidence.source_lineage_stratum_balance,
        evidence_window_lookback_days=evidence.evidence_window_lookback_days,
    )
    if today is not OMIT_TODAY:
        kwargs["today"] = today
    return kwargs


def _settlement_votes(
    outlet: Optional[str], claims_detail: Optional[list[ClaimDetail]],
) -> list[SettlementVote]:
    """The settling claims of one article, as the match gate sees them.

    Only claims the extractor marked ``settled`` — an article's other claims are
    ordinary evidence and are not what the pin rests on. The verbatim ``quote``
    rides along because the whole failure class this gate exists for is visible
    in the quote and invisible in the numbers: on retro#388 the claim summaries
    read as the outcome while the quotes said the decider had *announced* it.

    Empty when ``claims_detail`` is absent — a legacy row, or a caller that
    hasn't been widened yet (F1/retro#364). The gate treats that as "cannot
    check" rather than "does not settle".
    """
    return [
        SettlementVote(
            outlet=outlet, claim=c.claim, quote=c.quote, event_date=c.event_date,
            # Shadow fields for the deterministic gates (retro#691). Not
            # rendered into the verifier prompt — see SettlementVote.
            stance=c.stance, claim_strength=c.claim_strength,
            event_actors=c.event_actors, event_target=c.event_target,
            is_occurrence=c.is_occurrence, facet=c.facet,
            evidence_class=c.evidence_class,
        )
        for c in (claims_detail or [])
        if c.settled
    ]


def _settlement_config_fingerprint() -> str:
    """The settlement-relevant config, flattened into the verdict-store key
    (retro#532): a cached verdict must never outlive a config change that
    could alter what the gate is judging. The model, sample count and the
    prompt text itself are keyed separately (``verdict_key``); enforce is
    deliberately absent — it decides what a verdict DOES, not what it is."""
    s = settings
    return "|".join(str(v) for v in (
        s.settlement_min_sources, s.settlement_stance,
        s.settlement_min_claim_stance, s.settlement_min_claim_certainty,
        s.settlement_revalidate, s.settlement_post_deadline_grace_days,
        s.settlement_quality_floor,
    ))


def _log_semantic_gate_shadow(
    question: str, votes: Sequence[SettlementVote], *, claim_deadline: Optional[str],
) -> Optional[bool]:
    """Shadow-run the deterministic semantic gates over a pin about to publish.

    Logs what they WOULD have demoted and whether the pin would still have
    reached ``settlement_min_sources``. Returns that ``would_block`` verdict
    (``None`` if gates are disabled or the evaluation itself failed) so the
    caller can also use it as the retro#691 fail-open BACKSTOP — see
    ``settlement_semantic_gates_fallback_enforce`` in config — without a
    second, redundant gate evaluation. The logging behavior and its meaning
    are unchanged either way: this remains a shadow read of general
    verifier/gate agreement, not itself an enforcement path.

    Emitted on the same vote-set the verifier is about to judge, immediately
    before its own log line and carrying the same ``question`` hash, so a
    single grep pairs the deterministic verdict with the LLM one. That pairing
    is the point: the open question is whether these gates can stand in for a
    call that fails open, and only agreement measured on live traffic answers it.

    Never raises. A shadow signal that can break a forecast is worse than no
    shadow signal, so every failure is swallowed and logged.

    Unlike the verifier this is NOT decided once per vote-set — it is cheap and
    deterministic, so it re-evaluates on every recompute. Anyone reading the
    resulting logs must dedupe by (question hash, vote-set) before counting:
    the verifier's own log looked like 622 decisions and turned out to be 23
    distinct questions, one of them re-priced 144 times (retro#691).
    """
    if not settings.settlement_semantic_gates_enabled:
        return None
    try:
        gates = tuple(
            g.strip() for g in settings.settlement_semantic_gates.split(",")
            if g.strip() in ALL_GATES
        )
        if not gates:
            return None
        subject = claim_subject_from_question(question)
        candidates = [
            SettlementCandidate(
                claim=v.claim, stance=v.stance, certainty=v.claim_strength,
                outlet=v.outlet, event_actors=v.event_actors,
                event_target=v.event_target, event_date=v.event_date,
                is_occurrence=v.is_occurrence, facet=v.facet,
                evidence_class=v.evidence_class,
            )
            for v in votes
        ]
        outcome = apply_gates(subject, candidates, gates=gates, deadline=claim_deadline)
        survives = pin_survives(outcome, min_sources=settings.settlement_min_sources)
        would_block = not survives
        logger.warning(
            "event=settlement_semantic_gates would_block=%s votes=%d demoted=%d "
            "outlets_left=%d gates=%s reasons=%r question=%s",
            would_block, len(candidates), len(outcome.demoted),
            outcome.distinct_outlets, ",".join(gates),
            dict(Counter(r for _, r in outcome.demoted)), _question_hash(question),
        )
        return would_block
    except Exception:  # noqa: BLE001 — a shadow signal must never break a forecast
        logger.exception("event=settlement_semantic_gates outcome=error")
        return None


def _prompt_fingerprint(prompt_text: str) -> str:
    return hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:12]


async def _stored_verdict(
    prompt_text: str, *, model: str, samples: int,
) -> tuple[Optional[Verdict], bool]:
    """The verdict the store remembers for this exact prompt (retro#532), and whether it was
    carried over from ``settlement_verdict_carryover_model`` (retro#1225). ``(None, False)``
    on a miss or with the store off."""
    st = grouped(settings).settlement
    if not st.settlement_verdict_cache_enabled:
        return None, False
    store_path = settings.resolved_settlement_verdict_cache_path
    fingerprint = _settlement_config_fingerprint()
    key = verdict_key(prompt_text, model=model, samples=samples, config_fingerprint=fingerprint)
    cached = await get_verdict(store_path, key)
    carried = False
    carry_from = st.settlement_verdict_carryover_model
    if cached is None and carry_from and carry_from != model:
        # retro#1225: the verdict the previous verifier model remembered for this exact
        # prompt stands; copied under the current model's key so it outlives the setting.
        cached = await get_verdict(store_path, verdict_key(
            prompt_text, model=carry_from, samples=samples, config_fingerprint=fingerprint,
        ))
        if cached is not None:
            carried = True
            await put_verdict(
                store_path, key,
                settles=bool(cached.get("settles")), reason=str(cached.get("reason") or ""),
                model=str(cached.get("model") or carry_from),
                agree=int(cached.get("agree") or 0), samples=int(cached.get("samples") or samples),
            )
    if cached is None:
        return None, False
    return Verdict(settles=bool(cached.get("settles")), reason=str(cached.get("reason") or "")), carried


class _Roll(NamedTuple):
    verdict: Verdict
    rolled: int
    agree: int
    #: Every sample answered and a strict majority exists: the only kind of decision the
    #: store remembers, and the only kind the row verifier acts on.
    complete: bool


async def _roll_verdict(
    question: str,
    votes: Sequence[SettlementVote],
    *,
    prompt_text: str,
    answer: str,
    model: str,
    samples: int,
    all_errored: Optional[Verdict] = None,
) -> _Roll:
    """Ask the verifier ``samples`` times and take the majority (retro#532).

    Every sample errored: ``all_errored`` if given, else the first errored sample (fail-open).
    An even split of the samples that answered is undecided, and fails open too. Neither is
    remembered. A strict majority is remembered only when every sample answered: a roll
    degraded by timeouts is a worse decision procedure than the one configured, and caching
    it would make its verdict permanent."""
    st = grouped(settings).settlement
    results = await asyncio.gather(*(
        verify_settlement(
            question, votes, model=model,
            timeout_s=st.settlement_verifier_timeout_seconds,
            answer=answer,
            max_tokens=st.settlement_verifier_max_tokens,
            reasoning_effort=st.settlement_verifier_reasoning_effort or None,
        )
        for _ in range(samples)
    ))
    rolled = len(results)
    decided = [r for r in results if not r.errored]
    yes = [r for r in decided if r.settles]
    no = [r for r in decided if not r.settles]
    if not decided:
        return _Roll(all_errored or results[0], rolled, 0, False)
    if len(yes) == len(no):
        # Only reachable when errored samples thinned an odd roll. A tie must not veto.
        return _Roll(
            Verdict(settles=True, reason="verifier samples split evenly", errored=True),
            rolled, 0, False,
        )
    winner = yes if len(yes) > len(no) else no
    verdict = winner[0]
    complete = len(decided) == rolled
    if complete and st.settlement_verdict_cache_enabled:
        await put_verdict(
            settings.resolved_settlement_verdict_cache_path,
            verdict_key(
                prompt_text, model=model, samples=samples,
                config_fingerprint=_settlement_config_fingerprint(),
            ),
            settles=verdict.settles, reason=verdict.reason,
            model=model, agree=len(winner), samples=rolled,
        )
    return _Roll(verdict, rolled, len(winner), complete)


#: The outcomes of a row's second reading (retro#1197).
ROW_ACCEPTED: Literal["accepted"] = "accepted"
ROW_EARLY: Literal["early"] = "early"
ROW_DISPUTED: Literal["disputed"] = "disputed"
ROW_UNCHECKED: Literal["unchecked"] = "unchecked"


class RowReading(NamedTuple):
    state: Literal["accepted", "early", "disputed", "unchecked"]
    reason: str


#: The reader's word -> the row's state.
_ROW_STATES: dict[RowAnswerKind, Literal["accepted", "early", "disputed"]] = {
    "yes": ROW_ACCEPTED, "early": ROW_EARLY, "no": ROW_DISPUTED,
}
#: Rows in one call to the row reader, and how many of them may be rows already read, shown so
#: that a new article about the same event is judged with the others.
_ROW_BATCH = 8
_ROW_CONTEXT = 3


def _row_article(
    outlet: Optional[str], published: Optional[str], claims_detail: Optional[list[ClaimDetail]],
) -> Optional[RowArticle]:
    """A pool row for the row reader; None when it has no settled claim to read (a legacy row)."""
    votes = _settlement_votes(outlet, claims_detail)
    if not votes:
        return None
    return RowArticle(
        outlet=outlet, published=published, votes=tuple(votes),
        other_claims=tuple(c.claim for c in (claims_detail or []) if not c.settled),
    )


def _row_vote_stands(i: int, stance: float, pool_kwargs: dict[str, Any]) -> bool:
    """False when aggregation-time revalidation will demote row ``i``'s vote anyway
    (``settlement_vote_validity``), so asking the verifier about it would be a wasted call."""
    if not pool_kwargs.get("settlement_revalidate") or pool_kwargs.get("settlement_min_sources", 0) <= 0:
        return True
    event_dates = pool_kwargs.get("settlement_event_dates") or ()
    published = pool_kwargs.get("published_dates") or ()
    return settlement_vote_validity(
        stance,
        event_dates[i] if i < len(event_dates) else None,
        published[i] if i < len(published) else None,
        pool_kwargs.get("claim_direction"), pool_kwargs.get("claim_deadline"),
        pool_kwargs.get("claim_created_at"), pool_kwargs.get("claim_archetype"),
        today=pool_kwargs.get("today"),
        post_deadline_grace_days=pool_kwargs.get("settlement_post_deadline_grace_days", 14),
    ) is None


async def _second_read_settled_rows(
    *,
    question: Optional[str],
    stances: Sequence[float],
    settled_flags: Sequence[bool],
    article_for_index: Callable[[int], Optional[RowArticle]],
    pool_kwargs: dict[str, Any],
    urls: Sequence[Optional[str]],
) -> tuple[list[bool], dict[int, RowReading]]:
    """A second reading of each row that casts a settlement vote (retro#1197, which is
    retro#1223's fixes B and D as one mechanism; Mark, 2026-12-14).

    Runs before the pool is aggregated, on both paths, while
    ``settlement_row_verifier_enabled`` is on. It has its own prompt (``settlement_row_reader``)
    and the set-level gate's model and number of samples. Rows that point the same way and carry
    the same event date are read together, up to ``_ROW_BATCH`` per call, so articles about one
    event get one answer; each row is still answered, remembered and acted on by itself. So one
    convincing vote cannot carry a meaningless one past ``settlement_min_sources`` (the Brent
    pin), and a stray vote is caught when it arrives rather than only when a pin would fire.

    The verdict store makes this a one-time cost per row, asked again once when the question's
    deadline passes.

    Outcomes, per row:
    - **accepted**: the row's event decides the question the row's way. The vote stands.
    - **early**: the event happened and points the row's way, but the answer can still change.
      With ``enforce`` the vote is cleared and nothing else: no stance cap, and a caller should
      show and score the row as usual.
    - **disputed**: another event, a plan, or the other answer. With ``enforce`` the vote is
      cleared; the stance still counts as ordinary evidence, capped if
      ``settlement_row_verifier_cap_disputed`` is on.
    - **unchecked**: no claim detail (a legacy row), a failed, partial or tied reading, or no
      budget left this request. Nothing is remembered and nothing changes: the vote stands, and
      a pin resting on it still goes through the set-level gate.

    Rows that revalidation will demote anyway are not asked about. Returns the settled flags
    to aggregate with (early and disputed votes cleared only under ``enforce``) and the readings
    by row index. Never raises: a failure here leaves the flags as they came in.
    """
    flags = list(settled_flags)
    if not grouped(settings).settlement.settlement_row_verifier_enabled or not question or not any(flags):
        return flags, {}
    try:
        return await _second_read_settled_rows_unguarded(
            question=question, stances=stances, flags=flags,
            article_for_index=article_for_index, pool_kwargs=pool_kwargs, urls=urls,
        )
    except Exception:  # noqa: BLE001 - a second reading must never break a forecast
        logger.exception("event=settlement_row_readings outcome=error question=%s", _question_hash(question))
        return list(settled_flags), {}


async def _stored_row_answer(key: str) -> Optional[RowAnswer]:
    if not grouped(settings).settlement.settlement_verdict_cache_enabled:
        return None
    entry = await get_verdict(settings.resolved_settlement_verdict_cache_path, key)
    kind = (entry or {}).get("answer")
    return RowAnswer(kind, str((entry or {}).get("reason") or "")) if kind in _ROW_STATES else None


async def _roll_rows(
    question: str, articles: Sequence[RowArticle], *, answer: str, deadline: Optional[str],
    ended: bool, model: str, samples: int,
) -> list[tuple[Optional[RowAnswer], int, int]]:
    """Read ``articles`` ``samples`` times. Per article: the answer a strict majority gave, or
    None if any sample left it unread or no answer has a majority; then the size of the largest
    camp and how many samples answered."""
    st = grouped(settings).settlement
    rolls = await asyncio.gather(*(
        read_settled_rows(
            question, articles, answer=answer, deadline=deadline, ended=ended, model=model,
            timeout_s=st.settlement_verifier_timeout_seconds,
            max_tokens=st.settlement_row_verifier_max_tokens,
            reasoning_effort=st.settlement_verifier_reasoning_effort or None,
        )
        for _ in range(samples)
    ))
    out: list[tuple[Optional[RowAnswer], int, int]] = []
    for n in range(len(articles)):
        given = [r[n] for r in rolls if n in r]
        if not given:
            out.append((None, 0, 0))
            continue
        kind, agree = Counter(a.answer for a in given).most_common(1)[0]
        decided = len(given) == samples and agree * 2 > samples
        out.append((next(a for a in given if a.answer == kind) if decided else None, agree, len(given)))
    return out


async def _second_read_settled_rows_unguarded(
    *,
    question: str,
    stances: Sequence[float],
    flags: list[bool],
    article_for_index: Callable[[int], Optional[RowArticle]],
    pool_kwargs: dict[str, Any],
    urls: Sequence[Optional[str]],
) -> tuple[list[bool], dict[int, RowReading]]:
    groups = grouped(settings)
    st = groups.settlement
    enforce = st.settlement_row_verifier_enforce
    model = st.settlement_verifier_model or groups.extraction.judge_model
    samples = max(1, st.settlement_verifier_votes)
    budget = max(0, st.settlement_row_verifier_max_new)
    published = pool_kwargs.get("published_dates") or ()
    event_dates = pool_kwargs.get("settlement_event_dates") or ()
    deadline = pool_kwargs.get("claim_deadline")
    today = pool_kwargs.get("today") or datetime.now(timezone.utc).date().isoformat()
    ended = bool(deadline) and str(deadline)[:10] < str(today)[:10]
    fingerprint = _settlement_config_fingerprint()
    # Newest first, so a row that has just arrived is never the one left without budget.
    candidates = sorted(
        (i for i, f in enumerate(flags) if f and _row_vote_stands(i, stances[i], pool_kwargs)),
        key=lambda i: (published[i] if i < len(published) else None) or "",
        reverse=True,
    )

    readings: dict[int, RowReading] = {}
    articles: dict[int, RowArticle] = {}
    keys: dict[int, str] = {}
    # Rows about one event: same direction, same event date. (new rows, rows already read)
    events: dict[tuple[str, str], tuple[list[int], list[int]]] = {}
    new = 0
    for i in candidates:
        article = article_for_index(i)
        if article is None:
            readings[i] = RowReading(ROW_UNCHECKED, "no_claim_detail")
            continue
        articles[i] = article
        answer = "YES" if stances[i] >= 0 else "NO"
        # A row is remembered under the prompt that shows it alone, whatever it was read with.
        keys[i] = verdict_key(
            build_row_prompt(question, [article], answer=answer, deadline=deadline, ended=ended),
            model=model, samples=samples, config_fingerprint=fingerprint,
        )
        event_date = event_dates[i] if i < len(event_dates) else None
        fresh, read = events.setdefault((answer, event_date or f"row {i}"), ([], []))
        stored = await _stored_row_answer(keys[i])
        if stored is not None:
            readings[i] = RowReading(_ROW_STATES[stored.answer], stored.reason)
            read.append(i)
        elif new < budget:
            new += 1
            fresh.append(i)
        else:
            readings[i] = RowReading(ROW_UNCHECKED, "budget")

    batches: list[tuple[str, list[int], list[int]]] = []
    for (answer, _date), (fresh, read) in events.items():
        size = _ROW_BATCH - min(_ROW_CONTEXT, len(read))
        batches.extend(
            (answer, fresh[k:k + size], read[:_ROW_CONTEXT]) for k in range(0, len(fresh), size)
        )
    rolled = await asyncio.gather(*(
        _roll_rows(
            question, [articles[i] for i in fresh + context], answer=answer, deadline=deadline,
            ended=ended, model=model, samples=samples,
        )
        for answer, fresh, context in batches
    ))
    for (answer, fresh, context), results in zip(batches, rolled):
        for i, (row_answer, agree, answered) in zip(fresh, results):
            if row_answer is None:
                readings[i] = RowReading(
                    ROW_UNCHECKED, f"undecided: {agree} of {samples} samples agree, {answered} answered",
                )
            else:
                readings[i] = RowReading(_ROW_STATES[row_answer.answer], row_answer.reason)
                if st.settlement_verdict_cache_enabled:
                    await put_verdict(
                        settings.resolved_settlement_verdict_cache_path, keys[i],
                        settles=row_answer.answer == "yes", answer=row_answer.answer,
                        reason=row_answer.reason, model=model, agree=agree, samples=samples,
                    )
            # One line per NEW decision only: a remembered verdict is not re-logged on every
            # recompute (the semantic gates' log needed deduping for exactly that, retro#691).
            logger.warning(
                "event=settlement_row_reading state=%s enforced=%s samples=%d agree=%d answer=%s "
                "stance=%+.2f version=%s together=%d question=%s row=%s url=%s reason=%r",
                readings[i].state, enforce and readings[i].state in (ROW_EARLY, ROW_DISPUTED),
                samples, agree, answer, stances[i], SETTLEMENT_ROW_READER_PROMPT_VERSION,
                len(fresh) + len(context), _question_hash(question), keys[i][:12],
                urls[i] if i < len(urls) else None, readings[i].reason[:200],
            )

    states = Counter(r.state for r in readings.values())
    cap = (
        f"{abs(st.settlement_row_verifier_disputed_cap):g}"
        if enforce and st.settlement_row_verifier_cap_disputed else "off"
    )
    logger.warning(
        "event=settlement_row_readings rows=%d accepted=%d early=%d disputed=%d unchecked=%d new=%d "
        "enforce=%s cap=%s question=%s",
        len(readings), states[ROW_ACCEPTED], states[ROW_EARLY], states[ROW_DISPUTED],
        states[ROW_UNCHECKED], new, enforce, cap, _question_hash(question),
    )
    if enforce:
        for i, reading in readings.items():
            if reading.state in (ROW_EARLY, ROW_DISPUTED):
                flags[i] = False
    return flags, readings


def _cap_disputed_stances(
    stances: Sequence[float], readings: dict[int, RowReading],
) -> list[float]:
    """Mark's choice B on retro#1197 (2026-12-15): under ``enforce`` with
    ``settlement_row_verifier_cap_disputed``, a disputed row's stance is clamped to
    ±``settlement_row_verifier_disputed_cap`` (0.3, a precursor's cap) before pooling. It keeps
    its direction and its weight; it no longer decides an unpinned pool on its own. Rows that are
    accepted, early or unchecked are untouched, and so is the stance the row carries in the response."""
    out = list(stances)
    st = grouped(settings).settlement
    if not (st.settlement_row_verifier_enforce and st.settlement_row_verifier_cap_disputed):
        return out
    cap = abs(st.settlement_row_verifier_disputed_cap)
    for i, reading in readings.items():
        if reading.state == ROW_DISPUTED and i < len(out):
            out[i] = max(-cap, min(cap, out[i]))
    return out


def _accepted_rows(readings: dict[int, RowReading]) -> frozenset[int]:
    """Rows the set-level gate need not ask about again: only while the row verifier enforces."""
    if not grouped(settings).settlement.settlement_row_verifier_enforce:
        return frozenset()
    return frozenset(i for i, r in readings.items() if r.state == ROW_ACCEPTED)


def _settlement_readings_out(
    readings: dict[int, RowReading], urls: Sequence[Optional[str]],
) -> list[SettlementReading]:
    """The response's ``settlement_readings``: empty unless the row verifier enforces, so a
    shadow run never reaches what daatan shows."""
    if not grouped(settings).settlement.settlement_row_verifier_enforce:
        return []
    return [
        SettlementReading(url=urls[i] if i < len(urls) else None, state=r.state, reason=r.reason[:300])
        for i, r in sorted(readings.items())
    ]


async def _apply_settlement_match_gate(
    agg,
    *,
    question: Optional[str],
    votes_for_index,
    rerun,
    settled_flags: Sequence[Optional[bool]],
    claim_deadline: Optional[str] = None,
    accepted_rows: frozenset[int] = frozenset(),
):
    """Ask whether the settling facts ARE this claim's outcome (retro#388/#360).

    The verdict is logged either way; it acts only when
    ``settlement_verifier_enforce`` is set, which it has been since 2026-08-03
    (see ``settlement_verifier`` for the evidence, and for why the check is
    semantic rather than a field comparison).

    Asked ONCE per input, not once per recompute (retro#532): the verdict is
    an LLM judgment that returns both answers on an unchanged vote-set often
    enough that re-rolling it against daatan's one-way ``settled`` latch is a
    ratchet — any question the gate mostly vetoes still pins permanently on
    its first lucky YES. A first decision samples
    ``settlement_verifier_votes`` times and takes the majority; the result is
    remembered (``settlement_verdict_store``) and every later recompute over
    the same prompt/model/config reuses it, in both directions. Errored and
    undecided rolls stay fail-open for the current recompute and are never
    remembered — unless every sample errored AND
    ``settlement_semantic_gates_fallback_enforce`` is on, in which case the
    retro#691 deterministic gates' shadow-computed verdict is used instead of
    a blind allow (still not remembered; see the ``if not decided:`` branch
    below).

    Enforcement re-runs the *same* ``aggregate_pool`` with the vetoed votes'
    ``settled`` flags cleared, rather than editing the pinned result in place.
    Those rows keep voting as ordinary evidence — a vetoed settlement is a
    demotion, not a deletion — and the published number is one the pooling code
    actually produced, so a recompute over the stored pool still reproduces it.
    """
    if agg is None or not agg.settled:
        return agg
    if not question:
        logger.info("event=settlement_verifier outcome=skipped reason=no_question")
        return agg

    votes: list[SettlementVote] = []
    for i in agg.settlement_vote_indices:
        votes.extend(votes_for_index(i))
    if not votes:
        logger.info("event=settlement_verifier outcome=skipped reason=no_claim_detail")
        return agg

    # Before the verifier and independent of its kill switch: the deterministic
    # gates exist precisely because the verifier can be off, time out, or error,
    # and shadow data collected only while it is healthy would miss the cases
    # that motivate them.
    gates_would_block = _log_semantic_gate_shadow(question, votes, claim_deadline=claim_deadline)

    if not settings.settlement_verifier_enabled:
        return agg

    # The direction matters as much as the match: facts that decide the question
    # the OTHER way are not proof of the answer about to be published (the
    # France-World-Cup pin, found by replaying this gate over past pins).
    model = settings.settlement_verifier_model or settings.judge_model
    answer = "YES" if agg.mean >= 0 else "NO"
    samples = max(1, settings.settlement_verifier_votes)

    rolled = agree = 0
    # Fingerprint of the exact text the verifier is asked, logged on every decision (retro#835):
    # two rolls of "the same" question that disagree can be compared by this value instead of
    # guessing whether their inputs (fact order, re-extracted claims_detail, ...) differed.
    prompt_text = build_prompt(question, votes, answer=answer)
    prompt_fp = _prompt_fingerprint(prompt_text)
    verdict, carried = await _stored_verdict(prompt_text, model=model, samples=samples)
    if verdict is None and accepted_rows and set(agg.settlement_vote_indices) <= accepted_rows:
        # retro#1197: with the row verifier enforcing, every vote it accepted was already asked
        # about on its own, in its own direction, so no new roll is taken about the set. A
        # verdict already remembered for this exact vote-set still stands (above): a sticky veto,
        # including one carried over from the previous verifier model, is never bypassed. A pin
        # that rests on any unchecked vote still goes through this gate in full.
        logger.info(
            "event=settlement_verifier outcome=skipped reason=rows_verified votes=%d question=%s "
            "version=%s prompt=%s",
            len(agg.settlement_vote_indices), _question_hash(question),
            SETTLEMENT_VERIFIER_PROMPT_VERSION, prompt_fp,
        )
        return agg
    if verdict is None:
        # Every sample errored. Ordinarily fail-open (retro#691: this is the
        # one case the shadow read can't measure, since it only ever samples
        # while the verifier is healthy). If the fallback flag is on and the
        # deterministic gates already evaluated this vote-set as a would-block,
        # use that instead of a blind allow — see
        # `settlement_semantic_gates_fallback_enforce` in config for why this
        # stays scoped to exactly this branch. Nothing is remembered either
        # way: a fallback verdict is not the verifier's own decision.
        all_errored = None
        if settings.settlement_semantic_gates_fallback_enforce and gates_would_block:
            all_errored = Verdict(
                settles=False,
                reason="retro#691 fallback: verifier errored on every sample; "
                f"deterministic gates ({settings.settlement_semantic_gates}) would block",
            )
        roll = await _roll_verdict(
            question, votes, prompt_text=prompt_text, answer=answer, model=model,
            samples=samples, all_errored=all_errored,
        )
        verdict, rolled, agree = roll.verdict, roll.rolled, roll.agree
    logger.warning(
        "event=settlement_verifier settles=%s errored=%s enforced=%s votes=%d "
        "cached=%s samples=%d agree=%d question=%s version=%s prompt=%s carried=%s reason=%r",
        verdict.settles, verdict.errored,
        settings.settlement_verifier_enforce and not verdict.settles and not verdict.errored,
        len(votes), rolled == 0, rolled, agree, _question_hash(question),
        SETTLEMENT_VERIFIER_PROMPT_VERSION, prompt_fp, carried,
        verdict.reason[:200],
    )
    if verdict.settles or verdict.errored or not settings.settlement_verifier_enforce:
        return agg

    vetoed = set(agg.settlement_vote_indices)
    cleared = [
        (False if i in vetoed else flag) for i, flag in enumerate(settled_flags)
    ]
    return rerun(cleared) or agg


# Bump the version with any edit of the text: docs/prompt_versions.lock.json (retro#1253).
QUERY_DISTILL_PROMPT_VERSION = "v1"
QUERY_DISTILL_PROMPT = (
    "Extract 4-6 concise search keywords from this forecasting question. "
    "Output ONLY the keywords as a single line, space-separated. "
    "No explanations, no punctuation, no quotes.\n\n"
    "Question: {question}"
)


async def _distill_query(question: str) -> tuple[str, dict]:
    """Convert a long resolution-criterion question into 4-6 search keywords.

    Called only when verbatim search returns 0 results — adds ~200ms latency
    and a cheap Nova Micro call to unlock niche/Polymarket-style questions.
    Returns ``(keywords, usage)``; the original question (and whatever usage the
    failed call reported, usually ``{}``) on any error — preserves existing
    behaviour, and the usage feeds the response's ``token_usage`` total.
    """
    prompt = QUERY_DISTILL_PROMPT.format(question=question)
    try:
        # Non-retrying variant: this runs inside the latency-bounded /forecast
        # path, so it must not inherit complete_text's [30,60,120] backoff.
        text, usage = await complete_text_once_with_usage(
            settings.query_distill_model or _pipeline_settings.gatekeeper_model,
            prompt,
            timeout=role_timeout_s("query_distill"),
            **role_params("query_distill"),
        )
        keywords = text.strip()
        if keywords:
            logger.info("query_distilled original=%r distilled=%r", question[:60], keywords)
            return keywords, usage
        return question, usage
    except Exception as exc:  # noqa: BLE001 - logged, fail-open
        logger.warning("query distillation failed: %s", exc)
    return question, {}


def _is_known_degraded_domain(url: str) -> bool:
    """True when ``url``'s host is on ``settings.degraded_fetch_domains`` (retro#520) —
    a publisher whose live re-fetch is measured to fail almost always (paywalls/bot-
    challenges that serve news-indexer's crawler fine at ingest, then block a second
    visit). Used to skip a live fetch we already have strong evidence will fail."""
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return host in settings.degraded_fetch_domain_set


def _fetch_archived_text(url: str) -> str | None:
    """Look up ``url``'s body via news-indexer's archived-S3-text lookup
    (``GET /articles/text``, Daatan/news-indexer#277/retro#520).

    S3-only on news-indexer's side — never an origin re-fetch — so this never
    duplicates a live fetch we made or are about to make. Inert (returns ``None``
    immediately) when news-indexer isn't configured; best-effort on any other
    failure, since the caller always has its own fallback (live fetch or snippet).
    """
    if not (NEWS_INDEXER_URL and NEWS_INDEXER_API_KEY):
        return None
    try:
        resp = httpx.get(
            f"{NEWS_INDEXER_URL}/articles/text",
            params={"url": url},
            headers={"x-api-key": NEWS_INDEXER_API_KEY},
            timeout=httpx.Timeout(connect=2.0, read=5.0, write=2.0, pool=2.0),
        )
        resp.raise_for_status()
        return resp.json().get("text")
    except Exception as exc:  # noqa: BLE001 - logged, fail-open
        logger.debug("archived-text lookup failed for %s: %s", url, exc)
        return None


def _resolve_article_date(result: SearchResult) -> str | None:
    """The article's publication date, or None if we genuinely do not know it.

    Provider date first, then the date embedded in the URL path (``/2024/03/15/``).
    **No fallback to today** — that substitution (retro#705) told the gatekeeper and
    the extractor that an undated article was current, and `article_date` is not a
    display field: it is what ``_apply_relative_date_override`` walks the calendar
    against, so "on Friday" in an undated 2019 piece resolved into the last week and
    handed ``enforce_settlement_event_date`` a fresh, plausible, wrong date. It also
    made that guard's future-dated check vacuous, since nothing can be after today.

    HTML-metadata recovery (``tm.web_search_ingest._date_from_html``) is deliberately
    NOT added here: it needs the parsed soup, which would mean changing
    :func:`_fetch_article_text`'s return type, and the measured footprint does not
    justify that — 20 of 13,196 pool rows have no date at all, and none of them ever
    settled. Add it if the ``no_date`` skip counter says otherwise.

    The provider date is **normalised, not trusted** (retro#714). It used to be taken
    as ``(result.published_date or "").strip()[:10]``, so any non-empty string won and
    the URL leg behind it became unreachable — Brave hands its ``age`` field over raw,
    which is ``"2 days ago"`` as often as a date. Nothing raised: the string was stored,
    ``aggregation._parse_date`` returned None on it, and ``recency_weight`` applied the
    **floor** (0.02 rather than ~1.0, design rule R3 — missing data must never increase
    influence). A correctly dated article in an unexpected format therefore took a 50x
    weight penalty, silently. The ``[:10]`` slice made it worse by manufacturing
    garbage of its own: ``"Feb 24, 2026"`` was stored as ``"Feb 24, 20"``.
    """
    provider = normalise_published_date(result.published_date)
    if provider:
        return provider
    raw = (result.published_date or "").strip()
    if raw:
        # Not an outcome — the URL leg below may still date this article. Logged so the
        # rejected population stays measurable, the same reason `event_date_state`
        # exists for settlement dates (retro#554): a format we do not yet parse and a
        # provider that genuinely sent no date are different problems.
        logger.info(
            "event=provider_date_rejected raw=%s url=%s", raw[:40], result.url,
        )
    return _date_from_url(result.url)


# A live page can serve only the free start of an article that news-indexer archived in full
# (retro#1135). Texts below the first number are checked against the archive, and an archived
# body at least this many times longer replaces them. Of 1,054 such pages fetched live
# 2026-12-10..23, 28 had one: 15 of them one Substack newsletter's previews (~700 chars live,
# ~8,000 archived). Longer live texts are left alone: 2 of 242 had one, and /forecast reads only
# the first `max_article_chars` (4,000) anyway.
_PREVIEW_CHECK_MAX_CHARS = 3000
_ARCHIVE_LONGER_FACTOR = 2


def _fetch_article_text(url: str, fallback: str, *, try_archived: bool = True) -> str:
    """Fetch full article body with trafilatura; return fallback on error.

    Upgraded from a naive ``httpx.get(...).text`` pipeline:

    - Non-2xx responses (404/403/paywall redirects) used to silently feed
      the gatekeeper an HTML error page. We now detect them via
      ``raise_for_status`` and fall back to title+snippet immediately.
    - Paywall / registration-wall stubs that trafilatura faithfully
      extracts (e.g. "Subscribe to read the full article…") previously
      passed the ``len(extracted) > len(fallback)`` check and became the
      "article content". We reject short extractions containing a known
      paywall marker.
    - Each fetch now logs its outcome at INFO so we can measure from
      production how often paywalls / 404s cost us an article.

    The GET, the extraction call and the paywall-stub check are the shared ones in
    ``tm.article_fetch`` (retro#1119). The outcome ladder, the archive lookup and the
    ``event=article_fetch`` lines are this path's own and stay here;
    ``tests/test_forecast_fetch_pinned.py`` pins all of it on the wire.

    ``try_archived`` (retro#520): on any failure below, try news-indexer's
    archived-text lookup before giving up to ``fallback``; on a short success,
    prefer the archived body when it is much longer (retro#1135). Set False by
    ``_process_article``'s known-degraded-domain pre-check, which already tried
    and missed that same lookup — avoids a redundant second call for a URL that's
    on the degraded-domain list but was never archived.
    """
    outcome = "ok"
    status: int | None = None
    extracted_len = 0
    try:
        resp = fetch_article_page(url, timeout=6.0)
        status = resp.status_code
        resp.raise_for_status()
        extracted = extract_article_text(resp.text)
        if not extracted:
            outcome = "trafilatura_empty"
        else:
            extracted_len = len(extracted)
            if is_paywall_stub(extracted):
                outcome = "paywall_suspected"
            elif extracted_len <= len(fallback):
                # Fallback (title+snippet) is richer than the body — treat as
                # not helpful, keep the fallback. Common for link-only pages
                # and very short briefs.
                outcome = "extracted_too_short"
            else:
                if try_archived and extracted_len < _PREVIEW_CHECK_MAX_CHARS:
                    full = _fetch_archived_text(url)
                    if full and len(full) >= _ARCHIVE_LONGER_FACTOR * extracted_len:
                        logger.info(
                            "event=article_fetch outcome=preview url=%s status=%d "
                            "extracted_len=%d archived_len=%d using=archived",
                            url, status, extracted_len, len(full),
                        )
                        return full
                logger.info(
                    "event=article_fetch outcome=ok url=%s status=%d extracted_len=%d",
                    url, status, extracted_len,
                )
                return extracted
    except UnsafeURLError as exc:
        outcome = "blocked_unsafe_url"
        logger.warning("Blocked unsafe article URL %s: %s", url, exc)
    except httpx.HTTPStatusError as exc:
        outcome = "http_error"
        status = exc.response.status_code
    except Exception as exc:  # noqa: BLE001 - logged, fail-open
        outcome = "fetch_error"
        logger.debug("Article fetch failed for %s: %s", url, exc)

    # An SSRF-guard rejection has nothing to do with fetchability, so skip the
    # archived lookup there; otherwise, before giving up to the thin snippet
    # fallback, see if news-indexer already has this URL's body archived from
    # ingest (retro#520).
    if try_archived and outcome != "blocked_unsafe_url":
        archived = _fetch_archived_text(url)
        if archived and len(archived) > len(fallback):
            logger.info(
                "event=article_fetch outcome=%s url=%s status=%s extracted_len=%d using=archived",
                outcome, url, status, extracted_len,
            )
            return archived

    logger.info(
        "event=article_fetch outcome=%s url=%s status=%s extracted_len=%d using=fallback",
        outcome, url, status, extracted_len,
    )
    return fallback


def _truncate_article(text: str, max_chars: int) -> str:
    """
    Cap article body at ``max_chars``.

    News leads carry the thesis in the first ~2–3k chars; the remainder
    mostly burns LLM latency + tokens without improving stance extraction.
    Returns the original string untouched when already under the cap or when
    ``max_chars <= 0`` (truncation disabled).
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars]


# What one article contributes to the estimate, plus the article- and question-level fields
# that ride alongside it without entering aggregation. A NamedTuple rather than a bare tuple
# since retro#697: this was six positional elements and adding the WHO/WHAT/SCOPE trio would
# have made it nine, at which point `outcome[6]` stops being reviewable. Unpacking stays
# positional, so every existing call site reads unchanged.
class ArticleOutcome(NamedTuple):
    result: SearchResult
    relevance: float
    predictions: list
    author_lean: float | None
    author_lean_certainty: float | None
    consensus_view: Literal["expects_yes", "expects_no", "divided"] | None
    # retro#697 — the extractor's decomposition of the RELATED EVENT. Question-level, so
    # identical across every article in one forecast IF the extractor is consistent; carried
    # per-source precisely so that "if" is measurable rather than assumed.
    # The ELICITED object, not the wire one — `SourceSignal.claim_actor` is a separate
    # class in this module's own models, exactly as `voice` is, and the projection
    # below dumps across the boundary rather than passing the instance through.
    claim_actor: ElicitedClaimActor | None
    claim_predicate: str | None
    claim_scope: str | None


def _cache_coordinator_for(n_articles: int) -> CacheWriteCoordinator | None:
    """The retro#564 cache-write coordinator for one request, or None (the default).

    With one, the first extractor call writes the prompt cache and every other call in the
    request waits for it to finish before starting, inside its own per-article timeout. Off
    since retro#1178 (``extractor_cache_coordinator``): the prefix is usually already warm from
    the previous call, and the wait timed out articles. A single-article request has nothing to
    coordinate either way; whether its call carries the cache block is
    ``extractor_cache_single_article`` (retro#894, tm/config.py).
    """
    if n_articles < 2 or not grouped(settings).extraction.extractor_cache_coordinator:
        return None
    return CacheWriteCoordinator()


async def _process_article_bounded(
    result: SearchResult,
    question: str,
    *,
    max_article_chars: int,
    timings: list[dict],
    article_debugs: list[ArticleDebug],
    timeout_s: float,
    claim_deadline: str | None = None,
    claim_created_at: str | None = None,
    claim_direction: str | None = None,
    claim_archetype: str | None = None,
    prediction_id: str | None = None,
    resolution_criteria: str | None = None,
    usage_events: list[dict] | None = None,
    is_single_article: bool = False,
    cache_coordinator: CacheWriteCoordinator | None = None,
    extractor_model: str | None = None,
    event_decomposition: str | None = None,
    subject_card: SubjectCard | None = None,
) -> ArticleOutcome | None:
    """Run _process_article under a per-article wall-clock ceiling.

    Articles are processed in parallel, so one slow LLM call would otherwise
    stall the whole batch. On timeout we drop just this article (record it as a
    ``timeout`` outcome and return None) so the rest of the batch proceeds.
    """
    try:
        return await asyncio.wait_for(
            _process_article(
                result,
                question,
                max_article_chars=max_article_chars,
                timings=timings,
                article_debugs=article_debugs,
                claim_deadline=claim_deadline,
                claim_created_at=claim_created_at,
                claim_direction=claim_direction,
                claim_archetype=claim_archetype,
                prediction_id=prediction_id,
                resolution_criteria=resolution_criteria,
                usage_events=usage_events,
                is_single_article=is_single_article,
                cache_coordinator=cache_coordinator,
                extractor_model=extractor_model,
                event_decomposition=event_decomposition,
                subject_card=subject_card,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        logger.warning("event=article_timeout url=%s timeout_s=%s", result.url, timeout_s)
        timings.append({"url": result.url, "outcome": "timeout"})
        article_debugs.append(ArticleDebug(url=result.url, outcome="timeout"))
        return None


def _may_supply_verdict(client: Optional[ApiKeyClient]) -> bool:
    """True when ``client`` is allowlisted to hand the Oracul its own gatekeeper verdict
    (retro#536).

    ``reuse_supplied_relevance`` alone only said "reuse is on"; it never asked WHOSE verdict
    was being reused, so any holder of any valid API key could skip claim-aware judging for
    its own requests just by setting ``relevance``/``is_prediction`` on the request body.
    The allowlist is the missing half: in practice only the daatan backend (the primary key,
    ``"default"``) threads news-indexer's POST /relevance verdict, and it is the only caller
    that runs a real upstream gatekeeper pass before pushing.

    ``client is None`` = an in-process caller (the MCP lane, tests), which never carries an
    API key; it is treated as the primary client, exactly as the per-key cap does.
    """
    name = client.name if client else "default"
    return name in settings.relevance_reuse_allowed_client_set


def _supplied_verdict(result: SearchResult) -> tuple[bool, float] | None:
    """The caller's gatekeeper verdict carried on the SearchResult (news-indexer's POST
    /relevance result, threaded through daatan), or None when absent/incomplete. Both
    fields must be present — a relevance without a pass/reject is not a usable verdict."""
    rel = getattr(result, "_supplied_relevance", None)
    is_pred = getattr(result, "_supplied_is_prediction", None)
    if rel is None or is_pred is None:
        return None
    return bool(is_pred), float(rel)


def _log_jev_gate(
    pass1: dict, *, would_skip: bool, n_preds: int | None, text: str,
    language: str | None, url: str | None, prediction_id: str | None,
    question: str = "",
) -> None:
    """One `event=jev_gate` line per article that reached the extractor stage (retro#850):
    the verdict, the number it was made on, what Haiku then found (`n_preds`, absent when
    the article was actually skipped), and the script so the threshold can be read per
    language. `status` is `ok`, or the pass-1 `skip`/`err` reason the gate failed open on;
    `late=True` marks a shadow verdict logged after the article was already returned.
    `q8` is a stable 8-hex fingerprint of the question text: `prediction_id` is only set by
    callers that send one (empty on ~83% of lines, which left the per-article question fan-out
    unmeasurable), while the question itself is always present here. `jev_model` is the version
    the API reported serving (retro#863), empty when pass 1 got no answer; it goes last so
    existing parsers of the earlier fields are unaffected."""
    max_noul = pass1.get("max_noul")
    q8 = question_fingerprint(question)
    if settings.pool_shadow_a_enabled:
        put_max_noul(settings.resolved_pool_shadow_a_path, url, q8, max_noul,
                     resolve_provider().name)
    logger.info(
        "event=jev_gate would_skip=%s enforce=%s max_noul=%s threshold=%.2f n_preds=%s "
        "status=%s late=%s script=%s language=%s n_sents=%d jev_ms=%s q8=%s url=%s prediction_id=%s "
        "jev_model=%s",
        would_skip, settings.jev_gate_enforce and current_provider().calibrated,
        f"{max_noul:.3f}" if max_noul is not None else "none", settings.jev_gate_threshold,
        n_preds if n_preds is not None else "skipped",
        pass1_status(pass1), bool(pass1.get("late")), script_of(text), language or "",
        len(pass1.get("sentences") or ()), pass1.get("ms", ""), q8, url, prediction_id or "",
        pass1.get("jev_model") or "",
    )


def _jev_alt_on(jev) -> bool:
    """The second, log-only provider (retro#1188, jev_alt.py) runs when enabled and when it is
    not the live provider itself: after a switch to it, the same request would go out, and be
    paid for, twice."""
    return jev.jev_alt_enabled and jev.jev_alt_provider.strip() != current_provider().name


def _fire_jev_gate_alt(*, text: str, question: str, url: str | None, n_preds: int | None,
                       live_max_noul: float | None) -> None:
    """Pass 1 on the second, log-only provider (retro#1188, jev_alt.py) when it is on."""
    jev = grouped(settings).jev
    if _jev_alt_on(jev):
        fire_jev_gate_alt(text=text, question=question, url=url, n_preds=n_preds,
                          live_max_noul=live_max_noul, provider=jev.jev_alt_provider,
                          timeout_s=jev.jev_alt_timeout_seconds)


_AB_TASKS: set[asyncio.Task] = set()


def _fire_jev_gate_ab(*, text: str, question: str, url: str | None, n_preds: int,
                      live_max_noul: float | None) -> None:
    """Background A/B of the pass-1 question text (retro#849). Never awaited, never raises.

    Rewrites the question to its core event, runs a second pass 1 on it and logs both scores
    next to what Haiku found, so the two wordings can be compared on live traffic instead of
    165 offline pairs. The gate keeps deciding on the live question; this only measures.
    A failed rewrite or a failed second pass 1 logs nothing and costs nothing else.
    """
    async def go() -> None:
        try:
            simple = await simplify_question(
                question, model=settings.jev_gate_ab_model,
                timeout_s=settings.jev_gate_ab_rewrite_timeout_seconds,
            )
            if not simple:
                return
            alt = await jev_pass1(
                text=text, question=simple,
                api_key=settings.typesafe_api_key,
                timeout_s=settings.jev_gate_timeout_seconds,
            )
            if not alt or "max_noul" not in alt:
                return
            logger.info(
                "event=jev_gate_ab q8=%s live_max_noul=%s simp_max_noul=%.3f n_preds=%d "
                "script=%s n_sents=%d jev_ms=%s url=%s simp=%r jev_model=%s",
                question_fingerprint(question),
                f"{live_max_noul:.3f}" if live_max_noul is not None else "none",
                float(alt["max_noul"]), n_preds, script_of(text),
                len(alt.get("sentences") or ()), alt.get("ms", ""), url, simple,
                alt.get("jev_model") or "",
            )
        except Exception:  # noqa: BLE001 - measurement only
            logger.debug("jev gate A/B failed", exc_info=True)
    try:
        task = asyncio.get_running_loop().create_task(go())
    except RuntimeError:
        return
    _AB_TASKS.add(task)
    task.add_done_callback(_AB_TASKS.discard)


def _maybe_fire_gatekeeper_shadow(gate_kwargs: dict[str, Any], *, live_gate: Any,
                                  live_err: str | None, url: str,
                                  prediction_id: str | None) -> None:
    """Gatekeeper model shadow (Daatan/platform#69): log-only, background, never awaited.

    Off unless ``gatekeeper_shadow_model`` is set. Skipped for input the gate rejects without an
    LLM call (``carries_proposition``): both models would return the same canned verdict. The
    shadow gets ``gate_kwargs`` verbatim, so the pair differs only by model.
    """
    groups = grouped(settings)
    core = groups.core
    if not core.gatekeeper_shadow_model:
        return
    if not carries_proposition(str(gate_kwargs.get("article_text") or "")):
        return
    fire_gatekeeper_shadow(
        check=check_is_prediction,
        shadow_model=core.gatekeeper_shadow_model,
        live_model=_pipeline_settings.gatekeeper_model,
        live_gate=live_gate,
        live_err=live_err,
        call_kwargs=dict(gate_kwargs),
        url=url,
        prediction_id=prediction_id,
        timeout_s=core.gatekeeper_shadow_timeout_seconds,
        store_path=groups.caches.data_dir / "gatekeeper_shadow",
    )


def _extraction_memo() -> ExtractionMemoStore | None:
    """The extraction memo (retro#895) when enabled, else None. Read per call so the kill
    switch and TTL are the live settings; the diskcache handle itself is cached per path."""
    if not settings.extraction_memo_enabled:
        return None
    return ExtractionMemoStore(
        settings.resolved_extraction_memo_path,
        ttl_seconds=settings.extraction_memo_ttl_hours * 3600,
        schema_hash=EXTRACTOR_SCHEMA_HASH,
    )


async def _process_article(
    result: SearchResult,
    question: str,
    *,
    max_article_chars: int,
    timings: list[dict],
    article_debugs: list[ArticleDebug],
    claim_deadline: str | None = None,
    claim_created_at: str | None = None,
    claim_direction: str | None = None,
    claim_archetype: str | None = None,
    prediction_id: str | None = None,
    resolution_criteria: str | None = None,
    usage_events: list[dict] | None = None,
    is_single_article: bool = False,
    cache_coordinator: CacheWriteCoordinator | None = None,
    extractor_model: str | None = None,
    event_decomposition: str | None = None,
    subject_card: SubjectCard | None = None,
) -> ArticleOutcome | None:
    """
    Run gatekeeper + extractor for one article.
    Fetches full article text via trafilatura; falls back to title+snippet.
    Appends per-phase durations to ``timings`` and an ArticleDebug to ``article_debugs``.
    Non-empty gate/extract usage dicts are appended to ``usage_events`` (when given)
    as soon as each call returns — including for articles later rejected, whose
    tokens were still spent — feeding ForecastResponse.token_usage.
    ``extractor_model`` (retro#652), when given, overrides ``settings.extractor_model``
    for this article's extractor call only; the gatekeeper is never affected.
    ``event_decomposition`` (retro#758), when given, is a once-per-question
    WHO/WHAT/SCOPE line appended to the extractor's ``event_description`` input —
    computed once by the caller and reused across every article in the batch, not
    per-article. None (the default/off) keeps ``event_description`` byte-identical
    to today.
    """
    # Short-form sources are judged on content, not length (retro#297). The host list lives in
    # `tm.gatekeeper` — shared with the batch runner, which used to carry its own inline copy and
    # drifted from it (both missed INN when news-indexer added it in ni#380).
    short_form = is_short_form(result.url)
    # Caller-supplied language hint, threaded to the gatekeeper/extractor prompts (retro#417).
    language = getattr(result, "_language", None)

    # Fallback text = title + snippet
    parts = [p for p in [result.title, result.snippet] if p and p.strip()]
    fallback = " — ".join(parts)
    # Short-form posts are exempt from the 20-char floor (retro#417): the floor exists for
    # content-free search-result stubs, but a terse Telegram post IS the article — dropping
    # it here silently bypassed the _SHORT_FORM_OVERRIDE built for exactly that class. The
    # gatekeeper still rejects content-free posts without an LLM call (carries_proposition),
    # so only a truly-empty floor remains for them.
    min_fallback_chars = 5 if short_form else 20
    if not fallback or len(fallback) < min_fallback_chars:
        return None

    # An article we cannot date cannot be recency-weighted, cannot have its relative
    # expressions resolved, and cannot be checked for future-dating — so it has no
    # business voting, least of all settling (retro#705). Log it and drop it rather
    # than inventing a date. Checked before the fetch: a dropped article should not
    # cost a request and a per-host throttle slot. Same rule the batch path has always
    # applied (`web_search_ingest.py`'s `skipped_no_date`).
    article_date = _resolve_article_date(result)
    if not article_date:
        logger.info(
            "event=article_outcome outcome=no_date url=%s source=%s prediction_id=%s",
            result.url, result.source or "", prediction_id or "",
        )
        article_debugs.append(ArticleDebug(url=result.url, outcome="no_date"))
        return None

    # A search-engine link wrapper is not an article and its host is not a publisher
    # (retro#709). Dropped for the same reason an undatable article is: we cannot say
    # who published it, and an outlet is not a cosmetic label — it is what
    # `settlement_min_sources` counts distinct values of, so a wrong one can manufacture
    # corroboration between two copies of the same wrapper.
    #
    # Not unwrapped here, because it cannot be: the `goto?url=CAES…` token is Google's
    # encrypted article id, and news-indexer already resolves the ones it can by
    # following the real 30x hop at ingestion (news-indexer#306). This is the guard for
    # what still gets through — measured on prod, every one of the 52 pool rows whose
    # stored source reads `google.com` is one of these, and not one of the 72 wrapper
    # rows ever resolved an `outlet_name` at all.
    if is_redirector_url(result.url):
        logger.info(
            "event=article_outcome outcome=redirector_url url=%s source=%s prediction_id=%s",
            result.url, result.source or "", prediction_id or "",
        )
        article_debugs.append(ArticleDebug(url=result.url, outcome="redirector_url"))
        return None

    # Use caller-supplied text if available; otherwise fetch via trafilatura.
    fetch_start = time.perf_counter()
    if result._prefetched_text:
        text = result._prefetched_text
        logger.info("event=article_fetch outcome=prefetched url=%s", result.url)
    elif has_no_article_page(result.url):
        # Never origin-fetch t.me (retro#417): t.me serves a web preview that extracts to
        # near-nothing, so the fetch always lost the `extracted_len <= len(fallback)`
        # comparison in _fetch_article_text anyway — a wasted request plus a wasted
        # per-host throttle slot. news-indexer's rematch.py documents the same fact.
        # Deliberately NOT keyed on `short_form`: INN is short but has a real, fetchable
        # article page, and skipping it would silently reduce every INN item to its snippet.
        text = fallback
        logger.info("event=article_fetch outcome=short_form_no_fetch url=%s", result.url)
    elif _is_known_degraded_domain(result.url):
        # Pre-check (retro#520): this domain's live re-fetch is measured to fail almost
        # always (paywalls/bot-challenges), so try the archive first and skip straight to
        # a live fetch only on a miss — saves the ~always-wasted request+throttle slot.
        archived = await asyncio.to_thread(_fetch_archived_text, result.url)
        if archived and len(archived) > len(fallback):
            text = archived
            logger.info("event=article_fetch outcome=archived_precheck url=%s", result.url)
        else:
            # No archive for this specific URL — fall through to a normal live fetch.
            # try_archived=False: we already tried and missed the same lookup above.
            text = await asyncio.to_thread(_fetch_article_text, result.url, fallback, try_archived=False)
    else:
        text = await asyncio.to_thread(_fetch_article_text, result.url, fallback)
    fetch_ms = (time.perf_counter() - fetch_start) * 1000
    if not text:
        timings.append({"url": result.url, "fetch_ms": fetch_ms, "outcome": "empty_text"})
        article_debugs.append(ArticleDebug(url=result.url, outcome="empty_text", fetch_ms=round(fetch_ms, 1)))
        return None

    text = _truncate_article(text, max_article_chars)

    source_name = _source_name_of(result)

    gate_start = time.perf_counter()
    supplied = _supplied_verdict(result) if settings.reuse_supplied_relevance else None
    if supplied is not None:
        # Reuse the caller's gatekeeper verdict instead of re-judging. The SAME claim-aware
        # judge (tm.gatekeeper) already ran once upstream — in news-indexer's POST /relevance —
        # before this article was pushed. Only the duplicate RELEVANCE call is skipped; the
        # extractor below still runs (the Oracul is the only place stance/predictions are
        # produced). Design: news-indexer docs/MATCHING_ARCHITECTURE.md §3.
        is_pred, relevance_score = supplied
        gate = GatekeeperOutput(
            is_prediction=is_pred,
            reason="reused: gatekeeper verdict supplied by caller",
            relevance_score=relevance_score,
        )
        gate_usage = {}
        logger.info(
            "event=article_outcome outcome=gate_reused url=%s is_prediction=%s relevance=%.3f prediction_id=%s",
            result.url, is_pred, relevance_score, prediction_id or "",
        )
    else:
        gate_kwargs: dict[str, Any] = dict(
            article_text=text,
            source_name=source_name,
            article_date=article_date,
            event_name=question,
            # The override the floor exemption above exists for (retro#417): without it a
            # short t.me post survives the floor only to be rejected by the base prompt's
            # "under ~200 meaningful words" rule. Matches the /relevance rescue path.
            short_form=short_form,
            language=language,
            role="gatekeeper_forecast",  # pipeline/models.yaml; the shadow sends it too
        )
        try:
            gate, gate_usage = await check_is_prediction(**gate_kwargs)
        except Exception as exc:  # noqa: BLE001 - logged, fail-open
            logger.warning("Gatekeeper failed for %s: %s", result.url, exc)
            _maybe_fire_gatekeeper_shadow(gate_kwargs, live_gate=None, live_err=type(exc).__name__,
                                          url=result.url, prediction_id=prediction_id)
            gate_ms = (time.perf_counter() - gate_start) * 1000
            timings.append({
                "url": result.url, "fetch_ms": fetch_ms,
                "gate_ms": gate_ms, "outcome": "gate_error",
            })
            article_debugs.append(ArticleDebug(
                url=result.url, outcome="gate_error",
                fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1),
            ))
            return None
        _maybe_fire_gatekeeper_shadow(gate_kwargs, live_gate=gate, live_err=None,
                                      url=result.url, prediction_id=prediction_id)
        if usage_events is not None and gate_usage:
            usage_events.append(gate_usage)
    gate_ms = (time.perf_counter() - gate_start) * 1000

    if not gate.is_prediction:
        logger.info(
            "event=article_outcome outcome=gate_rejected url=%s reason=%r",
            result.url,
            (gate.reason or "")[:200],
        )
        timings.append({
            "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
            "outcome": "gate_rejected",
        })
        article_debugs.append(ArticleDebug(
            url=result.url, outcome="gate_rejected",
            gate_passed=False,
            gate_reason=gate.reason,
            gate_prediction_count_estimate=gate.prediction_count_estimate,
            gate_tokens=gate_usage.get("total_tokens"),
            fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1),
        ))
        return None

    # The per-article relevance bar (retro#393). INERT at the shipped default of 0.0 — this
    # branch cannot be taken unless someone raises `forecast_relevance_bar`, because a
    # relevance of 0.0 is not < 0.0. It exists so that raising the bar is a config change,
    # and so the `low_relevance` counter below stops being decorative when it is raised.
    #
    # Placed AFTER the is_prediction check and BEFORE the extractor, which is the only
    # position that saves anything: the gatekeeper call is already paid for by here, and the
    # extractor is the expensive one.
    if settings.forecast_relevance_bar > 0 and (gate.relevance_score or 0.0) < settings.forecast_relevance_bar:
        logger.info(
            "event=article_outcome outcome=low_relevance url=%s relevance=%.2f bar=%.2f",
            result.url, gate.relevance_score or 0.0, settings.forecast_relevance_bar,
        )
        timings.append({
            "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
            "outcome": "low_relevance",
        })
        article_debugs.append(ArticleDebug(
            url=result.url, outcome="low_relevance",
            gate_passed=True,
            gate_reason=gate.reason,
            gate_prediction_count_estimate=gate.prediction_count_estimate,
            gate_tokens=gate_usage.get("total_tokens"),
            fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1),
        ))
        return None

    # retro#353: resolution_criteria (when the caller sends it) is the actual
    # resolution rules — mirrors the batch pipeline's llm_referee_criteria
    # (orchestrator.py). Falls back to the bare question, today's behavior,
    # so a caller that hasn't started sending it sees no change at all.
    event_description = resolution_criteria or question
    if event_decomposition:
        # retro#758: appended, not substituted — a caller/model combination that
        # never populates event_decomposition (the off-by-default common case)
        # sees byte-identical input to before this existed.
        event_description = f"{event_description}\n{event_decomposition}"

    # Jev skip-gate (retro#850). Pass 1 (one noul per sentence) starts here, before the
    # extractor; its `max_noul` says whether Haiku would find anything (AUC 0.93 live). In
    # shadow it runs concurrently with the extractor and the verdict is logged next to what
    # Haiku found; in enforce it is awaited first and a below-threshold article skips the
    # extractor. Every failure path — no key, timeout, HTTP error, no sentences — extracts as
    # before: the gate can only ever save a call, never lose one to Jev being down.
    jev_pass1_task = None
    jev_pass1_result: dict | None = None
    if settings.jev_gate_enabled:
        jev_pass1_task = fire_jev_pass1(
            text=text, question=question,
            api_key=settings.typesafe_api_key,
            timeout_s=settings.jev_gate_timeout_seconds,
        )
    if jev_pass1_task is not None and settings.jev_gate_enforce:
        try:
            jev_pass1_result = await asyncio.wait_for(
                asyncio.shield(jev_pass1_task), timeout=settings.jev_gate_timeout_seconds,
            )
        except Exception:  # noqa: BLE001 - fail open, including asyncio.TimeoutError
            jev_pass1_result = {"err": "gate_timeout"}
        would_skip, max_noul = evaluate_jev_gate(jev_pass1_result, settings.jev_gate_threshold, question)
        # An uncalibrated Jev provider (retro#901, e.g. Clef before it is measured) runs log-only.
        # Checked after pass 1: that call is what resolves the provider on a fresh worker.
        if would_skip and jev_pass1_result is not None and current_provider().calibrated:
            _log_jev_gate(jev_pass1_result, would_skip=True, n_preds=None, text=text,
                          language=language, url=result.url, prediction_id=prediction_id,
                          question=question)
            _fire_jev_gate_alt(text=text, question=question, url=result.url, n_preds=None,
                               live_max_noul=max_noul)
            logger.info(
                "event=article_outcome outcome=jev_gated url=%s max_noul=%.3f threshold=%.2f prediction_id=%s",
                result.url, max_noul or 0.0, settings.jev_gate_threshold, prediction_id or "",
            )
            jev_ms = float(jev_pass1_result.get("ms", 0.0))
            timings.append({
                "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
                "jev_ms": jev_ms, "outcome": "jev_gated",
            })
            article_debugs.append(ArticleDebug(
                url=result.url, outcome="jev_gated",
                gate_passed=True,
                gate_reason=gate.reason,
                gate_prediction_count_estimate=gate.prediction_count_estimate,
                gate_tokens=gate_usage.get("total_tokens"),
                fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1),
            ))
            return None

    extract_start = time.perf_counter()
    try:
        extraction, extract_usage = await extract_predictions(
            article_text=text,
            source_name=source_name,
            article_date=article_date,
            event_name=question,
            event_description=event_description,
            claim_deadline=claim_deadline,
            short_form=short_form,
            language=language,
            is_single_article=is_single_article,
            cache_coordinator=cache_coordinator,
            model=extractor_model,
            memo=_extraction_memo(),
        )
        if usage_events is not None and extract_usage:
            usage_events.append(extract_usage)
        # Extractor model shadow (retro#921): log-only, background, never awaited.
        if settings.extractor_shadow_model:
            fire_extractor_shadow(
                extract=extract_predictions,
                shadow_model=settings.extractor_shadow_model,
                live_model=extractor_model or "default",
                live_extraction=extraction,
                call_kwargs=dict(
                    article_text=text, source_name=source_name, article_date=article_date,
                    event_name=question, event_description=event_description,
                    claim_deadline=claim_deadline, short_form=short_form, language=language,
                    is_single_article=is_single_article,
                ),
                url=result.url,
                prediction_id=prediction_id,
                timeout_s=settings.extractor_shadow_timeout_seconds,
            )
        # Jev skip-gate, shadow verdict (retro#850): pass 1 ran alongside the extractor; log
        # what it would have done against what Haiku actually found. Shadow must not add
        # latency, so it waits only `jev_gate_shadow_wait_seconds` for a pass 1 still in
        # flight (pass 1 alone is far quicker than Haiku, so this is rare) and otherwise logs
        # the verdict from a done-callback when it lands, with Haiku's count captured now.
        if jev_pass1_task is not None and jev_pass1_result is None:
            try:
                jev_pass1_result = await asyncio.wait_for(
                    asyncio.shield(jev_pass1_task), timeout=settings.jev_gate_shadow_wait_seconds,
                )
            except asyncio.TimeoutError:
                def _log_late(task: asyncio.Task, *, n_preds=len(extraction.predictions),
                              text=text, language=language, url=result.url,
                              prediction_id=prediction_id) -> None:
                    late = task.result() if not task.cancelled() and task.exception() is None \
                        else {"err": "pass1_task_failed"}
                    late = dict(late, late=True)
                    ws, _ = evaluate_jev_gate(late, settings.jev_gate_threshold, question)
                    _log_jev_gate(late, would_skip=ws, n_preds=n_preds, text=text,
                                  language=language, url=url, prediction_id=prediction_id,
                                  question=question)
                jev_pass1_task.add_done_callback(_log_late)
            except Exception:  # noqa: BLE001
                jev_pass1_result = {"err": "pass1_task_failed"}
        if jev_pass1_result is not None:
            would_skip, _ = evaluate_jev_gate(jev_pass1_result, settings.jev_gate_threshold, question)
            _log_jev_gate(jev_pass1_result, would_skip=would_skip, n_preds=len(extraction.predictions),
                          text=text, language=language, url=result.url, prediction_id=prediction_id,
                          question=question)
            if settings.jev_gate_ab_enabled:
                _fire_jev_gate_ab(text=text, question=question, url=result.url,
                                  n_preds=len(extraction.predictions),
                                  live_max_noul=jev_pass1_result.get("max_noul"))
        if jev_pass1_task is not None:
            # Second provider, log-only (retro#1188), on every article the live pass 1 ran on,
            # including one whose live verdict lands late (live_max_noul is then `none`).
            _fire_jev_gate_alt(text=text, question=question, url=result.url,
                               n_preds=len(extraction.predictions),
                               live_max_noul=(jev_pass1_result or {}).get("max_noul"))
        # Jev shadow (retro#840) — background, log-only. Snapshot Haiku's RAW output now,
        # before the enforce_* chain below rewrites stance/settled: raw vs raw is the
        # comparison that says whether Jev can stand in for the model.
        if settings.jev_shadow_enabled:
            fire_jev_shadow(
                text=text, question=question, url=result.url or "",
                haiku_predictions=[
                    {"quote": p.quote, "stance": p.stance, "settled": p.settled,
                     "claim_strength": p.claim_strength, "evidence_class": p.evidence_class,
                     "event_date": p.event_date}
                    for p in extraction.predictions
                ],
                api_key=settings.typesafe_api_key,
                select_bar=settings.jev_shadow_select_bar,
                min_top=settings.jev_shadow_min_top,
                max_candidates=settings.jev_shadow_max_candidates,
                timeout_s=settings.jev_shadow_timeout_seconds,
                # One selection call per article when both flags are on (retro#850).
                pass1=jev_pass1_result if jev_pass1_result and "nouls" in jev_pass1_result else None,
                article_date=article_date,
            )
        # Jev evidence_class corrector (retro#851): Jev re-reads each claim's quote with the
        # whole article. After the shadow snapshot above (it keeps Haiku's raw class) and
        # before anchor provenance and the class weights read the class. Fail-open.
        if settings.jev_class_enabled and extraction.predictions:
            # Haiku's raw classes, before an enforcing corrector rewrites them (retro#1188).
            haiku_classes = [p.evidence_class for p in extraction.predictions]
            jev_class_kwargs: dict[str, Any] = dict(
                text=text, question=question,
                quotes=[p.quote for p in extraction.predictions],
                api_key=settings.typesafe_api_key,
                timeout_s=settings.jev_class_timeout_seconds,
            )
            if settings.jev_class_enforce and current_provider().calibrated:
                extraction.predictions = apply_jev_classes(
                    extraction.predictions, await jev_evidence_classes(**jev_class_kwargs),
                    enforce=True, url=result.url or "",
                )
            else:
                fire_jev_class_shadow(extraction.predictions, url=result.url or "", **jev_class_kwargs)
            jev = grouped(settings).jev
            if _jev_alt_on(jev):
                fire_jev_class_alt(text=text, question=question, quotes=jev_class_kwargs["quotes"],
                                   haiku_classes=haiku_classes, url=result.url or "",
                                   provider=jev.jev_alt_provider, timeout_s=jev.jev_alt_timeout_seconds)
        # The enforce_*/audit_*/flag_* chain, shared with the batch lane (tm/runner.py) so the
        # two cannot drift again (retro#553, retro#1118). It runs on the model's raw output,
        # after the Jev snapshot/corrector above. Nothing is excluded on this lane; what batch
        # skips, and why, is tm.guards.LANE_EXCLUSIONS. An exception here lands in the
        # except below, as before.
        extraction.predictions = apply_guard_chain(
            extraction.predictions,
            GuardContext(
                article_date=article_date,
                event_name=question,
                event_description=resolution_criteria or question,
                url=result.url,
                text=text,
                claim_deadline=claim_deadline,
                claim_direction=claim_direction,
                claim_created_at=claim_created_at,
                claim_archetype=claim_archetype,
            ),
            lane=Lane.LIVE,
        )
    except Exception as exc:  # noqa: BLE001 - logged, fail-open
        logger.warning("Extractor failed for %s: %s", result.url, exc)
        extract_ms = (time.perf_counter() - extract_start) * 1000
        timings.append({
            "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
            "extract_ms": extract_ms, "outcome": "extract_error",
        })
        article_debugs.append(ArticleDebug(
            url=result.url, outcome="extract_error",
            gate_passed=True,
            gate_reason=gate.reason,
            gate_prediction_count_estimate=gate.prediction_count_estimate,
            gate_tokens=gate_usage.get("total_tokens"),
            fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1), extract_ms=round(extract_ms, 1),
        ))
        return None
    extract_ms = (time.perf_counter() - extract_start) * 1000

    # retro#805 — the subject gate. Article-level, evaluated on the model's verified
    # article card against the once-per-question subject card; shadow-logged on every
    # article, and a dropped article only behind `subject_gate_enforce`, where
    # `gate_enforced_here` says so (retro#1250). Live path only,
    # like audit_scheduled_deadline_unconfirmed: runner.py's batch schema has no
    # resolution_criteria to derive a subject card from. Own try/except: a bug here must
    # read as "gate skipped", never as an extract_error on a real article.
    subject_gate_drops = False
    if subject_card is not None:
        try:
            gate_settings = grouped(settings).subject
            pushed = has_no_article_page(result.url)
            gate_result = evaluate_subject_gate(
                extraction.article_card, text, subject_card,
                trust_gloss=gate_settings.subject_gate_trust_gloss,
                # retro#833: a t.me post naming nobody must not skip the gate.
                fail_closed_without_spans=gate_settings.subject_gate_pushed_fail_closed and pushed,
            )
            # Per article, not the raw setting: `enforce=` on the line below says whether a
            # fire drops THIS article.
            enforced = gate_settings.subject_gate_enforce and gate_enforced_here(
                subject_card, pushed=pushed, everywhere=gate_settings.subject_gate_enforce_all,
            )
            subject_gate_drops = gate_result.fired and enforced
            logger.info(
                "event=subject_gate fired=%s enforce=%s matched_via=%s matched_actor=%r "
                "matched_form=%r skip=%s subjects=%r verified_spans=%r dropped_spans=%r "
                "bears_on_question=%s n_preds=%d url=%s prediction_id=%s",
                gate_result.fired, enforced, gate_result.matched_via,
                gate_result.matched_actor, gate_result.matched_form, gate_result.skip_reason,
                gate_result.subjects, gate_result.verified_spans, gate_result.dropped_spans,
                gate_result.bears_on_question, len(extraction.predictions), result.url,
                prediction_id,
            )
        except Exception:  # noqa: BLE001 - fail open
            logger.warning("event=subject_gate_error url=%s", result.url, exc_info=True)
    if subject_gate_drops and extraction.predictions:
        timings.append({
            "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
            "extract_ms": extract_ms, "outcome": "subject_absent",
        })
        article_debugs.append(ArticleDebug(
            url=result.url, outcome="subject_absent",
            gate_passed=True,
            gate_reason=gate.reason,
            gate_prediction_count_estimate=gate.prediction_count_estimate,
            gate_tokens=gate_usage.get("total_tokens"),
            extract_tokens=extract_usage.get("total_tokens"),
            total_tokens=(gate_usage.get("total_tokens", 0) + extract_usage.get("total_tokens", 0)) or None,
            fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1), extract_ms=round(extract_ms, 1),
        ))
        return None

    if not extraction.predictions:
        timings.append({
            "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
            "extract_ms": extract_ms, "outcome": "no_predictions",
        })
        article_debugs.append(ArticleDebug(
            url=result.url, outcome="no_predictions",
            gate_passed=True,
            gate_reason=gate.reason,
            gate_prediction_count_estimate=gate.prediction_count_estimate,
            gate_tokens=gate_usage.get("total_tokens"),
            extract_tokens=extract_usage.get("total_tokens"),
            total_tokens=(gate_usage.get("total_tokens", 0) + extract_usage.get("total_tokens", 0)) or None,
            fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1), extract_ms=round(extract_ms, 1),
        ))
        return None

    # Certainty-weight the claims so a decisive claim isn't washed out by
    # tangential hedged ones (mirrors the cross-source weighting below).
    avg_stance = claim_weighted_stance(
        [p.stance for p in extraction.predictions],
        [p.claim_strength for p in extraction.predictions],
        [p.specificity for p in extraction.predictions],
    )
    avg_certainty = sum(p.claim_strength for p in extraction.predictions) / len(extraction.predictions)
    first_claim = (extraction.predictions[0].claim or "")[:160]
    logger.info(
        "event=article_outcome outcome=ok url=%s stance=%.3f certainty=%.3f n_preds=%d claim=%r",
        result.url, avg_stance, avg_certainty, len(extraction.predictions), first_claim,
    )
    # Log-only (retro#326): does the byline's own directional forecast disagree
    # in sign with what their own claims just affirmed? See
    # audit_author_lean_sign_mismatch's docstring — this is the live path that
    # actually populates daatan's evidence_pool_articles, unlike the batch/atlas
    # pipeline in runner.py which has no per-article stance aggregate to compare
    # against.
    audit_author_lean_sign_mismatch(
        extraction.author_lean, extraction.author_lean_certainty,
        avg_stance, avg_certainty, url=result.url,
    )
    timings.append({
        "url": result.url, "fetch_ms": fetch_ms, "gate_ms": gate_ms,
        "extract_ms": extract_ms, "outcome": "ok",
    })
    gate_tok = gate_usage.get("total_tokens", 0)
    ext_tok = extract_usage.get("total_tokens", 0)
    article_debugs.append(ArticleDebug(
        url=result.url, outcome="ok",
        gate_passed=True,
        gate_reason=gate.reason,
        gate_prediction_count_estimate=gate.prediction_count_estimate,
        gate_tokens=gate_tok or None,
        extract_tokens=ext_tok or None,
        total_tokens=(gate_tok + ext_tok) or None,
        fetch_ms=round(fetch_ms, 1), gate_ms=round(gate_ms, 1), extract_ms=round(extract_ms, 1),
    ))
    # author_lean / author_lean_certainty are the byline author's OWN forecast
    # (retro #308/#309) — surfaced per-source for daatan's author-accuracy scoring
    # lane, kept entirely OUT of the estimate (never merged into stance/predictions).
    # consensus_view (retro#686) rides here for the same reason and under the same
    # rule: it is article-level, not per-claim, and nothing in aggregation reads it.
    # claim_actor/claim_predicate/claim_scope (retro#697) ride under that rule too, one step
    # further out — they describe the QUESTION, not this article, and exist so the
    # decomposition MATCH THE EVENT already demands becomes checkable instead of internal.
    return ArticleOutcome(
        result,
        gate.relevance_score,
        extraction.predictions,
        extraction.author_lean,
        extraction.author_lean_certainty,
        extraction.consensus_view,
        extraction.claim_actor,
        extraction.claim_predicate,
        extraction.claim_scope,
    )


def build_claim_meta(req: ForecastRequest) -> Optional[str]:
    """Cache-key discriminator for request metadata that changes the answer.

    ``claim_direction`` and ``claim_deadline`` are folded in because the settlement
    direction guard makes the estimate depend on them. ``resolution_criteria``
    (retro#353) joins them for the same reason: it changes what the extractor is
    told the question means, so a criteria-less response must not be served to a
    criteria-bearing request or vice versa (retro#510).

    ``antecedent_query``/``antecedent_query_polarity`` (retro#583) join them for the
    same reason again: they filter the extracted pool BEFORE aggregation (see
    ``antecedent_keep_mask`` in ``_run_forecast_inner``), so an unconditional cached
    answer must never be served to a conditional query, two DIFFERENT antecedents on
    the same consequent must never collide on the same key, and an affirmative query
    must never be served a negated one's answer — hence the polarity is folded in too,
    not just the antecedent text.

    Every segment past the first two is *appended* rather than interpolated so that
    requests which don't set it hash exactly as they did before that segment existed
    — the live cache survives each deploy instead of being invalidated wholesale.
    """
    parts = [req.claim_direction or "", str(req.claim_deadline or "")]
    if req.resolution_criteria:
        parts.append(req.resolution_criteria)
    if req.antecedent_query:
        parts.append(req.antecedent_query)
        parts.append(str(req.antecedent_query_polarity))
    if req.as_of:
        # retro#1077: an as-of answer must never be served to a live request.
        parts.append(f"as_of={req.as_of}")
    return "|".join(parts) if any(parts) else None


def _article_timeout_s(request_model: Optional[str]) -> int:
    """The per-article ceiling: longer for a request with a body ``model`` when
    ``request_model_article_timeout_seconds`` is set (Daatan/daatan#2542)."""
    longer = settings.request_model_article_timeout_seconds
    if request_model and longer is not None:
        return longer
    return settings.per_article_timeout_seconds


def resolve_request_model(
    model: Optional[str], *, route: str, client: Optional[ApiKeyClient] = None
) -> Optional[str]:
    """A caller's request-body ``model`` after ``request_model_map`` (Daatan/platform#69).

    Exact match only; a model not in the map, and ``None``, pass through unchanged, so with the
    default empty map every request is untouched. One INFO line per rewrite: the callers that
    send a body ``model`` are a twice-weekly cron and /llm's fallback leg, so the line is rare.

    The caller's own name is checked against the allow-list first (retro#1082).
    """
    if not model:
        return model
    check_request_model(model, route=route, client=client)
    mapped = grouped(settings).core.request_model_map.get(model)
    if not mapped or mapped == model:
        return model
    logger.info("event=request_model_mapped route=%s from=%s to=%s", route, model, mapped)
    return mapped


async def run_forecast(
    req: ForecastRequest,
    client: Optional[ApiKeyClient] = None,
) -> ForecastResponse:
    # Daatan/platform#69: rewrite the body `model` first, so the cache key, every stage it
    # reaches and the provenance all carry the model that actually runs. Assigned in place, like
    # the per-key `req.articles` cap below.
    mapped_model = resolve_request_model(req.model, route="forecast", client=client)
    if mapped_model != req.model:
        req.model = mapped_model
    limit = req.max_articles or settings.max_articles
    # Per-key ceiling (docs#57 item 1): clamps the search/extract limit AND the
    # caller-supplied articles list, which used to bypass every cap. Applied
    # before hashing/caching so the cache reflects the effective inputs.
    cap = client.max_articles if client else None
    if client is not None and cap is not None:
        if limit > cap:
            logger.info(
                "event=per_key_cap client=%s limit=%d capped_to=%d",
                client.name, limit, cap,
            )
            limit = cap
        if req.articles and len(req.articles) > cap:
            logger.info(
                "event=per_key_cap client=%s supplied_articles=%d capped_to=%d",
                client.name, len(req.articles), cap,
            )
            req.articles = req.articles[:cap]
    # Caller allowlist for supplied gatekeeper verdicts (retro#536). `ArticleInput.relevance`
    # / `.is_prediction` let a caller hand the Oracul a verdict and skip the real judge
    # entirely; strip them here, at the trust boundary where the request meets the caller's
    # identity, so `_supplied_verdict` downstream can only ever see a verdict we accepted.
    # Fail-safe: a dropped verdict costs one gatekeeper call and lands on the pre-existing
    # judge-it path — never a 4xx, so an un-allowlisted caller degrades instead of breaking.
    if req.articles and not _may_supply_verdict(client):
        supplied = sum(
            1 for a in req.articles if a.relevance is not None or a.is_prediction is not None
        )
        if supplied:
            logger.warning(
                "event=supplied_verdict_dropped client=%s articles=%d reason=client_not_allowlisted",
                client.name if client else "default", supplied,
            )
            req.articles = [
                a.model_copy(update={"relevance": None, "is_prediction": None})
                for a in req.articles
            ]
    total_start = time.perf_counter()

    # Step 0a: forecast cache lookup.
    # When caller supplies articles, key includes an MD5 of sorted URLs so
    # two calls with the same question but different article sets don't collide.
    articles_hash: Optional[str] = None
    if req.articles:
        articles_hash = hashlib.md5(
            "|".join(sorted(a.url for a in req.articles)).encode()
        ).hexdigest()[:12]
    claim_meta = build_claim_meta(req)
    # Keyed on the EFFECTIVE limit, not the raw request value — two keys with
    # different caps must not alias to the same cached response.
    cache_key = forecast_cache.make_key(req.question, limit, articles_hash, claim_meta, req.model)
    cached = forecast_cache.get(cache_key)
    if cached is not None:
        _log_phase(
            "cache_hit",
            (time.perf_counter() - total_start) * 1000,
            question=req.question,
            articles_used=cached.articles_used,
        )
        return cached

    # Step 0b: in-flight deduplication.
    # If another coroutine is already processing this exact key, wait for it
    # and return its result rather than launching a duplicate pipeline.
    if cache_key in _inflight:
        logger.info(
            "event=inflight_wait question_hash=%s", _question_hash(req.question)
        )
        await _inflight[cache_key].wait()
        result = forecast_cache.get(cache_key)
        if result is not None:
            return result
        return _empty_response(req.question, reason="no_result", max_articles=limit)

    event = asyncio.Event()
    _inflight[cache_key] = event

    try:
        resp = await asyncio.wait_for(
            _run_forecast_inner(req, cache_key, limit, total_start),
            timeout=settings.forecast_timeout_seconds,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "event=forecast_timeout question_hash=%s timeout_s=%s",
            _question_hash(req.question),
            settings.forecast_timeout_seconds,
        )
        _log_phase(
            "total",
            (time.perf_counter() - total_start) * 1000,
            question=req.question,
            articles_used=0,
            outcome="timeout",
        )
        return _empty_response(req.question, reason="timeout", max_articles=limit)
    finally:
        event.set()
        _inflight.pop(cache_key, None)

    # retro#621 fallback ladder rung 1. Only for live search paths — a caller
    # who supplied articles directly skipped search, so a wider limit can't
    # recover anything for them.
    if (
        settings.retry_relaxed_search_enabled
        and resp.insufficient_data
        and not req.articles
    ):
        resp = await _maybe_retry_relaxed_search(
            req, resp, limit, cap, articles_hash, claim_meta,
        )

    return resp


async def _maybe_retry_relaxed_search(
    req: ForecastRequest,
    primary_resp: ForecastResponse,
    primary_limit: int,
    cap: Optional[int],
    articles_hash: Optional[str],
    claim_meta,
) -> ForecastResponse:
    """retro#621 fallback ladder rung 1: retry once with a wider article limit
    when the primary pass returned no usable forecast (insufficient_data).

    Shadow-gated the same way premise_verifier/precursor_match/settled_grounding
    are: retry_relaxed_search_enabled runs the retry and logs what it would
    have produced; retry_relaxed_search_enforce additionally lets a recovered
    result replace the empty response the caller sees. Both default False.
    Caller (run_forecast) has already confirmed enabled=True and
    primary_resp.insufficient_data before calling this.
    """
    retry_limit = int(primary_limit * settings.retry_relaxed_search_limit_multiplier)
    if cap is not None:
        retry_limit = min(retry_limit, cap)
    if retry_limit <= primary_limit:
        # Already at the per-key ceiling — a wider limit isn't available.
        logger.info(
            "event=retry_relaxed_search question=%s primary_reason=%s skipped=at_limit_cap",
            _question_hash(req.question), primary_resp.reason,
        )
        return primary_resp

    retry_cache_key = forecast_cache.make_key(
        req.question, retry_limit, articles_hash, claim_meta
    )
    retry_cached = forecast_cache.get(retry_cache_key)
    if retry_cached is not None:
        retry_resp = retry_cached
    else:
        retry_start = time.perf_counter()
        try:
            retry_resp = await asyncio.wait_for(
                _run_forecast_inner(req, retry_cache_key, retry_limit, retry_start),
                timeout=settings.forecast_timeout_seconds,
            )
        except asyncio.TimeoutError:
            retry_resp = _empty_response(req.question, reason="timeout", max_articles=retry_limit)

    recovered = not retry_resp.insufficient_data
    logger.info(
        "event=retry_relaxed_search question=%s primary_reason=%s primary_limit=%d "
        "retry_limit=%d recovered=%s enforce=%s",
        _question_hash(req.question), primary_resp.reason, primary_limit,
        retry_limit, recovered, settings.retry_relaxed_search_enforce,
    )
    if settings.retry_relaxed_search_enforce and recovered:
        retry_resp.fallback_path = "retry-relaxed"
        return retry_resp
    return primary_resp


async def _run_forecast_inner(
    req: ForecastRequest,
    cache_key: str,
    limit: int,
    total_start: float,
) -> ForecastResponse:
    # Step 1: search (skipped when caller provides articles directly)
    search_start = time.perf_counter()
    search_provider: str
    provider_chain: list[str]
    distilled_query: Optional[str] = None
    # LLM token spend of this run (docs#57 item 3): every usage dict the run's
    # LLM calls report lands here — distillation, gatekeeper, extractor —
    # summed into ForecastResponse.token_usage on EVERY exit path below,
    # debug or not.
    usage_events: list[dict] = []
    # retro#652: caller's per-request extractor override, or the configured default.
    # Computed once here so the premise verifier and every per-article extractor call
    # in this request agree, and so DebugInfo/provenance report what actually ran
    # rather than the raw global default.
    effective_extractor_model = req.model or _pipeline_settings.extractor_model
    # Strip leading emoji/markers the frontend may prepend (e.g. "🤖 Question…")
    # before any provider sees the query; supplementary-plane chars (U+10000+) cover
    # virtually all emoji while leaving ordinary punctuation and non-ASCII text intact.
    search_query = re.sub(r'^[\U00010000-\U0010FFFF\s]+', '', req.question).strip()
    if search_query != req.question:
        logger.info("Stripped leading markers from search query: %r → %r", req.question[:40], search_query[:40])
    if req.articles:
        search_results: list[SearchResult] = [
            SearchResult(
                title=a.title,
                url=a.url,
                snippet=a.snippet,
                source=a.source,
                published_date=a.published_date,
                _prefetched_text=a.text,
                _supplied_relevance=a.relevance,
                _supplied_is_prediction=a.is_prediction,
                _language=a.language,
            )
            for a in req.articles
        ]
        search_provider = "caller"
        provider_chain = ["caller"]
        _log_phase(
            "search",
            (time.perf_counter() - search_start) * 1000,
            question=req.question,
            results=len(search_results),
            provider=search_provider,
        )
    else:
        # Check search cache before hitting provider APIs.
        search_key = search_cache.make_key(req.question, limit)
        cached_results = search_cache.get(search_key)
        if cached_results is not None:
            search_results = cached_results
            search_provider = "search_cache"
            provider_chain = ["search_cache"]
            _log_phase(
                "search",
                (time.perf_counter() - search_start) * 1000,
                question=req.question,
                results=len(search_results),
                provider=search_provider,
            )
        else:
            # Distill the natural-language question to keywords BEFORE searching.
            # The chain's keyword matchers (esp. GDELT, the usual winner) return
            # off-topic junk when fed a verbose question like "Will X happen by
            # 2027?"; distilling to e.g. "Russia Ukraine ceasefire" restores
            # relevance. _distill_query returns the original on any error.
            verbatim = search_query
            search_query, distill_usage = await _distill_query(verbatim)
            if distill_usage:
                usage_events.append(distill_usage)
            distilled = search_query != verbatim
            # Capture the distilled keywords now, before the verbatim fallback
            # below can overwrite search_query.
            distilled_query = search_query if distilled else None
            try:
                search_results, search_provider, provider_chain = await asyncio.to_thread(
                    search_capturing, search_query, limit
                )
            except Exception as exc:  # noqa: BLE001 - logged, fail-open
                logger.error("Search failed: %s", exc)
                search_results, search_provider, provider_chain = [], "none", []
            # Recall safety: if distilled keywords found nothing, retry verbatim.
            if not search_results and distilled:
                try:
                    search_results, search_provider, provider_chain = await asyncio.to_thread(
                        search_capturing, verbatim, limit
                    )
                    search_query = verbatim
                except Exception as exc:  # noqa: BLE001 - logged, fail-open
                    logger.error("Search (verbatim fallback) failed: %s", exc)
            _log_phase(
                "search",
                (time.perf_counter() - search_start) * 1000,
                question=req.question,
                results=len(search_results),
                provider=search_provider,
                distilled=distilled,
            )
            search_cache.set(search_key, search_results)

    if not search_results:
        logger.warning("No articles found for: %s", req.question[:80])
        _log_phase(
            "total",
            (time.perf_counter() - total_start) * 1000,
            question=req.question,
            articles_used=0,
            outcome="no_search_results",
        )
        resp = _empty_response(
            req.question,
            reason="no_search_results",
            articles_found=0,
            provider=search_provider,
            provider_chain=provider_chain,
            distilled_query=distilled_query,
            max_articles=limit,
        )
        # Only the distillation call (if any) ran by this point — still spend.
        resp.token_usage = TokenUsage.from_usages(usage_events)
        if req.debug:
            resp.debug = DebugInfo(
                search_query=search_query,
                search_provider=search_provider,
                search_provider_chain=provider_chain,
                gatekeeper_model=_pipeline_settings.gatekeeper_model,
                extractor_model=effective_extractor_model,
                articles_fetched=0,
                articles_gate_passed=0,
                articles_extracted=0,
                total_prompt_tokens=0,
                total_completion_tokens=0,
                total_tokens=0,
                per_article=[],
                gatekeeper_prompt=GATEKEEPER_PROMPT,
                extractor_prompt=EXTRACTOR_PROMPT,
            )
        return resp

    # Log the URLs that came back so we can trace exactly which articles each
    # downstream phase saw. The search query == the question (we don't rewrite
    # it), so question_hash + this line is enough to reconstruct the call.
    logger.info(
        "event=search_results count=%d question=%r urls=%s",
        len(search_results),
        req.question[:120],
        [r.url for r in search_results],
    )

    # Step 1b: collapse syndicated near-duplicates (one wire story re-hosted across
    # aggregators) to a single highest-credibility source, so it can't triple its
    # weight in the pool or pad the evidence mass. Done before fetch/extract to save
    # work too. Conservative (high title-similarity threshold) — different stories
    # on the same topic survive.
    n_before_dedupe = len(search_results)
    search_results = dedupe_syndicated(
        search_results,
        title_of=lambda r: r.title or "",
        url_of=lambda r: r.url or "",
        priority_of=lambda r: get_credibility_weight(credibility_key(_source_id_from_url(r.url), _source_name_of(r))),
        threshold=settings.syndication_title_similarity,
    )
    if len(search_results) < n_before_dedupe:
        logger.info(
            "event=syndication_dedupe before=%d after=%d collapsed=%d",
            n_before_dedupe, len(search_results), n_before_dedupe - len(search_results),
        )

    # The premise verifier (retro#575 slice 1) — shadow/log-only. Fired here,
    # concurrently with Step 2's much slower gatekeeper/extractor fan-out
    # below, so it never adds to the critical path; awaited and logged once
    # the pool's own outcome is known (see below). Gated to the population
    # where a dead premise is plausible (premise_check_triggered) so this
    # doesn't double LLM cost on every ordinary request.
    premise_task = (
        asyncio.create_task(verify_premise(
            req.question, req.claim_deadline,
            [
                PremiseResult(
                    title=r.title, snippet=r.snippet,
                    published_date=r.published_date, source=r.source,
                )
                for r in search_results
            ],
            model=settings.premise_verifier_model or req.model or settings.judge_model,
            timeout_s=settings.premise_verifier_timeout_seconds,
            today=req.as_of,
            max_tokens=settings.premise_verifier_max_tokens,
            reasoning_effort=settings.premise_verifier_reasoning_effort or None,
        ))
        if settings.premise_verifier_enabled
        and premise_check_triggered(req.claim_deadline, req.claim_archetype, today=req.as_of)
        else None
    )

    # retro#758: once per question (not per article) — the same decomposition is
    # appended to every article's event_description in this batch. Off by
    # default (settings.inject_event_decomposition); fails open to None on any
    # cache/LLM error, which leaves event_description exactly as it was before
    # this existed.
    event_decomposition: Optional[str] = None
    if settings.inject_event_decomposition:
        decomposition_model = settings.event_decomposition_model or req.model or settings.judge_model
        decomp_key = decomposition_key(
            req.question, req.resolution_criteria, model=decomposition_model,
        )
        decomp_store_path = settings.resolved_event_decomposition_cache_path
        if settings.event_decomposition_cache_enabled:
            event_decomposition = await get_cached_decomposition(decomp_store_path, decomp_key)
        if event_decomposition is None:
            event_decomposition = await decompose_event(
                req.question, req.resolution_criteria,
                model=decomposition_model,
                timeout_s=settings.event_decomposition_timeout_seconds,
            )
            if event_decomposition and settings.event_decomposition_cache_enabled:
                await put_decomposition(decomp_store_path, decomp_key, event_decomposition)

    # retro#805: the subject card — who the QUESTION is about, with multilingual surface
    # forms — once per question, cached. Fails open to None on any error, which makes the
    # per-article gate a no-op ("skipped"), exactly like the decomposition above.
    subject_card: Optional[SubjectCard] = None
    if settings.subject_gate_enabled:
        subject_model = (
            settings.subject_gate_model or settings.settlement_verifier_model or req.model
            or settings.judge_model
        )
        sc_key = subject_card_key(req.question, req.resolution_criteria, model=subject_model)
        sc_path = settings.resolved_subject_card_cache_path
        if settings.subject_gate_cache_enabled:
            subject_card = await get_subject_card(sc_path, sc_key)
        if subject_card is None:
            subject_card = await derive_subject_card(
                req.question, req.resolution_criteria,
                model=subject_model, languages=settings.subject_gate_languages,
                timeout_s=settings.subject_gate_timeout_seconds,
                max_tokens=settings.subject_gate_max_tokens,
                reasoning_effort=settings.subject_gate_reasoning_effort or None,
            )
            if subject_card is not None:
                logger.info(
                    "event=subject_card_derived question=%r version=%s actors=%r",
                    req.question[:120], SUBJECT_CARD_PROMPT_VERSION,
                    [(a.name_en, len(a.surface_forms)) for a in subject_card.actors],
                )
                if settings.subject_gate_cache_enabled:
                    await put_subject_card(sc_path, sc_key, subject_card)

    # Step 2: gatekeeper + extractor in parallel
    process_start = time.perf_counter()
    timings: list[dict] = []
    article_debugs: list[ArticleDebug] = []
    is_single_article = len(search_results) == 1
    cache_coordinator = _cache_coordinator_for(len(search_results))
    outcomes = await asyncio.gather(
        *[
            _process_article_bounded(
                r,
                req.question,
                max_article_chars=settings.max_article_chars,
                timings=timings,
                article_debugs=article_debugs,
                timeout_s=_article_timeout_s(req.model),
                claim_deadline=req.claim_deadline,
                claim_created_at=req.claim_created_at,
                claim_direction=req.claim_direction,
                claim_archetype=req.claim_archetype,
                prediction_id=req.prediction_id,
                resolution_criteria=req.resolution_criteria,
                usage_events=usage_events,
                is_single_article=is_single_article,
                cache_coordinator=cache_coordinator,
                extractor_model=effective_extractor_model,
                event_decomposition=event_decomposition,
                subject_card=subject_card,
            )
            for r in search_results
        ],
        return_exceptions=True,
    )
    process_ms = (time.perf_counter() - process_start) * 1000
    _log_phase(
        "articles_processed",
        process_ms,
        question=req.question,
        articles=len(search_results),
        ok=sum(1 for t in timings if t.get("outcome") == "ok"),
        avg_fetch_ms=_avg(timings, "fetch_ms"),
        avg_gate_ms=_avg(timings, "gate_ms"),
        avg_extract_ms=_avg(timings, "extract_ms"),
    )

    # Step 3: build per-source signals.
    # Recency is measured against "now" so the latest reporting dominates as an
    # event resolves (stale pre-resolution coverage stops diluting the result).
    source_signals: list[SourceSignal] = []
    all_stances: list[float] = []
    all_weights: list[float] = []
    all_valve_weights: list[float] = []
    all_age_adjusted_weights: list[float] = []
    relevances: list[float] = []
    all_settled: list[bool] = []
    all_settlement_dates: list[Optional[str]] = []
    all_published_dates: list[Optional[str]] = []
    all_source_ids: list[Optional[str]] = []
    # retro#1077: recency decays against the as-of date for a retro run.
    ref_date = req.as_of or datetime.now().strftime("%Y-%m-%d")
    # S2 cutover (retro docs/ORACLE_VARIABLES.md §5) — evidence_class now drives
    # `weight` below via evidence_class_weight(); this dict remains for
    # operational visibility into real-traffic classification coverage/mix.
    evidence_class_counts: dict[str, int] = {}

    for result, outcome in zip(search_results, outcomes):
        if isinstance(outcome, BaseException):
            # Previously skipped silently — surface it so a systemic failure in
            # _process_article isn't invisible, and record it in the histogram.
            logger.warning("event=article_unhandled_error url=%s err=%r", result.url, outcome)
            timings.append({"url": result.url, "outcome": "unhandled_error"})
            continue
        if outcome is None:
            continue
        _, relevance, predictions, author_lean, author_lean_certainty, consensus_view, \
            claim_actor, claim_predicate, claim_scope = outcome
        for p in predictions:
            if p.evidence_class is not None:
                evidence_class_counts[p.evidence_class] = evidence_class_counts.get(p.evidence_class, 0) + 1
        # A source with an explicit quantitative_estimate has its stance/certainty
        # resolved from that figure rather than trusted verbatim from the extractor
        # — see resolve_stance_certainty() for why.
        resolved_predictions = []
        for p in predictions:
            # Settlement-grade claims keep the extractor's own stance/certainty:
            # a cited retrospective number in the same claim ("...defying models
            # that gave him 22%") must not flip an accomplished fact's direction.
            # A settled=true claim that doesn't clear the settlement_grade bar
            # (hedged, below-boundary) is not trusted as an accomplished fact —
            # it must still go through the same realignment as ordinary evidence,
            # or it keeps evidence_class_weight's cited_probability premium below
            # while carrying an unrealigned, possibly wrong-direction stance.
            if p.settled and settlement_grade(
                p.stance, p.claim_strength,
                min_stance=settings.settlement_min_claim_stance,
                min_certainty=settings.settlement_min_claim_certainty,
            ):
                resolved_predictions.append(p)
                continue
            stance, certainty = resolve_stance_certainty(
                p.stance, p.claim_strength, p.quantitative_estimate,
                evidence_class=p.evidence_class,
            )
            resolved_predictions.append(p.model_copy(update={"stance": stance, "claim_strength": certainty}))
        predictions = resolved_predictions

        source_id = _source_id_from_url(result.url)
        credibility = get_credibility_weight(credibility_key(source_id, _source_name_of(result)))
        # F1/F15 (retro#364): project the claims onto the wire's per-claim model
        # FIRST, then reduce the article's scalars from that layer. The claims
        # are no longer a by-product of the reduction — they are its input, so
        # what gets persisted is by construction what produced these numbers.
        #
        # Layer A: certainty-weight the article's claims so a decisive claim
        # dominates tangential hedged ones instead of being washed out.
        # Settlement claims (the outcome reported as an accomplished fact) go
        # further and *replace* the article's mixed claim set: a verdict must
        # not be averaged down by the same article's color quotes.
        # Layer A.5 (S2 cutover): evidence-class weight becomes the linear
        # factor in the cross-article `weight` below. A pool of only weak/hedged
        # sources still ends up below decisiveness_floor and surfaces as a
        # wide-CI low-confidence estimate (see the thin-evidence widening after
        # pooling), rather than being deleted and forcing an abstention on
        # on-topic coverage.
        claims_detail = build_claims_detail(predictions)
        reduction = reduce_article(
            claims_detail,
            settlement_min_stance=settings.settlement_min_claim_stance,
            settlement_min_certainty=settings.settlement_min_claim_certainty,
            class_weights=settings.evidence_class_weight,
            class_weight_default=settings.evidence_class_weight_default,
            class_weight_unclassified_cap=settings.evidence_class_weight_unclassified_cap,
            conditional_attenuation_enabled=settings.conditional_attenuation_enabled,
            conditional_attenuation_enforce=settings.conditional_attenuation_enforce,
        )
        if reduction.settlement_demoted:
            logger.info(
                "event=settlement_demoted url=%s demoted=%d (below stance/certainty gates)",
                result.url, reduction.settlement_demoted,
            )
        if reduction.stance_conditional_shadow is not None:
            # Fires only on an article carrying a conditional claim (retro#568) —
            # `reduction.stance_conditional_shadow` is None otherwise, per
            # reduce_article()'s own guard — so this stays quiet on the ~97% of
            # articles with none, not one line per forecast.
            n_conditional = sum(1 for c in claims_detail if c.is_conditional)
            logger.info(
                "event=conditional_attenuation_shadow url=%s question_hash=%s "
                "n_scored=%d n_conditional=%d stance_live=%.4f stance_attenuated=%.4f "
                "stance_delta=%.4f fact_signal_live=%s fact_signal_attenuated=%s enforce=%s",
                result.url, _question_hash(req.question),
                len(claims_detail), n_conditional,
                reduction.stance, reduction.stance_conditional_shadow,
                reduction.stance_conditional_shadow - reduction.stance,
                reduction.fact_signal, reduction.fact_signal_conditional_shadow,
                settings.conditional_attenuation_enforce,
            )
        avg_stance = reduction.stance
        avg_certainty = reduction.certainty
        avg_evidence_weight = reduction.evidence_weight
        all_settled.append(reduction.settled)
        all_settlement_dates.append(reduction.settlement_event_date)
        # Layer B: down-weight older articles via exponential recency decay.
        # Same resolution the extractor was given (retro#705). Leaving this as
        # `result.published_date or None` was how the two derivations drifted in
        # the first place; a URL-path date good enough to anchor the extractor's
        # calendar arithmetic is good enough to decay against and to store.
        article_date = _resolve_article_date(result)
        row_weight = pool_row_weight(
            credibility=credibility, evidence_weight=avg_evidence_weight,
            published_date=article_date, relevance=relevance, ref_date=ref_date,
        )
        weight = row_weight.weight
        valve_weight = row_weight.valve_weight
        age_adjusted_weight = row_weight.age_adjusted_weight

        all_stances.append(avg_stance)
        all_weights.append(weight)
        all_valve_weights.append(valve_weight)
        all_age_adjusted_weights.append(age_adjusted_weight)
        relevances.append(relevance)
        all_published_dates.append(article_date)
        all_source_ids.append(source_id)

        source_signals.append(SourceSignal(
            source_id=source_id,
            source_name=_source_name_of(result),
            url=result.url,
            stance=round(avg_stance, 3),
            certainty=round(avg_certainty, 3),
            credibility_weight=round(credibility, 3),
            claims=reduction.claims,
            published_date=article_date,
            recency_weight=round(row_weight.recency, 3),
            relevance_score=round(relevance, 3),
            settled=reduction.settled or None,
            quantitative_estimate=reduction.quantitative_estimate,
            evidence_weight=round(avg_evidence_weight, 3),
            evidence_class=reduction.evidence_class,
            settlement_event_date=reduction.settlement_event_date,
            author_lean=author_lean,
            author_lean_certainty=author_lean_certainty,
            consensus_view=consensus_view,
            claim_actor=claim_actor.model_dump() if claim_actor is not None else None,
            claim_predicate=claim_predicate,
            claim_scope=claim_scope,
            fact_signal=round(reduction.fact_signal, 3) if reduction.fact_signal is not None else None,
            event_actors=reduction.event_actors,
            event_target=reduction.event_target,
            is_occurrence=reduction.is_occurrence,
            verified=reduction.verified,
            fact_signal_absent_reason=reduction.fact_signal_absent_reason,
            facet=reduction.facet,
            tone=reduction.tone,
            voice=reduction.voice,
            grounds=reduction.grounds,
            reader_confidence_level=reduction.reader_confidence_level,
            reader_confidence_traps=reduction.reader_confidence_traps,
            # F1/F15 (retro#364): the claims every scalar above was reduced
            # FROM, kept instead of discarded. Additive — nothing in
            # aggregation reads it.
            claims_detail=claims_detail,
        ))

    if evidence_class_counts:
        logger.info("event=evidence_class_weighted question=%s counts=%s", _question_hash(req.question), evidence_class_counts)

    # Pool-split (retro#573 Option 1, live-path counterpart added #583): filter to
    # sources relevant to the antecedent being asked about, before aggregate_pool()
    # runs — same placement (and rationale) as run_pool_aggregate's antecedent filter
    # below. Unlike that path's single list of PoolSourceInput, this loop just built
    # NINE parallel arrays (one per aggregation input) plus source_signals, one entry
    # per article, in lockstep — so filtering means masking every one of them by the
    # same keep/drop decision, not calling filter_pool_by_antecedent (which filters
    # one sequence). antecedent_keep_mask is the shared primitive both paths use.
    # Inert when antecedent_query is None, which is every caller today.
    if req.antecedent_query:
        n_before_antecedent = len(source_signals)
        keep_mask = antecedent_keep_mask(
            [s.claims_detail for s in source_signals],
            req.antecedent_query, req.antecedent_query_polarity,
        )
        if not all(keep_mask):
            source_signals = [s for s, k in zip(source_signals, keep_mask) if k]
            all_stances = [v for v, k in zip(all_stances, keep_mask) if k]
            all_weights = [v for v, k in zip(all_weights, keep_mask) if k]
            all_valve_weights = [v for v, k in zip(all_valve_weights, keep_mask) if k]
            all_age_adjusted_weights = [v for v, k in zip(all_age_adjusted_weights, keep_mask) if k]
            relevances = [v for v, k in zip(relevances, keep_mask) if k]
            all_settled = [v for v, k in zip(all_settled, keep_mask) if k]
            all_settlement_dates = [v for v, k in zip(all_settlement_dates, keep_mask) if k]
            all_published_dates = [v for v, k in zip(all_published_dates, keep_mask) if k]
            all_source_ids = [v for v, k in zip(all_source_ids, keep_mask) if k]
        logger.info(
            "event=antecedent_filter_forecast before=%d after=%d antecedent=%s polarity=%s",
            n_before_antecedent, len(source_signals), _question_hash(req.antecedent_query),
            req.antecedent_query_polarity,
        )
        if not source_signals and n_before_antecedent:
            # Distinct from "no_usable_predictions" (nothing extracted at all): articles
            # WERE extracted, none of them spoke to this antecedent. Abstain rather than
            # silently re-running the UNFILTERED pool — a conditional question answered
            # with an unconditional number is exactly the retro#573 bug, and pricing a
            # live forecast on a fabricated match would be worse than an honest
            # insufficient_data (mirrors run_pool_aggregate's identical guard, #582).
            _log_phase(
                "total",
                (time.perf_counter() - total_start) * 1000,
                question=req.question,
                articles_used=0,
                outcome="no_matching_antecedent",
            )
            return _empty_response(
                req.question,
                reason="no_matching_antecedent",
                articles_found=len(search_results),
                provider=search_provider,
                provider_chain=provider_chain,
                distilled_query=distilled_query,
                max_articles=limit,
            )

    # Steps 4-4b: relevance off-topic safety net, logit pooling, thin-evidence
    # CI widening, and the settlement override — all delegated to
    # aggregate_pool() (see aggregation.py) so a future recompute over an
    # accumulated evidence pool can never silently drift from what a fresh
    # run produces here. The kwargs come from build_pool_kwargs(), shared with
    # run_pool_aggregate (retro#1120).
    _pool_kwargs = build_pool_kwargs(
        source_signals,
        question_hash=_question_hash(req.question),
        claim_direction=req.claim_direction,
        claim_deadline=req.claim_deadline,
        claim_created_at=req.claim_created_at,
        claim_archetype=req.claim_archetype,
        today=req.as_of,  # retro#1077 — None on live requests = wall clock
        settlement_event_dates=all_settlement_dates,
        published_dates=all_published_dates,
        valve_weights=all_valve_weights,
        age_adjusted_weights=all_age_adjusted_weights,
        source_ids=all_source_ids,
    )

    def _live_votes(i: int) -> list[SettlementVote]:
        return _settlement_votes(source_signals[i].source_name, source_signals[i].claims_detail)

    def _live_article(i: int) -> Optional[RowArticle]:
        s = source_signals[i]
        return _row_article(s.source_name, s.published_date, s.claims_detail)

    # retro#1197: the second reading of every settlement-voting row, before anything below
    # reads the flags. Off by default; with enforce, a disputed row's vote is cleared here.
    all_settled, settlement_readings = await _second_read_settled_rows(
        question=req.question, stances=all_stances, settled_flags=all_settled,
        article_for_index=_live_article, pool_kwargs=_pool_kwargs,
        urls=[s.url for s in source_signals],
    )
    all_stances = _cap_disputed_stances(all_stances, settlement_readings)
    # F12 residual instrumentation (retro#449 Stage A): every settlement-voting
    # row, unconditionally — mirroring event=evidence_clusters (retro#412),
    # which logs every request regardless of outcome so a later measurement
    # (here: the real weight distribution of verified=null vs true/false
    # settlement votes) has something to query. Nothing reads this today;
    # #449's own 2026-08-09 investigation found no existing log line captures
    # (weight, verified) together for a settlement vote, which is what any
    # real threshold fix (Stage B) needs to be calibrated against rather than
    # guessed.
    for idx, is_settled in enumerate(all_settled):
        if is_settled:
            logger.info(
                "event=settlement_vote_weight source=%s weight=%.4f credibility=%.3f verified=%s",
                source_signals[idx].url, all_weights[idx],
                source_signals[idx].credibility_weight,
                _settlement_vote_verified(source_signals[idx].claims_detail),
            )
    # Confusion flags (retro#687): deterministic self-inconsistency counts per
    # rater. Placed here, over the post-`enforce_*` signals, because ClaimDetail
    # records POST-resolution values (its own docstring) — flagging the
    # extractor's raw output would flag rows the resolution chain already fixed.
    log_confusion_flags(
        source_signals,
        question_hash=_question_hash(req.question),
        extractor_model=effective_extractor_model,
        claim_strength_min=settings.confusion_flag_claim_strength_min,
        prediction_id=req.prediction_id,
        question_quantity=question_threshold(req.question_quantity),
    )
    agg = aggregate_pool(all_stances, all_weights, relevances, all_settled, **_pool_kwargs)
    if agg is not None:
        # Gate 0 (retro#545 slice iii, enforced 2026-08-26): per-row lines plus
        # one per-pool summary — the summary logs on EVERY pool so drift has a
        # denominator (share of pools affected), same rationale as
        # event=evidence_clusters logging every request (retro#412). These
        # rows are already excluded from `agg`'s pooled estimate by this
        # point — the log exists so an exclusion can be traced back to a URL.
        for idx, window_reason in agg.evidence_window_outside_rows:
            logger.info(
                "event=evidence_window_outside reason=%s url=%s stance=%+.2f "
                "event_date=%s published=%s created=%s deadline=%s",
                window_reason, source_signals[idx].url, all_stances[idx],
                all_settlement_dates[idx], all_published_dates[idx],
                req.claim_created_at, req.claim_deadline,
            )
        logger.info(
            "event=evidence_window_shadow question=%s outside=%d n=%d lookback_days=%d",
            _question_hash(req.question), len(agg.evidence_window_outside_rows),
            agg.n, settings.evidence_window_lookback_days,
        )
        # Leave-one-source-out sensitivity (retro#783, source-dependence Rule
        # 4, umbrella #779) — reporting only, and only meaningful when the
        # pool actually pooled (max_swing is None on abstained/settlement-pin
        # results, see PoolAggregateResult's docstring).
        if agg.max_swing is not None:
            logger.info(
                "event=source_sensitivity question=%s rows=%d max_swing=%.4f dominant=%s",
                _question_hash(req.question), agg.n, agg.max_swing, agg.dominant_source,
            )
        # question (hash) + the claim-window bounds the rule actually compared
        # against, so a demotion can be tied back to its forecast and audited
        # for false positives; event_date_state separates genuinely undated
        # articles from parse failures (retro#554). Field names match the
        # evidence_window_outside / evidence_window_shadow lines above.
        for idx, demotion_reason in agg.settlement_demotions:
            logger.warning(
                "event=settlement_vote_demoted reason=%s url=%s stance=%+.2f "
                "event_date=%s event_date_state=%s question=%s created=%s deadline=%s",
                demotion_reason, source_signals[idx].url, all_stances[idx],
                all_settlement_dates[idx], event_date_state(all_settlement_dates[idx]),
                _question_hash(req.question), req.claim_created_at, req.claim_deadline,
            )
        if agg.settlement_suppressed:
            logger.warning(
                "event=settlement_suppressed reason=%s question=%s",
                agg.suppression_reason, _question_hash(req.question),
            )
        # The match gate (retro#388/#360) — shadow unless enforce is on. It runs
        # here rather than inside aggregate_pool because aggregation is a pure,
        # log-free, synchronous function and this is an LLM call; keeping the
        # split is what lets a recompute reproduce a live run exactly.
        agg = await _apply_settlement_match_gate(
            agg,
            question=req.question,
            votes_for_index=_live_votes,
            rerun=lambda flags: aggregate_pool(
                all_stances, all_weights, relevances, flags, **_pool_kwargs,
            ),
            settled_flags=all_settled,
            claim_deadline=req.claim_deadline,
            accepted_rows=_accepted_rows(settlement_readings),
        )
        # retro#449 Stage B detector. After the match gate, not before: the
        # gate can re-run aggregation and drop the pin, and an alert for a pin
        # that never shipped is a false one.
        unverified_votes = unverified_only_pin_votes(
            agg, lambda i: _settlement_vote_verified(source_signals[i].claims_detail),
        )
        if unverified_votes:
            logger.warning(
                "event=unverified_only_pin question=%s votes=%d weight=%.4f urls=%s",
                _question_hash(req.question), len(unverified_votes),
                sum(all_weights[i] for i in unverified_votes),
                ",".join(source_signals[i].url or "?" for i in unverified_votes),
            )

    if premise_task is not None:
        premise_verdict = await premise_task
        logger.warning(
            "event=premise_verifier dead=%s errored=%s question=%s version=%s reason=%r",
            premise_verdict.dead, premise_verdict.errored,
            _question_hash(req.question), PREMISE_VERIFIER_PROMPT_VERSION, premise_verdict.reason[:200],
        )

    if agg is None or agg.insufficient_reason is not None:
        # Outcome histogram tells us *why* we got nothing — were articles
        # rejected by the gatekeeper, did extraction return empty, or did
        # fetch fail? Without this the warning is uninvestigatable.
        outcome_counts: dict[str, int] = {}
        for t in timings:
            key = str(t.get("outcome", "unknown"))
            outcome_counts[key] = outcome_counts.get(key, 0) + 1
        if agg is not None and agg.insufficient_reason == "all_articles_off_topic":
            outcome_counts["all_low_relevance"] = len(relevances)
            reason = "all_articles_off_topic"
        elif agg is not None and agg.insufficient_reason == "no_usable_weight":
            outcome_counts["zero_weight_pool"] = len(all_weights)
            reason = "no_usable_weight"
        elif agg is not None and agg.insufficient_reason == "no_decisive_signal":
            outcome_counts["low_evidence_mass"] = len(all_weights)
            reason = "no_decisive_signal"
        else:
            reason = _reason_from_outcomes(outcome_counts)
        logger.warning(
            "No usable predictions extracted from %d articles (reason=%s outcomes=%s)",
            len(search_results),
            reason,
            outcome_counts,
        )
        _log_phase(
            "total",
            (time.perf_counter() - total_start) * 1000,
            question=req.question,
            articles_used=0,
            outcome="no_usable_predictions",
            reason=reason,
            **{f"n_{k}": v for k, v in outcome_counts.items()},
        )
        empty_debug: Optional[DebugInfo] = None
        if req.debug:
            empty_debug = DebugInfo(
                search_query=search_query,
                search_provider=search_provider,
                search_provider_chain=provider_chain,
                gatekeeper_model=_pipeline_settings.gatekeeper_model,
                extractor_model=effective_extractor_model,
                articles_fetched=len(search_results),
                articles_gate_passed=sum(1 for d in article_debugs if d.gate_passed),
                articles_extracted=0,
                total_prompt_tokens=0,
                total_completion_tokens=0,
                total_tokens=0,
                per_article=article_debugs,
                gatekeeper_prompt=GATEKEEPER_PROMPT,
                extractor_prompt=EXTRACTOR_PROMPT,
            )
        resp = _empty_response(
            req.question,
            reason=reason,
            articles_found=len(search_results),
            outcome_counts=outcome_counts,
            provider=search_provider,
            provider_chain=provider_chain,
            distilled_query=distilled_query,
            debug=empty_debug,
            max_articles=limit,
        )
        # The gate/extract calls were made and paid for even though no usable
        # forecast came out — an empty answer still reports its spend.
        resp.token_usage = TokenUsage.from_usages(usage_events)
        return resp

    n, mean, std, ci_low, ci_high, settled, evidence_mass, thin_evidence = (
        agg.n, agg.mean, agg.std, agg.ci_low, agg.ci_high, agg.settled,
        agg.evidence_mass, agg.thin_evidence,
    )
    if agg.settlement_suppressed:
        logger.info(
            "event=settlement_suppressed claim_direction=%s claim_deadline=%s",
            req.claim_direction, req.claim_deadline,
        )
    if agg.settled:
        logger.info(
            "event=settlement_override settled_sources=%d of=%d mean=%.3f",
            agg.settled_sources, n, mean,
        )

    logger.info(
        "Forecast: mean=%.3f std=%.3f ci=[%.3f,%.3f] articles=%d mass=%.3f valve_mass=%.4f settled=%s (logit-pool)",
        mean, std, ci_low, ci_high, n, evidence_mass, agg.valve_mass, settled,
    )

    # Per-article outcome histogram on the success path too, plus a low_relevance
    # tally so the admin dashboard can see how many sources were down-weighted.
    success_outcome_counts: dict[str, int] = {}
    for t in timings:
        key = str(t.get("outcome", "unknown"))
        success_outcome_counts[key] = success_outcome_counts.get(key, 0) + 1
    success_outcome_counts["low_relevance"] = sum(1 for r in relevances if r < 0.3)
    if thin_evidence:
        success_outcome_counts["thin_evidence"] = len(all_weights)

    debug_info: Optional[DebugInfo] = None
    if req.debug:
        total_prompt_tok = sum(
            (d.gate_tokens or 0) + (d.extract_tokens or 0)
            for d in article_debugs
        )
        debug_info = DebugInfo(
            search_query=search_query,
            search_provider=search_provider,
            search_provider_chain=provider_chain,
            gatekeeper_model=_pipeline_settings.gatekeeper_model,
            extractor_model=effective_extractor_model,
            articles_fetched=len(search_results),
            articles_gate_passed=sum(1 for d in article_debugs if d.gate_passed),
            articles_extracted=n,
            total_prompt_tokens=sum(
                (d.gate_tokens or 0) + (d.extract_tokens or 0)
                for d in article_debugs
            ),
            total_completion_tokens=0,
            total_tokens=total_prompt_tok,
            per_article=article_debugs,
            gatekeeper_prompt=GATEKEEPER_PROMPT,
            extractor_prompt=EXTRACTOR_PROMPT,
        )

    response = ForecastResponse(
        question=req.question,
        mean=round(mean, 4),
        std=round(std, 4),
        ci_low=round(ci_low, 4),
        ci_high=round(ci_high, 4),
        articles_used=n,
        articles_found=len(search_results),
        sources=source_signals,
        placeholder=False,
        outcome_counts=success_outcome_counts,
        provider=search_provider,
        provider_chain=provider_chain,
        distilled_query=distilled_query,
        settled=settled,
        # Which admission regime produced these sources (retro#393). 0.0 = no bar, this
        # path's historical behaviour; a caller persisting the rows can record it and
        # filter the pool retroactively instead of re-deriving which path admitted what.
        relevance_bar=settings.forecast_relevance_bar,
        settlement_readings=_settlement_readings_out(
            settlement_readings, [s.url for s in source_signals],
        ),
        token_usage=TokenUsage.from_usages(usage_events),
        debug=debug_info,
        evidence_mass=round(agg.evidence_mass, 4),
        n_eff=round(agg.n_eff, 4),
        age_adjusted_mass=round(agg.age_adjusted_mass, 4),
        mean_evidence_age_days=_round_or_none(agg.mean_evidence_age_days),
        provenance=build_provenance(
            method="live",
            chain=provider_chain,
            max_articles=limit,
            gatekeeper_model=_pipeline_settings.gatekeeper_model,
            extractor_model=effective_extractor_model,
            gatekeeper_prompt_version=GATEKEEPER_PROMPT_VERSION,
            gatekeeper_prompt_hash=GATEKEEPER_PROMPT_HASH,
            extractor_prompt_version=EXTRACTOR_PROMPT_VERSION,
            extractor_prompt_hash=EXTRACTOR_PROMPT_HASH,
            gatekeeper_schema_hash=GATEKEEPER_SCHEMA_HASH,
            extractor_schema_hash=EXTRACTOR_SCHEMA_HASH,
        ),
    )

    forecast_cache.set(cache_key, response)

    _log_phase(
        "total",
        (time.perf_counter() - total_start) * 1000,
        question=req.question,
        articles_used=n,
        outcome="ok",
    )

    return response


def _log_pool_shadow_a(
    req: PoolAggregateRequest, sources, live, stances, weights, relevances, settled_flags,
    valve_weights, age_adjusted_weights, pool_kwargs,
) -> None:
    """Log-only (retro#955): the pooled mean with Jev's pass-1 `max_noul` as the relevance of
    every row that has one (Nova's score elsewhere), next to the live mean. Only values on the
    live provider's scale are used (retro#1214): Jev and Gemini Decision 1 score differently, so
    a row last scored on the other scale counts as uncovered and is reported as `n_other`. Lines
    logged before that change have no `scale=` and may mix the two. Compares the
    pre-settlement-gate aggregate on both sides, calls `aggregate_pool` directly and so adds no
    LLM call, no settlement-gate rerun and no second set of per-row log lines. Never raises."""
    try:
        q8 = question_fingerprint(req.question or "")
        if not q8:
            return
        scale = score_scale(resolve_provider().name)
        stored = [get_max_noul(settings.resolved_pool_shadow_a_path, s.url, q8) for s in sources]
        vals = [v[0] if v is not None and score_scale(v[1]) == scale else None for v in stored]
        n_other = sum(v is not None and score_scale(v[1]) != scale for v in stored)
        n_cov = sum(v is not None for v in vals)
        if n_cov == 0:
            logger.info("event=pool_shadow_a q8=%s n=%d n_cov=0 scale=%s n_other=%d",
                        q8, len(sources), scale, n_other)
            return
        out: dict[str, float | None] = {}
        for name, curve in (("a", lambda x: x * x), ("a_x", lambda x: x)):
            w, vw, aw, rel = [], [], [], []
            for i, v in enumerate(vals):
                if v is None:
                    w.append(weights[i]); vw.append(valve_weights[i]); aw.append(age_adjusted_weights[i])
                    rel.append(relevances[i])
                    continue
                old = relevance_weight(relevances[i])
                new = curve(v)
                # The three weights are products with relevance_weight as one factor; swap it.
                ratio = new / old if old > 0 else 0.0
                w.append(weights[i] * ratio); vw.append(valve_weights[i] * ratio)
                aw.append(age_adjusted_weights[i] * ratio)
                rel.append(v)
            kw = dict(pool_kwargs, valve_weights=vw, age_adjusted_weights=aw)
            r = aggregate_pool(stances, w, rel, settled_flags, **kw)
            out[name] = r.mean if r is not None and r.insufficient_reason is None else None
        fmt = lambda v: f"{v:.4f}" if v is not None else "none"
        logger.info(
            "event=pool_shadow_a q8=%s n=%d n_cov=%d live=%s a=%s a_x=%s scale=%s n_other=%d",
            q8, len(sources), n_cov,
            fmt(live.mean if live.insufficient_reason is None else None), fmt(out["a"]), fmt(out["a_x"]),
            scale, n_other,
        )
    except Exception:  # noqa: BLE001 - shadow must never break the recompute
        logger.warning("event=pool_shadow_a_error", exc_info=True)


def with_current_weights(
    sources: Sequence[PoolSourceInput], *, as_of: Optional[str],
) -> tuple[list[PoolSourceInput], dict[str, float]]:
    """Rows weighed by their source's record as it stands now (retro#1312), and the weights used,
    by source name. A row that sends no `source`, or whose source has no current weight, keeps
    the stored one. A recompute dated to a past day keeps every stored weight: today's record
    includes outcomes that were not known then."""
    if as_of:
        return list(sources), {}
    names = {s.source for s in sources if s.source}
    current = {name: w for name in names if (w := current_source_weight(name)) is not None}
    return [
        s.model_copy(update={"credibility_weight": current[s.source]}) if s.source in current else s
        for s in sources
    ], current


def dedupe_pool_sources(sources: Sequence[Any]) -> list[Any]:
    """Collapse syndicated near-duplicates in a stored pool, as `/pool/aggregate` does
    before weighting. See the comment at its call in `run_pool_aggregate`."""
    return dedupe_syndicated(
        sources,
        title_of=lambda s: _cluster_text_of(s) or "",
        url_of=lambda s: s.url or "",
        priority_of=lambda s: s.credibility_weight,
        threshold=settings.syndication_title_similarity,
    )


class PoolRowArrays(NamedTuple):
    """The per-row arrays `/pool/aggregate` pools, in row order."""

    stances: list[float]
    weights: list[float]
    valve_weights: list[float]
    age_adjusted_weights: list[float]
    relevances: list[float]
    settled_flags: list[bool]
    settlement_dates: list[Optional[str]]
    published_dates: list[Optional[str]]
    source_ids: list[Optional[str]]


class PoolRowWeight(NamedTuple):
    weight: float
    valve_weight: float
    age_adjusted_weight: float
    recency: float


def pool_row_weight(
    *,
    credibility: float,
    evidence_weight: float,
    published_date: Optional[str],
    relevance: float,
    ref_date: str,
) -> PoolRowWeight:
    """What one row weighs in the pool. The one copy of the product: live `/forecast` and
    the recompute path (`pool_row_arrays`) both call it (retro#1219), so the two cannot
    disagree about a row they have both weighted.

    Three numbers from the same four factors:

    - `weight`, the voting weight: credibility x evidence weight x recency x relevance band.
      Recency is floored (`recency_floor`) so an old row's vote never reaches exactly zero.
      Relevance is read off `RELEVANCE_BAND_WEIGHTS`, not squared inline: the score is four
      band labels, not a gradient (retro#394).
    - `valve_weight`, the same product with recency un-floored (retro#397, system-model
      section 6.1). The abstention and CI valves read this one: reusing the floor to decide
      whether we still know anything is what would stop an aging pool from ever fading out.
    - `age_adjusted_weight`, the product without recency, "what this row would weigh had it
      not aged" (retro#458 Phase 2). Reporting only; no pooling step reads it.

    `recency` is the floored recency factor on its own, for the per-source report.

    The order of multiplication is part of the contract: float products are not associative,
    and stored estimates were computed in this order.
    """
    rweight = recency_weight(
        published_date, ref_date, settings.recency_half_life_days, floor=settings.recency_floor,
    )
    weight = credibility * evidence_weight * rweight * relevance_weight(relevance)
    valve_weight = (
        credibility * evidence_weight
        * recency_weight(published_date, ref_date, settings.recency_half_life_days, floor=0.0)
        * relevance_weight(relevance)
    )
    age_adjusted_weight = credibility * evidence_weight * relevance_weight(relevance)
    return PoolRowWeight(weight, valve_weight, age_adjusted_weight, rweight)


def pool_row_arrays(rows: Sequence[Any], ref_date: str) -> PoolRowArrays:
    """Turn stored pool rows into the arrays `aggregate_pool` reads, with recency measured
    against `ref_date`. Used by `run_pool_aggregate`, the outlier scan and the pool what-if
    replay (retro#1218); the weight itself is `pool_row_weight`."""
    stances: list[float] = []
    weights: list[float] = []
    valve_weights: list[float] = []
    age_adjusted_weights: list[float] = []
    relevances: list[float] = []
    settled_flags: list[bool] = []
    settlement_dates: list[Optional[str]] = []
    published_dates: list[Optional[str]] = []
    source_ids: list[Optional[str]] = []
    for s in rows:
        # A row with no stored evidence_weight (legacy, pre-S2-cutover) falls back
        # to its certainty under the same R3 cap the live path applies to an
        # unclassified claim — the two are the same missing-data shape, and an
        # uncapped fallback would let the rows we know least about weigh most
        # (F10; 22 of 5729 prod COMPLETE rows, all above the cap, 2026-08-01).
        evidence_weight = (
            s.evidence_weight if s.evidence_weight is not None
            else min(s.certainty, settings.evidence_class_weight_unclassified_cap)
        )
        row_weight = pool_row_weight(
            credibility=s.credibility_weight, evidence_weight=evidence_weight,
            published_date=s.published_date, relevance=s.relevance_score, ref_date=ref_date,
        )
        weight = row_weight.weight
        valve_weight = row_weight.valve_weight
        age_adjusted_weight = row_weight.age_adjusted_weight
        stances.append(s.stance)
        weights.append(weight)
        valve_weights.append(valve_weight)
        age_adjusted_weights.append(age_adjusted_weight)
        relevances.append(s.relevance_score)
        settled_flags.append(s.settled)
        settlement_dates.append(s.settlement_event_date)
        published_dates.append(s.published_date)
        source_ids.append(s.source_id)
    return PoolRowArrays(
        stances, weights, valve_weights, age_adjusted_weights, relevances, settled_flags,
        settlement_dates, published_dates, source_ids,
    )


def drop_pre_creation_claims(
    sources: list[PoolSourceInput], claim_created_at: Optional[str],
) -> tuple[list[PoolSourceInput], int, int, int]:
    """Option C of retro#1070 item 2 (Mark 2026-12-18): a claim about an event dated before
    the forecast was created leaves its row, and the row is re-reduced from the claims left.

    Before this, such a claim could not settle (``event_before_claim_window``) but still voted
    in the pooled mean with its full stance. The 2026-12-18 measurement on Gemini-era rows
    (retro#1070) found the "earlier event read as the outcome" class there: Bitcoin's October
    2025 peak voting +1 on "$100k by end of 2026", created 2026-02-13. Dropping one claim keeps
    the row's other claims, which excluding the whole row by hand does not.

    The re-reduced row follows the offline replay that measured the effect
    (``~/.claude-runs/2026-12-18-day/r1070/scripts/cf_gemini.py``): new stance, certainty and
    evidence weight; ``settled`` only if it was stored settled and still is; a stored
    ``settlement_event_date`` follows the new reduction; ``claims_detail`` holds the claims kept.
    A row with no claim left leaves the pool. A row the reduction rejects is kept as stored.

    Returns ``(sources, rows_changed, claims_dropped, rows_emptied)``.
    """
    if not claim_created_at:
        return sources, 0, 0, 0
    out: list[PoolSourceInput] = []
    rows_changed = claims_dropped = rows_emptied = 0
    for src in sources:
        claims = src.claims_detail or []
        kept = [c for c in claims if not claim_event_predates_creation(c.event_date, claim_created_at)]
        if len(kept) == len(claims):
            out.append(src)
            continue
        if not kept:
            rows_changed += 1
            claims_dropped += len(claims)
            rows_emptied += 1
            continue
        try:
            red = reduce_article(
                kept,
                settlement_min_stance=settings.settlement_min_claim_stance,
                settlement_min_certainty=settings.settlement_min_claim_certainty,
                class_weights=settings.evidence_class_weight,
                class_weight_default=settings.evidence_class_weight_default,
                class_weight_unclassified_cap=settings.evidence_class_weight_unclassified_cap,
                conditional_attenuation_enabled=settings.conditional_attenuation_enabled,
                conditional_attenuation_enforce=settings.conditional_attenuation_enforce,
            )
        except Exception:  # noqa: BLE001 — fail open: the row stays exactly as stored
            logger.warning("event=pre_creation_reduce_failed url=%s", src.url, exc_info=True)
            out.append(src)
            continue
        rows_changed += 1
        claims_dropped += len(claims) - len(kept)
        update: dict[str, Any] = {
            "stance": max(-1.0, min(1.0, float(red.stance))),
            "certainty": max(0.0, min(1.0, float(red.certainty))),
            "settled": bool(src.settled) and bool(red.settled),
            "claims_detail": kept,
        }
        if red.evidence_weight is not None:
            update["evidence_weight"] = float(red.evidence_weight)
        if src.settlement_event_date:
            update["settlement_event_date"] = red.settlement_event_date or None
        out.append(src.model_copy(update=update))
    return out, rows_changed, claims_dropped, rows_emptied


async def run_pool_aggregate(req: PoolAggregateRequest) -> PoolAggregateResponse:
    """Recompute a pooled estimate over a caller-supplied set of already-
    extracted per-source signals — no search and no extraction calls (retro
    docs/ORACLE_VARIABLES.md, recompute-over-pool); a pool that reaches a
    settlement pin still runs the settlement verifier unless the verdict
    store hits (retro#388, retro#835). Reuses aggregate_pool()
    (aggregation.py), the exact same pooling math run_forecast() uses live,
    so a recompute over an accumulated evidence pool can never silently
    drift from what a fresh run of the same evidence would produce.

    Recency is recomputed fresh against "now" for each source's
    published_date, exactly like the live pipeline — an article decays
    further by the time of a LATER recompute even if nothing else about it
    changed, which is the whole point of recomputing over an accumulated
    pool rather than trusting a stale weight from first extraction.
    """
    ref_date = req.as_of or datetime.now().strftime("%Y-%m-%d")
    pool_sources, credibility_weights = with_current_weights(req.sources, as_of=req.as_of)
    if grouped(settings).evidence.pool_drop_pre_creation_claims_enabled:
        # retro#1070 item 2, option C: first, so dedup and everything after it see the rows
        # as they will vote (the order the 2026-12-18 measurement used).
        pool_sources, n_rows, n_claims, n_emptied = drop_pre_creation_claims(
            pool_sources, req.claim_created_at,
        )
        if n_claims:
            logger.info(
                "event=pre_creation_claims_dropped question_hash=%s created=%s rows=%d claims=%d "
                "rows_emptied=%d",
                _question_hash(req.question or ""), (req.claim_created_at or "")[:10],
                n_rows, n_claims, n_emptied,
            )
    # Collapse syndicated near-duplicates BEFORE the per-source loop below builds
    # the pooled arrays — mirrors the /forecast path's Step 1b (this file, above)
    # so a wire story re-hosted across aggregators can't triple its weight here
    # either (retro#458 Phase 3; this path previously had zero dedup coverage).
    # `PoolSourceInput.title` is not read here (see `_cluster_text_of`'s
    # docstring): `title_of` reuses the same claims_detail-derived text the
    # clustering call below already computes for each row — the closest analog
    # this model has, and reusing it keeps a single source of truth. It is NOT
    # backed by `outlet`: an outlet name alone can exceed `_MIN_CLUSTER_TOKENS`
    # (e.g. "Yahoo News UK Edition") and would falsely cluster unrelated
    # same-outlet stories as reprints. `priority_of` uses `credibility_weight`
    # directly (already resolved onto the row, unlike the /forecast path which
    # derives it via a URL lookup) so the highest-credibility duplicate survives.
    n_before_dedupe = len(pool_sources)
    sources = dedupe_pool_sources(pool_sources)
    if len(sources) < n_before_dedupe:
        logger.info(
            "event=syndication_dedupe_pool before=%d after=%d collapsed=%d",
            n_before_dedupe, len(sources), n_before_dedupe - len(sources),
        )
    # Pool-split (retro#573, Option 1): filter to sources relevant to the
    # antecedent being asked about, BEFORE the whitelist loop below computes
    # weights — same placement as the dedup step above, and for the same
    # reason: it changes WHICH rows enter the loop, never a value inside it.
    # Inert when antecedent_query is None, which is every caller today.
    if req.antecedent_query:
        n_before_antecedent = len(sources)
        sources = filter_pool_by_antecedent(
            sources, req.antecedent_query, req.antecedent_query_polarity,
        )
        logger.info(
            "event=antecedent_filter_pool before=%d after=%d antecedent=%s polarity=%s",
            n_before_antecedent, len(sources), _question_hash(req.antecedent_query),
            req.antecedent_query_polarity,
        )
        if not sources and n_before_antecedent:
            # Distinct from "no_sources" (the caller supplied nothing at all):
            # the pool had evidence, none of it spoke to this antecedent. Fall
            # back to insufficient_data rather than silently re-running the
            # UNFILTERED pool — a conditional question answered with an
            # unconditional number is exactly the retro#573 bug, and pricing a
            # live forecast on a fabricated match would be worse than
            # abstaining honestly.
            return PoolAggregateResponse(
                mean=0.0, std=0.0, ci_low=-_PLACEHOLDER_CI_HALF_WIDTH, ci_high=_PLACEHOLDER_CI_HALF_WIDTH, articles_used=0,
                settled=False, insufficient_data=True, reason="no_matching_antecedent",
                credibility_weights=credibility_weights,
                provenance=build_provenance(method="pool"),
            )
    # Confusion flags (retro#687) on the recompute path too: these rows are the
    # accumulated pool daatan#1636's second-family re-read samples FROM, so
    # flagging only live extractions would miss the population the filter is for.
    #
    # `extractor_model` is "unknown" here and deliberately not
    # `settings.extractor_model`: a stored row was produced by whatever model ran
    # at ITS extraction time, and stamping today's model on it would silently
    # attribute one rater's confusions to another — corrupting the per-rater
    # grouping that is the whole point of the measurement. PoolSourceInput does
    # not carry the model that wrote it; when it does, pass it through here.
    log_confusion_flags(
        sources,
        question_hash=_question_hash(req.question or ""),
        extractor_model="unknown",
        claim_strength_min=settings.confusion_flag_claim_strength_min,
        question_quantity=question_threshold(req.question_quantity),
    )
    # Whitelist, deliberately: only the eight scalars below reach the
    # estimator. PoolSourceInput also carries identity and per-claim data
    # (url / source_id / outlet / evidence_class / fact_signal + facets /
    # claims_detail — F1/F15, retro#364); reading any of them here would be an
    # estimator behaviour change smuggled in under a persistence PR. Claim-level
    # weighting (R1) remains the issue that gets to spend this data next;
    # claims_detail is already spent, deliberately and with its own R8 movement
    # report each time, by retro#355 (clustering, via _cluster_text_of below),
    # retro#372 (the settlement count over those clusters), and retro#573
    # (the antecedent filter above, which rows even reach `sources` at all).
    # `source_id` is
    # spent the same way as of retro#458: read below (not merely persisted and
    # ignored) so `cap_source_mass` can group rows by outlet, but only ever
    # AS a grouping key — the identity string itself never enters the pooled
    # math, and the cap is inert at its shipped default like every other
    # widening on this list. `url` joins `source_id` in retro#458 Phase 3, for
    # the same reason: the syndication dedup call above groups rows by URL (and
    # by claims_detail-derived title similarity) before this loop even starts —
    # again identity only, never a value in the weight formula below.
    (
        stances, weights, valve_weights, age_adjusted_weights, relevances, settled_flags,
        settlement_dates, published_dates, source_ids,
    ) = pool_row_arrays(sources, ref_date)

    # Same builder as the live /forecast path above (retro#1120). Clustering here is
    # the first estimator use of claims_detail, which the whitelist comment above
    # reserved for exactly that (retro#355).
    _pool_kwargs = build_pool_kwargs(
        sources,
        question_hash=_question_hash(req.question or ""),
        claim_direction=req.claim_direction,
        claim_deadline=req.claim_deadline,
        claim_created_at=req.claim_created_at,
        claim_archetype=req.claim_archetype,
        # Without as_of this path has never passed `today`, so aggregate_pool keeps
        # its default (None = wall clock).
        today=req.as_of if req.as_of is not None else OMIT_TODAY,
        settlement_event_dates=settlement_dates,
        published_dates=published_dates,
        valve_weights=valve_weights,
        age_adjusted_weights=age_adjusted_weights,
        source_ids=source_ids,
    )

    def _pool_votes(i: int) -> list[SettlementVote]:
        return _settlement_votes(sources[i].outlet or sources[i].url, sources[i].claims_detail)

    def _pool_article(i: int) -> Optional[RowArticle]:
        s = sources[i]
        return _row_article(s.outlet or s.url, s.published_date, s.claims_detail)

    # retro#1197: recompute-path twin of the live path's second reading. This is the path
    # daatan publishes from, so it is where a newly pushed row is first read.
    source_urls = [s.url for s in sources]
    settled_flags, settlement_readings = await _second_read_settled_rows(
        question=req.question, stances=stances, settled_flags=settled_flags,
        article_for_index=_pool_article, pool_kwargs=_pool_kwargs, urls=source_urls,
    )
    stances = _cap_disputed_stances(stances, settlement_readings)
    readings_out = _settlement_readings_out(settlement_readings, source_urls)
    # F12 residual instrumentation (retro#449 Stage A) — same event as the
    # live path above, recompute-path twin.
    for idx, is_settled in enumerate(settled_flags):
        if is_settled:
            logger.info(
                "event=settlement_vote_weight source=%s weight=%.4f credibility=%.3f verified=%s",
                sources[idx].url, weights[idx],
                sources[idx].credibility_weight,
                _settlement_vote_verified(sources[idx].claims_detail),
            )
    agg = aggregate_pool(stances, weights, relevances, settled_flags, **_pool_kwargs)
    if agg is not None and settings.pool_shadow_a_enabled:
        _log_pool_shadow_a(
            req, sources, agg, stances, weights, relevances, settled_flags, valve_weights,
            age_adjusted_weights, _pool_kwargs,
        )
    if agg is not None and settings.pool_digest_shadow_enabled:
        # retro#1201: a model's reading of the pool's claim texts, logged beside the pooled
        # mean (here still before the settlement pin and the time step). Background, log-only.
        digest_shadow.maybe_fire(
            req, pool_mean_pct=round((1 + agg.mean) * 50, 1), settings=settings,
        )
    if agg is not None:
        # Evidence-window shadow (retro#545 slice iii) — recompute-path twin of
        # the live path's lines above; the row index is the identifier, as with
        # this path's other log lines.
        for idx, window_reason in agg.evidence_window_outside_rows:
            logger.info(
                "event=evidence_window_outside reason=%s source_index=%d stance=%+.2f "
                "event_date=%s published=%s created=%s deadline=%s",
                window_reason, idx, stances[idx],
                settlement_dates[idx], published_dates[idx],
                req.claim_created_at, req.claim_deadline,
            )
        logger.info(
            "event=evidence_window_shadow question=%s outside=%d n=%d lookback_days=%d",
            _question_hash(req.question or ""), len(agg.evidence_window_outside_rows),
            agg.n, settings.evidence_window_lookback_days,
        )
        # Recompute-path twin of the live path's source-sensitivity line.
        if agg.max_swing is not None:
            logger.info(
                "event=source_sensitivity question=%s rows=%d max_swing=%.4f dominant=%s",
                _question_hash(req.question or ""), agg.n, agg.max_swing, agg.dominant_source,
            )
        # Recompute-path twin of the live path's demotion line: question hash +
        # claim-window bounds + event_date_state, same rationale (retro#554).
        for idx, demotion_reason in agg.settlement_demotions:
            logger.warning(
                "event=settlement_vote_demoted reason=%s source_index=%d stance=%+.2f "
                "event_date=%s event_date_state=%s question=%s created=%s deadline=%s",
                demotion_reason, idx, stances[idx], settlement_dates[idx],
                event_date_state(settlement_dates[idx]),
                _question_hash(req.question or ""), req.claim_created_at, req.claim_deadline,
            )
        if agg.settlement_suppressed:
            logger.warning("event=settlement_suppressed reason=%s sources=%d", agg.suppression_reason, agg.n)
        # Same match gate as the live path. `question` is optional on this
        # request precisely because the recompute path historically had no need
        # for the claim text; without it the gate cannot run and says so, rather
        # than guessing from the rows.
        agg = await _apply_settlement_match_gate(
            agg,
            question=req.question,
            votes_for_index=_pool_votes,
            rerun=lambda flags: aggregate_pool(stances, weights, relevances, flags, **_pool_kwargs),
            settled_flags=settled_flags,
            claim_deadline=req.claim_deadline,
            accepted_rows=_accepted_rows(settlement_readings),
        )
        # retro#449 Stage B detector — recompute-path twin of the live path's,
        # same placement rationale (after the gate). No `url` guarantee here, so
        # the row index is the identifier, as with this path's other log lines.
        unverified_votes = unverified_only_pin_votes(
            agg, lambda i: _settlement_vote_verified(sources[i].claims_detail),
        )
        if unverified_votes:
            logger.warning(
                "event=unverified_only_pin question=%s votes=%d weight=%.4f source_indices=%s",
                _question_hash(req.question or ""), len(unverified_votes),
                sum(weights[i] for i in unverified_votes),
                ",".join(str(i) for i in unverified_votes),
            )

    if agg is None:
        return PoolAggregateResponse(
            mean=0.0, std=0.0, ci_low=-_PLACEHOLDER_CI_HALF_WIDTH, ci_high=_PLACEHOLDER_CI_HALF_WIDTH, articles_used=0,
            settled=False, insufficient_data=True, reason="no_sources",
            credibility_weights=credibility_weights,
            provenance=build_provenance(method="pool"),
        )
    if agg.insufficient_reason is not None:
        return PoolAggregateResponse(
            mean=0.0, std=0.0, ci_low=-_PLACEHOLDER_CI_HALF_WIDTH, ci_high=_PLACEHOLDER_CI_HALF_WIDTH, articles_used=agg.n,
            settled=False, insufficient_data=True, reason=agg.insufficient_reason,
            # The pool the abstention judged unusable still had a shape — see
            # PoolAggregateResult's docstring on why evidence_mass/thin_evidence
            # ride along on an insufficient result (retro#458 Phase 2 extends
            # that to n_eff/age_adjusted_mass). settlement_votes_demoted rides
            # along too (Gate 0, retro#545 slice iii): a vote can now be BOTH
            # demoted (fails settlement_vote_validity) AND weight-zeroed by the
            # evidence window, which can make its otherwise-single-source pool
            # abstain (no_usable_weight) rather than fall through to the
            # normal-path response below — losing the demotion count here
            # would silently hide why an abstained pool had nothing usable.
            settlement_votes_demoted=len(agg.settlement_demotions),
            settlement_readings=readings_out,
            evidence_mass=round(agg.evidence_mass, 4),
            n_eff=round(agg.n_eff, 4),
            age_adjusted_mass=round(agg.age_adjusted_mass, 4),
            mean_evidence_age_days=_round_or_none(agg.mean_evidence_age_days),
            credibility_weights=credibility_weights,
            provenance=build_provenance(method="pool"),
        )

    logger.info(
        "Pool aggregate: mean=%.3f std=%.3f ci=[%.3f,%.3f] articles=%d mass=%.3f valve_mass=%.4f settled=%s",
        agg.mean, agg.std, agg.ci_low, agg.ci_high, agg.n, agg.evidence_mass, agg.valve_mass, agg.settled,
    )
    unpinned_mean, unpinned_lo, unpinned_hi, unpinned_std = agg.unpinned or (None, None, None, None)
    return PoolAggregateResponse(
        mean=round(agg.mean, 4), std=round(agg.std, 4),
        ci_low=round(agg.ci_low, 4), ci_high=round(agg.ci_high, 4),
        articles_used=agg.n, settled=agg.settled,
        settlement_suppressed=agg.settlement_suppressed,
        settlement_suppression_reason=agg.suppression_reason,
        settlement_votes_demoted=len(agg.settlement_demotions),
        settlement_readings=readings_out,
        evidence_mass=round(agg.evidence_mass, 4),
        n_eff=round(agg.n_eff, 4),
        age_adjusted_mass=round(agg.age_adjusted_mass, 4),
        mean_evidence_age_days=_round_or_none(agg.mean_evidence_age_days),
        unpinned_mean=_round_or_none(unpinned_mean, 4),
        unpinned_std=_round_or_none(unpinned_std, 4),
        unpinned_ci_low=_round_or_none(unpinned_lo, 4),
        unpinned_ci_high=_round_or_none(unpinned_hi, 4),
        credibility_weights=credibility_weights,
        provenance=build_provenance(method="pool"),
    )


def _reason_from_outcomes(outcome_counts: dict[str, int]) -> str:
    """Pick the dominant failure reason from the per-article outcome histogram.

    Turns the (already-computed, previously-discarded) histogram into a single
    actionable label so an empty forecast says *why* — search returned junk vs
    the extractor is erroring vs fetches failed are very different problems.
    """
    if not outcome_counts:
        return "no_usable_predictions"
    errors = outcome_counts.get("gate_error", 0) + outcome_counts.get("extract_error", 0) + outcome_counts.get("unhandled_error", 0)
    total = sum(outcome_counts.values())
    if errors and errors >= total / 2:
        return "extraction_errors"
    if outcome_counts.get("gate_rejected", 0) >= total / 2:
        return "all_articles_off_topic"
    if outcome_counts.get("empty_text", 0) >= total / 2:
        return "all_fetches_failed"
    return "no_usable_predictions"


# Half-width of the interval published with mean 0 when there is nothing to
# estimate from (an empty forecast, or an empty or abstaining pool). It is a
# placeholder, not a computed interval. It arrived when the live pipeline was
# wired in (commit 7750acec7, 2026-04-14), and why 0.2 is not recorded.
_PLACEHOLDER_CI_HALF_WIDTH = 0.2


def _empty_response(
    question: str,
    *,
    reason: Optional[str] = None,
    articles_found: int = 0,
    outcome_counts: Optional[dict[str, int]] = None,
    provider: str = "",
    provider_chain: Optional[list[str]] = None,
    distilled_query: Optional[str] = None,
    debug: Optional[DebugInfo] = None,
    max_articles: Optional[int] = None,
) -> ForecastResponse:
    """Return a maximally uncertain response when no usable articles are found.

    Always carries ``insufficient_data=True`` and a ``reason`` so callers can
    distinguish 'couldn't answer (and why)' from a real 0.5 probability.
    ``provider``/``provider_chain`` surface which engine served (or failed to
    serve) the search, so an empty forecast still says where it looked.
    ``max_articles`` (retro#652) is the effective ceiling this attempt ran
    with, when the caller knows it — omitted on the couple of very early exits
    (in-flight-wait race, outer timeout) that precede computing it.
    """
    return ForecastResponse(
        question=question,
        mean=0.0,
        std=0.0,
        ci_low=-_PLACEHOLDER_CI_HALF_WIDTH,
        ci_high=_PLACEHOLDER_CI_HALF_WIDTH,
        articles_used=0,
        sources=[],
        placeholder=True,
        insufficient_data=True,
        reason=reason,
        articles_found=articles_found,
        outcome_counts=outcome_counts or {},
        provider=provider,
        provider_chain=provider_chain or [],
        distilled_query=distilled_query,
        debug=debug,
        provenance=build_provenance(method="live", chain=provider_chain, max_articles=max_articles),
    )


def _avg(timings: list[dict], key: str) -> Optional[float]:
    """Mean of ``key`` across ``timings`` entries that carry it, rounded to 1 dp."""
    values = [t[key] for t in timings if key in t and t[key] is not None]
    if not values:
        return None
    return round(sum(values) / len(values), 1)
