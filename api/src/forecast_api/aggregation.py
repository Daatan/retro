"""Pure aggregation helpers for the live forecaster.

These functions are dependency-free and side-effect-free so they are trivially
unit-testable. The forecaster converts each source's stance to a probability and
pools the sources in **log-odds (logit) space**, weighting by
``credibility × evidence_class_weight × recency × relevance²``. (Certainty is
*not* in that product for a classified claim — :func:`evidence_class_weight`
reads it only on the ``unclassified`` fallback. It shapes the within-article
stance instead, via :func:`claim_weighted_stance`.)

Why logit pooling instead of an arithmetic mean of stance?
  An arithmetic mean is easily dragged toward the middle by a few off-topic or
  stale sources (the original "73% on a decided series" bug). Pooling in log-odds
  space (a logarithmic opinion pool) is robust to such outliers: a single weak
  dissenter cannot pull a confident consensus back toward 0.5, and the pooled
  estimate stays bounded by its members. Paired with certainty weighting within
  an article and recency weighting across sources, a decided event reads as
  decisive instead of wishy-washy.

Stance is on [-1, 1] (−1 = event won't happen, +1 = will happen); probability is
``(stance + 1) / 2``.
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple, Optional, Sequence

logger = logging.getLogger(__name__)

# Two-sided 95% normal quantile. Hoisted so the pooled standard error and the
# dispersion floor provably use the same one.
_Z95 = 1.96

# Saturation bounds on the settlement pin's own band — the module's THIRD set of
# probability bounds, after logit_clamp (per-source + pooled CI + thin widening)
# and the [0,1] validity bound F16 removed. Named rather than unified; see
# _settlement_pin for why.
_SETTLEMENT_CI_MIN_P = 0.005
_SETTLEMENT_CI_MAX_P = 0.995


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def stance_to_prob(stance: float) -> float:
    """Map stance [-1, 1] → probability [0, 1]."""
    return (stance + 1.0) / 2.0


def prob_to_stance(p: float) -> float:
    """Inverse of :func:`stance_to_prob`: probability [0, 1] → stance [-1, 1]."""
    return 2.0 * p - 1.0


def confidence_bucket(
    *,
    settled: bool,
    ci_low: float,
    ci_high: float,
    articles_used: int,
    insufficient_data: bool = False,
) -> Optional[str]:
    """The CI-width heuristic (F16, retro#365) as "low"/"medium"/"high" — or
    None when there's no estimate to be confident about (insufficient_data).

    Single definition so /forecast, /pool/aggregate, and the MCP tools
    (mcp_server._confidence, which delegates here) can't drift apart
    (retro#618 — the plain HTTP responses didn't expose this at all, so a
    caller not going through MCP had nothing but raw CI width to notice a
    thin, single-source pool with). Bucket boundaries are pinned by
    test_mcp_server.py::TestConfidenceBucket — do not retune here without
    updating those.
    """
    if insufficient_data:
        return None
    if settled:
        return "high"
    width = stance_to_prob(ci_high) - stance_to_prob(ci_low)
    if articles_used >= 5 and width <= 0.30:
        return "high"
    if width <= 0.50:
        return "medium"
    return "low"


def logit(p: float) -> float:
    """Log-odds of a probability. Caller must pass p in the open interval (0, 1)."""
    return math.log(p / (1.0 - p))


def sigmoid(x: float) -> float:
    """Inverse of :func:`logit`, computed in a numerically stable way."""
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _parse_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value[:10]).date()
    except (ValueError, TypeError):
        return None


def event_date_state(value: Optional[str]) -> str:
    """``absent`` | ``unparseable`` | ``parsed`` — HOW a settlement vote's
    ``settlement_event_date`` reached ``settlement_vote_validity`` (retro#554).

    The undated demotion reasons (``missing_event_date``,
    ``undated_foreclosure``, ``stale_undated_foreclosure``) all fire on
    ``_parse_date(...) is None``, which conflates two very different inputs:
    an article that genuinely carried no date (``absent``) and one whose date
    string exists but fails ISO parsing (``unparseable`` — a fixable
    extraction defect, not a property of the article). Audit log lines carry
    this alongside the raw value so the two populations can be separated
    read-only. ``parsed`` is the ordinary dated case, present so the field
    can ride on every demotion line, not just the undated reasons.
    """
    if not value or not str(value).strip():
        return "absent"
    return "parsed" if _parse_date(value) is not None else "unparseable"


def recency_weight(
    article_date: Optional[str],
    ref_date: Optional[str],
    half_life_days: float,
    floor: float = 0.02,
) -> float:
    """Exponential recency decay: ``0.5 ** (age_days / half_life_days)``.

    ``age_days`` is measured from ``article_date`` up to ``ref_date`` (the newest
    article / "now"). The result is floored at ``floor`` so very old articles
    still count a little.

    An article with **no usable date decays straight to** ``floor`` (F13, design
    rule R3: missing data never increases influence). It used to return a
    neutral 1.0 — the single best multiplier the term can produce — so an
    article that never said when it was written outweighed an honest, dated
    three-week-old report by 50×, and the less we knew about a source the more
    it was worth. The floor is the other end of the same scale: an undated
    article is treated as maximally stale rather than maximally fresh. It still
    votes; it just cannot buy influence with an absence.

    ``ref_date`` missing or ``half_life_days <= 0`` is a different thing — the
    caller has switched recency off, or has no reference point at all — and
    still returns a neutral 1.0 for every article alike.
    """
    art = _parse_date(article_date)
    ref = _parse_date(ref_date)
    if ref is None or half_life_days <= 0:
        return 1.0
    if art is None:
        return floor
    age_days = max(0, (ref - art).days)
    w = 0.5 ** (age_days / half_life_days)
    return max(floor, w)


def shadow_hazard_mean(
    mean: float,
    *,
    claim_archetype: Optional[str],
    claim_created_at: Optional[str],
    claim_deadline: Optional[str],
    base_rate: Optional[float],
    half_life_fraction: float,
    occurrence_seen: bool,
    today: Optional[date] = None,
) -> Optional[float]:
    """Shadow-only (retro#356): what the pooled ``mean`` would be if sustained
    ABSENCE of occurrence evidence counted against a by-deadline arrival claim.

    No article-driven extractor ever emits "the deadline is approaching and
    nothing has happened", so the pool only ever accumulates positive article
    signals and a rumor-heavy claim holds its elevated P right up to the
    deadline. This drifts that P toward the resolved base rate as the claim's
    window elapses with no occurrence on record.

    **Nothing reads this back into the published estimate.** It rides
    ``PoolAggregateResult.hazard_shadow_mean`` under the same
    compute-but-don't-use contract as ``age_adjusted_mass`` / ``n_eff``
    (retro#458 Phase 2), so its Brier can be compared against the live P's once
    resolutions accumulate — this issue's own calibration path.

    Returns ``None`` — meaning "no shadow opinion", not "no decay" — whenever
    the hazard does not apply. Every such gate is deliberate:

    * ``base_rate is None`` or ``half_life_fraction <= 0``: the feature is off.
    * ``claim_archetype != "diffuse"``: scope decision on the issue. A
      ``scheduled`` claim has a known event date, so its open question is the
      OUTCOME, not the ARRIVAL, and decaying it would be simply wrong;
      ``threshold`` is arguably hazard-shaped but a threshold can be crossed
      and un-crossed; ``none``/absent stays off per design rule R3 (missing
      data never increases influence).
    * ``occurrence_seen``: the hazard's whole claim is about absence. Once a
      settlement-grade row exists, the pool HAS occurrence evidence and there
      is no absence to price.
    * Unparseable/degenerate window: fail-open, again R3.

    The decay is exponential in elapsed FRACTION of the claim's own window,
    reusing :func:`recency_weight`'s ``0.5 ** (x / half_life)`` idiom — at
    ``half_life_fraction`` of the way to the deadline, half the excess over the
    base rate is gone. Fraction rather than absolute days because the deadline
    is what the claim is *about*: a 3-day window and a 2-year window are both
    fully elapsed at their deadline, and absolute-time decay would leave the
    short claim essentially untouched.

    Worth stating plainly, since it is the most likely thing to revisit: a
    strict Poisson arrival model would decay toward **0**, not toward a base
    rate (if nothing has arrived by ``t``, ``P(arrive before T) = 1 -
    exp(-lambda(T - t))``, which vanishes as ``t -> T``). Shrinking toward the
    resolved base rate instead is the deliberately more conservative choice
    this issue and its design decision both specify. The functional form is a
    dial to re-fit against shadow Briers, not a claim to have been calibrated.
    """
    if base_rate is None or half_life_fraction <= 0:
        return None
    if (claim_archetype or "").strip().lower() != "diffuse":
        return None
    if occurrence_seen:
        return None
    created = _parse_date(claim_created_at)
    deadline = _parse_date(claim_deadline)
    if created is None or deadline is None:
        return None
    window_days = (deadline - created).days
    if window_days <= 0:
        return None
    ref = today or datetime.now().date()
    elapsed = clamp(float((ref - created).days), 0.0, float(window_days))
    decay = 0.5 ** ((elapsed / window_days) / half_life_fraction)
    p_live = stance_to_prob(mean)
    p_shadow = base_rate + (p_live - base_rate) * decay
    return prob_to_stance(clamp(p_shadow, 0.0, 1.0))


def weighted_mean(values: Sequence[float], weights: Sequence[float]) -> float:
    """Weighted arithmetic mean; falls back to a plain mean when weights sum to 0."""
    total = sum(weights)
    if total == 0:
        return sum(values) / len(values)
    return sum(v * w for v, w in zip(values, weights)) / total


def claim_weighted_stance(
    stances: Sequence[float],
    certainties: Sequence[float],
    specificities: Optional[Sequence[Optional[float]]] = None,
    conditional_coefficients: Optional[Sequence[Optional[float]]] = None,
) -> float:
    """Within-article aggregation: certainty(×specificity×conditional-coefficient)-weighted
    mean stance.

    A decisive claim ("they clinched it", certainty ≈ 1) dominates tangential,
    hedged claims (certainty ≈ 0.2) extracted from the same article, instead of
    being washed out by a flat mean. ``specificity`` is optional (the live
    extractor does not emit it) and defaults to a neutral 1.0.

    ``conditional_coefficients`` (retro#568) attenuates a claim asserted only
    *given* an antecedent ("if the court rules X, Y will happen"), which today
    would otherwise vote as if asserted flat. None-safe like ``specificities``:
    a missing list, or a ``None`` element, defaults to a neutral 1.0 — so a
    caller that never computes coefficients (or a claim that isn't
    conditional, per :func:`conditional_attenuation_coefficient`) reproduces
    pre-#568 math exactly.
    """
    if not stances:
        raise ValueError("claim_weighted_stance requires at least one claim")
    if specificities is None:
        specificities = [None] * len(stances)
    if conditional_coefficients is None:
        conditional_coefficients = [None] * len(stances)
    weights = [
        c * (sp if sp is not None else 1.0) * (cc if cc is not None else 1.0)
        for c, sp, cc in zip(certainties, specificities, conditional_coefficients)
    ]
    return weighted_mean(list(stances), weights)


# Ordinal strength -> attenuation coefficient (retro#568, Phase 4 of
# docs/CONDITIONAL_CAPTURE.md). "certain" reads as close to unconditional in
# practice ("if the court rules X, which it basically will, Y follows") through
# "unlikely" reads as mostly a hedge. Missing/unrecognised strength on a
# conditional claim lands on the neutral midpoint, deliberately below the 1.0
# an unconditional claim gets — the claim is still conditional even without a
# reported strength.
_CONDITIONAL_STRENGTH_COEFFICIENTS: dict[str, float] = {
    "certain": 0.9,
    "likely": 0.7,
    "possible": 0.5,
    "unlikely": 0.3,
}
_CONDITIONAL_STRENGTH_NEUTRAL = 0.5


def conditional_attenuation_coefficient(
    is_conditional: Optional[bool],
    strength: Optional[str],
    stated_probability: Optional[float],
) -> Optional[float]:
    """Per-claim conditional-attenuation coefficient (retro#568, shadow-only until
    the min-n Brier gate in docs/CONDITIONAL_CAPTURE.md clears).

    Returns ``None`` when ``is_conditional`` is not True — :func:`claim_weighted_stance`'s
    own None-safe default then applies a neutral 1.0, so unconditional claims
    (the large majority of the corpus) are byte-identical to pre-#568 behaviour.

    When conditional: ``stated_probability`` (the source's own explicit
    P(consequent|antecedent), when given) is used directly, as a strictly more
    precise version of the same signal ``strength`` encodes qualitatively.
    Otherwise ``strength`` maps through the ordinal table above; a missing or
    unrecognised strength on a conditional claim falls to the neutral midpoint.
    """
    if not is_conditional:
        return None
    if stated_probability is not None:
        return stated_probability
    if strength is None:
        return _CONDITIONAL_STRENGTH_NEUTRAL
    return _CONDITIONAL_STRENGTH_COEFFICIENTS.get(strength, _CONDITIONAL_STRENGTH_NEUTRAL)


def resolve_stance_certainty(
    stance: float,
    certainty: float,
    quantitative_estimate: Optional[float],
    *,
    evidence_class: Optional[str] = None,
    min_certainty: float = 0.9,
) -> tuple[float, float]:
    """Resolve a source's (stance, certainty), overriding both from an explicit
    cited ``quantitative_estimate`` rather than trusting the extractor to have
    aligned them itself.

    extractor.py's prompt instructs the LLM to set stance/certainty to match a
    cited quantitative_estimate, but nothing enforces that — a misaligned
    stance would get amplified, not fixed, by evidence_class_weight's
    cited_probability premium below (a correctly-extracted number weighted onto
    the wrong direction is worse than not extracting it at all).

    The rewrite applies ONLY to ``evidence_class == "cited_probability"``: that
    class is defined as "the same figure that would populate
    quantitative_estimate as a genuine probability of the event occurring". Any
    other class carrying a number — a cited_share vote share, a seat count, a
    reported measurement — is a different quantity whose value is NOT a
    probability of the event, so ``prob_to_stance`` on it is a category error
    (retro#362: 47 of the 117 qe-carrying prod pool rows were cited_share seat
    shares rewritten to stance = 2×share−1 at certainty 0.9). Unclassified
    (``None``) claims are also left alone — missing data must not increase
    influence. Returns ``(stance, certainty)`` unchanged in all those cases.
    """
    if quantitative_estimate is None or evidence_class != "cited_probability":
        return stance, certainty
    return prob_to_stance(quantitative_estimate), max(certainty, min_certainty)


def settlement_grade(
    stance: float,
    certainty: float,
    *,
    min_stance: float,
    min_certainty: float,
) -> bool:
    """Whether a ``settled`` claim is decisive enough to count toward the
    settlement pin.

    The extractor's prompt mandates that an accomplished-fact claim carry the
    full ±1.0 stance at certainty ≥ 0.9 — but prompts are advisory. A hedged,
    half-confident "settlement" (the 2026-07-08 F-35 false pin rode on claims
    at stance −0.8 / certainty 0.52) is treated as ordinary evidence instead:
    it still votes in the pool, it just cannot pin the estimate to a boundary.
    """
    return abs(stance) >= min_stance and certainty >= min_certainty


def settlement_direction_allowed(
    direction: float,
    claim_direction: Optional[str],
    claim_deadline: Optional[str],
    today: Optional[str] = None,
) -> bool:
    """Whether a settlement pin in ``direction`` is temporally coherent.

    Before a claim's deadline, the only reportable accomplished fact is that
    the event OCCURRED — for an *arrival* claim that settles YES (+1), for a
    *survival* claim ("X will NOT happen by D") it settles NO (−1). The
    opposite direction ("it didn't happen") is not a fact until the window
    closes: the F-35 forecast was falsely pinned to 3% five months before its
    deadline by background history, which no genuine early settlement could
    assert. Once the deadline has passed, either direction is coherent.

    Fail-open: without direction metadata or a parseable deadline (callers
    that don't classify claims), behavior is unchanged.
    """
    if claim_direction not in ("arrival", "survival"):
        return True
    deadline = _parse_date(claim_deadline)
    if deadline is None:
        return True
    ref = _parse_date(today) or datetime.now().date()
    if deadline <= ref:
        return True
    return direction > 0 if claim_direction == "arrival" else direction < 0


def settlement_vote_validity(
    stance: float,
    settlement_event_date: Optional[str],
    published_date: Optional[str],
    claim_direction: Optional[str],
    claim_deadline: Optional[str],
    claim_created_at: Optional[str],
    claim_archetype: Optional[str],
    today: Optional[str] = None,
    post_deadline_grace_days: int = 14,
) -> Optional[str]:
    """Why this single settlement vote must NOT count — or ``None`` if it stands.

    Extraction-time guards (``enforce_settlement_event_date``, retro #276/#291)
    only protect fresh extractions; a pool recompute replays stored ``settled``
    bits written before those guards existed, or poisoned since (the 2026-07-16
    audit: stale rows re-pinned wrong estimates on every recompute, and
    re-pushes re-flipped cleaned flags within hours). This makes the anchor
    requirement an invariant re-checked on every aggregation.

    A vote's obligations depend on which way it points relative to the claim's
    temporal direction (raw sign is not enough — a survival claim settles
    POSITIVE precisely when nothing happened, which is inherently undatable):

    - **Occurrence-direction** (arrival:+, survival:−, unclassified:+ — the
      vote asserts the underlying event HAPPENED): must carry a parseable
      ``settlement_event_date``; the date must not fall after ``claim_deadline``
      (an occurrence after the window contradicts an arrival claim rather than
      settling it), must not precede ``claim_created_at`` — any archetype
      since 2026-08-16; previously ``scheduled`` only (a dated fact from
      before the claim existed: the 2021/2022-article class, and the
      2024-election rows that pinned the survival-class Putin claim) — and
      must not post-date the article that
      "reported" it (a schedule, not a fact — re-asserting the extraction
      guard on stored rows).
    - **Non-occurrence-direction** (arrival:−, survival:+ — the vote asserts
      the event didn't/can't happen): valid once the deadline has passed (the
      absence itself is then the evidence, no date needed), or when it carries
      a dated FORECLOSING event within the window (France eliminated by Spain
      settles "France wins" NO five days before the final). An undated
      non-occurrence vote before (or without) a known deadline has no anchor —
      that is the F-35/Netanyahu background-history class — and is demoted.
      A non-occurrence vote ANCHORED on an occurrence dated far past the
      closed window is a non-sequitur, not an expiry observation: the
      2026-07-19 pool audit's "US bombs Iran in 2025" rows were settled NO at
      0.93+ by articles reporting the US actively bombing Iran in July 2026 —
      an out-of-window occurrence of a REPEATABLE event says nothing about the
      window (and ground truth there was YES). Only a small grace past the
      deadline (``post_deadline_grace_days``) is honored, for the flipped
      late-arrival class where the occurrence itself proves the miss: the
      Knesset dissolving July 17 against a July 15 deadline settles NO, the
      same claim "settled" by a strike seven months later does not. The same
      non-sequitur reaches an UNDATED vote too, via ``published`` instead of
      ``event`` (retro#295, the #293 residue): 12 of that pool's rows had no
      ``settlement_event_date`` at all but were extracted from articles
      *published* ~7 months after the deadline reporting the SAME event class
      recurring in a later year — timeframe misattribution the extractor
      prompt already forbids (retro#295's fix), demoted here as a backstop
      for whatever slips through. An undated vote from an article published
      within grace of the deadline is unaffected — that is the ordinary,
      honest "window closed quietly" case.

    Both directions share the creation-date lower bound
    (``event_before_claim_window``): any DATED vote whose event precedes
    ``claim_created_at`` is demoted, on every archetype (widened from
    ``scheduled``-only after the 2026-08-16 audit — see the inline comment).

    Every individual check is fail-open on absent metadata (no deadline → no
    deadline comparison), but the date requirement itself is fail-closed: an
    occurrence vote with no date never counts. Demoted votes keep their stance
    (the row still moves the pooled mean as ordinary evidence).
    """
    event = _parse_date(settlement_event_date)
    deadline = _parse_date(claim_deadline)
    published = _parse_date(published_date)
    ref = _parse_date(today) or datetime.now().date()

    occurrence_sign_positive = claim_direction != "survival"
    is_occurrence_vote = (stance >= 0) == occurrence_sign_positive

    if is_occurrence_vote:
        if event is None:
            return "missing_event_date"
        if deadline is not None and event > deadline:
            return "event_after_deadline"
    else:
        window_closed = deadline is not None and deadline <= ref
        if event is None:
            if window_closed:
                if (
                    published is not None
                    and deadline is not None
                    and published > deadline + timedelta(days=post_deadline_grace_days)
                ):
                    # An undated "nothing happened" vote from an article published
                    # long after the window closed is more likely reporting a LATER,
                    # different-timeframe occurrence of a recurring event — misread
                    # as silence on the closed window — than genuine retrospective
                    # silence (the 2026-07-19 "US bombs Iran 2025" class: mid-2026
                    # articles about active 2026 strikes, extracted as an undated NO
                    # for the closed 2025 window). The extractor prompt already
                    # forbids cross-timeframe extraction (retro#295); this is the
                    # aggregation-time backstop for rows that slip through it.
                    return "stale_undated_foreclosure"
                return None  # window closed — absence of the event is the anchor
            return "undated_foreclosure"
        if deadline is not None and event > deadline:
            if not window_closed:
                # A foreclosure dated after a still-open window forecloses
                # nothing in it.
                return "event_after_deadline"
            if event > deadline + timedelta(days=post_deadline_grace_days):
                # Dated anchor far past the closed window — the repeatable-event
                # non-sequitur ("it is happening NOW"), not evidence of
                # in-window absence. Undated expiry votes (event None above)
                # remain the honest way to settle NO on a closed window.
                return "post_window_occurrence"
            # Within grace: the flipped late arrival — the occurrence itself
            # proves the event missed the window.
    # Both directions, EVERY archetype: a dated fact from before this claim
    # existed can neither settle nor foreclose it. Originally scoped to
    # ``scheduled`` claims (2021 "Bennett formed the government" rows voting
    # on 2026 claims), on the theory that a threshold may legitimately be
    # crossed before its claim is created (models.py records that rationale
    # as historical). The 2026-08-16 pool audit showed the un-scoped
    # archetypes leak the identical failure: the survival-class
    # "Putin not president" claim pinned at 57% by two articles about the
    # 2024 election (events 2024-03-17/21), a 2022 maritime-deal story
    # re-pinning the 2026 Lebanon-agreement claim at 97%, and a 2022
    # swearing-in article voting on the Netanyahu-2026 claim. Ruling
    # (2026-08-16): a claim created mid-window reads future-facing — a
    # pre-creation crossing may inform the pooled mean (demoted rows still
    # vote as ordinary evidence) but must not settle. Strict ``<`` at date
    # granularity keeps creation-day events valid (the Brent $100 pin,
    # event on its claim's creation day, survives). Fail-open when
    # ``claim_created_at`` is absent or unparseable. The undated-foreclosure
    # branches above return earlier and are deliberately out of scope — they
    # carry no event date to bound.
    created = _parse_date(claim_created_at)
    if created is not None and event < created:
        return "event_before_claim_window"
    if published is not None and event > published:
        return "event_after_article"
    return None


def evidence_window_outside(
    n: int,
    settlement_event_dates: Optional[Sequence[Optional[str]]],
    published_dates: Optional[Sequence[Optional[str]]],
    claim_created_at: Optional[str],
    claim_deadline: Optional[str],
    claim_archetype: Optional[str],
    *,
    lookback_days: int,
) -> tuple:
    """Which rows fall outside the claim's evidence window
    ``[claim_created_at − lookback_days, claim_deadline]`` — as
    ``((index, reason), …)``, empty when every row is inside.

    Shadow instrumentation for retro#545 slice (iii), per the 2026-08-19
    Gate-0 decision (Daatan/docs decisions.md): nothing here excludes or
    demotes anything — the caller logs the result so the movement of
    bounding the window can be measured before it is enforced (the F4/F20
    pattern). The lookback keeps legitimate precursor/trend coverage that
    makes a young forecast estimable; rows before it are the adjacent-event
    class — an earlier, similar incident counted as evidence for the
    forecasted one.

    Scoped to non-``scheduled`` archetypes: the decision bounds the window
    exactly where today's is ``(−∞, deadline]``, and ``scheduled`` claims
    already consult ``claim_created_at`` in :func:`settlement_vote_validity`
    under their own historical rationale (models.py records it).

    A row's date is its ``settlement_event_date`` when parseable, else its
    ``published_date``; a row with neither is skipped (fail-open on absent
    metadata, matching every other check in this module — an unboundable row
    is not evidence *against* the window). Reasons: ``before_window`` (date
    precedes ``created − lookback``) and ``after_deadline`` (date past the
    deadline — expected ≈0 in the shadow numbers if the upper edge is as
    bound as believed; a non-zero count is itself a finding). Negative
    ``lookback_days`` disables the check entirely (the config kill switch).
    """
    if lookback_days < 0 or claim_archetype == "scheduled":
        return ()
    created = _parse_date(claim_created_at)
    if created is None:
        return ()
    deadline = _parse_date(claim_deadline)
    window_start = created - timedelta(days=lookback_days)
    outside: list[tuple[int, str]] = []
    for i in range(n):
        date = _parse_date(settlement_event_dates[i]) if settlement_event_dates else None
        if date is None:
            date = _parse_date(published_dates[i]) if published_dates else None
        if date is None:
            continue
        if date < window_start:
            outside.append((i, "before_window"))
        elif deadline is not None and date > deadline:
            outside.append((i, "after_deadline"))
    return tuple(outside)


def evidence_class_weight(
    evidence_class: Optional[str],
    certainty: float,
    *,
    weights: dict[str, float],
    default: float = 0.6,
    unclassified_cap: float = 0.25,
) -> float:
    """Per-claim weight component for the cross-article ``weight`` term (S2
    cutover, retro docs/ORACLE_VARIABLES.md §5).

    Classified evidence (``evidence_class`` set by the extractor) is weighted by
    its evidence type via ``weights`` — one lookup table replacing
    certainty-as-weight, the 0.9 certainty floor :func:`resolve_stance_certainty`
    applied on a cited quantitative estimate, and the old standalone ×4
    quantitative-anchor multiplier. A single named-model/poll/market baseline
    (``cited_probability``) is materially stronger evidence than qualitative
    "favorite"/"strong candidate" framing and must not be diluted by volume when
    several such qualitative articles are pooled alongside it — the France 2026
    World Cup regression (a 75% pooled estimate against a cited Opta baseline of
    18.83%) is exactly this failure; see ``weights["cited_probability"]``.

    Unclassified evidence (``evidence_class`` is ``None`` — the extractor omitted
    it) falls back to the claim's own ``certainty``, so partial classification
    coverage doesn't regress weighting quality for claims the classifier skipped
    — but **capped at** ``unclassified_cap`` (F10, design rule R3: missing data
    never increases influence). Certainty and the class table are two
    incommensurable scales sharing one slot: uncapped, a confident unlabelled
    claim resolved to 0.95 and out-weighed an identically confident claim the
    classifier *did* label ``reporting`` (0.6) — silence about the evidence type
    bought more influence than any answer would have. With the cap at the
    weakest class's weight, an unlabelled claim can tie the weakest classified
    one and never beat it, while a hedged unlabelled claim still resolves below
    that on its own certainty (the conservative direction is preserved, not
    flattened).
    """
    if evidence_class is None:
        return min(certainty, unclassified_cap)
    return weights.get(evidence_class, default)


def effective_sample_size(weights: Sequence[float]) -> float:
    """Kish's effective sample size, ``(Σ w)² / Σ w²``.

    Equal weights give exactly ``n``; a pool one row dominates gives ``1``.
    Mirrors :func:`pool_sources`' zero-total fallback (flat weights ⇒ ``n``) so
    the two can never disagree about how many sources a pool really has.

    A row count is not a sample size when the rows carry unequal weight (F16,
    retro#365). Measured over the 118 live pools on 2026-08-02 the median
    ``n_eff / n`` is 0.50 and 79.7% of pools sit below 0.8 — driven by recency
    decay across a weeks-long pool, not by near-zero weights.
    """
    n = len(weights)
    if n == 0:
        return 0.0
    total_w = sum(weights)
    if total_w <= 0:
        return float(n)
    sum_w2 = sum(w * w for w in weights)
    if sum_w2 <= 0:
        return float(n)
    return clamp((total_w * total_w) / sum_w2, 1.0, float(n))


def capped_weight_count(weights: Sequence[float], cap: float) -> float:
    """Capped-weight count, ``Σ min(wᵢ, cap) / cap`` (retro#382).

    How many rows' worth of evidence the pool carries if no single row may
    claim more than ``cap`` of it. Kish's ``n_eff`` is exactly the row count
    for equal weights, so a pool of N identical low-mass rows — the funnel's
    76× fan-out shape — reads as N full samples no matter how little mass each
    carries (matrix case C15). This statistic charges those rows for their
    mass: fifty rows at w=0.02 count as one.

    Not a sample size on its own — it is unbounded below 1 and overcounts a
    pool one heavy row dominates (the D1 objection recorded in retro#382, ~22%
    too narrow). Callers must take ``min(effective_sample_size(w), k)``: each
    statistic overcounts in the failure mode the other catches, and the min is
    conservative in both.

    ``cap`` ≤ 0 is a caller error; guarded at the call site (the cap tracks
    ``decisiveness_floor``, whose kill switch is 0).
    """
    if cap <= 0:
        raise ValueError("capped_weight_count requires cap > 0")
    return sum(min(w, cap) for w in weights) / cap


def pool_sources(
    stances: Sequence[float],
    weights: Sequence[float],
    *,
    clamp_eps: float = 0.01,
) -> tuple[float, float, float, float]:
    """Logit-pool source stances into ``(mean, std, ci_low, ci_high)``.

    Each stance is converted to a probability, clamped to ``[eps, 1-eps]`` (so the
    log-odds are finite), pooled in log-odds space (weighted), then converted back
    to the stance scale. Spread / 95% CI are computed in probability space (the
    weighted std of the per-source probabilities) and converted back to stance.

    All four returned values are on the stance scale [-1, 1], matching
    :class:`forecast_api.models.ForecastResponse`.

    The standard error divides by Kish's **effective** sample size,
    :func:`effective_sample_size` — exactly ``n`` for equal weights, exactly
    ``1`` for a single source or a pool one row dominates (F16, retro#365).

    Note this function reports *observed* dispersion, so a unanimous pool still
    returns a zero-width interval. The published minimum width is policy and
    lives in :func:`widen_ci_for_unresolved_dispersion`, which
    :func:`aggregate_pool` always applies.
    """
    n = len(stances)
    if n == 0:
        raise ValueError("pool_sources requires at least one source")

    probs = [clamp(stance_to_prob(s), clamp_eps, 1.0 - clamp_eps) for s in stances]
    w = list(weights)
    total_w = sum(w)
    if total_w <= 0:
        w = [1.0] * n
        total_w = float(n)

    pooled_logit = sum(wi * logit(p) for p, wi in zip(probs, w)) / total_w
    pooled_p = sigmoid(pooled_logit)

    var_p = sum(wi * (p - pooled_p) ** 2 for p, wi in zip(probs, w)) / total_w
    std_p = math.sqrt(var_p)
    # The old divisor was the raw row count, with an `if n > 1 else std_p`
    # special case. n_eff subsumes both exactly: it is 1.0 for a single source,
    # so sqrt(n_eff) is a no-op there.
    sem_p = std_p / math.sqrt(effective_sample_size(w))
    ci_low_p = clamp(pooled_p - _Z95 * sem_p, clamp_eps, 1.0 - clamp_eps)
    ci_high_p = clamp(pooled_p + _Z95 * sem_p, clamp_eps, 1.0 - clamp_eps)

    # stance = 2·p − 1 is linear, so a probability-scale std maps to 2× on the
    # stance scale.
    mean = prob_to_stance(pooled_p)
    std = 2.0 * std_p
    ci_low = prob_to_stance(ci_low_p)
    ci_high = prob_to_stance(ci_high_p)
    return mean, std, ci_low, ci_high


def leave_one_source_out_sensitivity(
    stances: Sequence[float],
    weights: Sequence[float],
    source_ids: Optional[Sequence[str]],
    *,
    clamp_eps: float,
) -> tuple[Optional[float], Optional[str]]:
    """How far the pooled needle would move without its most influential
    source (retro#783, source-dependence Rule 4, umbrella #779).

    For each distinct `source_id` carrying positive weight, re-pools with
    that group's weight zeroed and compares the resulting mean against the
    full pool's mean. `max_swing` is the largest such `|Δmean|`;
    `dominant_source` is the `source_id` responsible for it. Reporting only —
    this never changes a weight or the published mean, same
    compute-but-don't-use contract as `age_adjusted_mass`/`hazard_shadow_mean`.
    Rules 1-3 (#780/#781/#782) change how weights are formed; this is their
    acceptance test, answering "did that make the needle less dependent on
    any one outlet" without needing an outcome backtest.

    `(None, None)` when there is nothing to compare: `source_ids` is absent
    or mismatched in length, or fewer than two distinct sources carry
    positive weight. A single-source pool is deliberately left unmeasured
    rather than reported as zero swing — zeroing the only source's weight
    just makes `pool_sources` fall back to flat weighting on that same lone
    row (its zero-total guard), which reproduces the original mean and would
    silently under-report the exact case (total dependence on one outlet)
    this function exists to flag.
    """
    if not source_ids or len(source_ids) != len(stances):
        return None, None
    by_source: dict[str, list[int]] = {}
    for i, (sid, w) in enumerate(zip(source_ids, weights)):
        if sid and w > 0:
            by_source.setdefault(sid, []).append(i)
    if len(by_source) < 2:
        return None, None
    full_mean, _, _, _ = pool_sources(stances, weights, clamp_eps=clamp_eps)
    max_swing = 0.0
    dominant_source: Optional[str] = None
    for sid, indices in by_source.items():
        excluded = frozenset(indices)
        without = [0.0 if i in excluded else w for i, w in enumerate(weights)]
        mean_without, _, _, _ = pool_sources(stances, without, clamp_eps=clamp_eps)
        swing = abs(full_mean - mean_without)
        if swing > max_swing:
            max_swing = swing
            dominant_source = sid
    return max_swing, dominant_source


def widen_ci_for_thin_evidence(
    mean: float,
    ci_low: float,
    ci_high: float,
    std: float,
    *,
    deficit: float,
    max_inflation: float,
    clamp_eps: float,
) -> tuple[float, float, float]:
    """Widen a pooled CI to reflect *thin* evidence.

    :func:`pool_sources` derives its interval from how much the sources *disagree*
    and how many there are — not from how *much* evidence backs them. So a handful
    of hedged articles that happen to agree get a deceptively tight CI. Given a
    ``deficit`` ∈ [0, 1] (how far the certainty-weighted evidence mass falls below
    the decisiveness floor, 1 = no evidence) we add up to ``max_inflation`` of
    probability-space half-width symmetrically around the mean, so a thin on-topic
    pool self-reports as a low-confidence estimate with a wide band.

    Returns ``(ci_low, ci_high, std)`` on the stance scale [-1, 1]; a no-op when
    ``deficit`` or ``max_inflation`` is ≤ 0.
    """
    if deficit <= 0.0 or max_inflation <= 0.0:
        return ci_low, ci_high, std
    extra_p = clamp(deficit, 0.0, 1.0) * max_inflation
    p = stance_to_prob(mean)
    # F16(c): one endpoint convention for the module. ``[0.0, 1.0]`` was a type
    # constraint standing where a policy bound belongs — it made the widening
    # term, whose whole purpose is to express LESS confidence, the only path by
    # which the Oracul could publish "0%–100%": endpoints its own clamp declares
    # unreachable. pool_sources cannot relax to match; its clamp is logit()'s
    # domain requirement.
    lo_p = clamp(min(stance_to_prob(ci_low), p) - extra_p, clamp_eps, 1.0 - clamp_eps)
    hi_p = clamp(max(stance_to_prob(ci_high), p) + extra_p, clamp_eps, 1.0 - clamp_eps)
    # std is secondary (the CI is what callers display); bump it monotonically so
    # it can't claim more precision than the widened band.
    new_std = max(std, 2.0 * extra_p)
    return prob_to_stance(lo_p), prob_to_stance(hi_p), new_std


def widen_ci_for_unresolved_dispersion(
    mean: float,
    ci_low: float,
    ci_high: float,
    std: float,
    *,
    min_dispersion: float,
    n_eff: float,
    clamp_eps: float,
) -> tuple[float, float, float]:
    """Enforce a minimum published interval width (F16, retro#365).

    :func:`pool_sources` measures between-source *disagreement*. When there is
    none — a unanimous pool, or a pool of one — the measurement is exactly zero
    and the 95% band collapses onto the point estimate: maximum confidence from
    one article, with no gate in the way, because a single source that clears
    ``decisiveness_floor`` on its own never reaches
    :func:`widen_ci_for_thin_evidence`. Zero observed disagreement is a property
    of the sample, not of the world.

    So the band is floored as if the sources had scattered with a standard
    deviation of ``min_dispersion``, run through the same ``z / √n_eff``
    shrinkage :func:`pool_sources` applies. It therefore *decays with
    corroboration*: unanimity among twenty effective sources still buys
    precision, unanimity among one buys none. Because both the observed and the
    floored half-width divide by the same ``√n_eff``, the floor binds exactly
    when ``std_p < min_dispersion`` — a condition on dispersion alone,
    independent of pool size.

    Keyed on multiplicity, not mass, and that is deliberate: in prod the two
    populations are *anti*-correlated. Single-article pools already carry the
    widest median interval of any bucket (56pp) because thin-evidence widening
    dominates them; the zero-width cases are precisely the subset strong enough
    to escape it. A mass-keyed floor would fire on the pools that are already
    wide and miss the ones that are not. (The *divisor* is the exception:
    :func:`aggregate_pool` passes ``min(n_eff, capped_weight_count)`` so that
    equal-weight row volume cannot shrink the floor on multiplicity alone —
    retro#382, matrix case C15. The firing condition stays dispersion-only.)

    A floor, not an addition: ``min``/``max`` against whatever the band already
    is, so a pool with real dispersion — or one already widened for thin
    evidence — comes back untouched. Adding instead would charge a thin *and*
    unanimous pool twice for one deficiency.

    Returns ``(ci_low, ci_high, std)`` on the stance scale; a no-op when
    ``min_dispersion`` ≤ 0 (the kill switch).
    """
    if min_dispersion <= 0.0:
        return ci_low, ci_high, std
    half_p = _Z95 * min_dispersion / math.sqrt(max(n_eff, 1.0))
    p = stance_to_prob(mean)
    lo_p = clamp(min(stance_to_prob(ci_low), p - half_p), clamp_eps, 1.0 - clamp_eps)
    hi_p = clamp(max(stance_to_prob(ci_high), p + half_p), clamp_eps, 1.0 - clamp_eps)
    # std is a dispersion and does not shrink with count; only the standard
    # error does. So it is floored at min_dispersion itself, not at half_p.
    return prob_to_stance(lo_p), prob_to_stance(hi_p), max(std, 2.0 * min_dispersion)


class PoolAggregateResult(NamedTuple):
    """Result of :func:`aggregate_pool` pooling a set of already-weighted
    per-source signals into a final estimate.

    ``insufficient_reason`` is ``None`` on a usable result. When set
    (``"all_articles_off_topic"``, ``"no_usable_weight"`` or
    ``"no_decisive_signal"``), ``mean``/``std``/``ci_low``/``ci_high``/
    ``settled`` are not computed (pooling was skipped entirely, matching the
    live pipeline's early-return) and carry placeholder zeros — callers must
    check ``insufficient_reason`` first, the same way the live pipeline checks
    it before touching those fields.

    A pool that would abstain but carries a valid settlement pin is **not** one
    of those results: per §6.2's publish-time precedence the pin outranks
    abstention, so ``insufficient_reason`` is ``None``, ``settled`` is True and
    the fields carry the pin (retro#396). ``thin_evidence`` and
    ``evidence_mass`` still describe the pool the pin overrode, so a caller
    logging them sees the abstention that was outranked.

    ``n_eff`` and ``age_adjusted_mass`` are reporting-only additions
    (retro#458 Phase 2): nothing in this module or its callers reads them back
    into the pooled estimate, they exist so a caller can report on the pool's
    shape without re-deriving it. Both are computed on every branch, including
    abstained/off-topic results, mirroring ``evidence_mass``/``valve_mass``.
    """
    mean: float
    std: float
    ci_low: float
    ci_high: float
    settled: bool
    n: int
    # Kish's effective sample size of the voting `weights` (retro#458 Phase 2):
    # exactly `n` for equal weights, shrinking toward 1 as one row dominates.
    # See effective_sample_size() — this is that exact call's result, computed
    # once and reused for the CI floor's divisor below so the two can never
    # disagree about how many sources a pool really has.
    n_eff: float
    evidence_mass: float
    thin_evidence: bool
    # The mass the VALVES actually read (retro#397): recency-weighted and
    # UN-floored, where ``evidence_mass`` is the floored voting mass. Equal to
    # ``evidence_mass`` when the caller supplies no ``valve_weights``. Both are
    # kept because they answer different questions — "how much did each row get
    # to say" vs "do we still know anything" — and collapsing them is exactly
    # the defect §6.1 records.
    valve_mass: float
    # Reporting-only twin of `evidence_mass` with time decay switched off
    # (retro#458 Phase 2): `credibility * evidence_weight * relevance_weight**2`,
    # no `recency_weight` factor. Answers "how much would this pool weigh if
    # nothing had aged" — a caller-visible signal of how much of the pool's
    # current mass is a function of elapsed time rather than the evidence
    # itself. Equal to `evidence_mass` when the caller supplies no
    # `age_adjusted_weights`, same fallback convention as `valve_mass`.
    age_adjusted_mass: float
    insufficient_reason: Optional[str]
    # Settlement diagnostics for callers that want to log the outcome without
    # re-deriving settled_directions themselves. settlement_suppressed is True
    # when a would-be pin was blocked — by the temporal direction guard on the
    # legacy path (suppression_reason="settlement_direction"), by conflicting
    # valid votes on the revalidation path ("settlement_conflict"), or by the
    # winning direction's votes not clearing settlement_quality_floor despite
    # clearing settlement_min_sources ("settlement_quality_floor");
    # settled/settled_sources still reflect the *applied* outcome, i.e. no pin.
    settled_sources: int
    settlement_suppressed: bool
    suppression_reason: Optional[str] = None
    # Revalidation path only: (source index, reason) per settlement vote that
    # was NOT counted (settlement_vote_validity) — the row still voted as
    # ordinary evidence. Callers log these; aggregation stays log-free.
    settlement_demotions: tuple = ()
    # Source indices of the votes that actually carried the pin: settled, not
    # demoted, pointing the winning way. Empty when nothing pinned. Exposed so a
    # caller can name the evidence a pin rests on without re-deriving the
    # validity rules (retro#388's match gate reads exactly these rows) —
    # aggregation itself neither logs nor judges them.
    settlement_vote_indices: tuple = ()
    # Gate 0 (retro#545 slice iii): (source index, reason) per row dated
    # outside the claim's evidence window — see evidence_window_outside().
    # Enforced (2026-08-26): every listed row's weight is already zeroed in
    # the pooled estimate this result carries. Exposed so callers can still
    # log which rows were dropped and why, same contract as
    # settlement_demotions. Empty when the check is disabled or nothing
    # falls outside.
    evidence_window_outside_rows: tuple = ()
    # Shadow instrumentation only (retro#356): the pooled mean re-drifted toward
    # the resolved base rate for a `diffuse` by-deadline claim whose window has
    # elapsed with no occurrence evidence — see shadow_hazard_mean(). None when
    # the hazard does not apply (feature off, wrong archetype, occurrence
    # already on record, or an unusable window), which is "no shadow opinion",
    # NOT "no decay". Nothing in this module or its callers reads it back into
    # the pooled estimate; same compute-but-don't-use contract as
    # age_adjusted_mass.
    hazard_shadow_mean: Optional[float] = None
    # Leave-one-source-out sensitivity (retro#783, source-dependence Rule 4,
    # umbrella #779) — see leave_one_source_out_sensitivity(). Unlike n_eff/
    # age_adjusted_mass, computed ONLY on the branch that actually calls
    # pool_sources: the abstained/off-topic branches return before any mean
    # exists to be sensitive about, and the settlement-pin branch replaces the
    # pooled mean with a categorical override that "swing" does not describe.
    # Measures the estimation-lane needle specifically — before, not after, any
    # settlement override this same result may still receive below (the
    # "estimation lane vs settlement lane" split retro#545's window-exclusion
    # gate also draws) — so a pool that both pools AND later pins still
    # reports how dependent its pre-pin needle was on one outlet.
    max_swing: Optional[float] = None
    dominant_source: Optional[str] = None
    # Unified burst collapse & concave excess-information diagnostics.
    # None when burst_collapse_enabled is False and diversity_extremize_eta == 0.0
    # so default responses keep exact compatibility with TestDiagnosticsStub.
    n_eff_event: Optional[float] = None
    echo_ratio: Optional[float] = None
    delta_i_eff: Optional[float] = None
    extremize_alpha: Optional[float] = None


# Layer C's weight, per relevance band (retro#394).
#
# The gatekeeper does not emit a graded score. Across 84,254 gate-passing judgments the
# value takes 13 discrete 0.1-grained values with **exactly zero mass in the open interval
# (0.60, 0.70)** — and none in 0.71-0.79 or 0.81-0.84 either:
#
#   1.00->112  0.90->291  0.85->5  0.80->2,374  0.70->5,859  0.60->6,760
#   0.50->28,557  0.40->29,234  0.30->9,736  0.20->267  0.10->414  0.05->104  0.00->541
#
# Those are the edge labels of the prompt's own bands. So ``relevance ** 2`` was arithmetic
# applied to a categorical label: in the live daatan pool 51.9% of voting rows sit at exactly
# 0.70 and 25.2% at 0.80, making the "how much does this article count" dial a three-position
# switch whose positions nobody chose — 0.49 and 0.64 are simply what squaring produces, a
# ratio of 1.31x between "just passed" and "clearly relevant".
#
# **These values are deliberately initialised to exactly ``band ** 2``, so this table is a
# no-op today.** That is the point: the numbers become one named place to tune, instead of
# being implicit in an exponent. Retuning them needs outcome data, and there is not enough
# yet — as of 2026-08-04 only 6 resolved BINARY forecasts have a usable evidence pool (see
# retro#393), which cannot carry a Brier comparison. Change them when that sample grows, and
# say why in the commit.
RELEVANCE_BAND_WEIGHTS: dict[float, float] = {
    0.00: 0.0000,
    0.05: 0.0025,
    0.10: 0.0100,
    0.20: 0.0400,
    0.30: 0.0900,
    0.40: 0.1600,
    0.50: 0.2500,
    0.60: 0.3600,
    0.70: 0.4900,
    0.80: 0.6400,
    0.85: 0.7225,
    0.90: 0.8100,
    1.00: 1.0000,
}


def relevance_weight(relevance: float) -> float:
    """Layer C's contribution for one article's relevance score.

    Falls back to ``relevance ** 2`` for any value not in {@link RELEVANCE_BAND_WEIGHTS} —
    the table covers every band the gatekeeper has ever emitted, but a model change (or a
    caller-supplied verdict from another judge) could produce an off-band value, and
    silently rounding it to a neighbouring band would be a quiet re-weighting. The fallback
    is also what keeps this function identical to the old expression everywhere.
    """
    return RELEVANCE_BAND_WEIGHTS.get(round(relevance, 2), relevance ** 2)


def cluster_downweight_factors(
    cluster_ids: Optional[Sequence[int]], exponent: float,
) -> Optional[list[float]]:
    """Per-row weight multipliers that discount correlated evidence (retro#355).

    A cluster of ``k`` rows echoing one development contributes ``k ** (1 -
    exponent)`` times a single row's weight instead of ``k``. At
    ``exponent = 0`` this is all-ones — the identity, and the shipped default —
    so the seam costs nothing until someone chooses to spend it. At ``0.5`` a
    cluster of 4 carries the weight of 2; at ``1.0`` a cluster carries exactly
    one row's worth however loudly it is repeated.

    Deliberately a smooth exponent rather than a hard cap: the honest amount of
    independence in k reports of one story is unknown and certainly not 0, so a
    cap at one row would overcorrect — twenty outlets independently confirming a
    development *is* worth more than one, just not twenty times more.

    Returns ``None`` when the discount cannot apply (no ids, or a no-op
    exponent), which callers treat as "leave the weights alone" rather than
    multiplying by ones.
    """
    if not cluster_ids or exponent <= 0.0:
        return None
    sizes: dict[int, int] = {}
    for cid in cluster_ids:
        sizes[cid] = sizes.get(cid, 0) + 1
    return [sizes[cid] ** -exponent for cid in cluster_ids]


def event_key_collapse_factors(
    event_ids: Optional[Sequence[int]], weights: Sequence[float], enabled: bool,
) -> Optional[list[float]]:
    """Per-row weight multipliers that collapse same-event echoes to one
    row's worth (retro#780, source-dependence Rule 1, umbrella #779).

    Rows sharing an ``event_key`` (retro#682's paraphrase-invariant ``(actor,
    target, day)`` triple, via :func:`clustering.cluster_by_event_key`) are
    scaled so the group's total weight equals its single most-weighted
    member's weight, instead of the sum of all of them — five outlets
    confirming one development stop reading as five independent facts and
    read as one, the strongest one. Every row in a group is scaled by the
    SAME factor, so the group's internal weighted-average stance is
    unchanged (uniform scaling cancels out of a weighted mean) — only the
    group's total contribution to the wider pool shrinks. That is
    mathematically identical to replacing the group with one collapsed row
    whose stance is the members' weighted mean and whose weight is their
    max, which is the exact mechanism `scripts/archive/measure_dependence_key_780.py`
    measured to produce the approved effect sizes (2026-09-02: 2.3% row
    collapse, up to 11.51pp needle move, 1/120 pools >= 5pp) — reproduced
    here as a per-row multiplier instead of a row-merge so every other
    consumer indexed by row (settlement voting, evidence-window logging,
    leave-one-source-out sensitivity) keeps seeing one row per source,
    unchanged.

    Event-key-only, deliberately: #780's original wording additionally
    required attribution or text-Jaccard corroboration before collapsing,
    but that combined bar barely fired (0.2% collapse, 2.38pp max move,
    0/120 pools) because `voice.attributed_to` fills only 2.7% of dominant
    claims today. Mark's 2026-09-03 decision ships the looser, stronger bar
    now rather than wait for attribution coverage to mature.

    A group whose total weight is zero (or negative) is left untouched
    (factor 1.0) rather than dividing by zero — those rows carry no
    influence to collapse.

    Returns ``None`` when ``enabled`` is falsy, ``event_ids`` is falsy, or
    the two sequences don't line up, which callers treat as "leave the
    weights alone" rather than multiplying by ones — same contract as
    `cluster_downweight_factors` and `harmonic_source_discount_factors`.
    """
    if not enabled or not event_ids:
        return None
    n = len(event_ids)
    if n == 0 or len(weights) != n:
        return None
    groups: dict[int, list[int]] = {}
    for i, eid in enumerate(event_ids):
        groups.setdefault(eid, []).append(i)
    factors = [1.0] * n
    for members in groups.values():
        if len(members) < 2:
            continue
        group_weights = [weights[i] for i in members]
        total = sum(group_weights)
        if total <= 0:
            continue
        factor = max(group_weights) / total
        for i in members:
            factors[i] = factor
    return factors


# ── Evidence mechanism classification & concave excess-info extremizing ──────

MECH_QUANT = 1
MECH_OBSERVED_FACT = 2
MECH_OFFICIAL_VOICE = 3
MECH_REPORTING = 4

_SECONDARY_MEDIA_PHRASES = (
    "amid reports",
    "according to reports",
    "media reports",
    "reports say",
    "לפי פרסומים",
    "על פי פרסומים",
    "בעקבות פרסומים",
    "לפי דיווחים",
)


def _claim_attr(obj: Any, name: str) -> Any:
    v = getattr(obj, name, None)
    if v is None and isinstance(obj, dict):
        v = obj.get(name)
    return v


def _dominant_claim_for_mech(claims_detail: Optional[Sequence[Any]]) -> Optional[Any]:
    if not claims_detail:
        return None
    best = None
    best_rank = None
    for i, c in enumerate(claims_detail):
        try:
            strength = float(_claim_attr(c, "claim_strength") or 0.0)
        except (TypeError, ValueError):
            strength = 0.0
        rank = (-strength, i)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = c
    return best


def _date_in_claim_window(
    associated_date: Optional[str],
    claim_created_at: Optional[str],
    claim_deadline: Optional[str],
    lookback_days: int = 30,
) -> bool:
    """Return False only when an explicit associated date sits outside [created - lookback, deadline]."""
    d = _parse_date(associated_date)
    if d is None:
        return True
    created = _parse_date(claim_created_at)
    if created is not None and d < created - timedelta(days=lookback_days):
        return False
    deadline = _parse_date(claim_deadline)
    if deadline is not None and d > deadline:
        return False
    return True


def classify_evidence_mechanism(
    claims_detail: Optional[Sequence[Any]],
    *,
    evidence_class: Optional[str] = None,
    verified: Optional[bool] = None,
    is_occurrence: Optional[bool] = None,
    claim_created_at: Optional[str] = None,
    claim_deadline: Optional[str] = None,
    lookback_days: int = 30,
) -> Optional[int]:
    """Deterministically classify a row into {1: QUANT, 2: OBSERVED_FACT, 3: OFFICIAL_VOICE, 4: REPORTING}
    or ``None`` for pure opinion (excluded from corroborating set S_ev).

    Reads directly from ``claims_detail`` (never from article-level ``SourceSignal.voice``,
    which ``reduce_article`` nulls whenever ``fact_signal is None``).
    """
    if claims_detail:
        classes = [_claim_attr(c, "evidence_class") for c in claims_detail]
        if classes and all(ec == "opinion" for ec in classes):
            return None

    dom = _dominant_claim_for_mech(claims_detail)
    ev_class = (_claim_attr(dom, "evidence_class") if dom is not None else None) or evidence_class
    if ev_class == "opinion":
        return None

    voice = _claim_attr(dom, "voice") if dom is not None else None
    voice_kind = _claim_attr(voice, "kind") if voice is not None else None
    dom_verified = _claim_attr(dom, "verified") if dom is not None else None
    eff_verified = dom_verified if dom_verified is not None else verified
    dom_occ = _claim_attr(dom, "is_occurrence") if dom is not None else None
    eff_occ = dom_occ if dom_occ is not None else is_occurrence
    absent_reason = _claim_attr(dom, "fact_signal_absent_reason") if dom is not None else None
    facet = _claim_attr(dom, "facet") if dom is not None else None
    quote = str(_claim_attr(dom, "quote") or "").lower() if dom is not None else ""

    quantity = _claim_attr(dom, "quantity") if dom is not None else None
    assoc_date = (
        (_claim_attr(quantity, "as_of") if quantity is not None else None)
        or (_claim_attr(dom, "event_date") if dom is not None else None)
    )
    in_window = _date_in_claim_window(assoc_date, claim_created_at, claim_deadline, lookback_days=lookback_days)
    is_opinion_precursor = eff_occ is False and absent_reason == "opinion"

    if ev_class in ("cited_probability", "cited_share") and in_window and not is_opinion_precursor:
        return MECH_QUANT

    if (
        ev_class == "reported_fact"
        and eff_verified is not False
        and voice_kind != "quoted_person"
        and in_window
        and not is_opinion_precursor
    ):
        return MECH_OBSERVED_FACT

    has_secondary_media_ref = any(phrase in quote for phrase in _SECONDARY_MEDIA_PHRASES)
    if (
        (voice_kind in ("institution", "quoted_person") or facet in ("announcement", "denial"))
        and not has_secondary_media_ref
    ):
        return MECH_OFFICIAL_VOICE

    return MECH_REPORTING


class ExcessCorroborationResult(NamedTuple):
    """Output of anchored concave excess-information corroboration (Delta I_eff)."""

    delta_i_eff: float
    alpha: float
    c_agree: float
    g_mass: float
    n_ev_clusters: int
    bucket_masses: tuple[float, float, float, float]


def compute_excess_corroboration(
    stances: Sequence[float],
    post_collapse_weights: Sequence[float],
    cluster_ids: Sequence[int],
    mechanism_categories: Sequence[Optional[int]],
    *,
    eta: float,
    scale_s0: float = 1.0,
    alpha_max: float = 2.2,
    mass_floor: float = 0.5,
    clamp_eps: float = 0.01,
) -> ExcessCorroborationResult:
    """Compute anchored concave excess corroborative information Delta I_eff and extremizing factor alpha.

    Groups rows by post-collapse ``cluster_ids`` so each collapsed cluster B_g contributes
    its total post-collapse weight W_{B_g} (== max_{i in B_g} w_i^raw) and weighted mean logit l_{B_g}.
    Pure opinion clusters (category is None) participate in C_agree's denominator / mean
    but are strictly excluded from the corroborating set S_ev.

    Invariants guaranteed mathematically:
      - |S_ev| <= 1 => Delta I_eff == 0.0 => alpha == 1.0.
      - Removing the heaviest anchor cluster g* before summing M_k^{corr} guarantees
        strict monotonicity whenever ANY independent positive corroborating cluster is added.
      - Common scale s_0 > 0 respects evidence-class weight while ln(1 + M_k^{corr}/s_0)
        saturates within any single mechanism bucket.
    """
    n = len(stances)
    if n == 0 or len(post_collapse_weights) != n or len(cluster_ids) != n:
        return ExcessCorroborationResult(0.0, 1.0, 0.0, 0.0, 0, (0.0, 0.0, 0.0, 0.0))

    groups: dict[int, list[int]] = {}
    for i, cid in enumerate(cluster_ids):
        groups.setdefault(cid, []).append(i)

    # Build per-cluster summaries: (weight, weighted_logit, category)
    cluster_summaries: list[tuple[float, float, Optional[int]]] = []
    for members in groups.values():
        w_sum = sum(post_collapse_weights[i] for i in members)
        if w_sum <= 0.0:
            continue
        l_num = 0.0
        for i in members:
            p = clamp(stance_to_prob(stances[i]), clamp_eps, 1.0 - clamp_eps)
            l_num += post_collapse_weights[i] * logit(p)
        l_mean = l_num / w_sum

        # Cluster category: heaviest member's non-None category (ties broken by smallest category id).
        best_cat: Optional[int] = None
        best_rank: Optional[tuple[float, int]] = None
        for i in members:
            cat = mechanism_categories[i] if i < len(mechanism_categories) else None
            if cat is None:
                continue
            rank = (-post_collapse_weights[i], cat)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_cat = cat
        cluster_summaries.append((w_sum, l_mean, best_cat))

    total_w = sum(w for w, _, _ in cluster_summaries)
    if total_w <= 0.0:
        return ExcessCorroborationResult(0.0, 1.0, 0.0, 0.0, 0, (0.0, 0.0, 0.0, 0.0))

    signed_sum = sum(
        w * (1.0 if l_val > 0.0 else -1.0 if l_val < 0.0 else 0.0)
        for w, l_val, _ in cluster_summaries
    )
    c_agree = (abs(signed_sum) / total_w) ** 2

    s_ev = [(w, cat) for w, _, cat in cluster_summaries if cat is not None and w > 0.0]
    ev_mass = sum(w for w, _ in s_ev)
    g_mass = min(1.0, ev_mass / mass_floor) if mass_floor > 0.0 else 1.0

    if len(s_ev) <= 1 or scale_s0 <= 0.0:
        return ExcessCorroborationResult(0.0, 1.0, c_agree, g_mass, len(s_ev), (0.0, 0.0, 0.0, 0.0))

    # Anchor g* = argmax (W_{B_g}, -m(B_g)): heaviest weight, tie-break smallest category index.
    anchor_idx = min(range(len(s_ev)), key=lambda idx: (-s_ev[idx][0], s_ev[idx][1]))
    buckets = [0.0, 0.0, 0.0, 0.0]
    for idx, (w, cat) in enumerate(s_ev):
        if idx == anchor_idx:
            continue
        if 1 <= cat <= 4:
            buckets[cat - 1] += w

    delta_i_eff = sum(math.log1p(m_k / scale_s0) for m_k in buckets)
    raw_alpha = 1.0 + max(0.0, eta) * delta_i_eff * c_agree * g_mass
    alpha = min(max(1.0, alpha_max), raw_alpha)
    return ExcessCorroborationResult(
        delta_i_eff=delta_i_eff,
        alpha=alpha,
        c_agree=c_agree,
        g_mass=g_mass,
        n_ev_clusters=len(s_ev),
        bucket_masses=(buckets[0], buckets[1], buckets[2], buckets[3]),
    )


def extremize_pooled_estimate(
    mean: float,
    ci_low: float,
    ci_high: float,
    std: float,
    *,
    alpha: float,
    clamp_eps: float = 0.01,
) -> tuple[float, float, float, float]:
    """Scale pooled log-odds by alpha >= 1.0 (bit-identical no-op when alpha <= 1.0)."""
    if alpha <= 1.0:
        return mean, ci_low, ci_high, std

    p_mean = clamp(stance_to_prob(mean), clamp_eps, 1.0 - clamp_eps)
    l_mean = logit(p_mean)
    l_star = alpha * l_mean
    p_star = clamp(sigmoid(l_star), clamp_eps, 1.0 - clamp_eps)
    mean_star = prob_to_stance(p_star)

    # Shift CI in logit space by (l_star - l_mean) so CI stays centered on mean_star
    # and never inverts across [clamp_eps, 1 - clamp_eps].
    delta_l = l_star - l_mean
    p_lo = clamp(stance_to_prob(ci_low), clamp_eps, 1.0 - clamp_eps)
    p_hi = clamp(stance_to_prob(ci_high), clamp_eps, 1.0 - clamp_eps)
    lo_star = prob_to_stance(clamp(sigmoid(logit(p_lo) + delta_l), clamp_eps, 1.0 - clamp_eps))
    hi_star = prob_to_stance(clamp(sigmoid(logit(p_hi) + delta_l), clamp_eps, 1.0 - clamp_eps))
    lo_star = min(lo_star, mean_star)
    hi_star = max(hi_star, mean_star)
    return mean_star, lo_star, hi_star, std


def compute_event_diagnostics(
    cluster_ids: Sequence[int],
    pre_collapse_weights: Sequence[float],
    post_collapse_weights: Sequence[float],
) -> tuple[float, float]:
    """Compute (n_eff_event, echo_ratio) from pre- and post-collapse weights."""
    pre_total = sum(w for w in pre_collapse_weights if w > 0.0)
    post_total = sum(w for w in post_collapse_weights if w > 0.0)
    if pre_total <= 0.0 or post_total <= 0.0:
        return 0.0, 0.0

    cluster_weights: dict[int, float] = {}
    for cid, w in zip(cluster_ids, post_collapse_weights):
        if w > 0.0:
            cluster_weights[cid] = cluster_weights.get(cid, 0.0) + w
    n_eff_event = effective_sample_size(list(cluster_weights.values()))
    echo_ratio = clamp(1.0 - (post_total / pre_total), 0.0, 1.0)
    return n_eff_event, echo_ratio


def harmonic_source_discount_factors(
    source_ids: Optional[Sequence[str]],
    published_dates: Optional[Sequence[Optional[str]]],
    enabled: bool,
) -> Optional[list[float]]:
    """Per-row weight multipliers bounding one outlet's influence by volume
    (retro#781, source-dependence Rule 2, umbrella #779).

    Within one `source_id` group, order rows by recency (most recent first;
    undated rows sort last, keeping their original relative order) and
    multiply the i-th row's (1-indexed) weight by `1/i`: the first row is
    full weight, the second half, the third a third. A group's total then
    grows like the harmonic number H_k (log) instead of linearly with k — 10
    rows from one outlet contribute ~2.9 rows' worth, 100 contribute ~5.2 —
    so a prolific outlet is still heard but cannot dominate by volume alone.
    Composes with rule 1 (retro#780, echo collapsing): once near-identical
    rows from one outlet collapse to one, what survives here is already
    genuinely distinct coverage, and this is the diminishing-returns shape on
    top of that.

    Unlike `cap_source_mass` (retro#458), this needs no tuned threshold — the
    `1/i` shape is a property (bounded, monotonically diminishing), not a
    value to backtest — so it ships gated only by `enabled`, no magnitude
    knob.

    A row with no `source_id` is its own singleton group (weight untouched),
    matching `cap_source_mass`'s convention for the same case.

    Returns `None` when `source_ids is None` or `enabled` is falsy, which
    callers treat as "leave the weights alone" rather than multiplying by
    ones.
    """
    if not enabled or source_ids is None:
        return None
    n = len(source_ids)
    if n == 0:
        return None
    dates = list(published_dates) if published_dates is not None and len(published_dates) == n else [None] * n

    groups: dict[object, list[int]] = {}
    for i, sid in enumerate(source_ids):
        key = sid if sid is not None else object()
        groups.setdefault(key, []).append(i)

    def sort_key(i: int) -> tuple[int, int]:
        d = _parse_date(dates[i])
        if d is None:
            return (1, i)
        return (0, -d.toordinal())

    factors = [1.0] * n
    for idxs in groups.values():
        for rank, i in enumerate(sorted(idxs, key=sort_key), start=1):
            factors[i] = 1.0 / rank
    return factors


def cap_source_mass(
    weights: Sequence[float],
    source_ids: Optional[Sequence[str]],
    max_share: float,
) -> list[float]:
    """Per-row weights after capping any one source's share of total pool mass (retro#458).

    Distinct from `cluster_downweight_factors` above, which discounts near-
    duplicate TEXT ("two outlets wrote up one wire report"): this caps
    identity. A source that supplies many rows of genuinely distinct
    coverage — five different analysts quoted across five articles, none of
    them echoing each other's text — still contributes one outlet's editorial
    judgment about which analysts to platform, and a text-similarity check
    has nothing to say about that. Measured on prod 2026-08-08: one live pool
    (the S&P-crash forecast) carried 87.4% of its evidence mass from a single
    aggregator (finance.yahoo.com), with no near-duplicate text in sight —
    exactly the shape clustering cannot catch.

    Unlike `cluster_downweight_factors`, which returns per-row multipliers
    because a cluster's discount needs nothing else to change, this returns
    absolute weights: capping a dominant source only means something if the
    mass it loses is handed back to every other row, so `sum(weights)` is
    unchanged and every downstream consumer (evidence_mass, the decisiveness
    floor, pool_sources, effective_sample_size) keeps reading one honest
    number instead of a pool that quietly lost mass.

    For any `source_id` group whose share of total weight exceeds
    `max_share`, that group's weights are scaled down so its total equals
    exactly `max_share * total_weight`; the freed mass is redistributed
    proportionally over every row NOT in a capped group (whether or not that
    row's own source is still under the bar), preserving the grand total. A
    row with no `source_id` (legacy pool rows predating retro#364, or a
    caller that never threaded the join key through) cannot be attributed to
    any outlet, so it is treated as its own singleton group rather than
    lumped in with every other anonymous row — lumping would cap unrelated,
    unidentified sources together on an identity none of them actually
    share.

    If redistributing one group's excess pushes another group over the same
    bar (several large sources at once), that group is capped in a later
    pass too — this repeats until every remaining group clears the bar. If a
    pass finds every remaining group over the bar (most simply: the whole
    pool is one source), there is no surviving group left to hand the freed
    mass to, so capping would have to shrink the grand total to enforce the
    share — which the contract above forbids. That pass's offenders are left
    uncapped instead: a single-source pool cannot be capped down to a
    minority share of itself without inventing evidence that isn't there.

    No-op (returns `weights` as a fresh, unmodified ``list``) when
    `source_ids is None` (no identity to group on) or `max_share >= 1.0` (no
    cap configured — the shipped default). Mirrors
    `cluster_downweight_factors`'s inert-by-default contract: nothing moves
    until both an identity column AND a sub-1.0 share are supplied.
    """
    if source_ids is None or max_share >= 1.0:
        return list(weights)
    n = len(weights)
    if n == 0 or len(source_ids) != n:
        return list(weights)
    total = sum(weights)
    if total <= 0:
        return list(weights)

    groups: dict[object, list[int]] = {}
    for i, sid in enumerate(source_ids):
        key = sid if sid is not None else object()
        groups.setdefault(key, []).append(i)

    out = list(weights)
    cap_amount = max_share * total
    capped: set[object] = set()
    # Each pass caps at least one more group or exits, so this always
    # terminates within len(groups) passes.
    for _ in range(len(groups)):
        free = [k for k in groups if k not in capped]
        sums = {k: sum(out[i] for i in groups[k]) for k in free}
        offenders = [k for k in free if sums[k] > cap_amount]
        if not offenders:
            break
        survivors = [k for k in free if k not in offenders]
        if not survivors:
            # No group left anywhere to receive the freed mass without
            # shrinking the grand total — leave these rows as they are.
            break
        for k in offenders:
            gsum = sums[k]
            share = gsum / total
            factor = cap_amount / gsum
            for i in groups[k]:
                out[i] *= factor
            capped.add(k)
            logger.info(
                "event=source_mass_capped source_id=%s pre_cap_share=%.4f "
                "max_share=%.2f rows=%d total_weight=%.4f",
                k if isinstance(k, str) else None,
                share, max_share, len(groups[k]), total,
            )
        freed = sum(sums[k] for k in offenders) - cap_amount * len(offenders)
        survivor_indices = [i for k in survivors for i in groups[k]]
        survivor_total = sum(out[i] for i in survivor_indices)
        if survivor_total > 0:
            scale = (survivor_total + freed) / survivor_total
            for i in survivor_indices:
                out[i] *= scale
    return out


def source_lineage_stratum_factors(
    source_ids: Optional[Sequence[str]],
    weights: Sequence[float],
    strata_map: Optional[dict[str, str]],
    min_stratum_share: float,
    enabled: bool,
) -> Optional[list[float]]:
    """Per-row weight multipliers balancing pool mass across outlet lineage
    strata (retro#782, source-dependence Rule 3, umbrella #779).

    Distinct from `harmonic_source_discount_factors` (Rule 2) and
    `cap_source_mass`, which both discount volume from one OUTLET: this
    balances across GROUPS of outlets that share a lineage (country +
    language in v1 — see `api/scripts/generate_source_strata_782.py`'s
    docstring for why ownership/wire-dependence are left for a later pass).
    Three outlets from the same stratum publishing five articles each should
    not out-vote a stratum represented by a single outlet, the way three
    individually distinct (non-clustering, non-repeating) outlets otherwise
    would.

    Each row's `source_id` is looked up in `strata_map` (outlet -> stratum
    key, e.g. "IL:he"); a row with no `source_id`, or one absent from
    `strata_map`, is its own singleton stratum — `cap_source_mass`'s
    convention for the same case. Any stratum (singleton or not) whose share
    of total pool weight is below `min_stratum_share` does not get its own
    vote — letting it through would give one fringe outlet (or a single
    unmapped row) a full stratum's worth of influence; instead every such
    stratum's rows are pooled into one shared "other" bucket, which then
    competes for its own share like any qualifying stratum. `min_stratum_share`
    is this rule's one tunable number — the issue's own text: "propose it
    from the offline measurement, not from a backtest" — see
    `api/scripts/measure_source_strata_782.py`.

    The issue's literal spec ("each row's weight is multiplied by
    `1 / (stratum's total weight)` x `(1 / number of strata present)`")
    normalizes total pool mass to 1.0, which would silently change the scale
    every downstream consumer of `weights` reads (evidence_mass, the
    decisiveness floor, `pool_sources`, effective_sample_size). This applies
    the same equal-share intent but preserves the grand total instead — the
    same substitution `cap_source_mass` makes for the analogous reason:
    `factor_g = (total_weight / stratum_total_weight_g) * (1 / n_strata_present)`,
    so `sum(factor_g * stratum_total_weight_g for g) == total_weight`.

    A pool with only one stratum present (after the min-share merge) is a
    no-op: `factor = (total/total) * (1/1) == 1`. A single-source pool
    cannot be balanced across strata it doesn't have — the same limit
    `cap_source_mass` documents for capping a single-source pool down to a
    minority share of itself.

    Returns `None` when `not enabled`, `strata_map` is `None`, `source_ids`
    is `None`, or the weights don't sum positive — callers treat `None` as
    "leave the weights alone."
    """
    if not enabled or strata_map is None or source_ids is None:
        return None
    n = len(weights)
    if n == 0 or len(source_ids) != n:
        return None
    total = sum(weights)
    if total <= 0:
        return None

    groups: dict[object, list[int]] = {}
    for i, sid in enumerate(source_ids):
        key: object = strata_map.get(sid) if sid is not None else None
        if key is None:
            key = object()  # singleton: unmapped or missing source_id
        groups.setdefault(key, []).append(i)

    sums = {k: sum(weights[i] for i in idxs) for k, idxs in groups.items()}
    qualifying = {k: idxs for k, idxs in groups.items() if sums[k] / total >= min_stratum_share}
    other_indices = [i for k, idxs in groups.items() if k not in qualifying for i in idxs]

    final_groups: dict[object, list[int]] = dict(qualifying)
    if other_indices:
        final_groups[object()] = other_indices  # shared "other" bucket
    n_strata = len(final_groups)

    factors = [1.0] * n
    for idxs in final_groups.values():
        gsum = sum(weights[i] for i in idxs)
        if gsum <= 0:
            continue
        factor = (total / gsum) * (1.0 / n_strata)
        for i in idxs:
            factors[i] = factor
    return factors


def _settlement_pin(
    settlement_stance: float, direction: float,
) -> tuple[float, float, float, float]:
    """The pinned ``(mean, ci_low, ci_high, std)`` for a settled direction.

    The pin uses _SETTLEMENT_CI_MIN_P/_MAX_P, NOT logit_clamp, and F16
    (retro#365) deliberately left it that way while unifying the other two
    conventions. Being allowed past the pooling clamp is the override's whole
    point (aggregation is bounded by its most confident member, so a decided
    event can never read as decided from averaging alone). Pulling the pin down
    to logit_clamp would move ci_high on every settled forecast in prod — 85.4%
    of them sit exactly on this bound — for no epistemic gain, since the pinned
    mean is already inside the pool clamp. The dispersion floor is applied
    BEFORE this on the pooled path, so a pinned interval is not subject to it
    either; that inconsistency is tracked, not hidden.

    Note that nothing here reads the pooled estimate: the pin is a function of
    ``settlement_stance`` and a sign alone. That is what makes it applicable to
    a pool that never got pooled (retro#396).
    """
    pinned_mean = settlement_stance * direction
    pinned_p = stance_to_prob(pinned_mean)
    if direction > 0:
        lo_p, hi_p = pinned_p - 0.06, min(_SETTLEMENT_CI_MAX_P, pinned_p + 0.025)
    else:
        lo_p, hi_p = max(_SETTLEMENT_CI_MIN_P, pinned_p - 0.025), pinned_p + 0.06
    return pinned_mean, prob_to_stance(lo_p), prob_to_stance(hi_p), 0.06


class SettlementDecision(NamedTuple):
    """Whether the settlement votes carry a pin, and the diagnostics of why not.

    ``direction`` is ``+1.0``/``-1.0`` when a pin is owed and ``None`` when it
    is not — either because no votes qualified or because a guard suppressed
    them (``suppressed`` says which). Deliberately decides nothing about the
    interval: :func:`_settlement_pin` owns that. Splitting the *decision* from
    its *application* is what lets the decision run before the abstention gate
    (retro#396) without pooling a set the gate has already judged unusable.
    """
    direction: Optional[float]
    settled_sources: int
    suppressed: bool
    suppression_reason: Optional[str]
    demotions: tuple
    vote_indices: tuple


def settlement_decision(
    stances: Sequence[float],
    weights: Sequence[float],
    settled_flags: Sequence[bool],
    *,
    settlement_min_sources: int,
    claim_direction: Optional[str] = None,
    claim_deadline: Optional[str] = None,
    settlement_event_dates: Optional[Sequence[Optional[str]]] = None,
    published_dates: Optional[Sequence[Optional[str]]] = None,
    claim_created_at: Optional[str] = None,
    claim_archetype: Optional[str] = None,
    settlement_revalidate: bool = False,
    settlement_post_deadline_grace_days: int = 14,
    settlement_quality_floor: float = 0.0,
    cluster_ids: Optional[Sequence[int]] = None,
    today: Optional[str] = None,
) -> SettlementDecision:
    """Count the settlement votes and decide whether they pin the estimate.

    Pure and pooling-free: it reads the same per-source ``weights``
    :func:`aggregate_pool` pools, but only to score the winning direction
    against ``settlement_quality_floor`` — it never averages anything.

    The count is over **independent clusters**, not rows, when a cluster
    assignment is available (retro#372, the second half of F12): two syndicated
    copies of one report are one observation, and ``settlement_min_sources``
    exists to demand corroboration, which an echo is not. Rows without cluster
    text are singletons (:func:`clustering.cluster_text_for_claims`), so a
    missing claim layer can never cost a vote — it just counts as itself, the
    pre-#372 behavior. ``settlement_quality_floor`` stays a sum over rows:
    mass is mass, however correlated; independence is the count's axis.
    Legacy (non-revalidation) path deliberately untouched, kill-switch shape.
    """
    if settlement_revalidate and settlement_min_sources > 0:
        # Revalidation path (SETTLEMENT_REVALIDATE, default on): every settled
        # flag must re-prove its anchor on every aggregation — see
        # settlement_vote_validity. Replaces settlement_direction_allowed
        # (the per-vote rules strictly subsume the pin-level guard: an
        # early non-occurrence pin is exactly an undated_foreclosure unless
        # it carries a dated in-window foreclosing event, which is the case
        # the old guard wrongly suppressed). Majority vote is replaced by
        # unanimity: valid votes in BOTH directions mean one extraction is
        # provably wrong, and facts are not decided by outvoting — suppress
        # the pin, keep the pooled mean, and let the conflict log line drive
        # a human (or the admin `excluded` flag) to resolve it.
        demotions: list[tuple[int, str]] = []
        pos = 0
        neg = 0
        pos_weight = 0.0
        neg_weight = 0.0
        pos_indices: list[int] = []
        neg_indices: list[int] = []
        for i, (s, is_settled) in enumerate(zip(stances, settled_flags)):
            if not is_settled:
                continue
            reason = settlement_vote_validity(
                s,
                settlement_event_dates[i] if settlement_event_dates else None,
                published_dates[i] if published_dates else None,
                claim_direction, claim_deadline, claim_created_at, claim_archetype,
                today=today,
                post_deadline_grace_days=settlement_post_deadline_grace_days,
            )
            if reason is not None:
                demotions.append((i, reason))
            elif s >= 0:
                pos += 1
                pos_weight += weights[i]
                pos_indices.append(i)
            else:
                neg += 1
                neg_weight += weights[i]
                neg_indices.append(i)
        demoted = tuple(demotions)
        if pos > 0 and neg > 0:
            return SettlementDecision(None, 0, True, "settlement_conflict", demoted, ())
        # Independent-cluster count (retro#372). Falls back to the row count
        # when no assignment exists or it doesn't cover this pool (length
        # mismatch would mis-map votes to clusters — worse than not counting).
        if cluster_ids is not None and len(cluster_ids) == len(stances):
            pos_count = len({cluster_ids[i] for i in pos_indices})
            neg_count = len({cluster_ids[i] for i in neg_indices})
        else:
            pos_count, neg_count = pos, neg
        if max(pos_count, neg_count) >= settlement_min_sources:
            winning_weight = pos_weight if pos > neg else neg_weight
            if settlement_quality_floor > 0 and winning_weight < settlement_quality_floor:
                # Count clears the bar, but the settling votes are uniformly
                # weak evidence (low credibility, thin relevance, decayed
                # recency) — out-counting quality is not the same as agreeing
                # decisively (retro#279). The pooled mean stands, unpinned.
                #
                # This floor is also the guard that keeps retro#396's
                # pin-beats-abstention ordering honest: the votes that survive
                # an unusable pool are exactly the ones carrying real weight,
                # so "the pool is worthless" and "the pin is worthless" stay
                # two separate questions, each answered by its own threshold.
                return SettlementDecision(
                    None, 0, True, "settlement_quality_floor", demoted, (),
                )
            return SettlementDecision(
                1.0 if pos > 0 else -1.0,
                # Independent observations, not rows — the honest number for
                # settled_sources now that the trigger counts the same way.
                max(pos_count, neg_count),
                False,
                None,
                demoted,
                tuple(pos_indices if pos > 0 else neg_indices),
            )
        return SettlementDecision(None, 0, False, None, demoted, ())

    if settlement_min_sources > 0:
        # Legacy path (kill switch off): trust the flags, majority vote,
        # pin-level direction guard — byte-for-byte the pre-revalidation
        # behavior.
        settled_directions = [
            1.0 if s >= 0 else -1.0
            for s, is_settled in zip(stances, settled_flags)
            if is_settled
        ]
        if settled_directions:
            pos = sum(1 for d in settled_directions if d > 0)
            neg = len(settled_directions) - pos
            direction = 1.0 if pos > neg else -1.0 if neg > pos else 0.0
            if (
                direction != 0.0
                and max(pos, neg) >= settlement_min_sources
                and not settlement_direction_allowed(direction, claim_direction, claim_deadline, today=today)
            ):
                # Temporally incoherent early settlement (e.g. "won't happen"
                # pinned months before an arrival claim's deadline — the F-35
                # false pin): suppress the pin, keep the pooled estimate.
                return SettlementDecision(None, 0, True, "settlement_direction", (), ())
            if direction != 0.0 and max(pos, neg) >= settlement_min_sources:
                return SettlementDecision(
                    direction,
                    max(pos, neg),
                    False,
                    None,
                    (),
                    tuple(
                        i for i, (s, is_settled) in enumerate(zip(stances, settled_flags))
                        if is_settled and ((s >= 0) == (direction > 0))
                    ),
                )

    return SettlementDecision(None, 0, False, None, (), ())


def aggregate_pool(
    stances: Sequence[float],
    weights: Sequence[float],
    relevances: Sequence[float],
    settled_flags: Sequence[bool],
    *,
    relevance_weight_floor: float,
    decisiveness_floor: float,
    thin_evidence_ci_inflation: float,
    defer_on_thin_evidence: bool,
    settlement_min_sources: int,
    settlement_stance: float,
    logit_clamp: float,
    pool_dispersion_floor: float,
    claim_direction: Optional[str] = None,
    claim_deadline: Optional[str] = None,
    settlement_event_dates: Optional[Sequence[Optional[str]]] = None,
    published_dates: Optional[Sequence[Optional[str]]] = None,
    claim_created_at: Optional[str] = None,
    claim_archetype: Optional[str] = None,
    settlement_revalidate: bool = False,
    settlement_post_deadline_grace_days: int = 14,
    settlement_quality_floor: float = 0.0,
    cluster_ids: Optional[Sequence[int]] = None,
    cluster_downweight_exponent: float = 0.0,
    event_key_ids: Optional[Sequence[int]] = None,
    event_key_dependence_collapse: bool = False,
    burst_cluster_ids: Optional[Sequence[int]] = None,
    burst_collapse_enabled: bool = False,
    mechanism_categories: Optional[Sequence[Optional[int]]] = None,
    diversity_extremize_eta: float = 0.0,
    diversity_scale_s0: float = 1.0,
    diversity_alpha_max: float = 2.2,
    valve_weights: Optional[Sequence[float]] = None,
    age_adjusted_weights: Optional[Sequence[float]] = None,
    source_ids: Optional[Sequence[str]] = None,
    max_source_share: float = 1.0,
    harmonic_source_discount: bool = False,
    source_strata_map: Optional[dict[str, str]] = None,
    min_stratum_share: float = 0.0,
    source_lineage_stratum_balance: bool = False,
    evidence_window_lookback_days: int = -1,
    hazard_shadow_base_rate: Optional[float] = None,
    hazard_shadow_half_life_fraction: float = 0.5,
    today: Optional[str] = None,
) -> Optional[PoolAggregateResult]:
    """Pool a set of already-extracted, already-weighted per-source signals
    into a final estimate: the relevance off-topic safety net, logit
    pooling, thin-evidence CI widening, and the settlement override.

    This is every step ``forecast_api.forecaster.run_forecast`` performs
    *after* its per-article extraction loop, extracted here so a recompute
    over an accumulated evidence pool (retro docs/ORACLE_VARIABLES.md,
    recompute-over-pool — no search, no LLM, just already-extracted signals)
    can never silently drift from what a fresh run would produce. Each
    ``stances[i]``/``weights[i]``/``relevances[i]``/``settled_flags[i]``
    corresponds to one source's already-computed
    ``avg_stance``/``credibility * evidence_weight * recency * relevance**2``/
    ``relevance``/``bool(settled_preds)`` — exactly the fields a caller
    already has from ``SourceSignal`` (live) or a persisted evidence-pool row
    (recompute).

    Returns ``None`` only when there is nothing to pool at all (empty
    input) — an unambiguous "no sources" case every caller handles the same
    way. When sources exist but the set is entirely off-topic
    (``relevance_weight_floor``), carries no weight at all (F14), or is too
    thin to trust with ``defer_on_thin_evidence`` set, pooling is skipped and
    the result's ``insufficient_reason`` says why
    (``"all_articles_off_topic"`` / ``"no_usable_weight"`` /
    ``"no_decisive_signal"``) — each caller builds its own
    insufficient-data response around that reason (the live pipeline adds
    request-specific fetch/gate/extract diagnostics a pool recompute has no
    equivalent of). The one exception is a pool that also carries a valid
    settlement pin: the pin outranks abstention (retro#396), so that result is
    returned settled and usable rather than insufficient.

    ``age_adjusted_weights`` (retro#458 Phase 2) is a reporting-only third
    weights list, mirroring how ``valve_weights`` is threaded through: when
    supplied it feeds ``PoolAggregateResult.age_adjusted_mass`` and nothing
    else — it is never read by the pooling math itself, exactly like
    ``valve_weights``.
    """
    if not stances:
        return None

    # Gate 0 (retro#545 slice iii, Daatan/docs decisions.md 2026-08-19):
    # which rows sit outside the evidence window. Computed on every branch,
    # like n_eff — a pool that abstains or pins still has a window worth
    # measuring. Disabled at this function's default (-1); Settings turns it
    # on at 30 days.
    window_outside = evidence_window_outside(
        len(stances), settlement_event_dates, published_dates,
        claim_created_at, claim_deadline, claim_archetype,
        lookback_days=evidence_window_lookback_days,
    )
    # Enforced (was shadow-only through the week of 2026-08-19 to 2026-08-26 —
    # the shadow review the decision gated enforcement on; see retro#545's
    # 2026-08-26 election-pool comment for the reviewed numbers). A row
    # outside the window is not weak evidence for this claim, it is not
    # evidence for this claim at all — the adjacent-event class — so it is
    # zeroed here (R3: missing/inapplicable data never increases influence),
    # the same "row stays counted in n, drops out of every weight-driven
    # quantity" shape as F14's zero-weight rows. This runs BEFORE the
    # correlated-evidence discount and the source-mass cap below, so an
    # excluded row can never re-enter through either (0 * anything is 0), and
    # before `settlement_decision` — deliberately: that call already applies
    # its OWN, separately-shipped temporal check (`event_before_claim_window`,
    # the 2026-08-16 decision) to individual votes, so zeroing the row's
    # weight here only removes it from the settlement quality-floor's mass
    # accounting, never from vote validity, which is exactly the "estimation
    # lane vs settlement lane" split the decision draws.
    if window_outside:
        _excluded = frozenset(i for i, _reason in window_outside)
        weights = [0.0 if i in _excluded else w for i, w in enumerate(weights)]
        if valve_weights is not None:
            valve_weights = [
                0.0 if i in _excluded else w for i, w in enumerate(valve_weights)
            ]
        if age_adjusted_weights is not None:
            age_adjusted_weights = [
                0.0 if i in _excluded else w for i, w in enumerate(age_adjusted_weights)
            ]

    # Event-key echo collapse (retro#780, source-dependence Rule 1, umbrella
    # #779), applied BEFORE every other correlated-evidence discount — rule 2
    # below (retro#781, harmonic per-outlet decay) is explicitly the
    # diminishing-returns shape "on top of" this one (see that function's
    # docstring): genuinely-echoing rows must already be collapsed by the
    # time it runs, or the same echo gets discounted twice by two different
    # mechanisms measured against two different baselines.
    #
    # Ships enabled at the Settings layer (Mark, 2026-09-03 decision on
    # retro#780) but defaults off here like every other discount in this
    # function — changing already-published pool weights needs the
    # republish sweep this repo's CLAUDE.md requires before it counts as
    # live for existing forecasts.
    pre_collapse_weights = list(weights)
    if burst_collapse_enabled and burst_cluster_ids is not None and len(burst_cluster_ids) == len(weights):
        # Unified burst & parent-source collapse subsumes event_key_collapse_factors
        # so overlapping clusters are never double-collapsed.
        collapse_factors = event_key_collapse_factors(burst_cluster_ids, weights, True)
        if collapse_factors is not None and len(collapse_factors) == len(weights):
            weights = [w * f for w, f in zip(weights, collapse_factors)]
        active_collapse_ids: Sequence[int] = burst_cluster_ids
    else:
        event_key_factors = event_key_collapse_factors(
            event_key_ids, weights, event_key_dependence_collapse,
        )
        if event_key_factors is not None and len(event_key_factors) == len(weights):
            weights = [w * f for w, f in zip(weights, event_key_factors)]
        active_collapse_ids = (
            event_key_ids
            if (event_key_dependence_collapse and event_key_ids is not None and len(event_key_ids) == len(weights))
            else tuple(range(len(weights)))
        )

    n_eff_event: Optional[float] = None
    echo_ratio: Optional[float] = None
    if burst_collapse_enabled or diversity_extremize_eta > 0.0:
        n_eff_event, echo_ratio = compute_event_diagnostics(
            active_collapse_ids, pre_collapse_weights, weights,
        )

    # Correlated-evidence discount (retro#355), applied FIRST of the
    # Jaccard-keyed mechanisms so that every downstream consumer —
    # evidence_mass, the decisiveness floor, pool_sources,
    # effective_sample_size, the settlement vote weighting — sees one consistent
    # set of weights. Discounting later would let the thin-evidence test pass on
    # inflated mass and only then shrink it, which is how a pool of twenty
    # echoes would keep reading as decisive.
    #
    # Inert at the shipped default (exponent 0.0 ⇒ factors is None). No caller
    # can turn it on by accident: it takes both a cluster assignment AND a
    # non-zero exponent.
    factors = cluster_downweight_factors(cluster_ids, cluster_downweight_exponent)
    if factors is not None and len(factors) == len(weights):
        weights = [w * f for w, f in zip(weights, factors)]

    # Harmonic per-source discount (retro#781, source-dependence Rule 2,
    # umbrella #779), applied AFTER the cluster discount and BEFORE the
    # source-mass cap for the same reason retro#355's discount is ordered
    # first: cap_source_mass caps a GROUP's total share, so it must see the
    # group's already-diminishing-returns total, not the raw one.
    #
    # Inert at the shipped default (harmonic_source_discount=False, factors
    # is None) -- a change to already-published pool weights needs the
    # republish sweep this repo's CLAUDE.md requires before it counts as live
    # for existing forecasts (retro#545 gate 0's 127-row miss).
    harmonic_factors = harmonic_source_discount_factors(
        source_ids, published_dates, harmonic_source_discount,
    )
    if harmonic_factors is not None and len(harmonic_factors) == len(weights):
        weights = [w * f for w, f in zip(weights, harmonic_factors)]

    # Per-source mass cap (retro#458, Phase 1), applied AFTER the cluster
    # discount so a correlated cluster's rows are judged on their
    # already-discounted weight, not their raw pre-cluster weight — otherwise
    # a cluster that clustering already shrank could get penalized twice for
    # the same echo (once by the discount, again by a cap computed as if the
    # discount hadn't happened). Inert at the shipped default
    # (max_source_share = 1.0 ⇒ cap_source_mass is a no-op); see config.py.
    weights = cap_source_mass(weights, source_ids, max_source_share)

    # Source lineage stratum balance (retro#782, source-dependence Rule 3,
    # umbrella #779), applied AFTER cap_source_mass so a group's already-
    # capped weight (not its raw pre-cap weight) is what competes for its
    # stratum's equal share — same "each stage sees the prior stage's
    # already-adjusted weights" chain philosophy as every earlier stage.
    #
    # Inert at the shipped default (source_lineage_stratum_balance=False,
    # factors is None) -- a change to already-published pool weights needs
    # the republish sweep this repo's CLAUDE.md requires before it counts as
    # live for existing forecasts.
    stratum_factors = source_lineage_stratum_factors(
        source_ids, weights, source_strata_map, min_stratum_share, source_lineage_stratum_balance,
    )
    if stratum_factors is not None and len(stratum_factors) == len(weights):
        weights = [w * f for w, f in zip(weights, stratum_factors)]

    # NOT discounted, deliberately — same reasoning as retro#404 kept it on the
    # raw square: this answers "is the whole set off-topic", a question about
    # topicality that echo does not bear on, and relevance_weight_floor was
    # tuned against the undiscounted sum.
    relevance_mass = sum(r * r for r in relevances)
    all_off_topic = relevance_mass < relevance_weight_floor

    evidence_mass = sum(weights)
    # Kish's effective sample size of the voting weights (retro#458 Phase 2),
    # computed once here and reused below as the CI floor's divisor (`floor_n`)
    # so the reporting field and the pooling math can never disagree about how
    # many sources this pool really has.
    n_eff = effective_sample_size(weights)
    # The VALVE mass (retro#397, system-model §6.1). `weights` carry recency
    # floored at `recency_floor` (0.02), which exists so an old row's *voting*
    # influence never goes to exactly zero. Reusing that floored mass to decide
    # whether we still know anything makes the fade-out impossible: 50
    # fully-decayed rows still sum to 1.0, so a large enough pool clears
    # decisiveness_floor forever and an abandoned question keeps publishing a
    # confident-ish number sourced entirely from stale coverage. The valves
    # therefore read an UN-floored, recency-weighted mass, supplied by the
    # caller alongside the voting weights.
    #
    # Absent (None) it falls back to the voting mass, which is exactly today's
    # behaviour — so a caller that has not been taught to compute it is
    # unchanged rather than silently switched to a stricter rule.
    valve_mass = sum(valve_weights) if valve_weights is not None else evidence_mass
    # Reporting-only twin of evidence_mass with recency decay switched off
    # (retro#458 Phase 2) — see PoolAggregateResult.age_adjusted_mass. Same
    # fallback convention as valve_mass: absent, it equals evidence_mass.
    age_adjusted_mass = (
        sum(age_adjusted_weights) if age_adjusted_weights is not None else evidence_mass
    )
    # Shadow hazard prior (retro#356) — reporting-only, see
    # PoolAggregateResult.hazard_shadow_mean and shadow_hazard_mean().
    # `occurrence_seen` reads the settlement-grade flags the caller already
    # supplies rather than a new parameter: a settled row IS occurrence
    # evidence, and this hazard exists only to price its ABSENCE. (The
    # extractor's `is_occurrence` would be the sharper signal, but it is itself
    # still an EXPERIMENTAL shadow field and is not threaded here — building
    # one shadow on top of another would compound, not measure, uncertainty.)
    _occurrence_seen = any(settled_flags)

    def _hazard(m: float) -> Optional[float]:
        return shadow_hazard_mean(
            m,
            claim_archetype=claim_archetype,
            claim_created_at=claim_created_at,
            claim_deadline=claim_deadline,
            base_rate=hazard_shadow_base_rate,
            half_life_fraction=hazard_shadow_half_life_fraction,
            occurrence_seen=_occurrence_seen,
            today=_parse_date(today),
        )
    # Glide-eligible AND still running: a deadline-shaped question whose
    # deadline has not passed. After it passes there is no glide left to
    # protect, so the carve-out below stops applying and a stale pool may
    # abstain like any other.
    _deadline = _parse_date(claim_deadline)
    glide_active = _deadline is not None and _deadline >= (_parse_date(today) or datetime.now().date())
    # F14 (design rule R3): every source weighs exactly nothing — every one of
    # them was blocked by credibility, or zeroed by relevance, or both. Pooling
    # anyway means falling through pool_sources' zero-total guard, which
    # replaces the weights with a flat 1.0 each: the answer would then come
    # from precisely the rows the weighting judged worthless, and it would come
    # out unweighted. Abstain instead — "we have nothing usable" is the honest
    # reading, and the caller already knows how to render it.
    #
    # Deliberately still the VOTING mass: this asks "did the weighting judge
    # every row worthless", a question about credibility and relevance that age
    # does not bear on. An ancient pool's un-floored mass is tiny but never
    # exactly zero, so routing F14 through the valve mass would not add an
    # abstention — it would only make F14's reason misdescribe why.
    no_usable_weight = not all_off_topic and evidence_mass <= 0.0
    thin_evidence = not all_off_topic and valve_mass < decisiveness_floor
    no_decisive_signal = thin_evidence and defer_on_thin_evidence and not no_usable_weight
    if no_decisive_signal and glide_active:
        # §6.1's one carve-out, load-bearing against §6.2: on a glide-eligible
        # question decayed mass widens the CI but never aborts an ACTIVE glide
        # into abstention. The glide is the deadline clock pricing the silence,
        # not the pool whispering its last headline, and it converges on the
        # very boundary the impossibility pin will declare from metadata alone.
        # Abstention outranks a glide only in its §6.2 sense — relevance mass
        # ≈ 0, i.e. no valid anchor ever existed or the pool was killed — which
        # is `all_off_topic` above and is deliberately NOT suppressed here.
        no_decisive_signal = False

    # The settlement decision is taken BEFORE the abstention gate, because
    # §6.2's publish-time precedence is
    #   settlement pin > impossibility pin > abstention > glide > pooled estimate
    # and evaluating it after the gate's early return inverted the top of that
    # list: a pool tripping any abstention reason could never publish a pin,
    # however well-founded (retro#396). A settled fact does not need a
    # topically-dense pool to be true — the clearest shape is a question whose
    # evidence is mostly off-topic noise but which carries two valid settling
    # votes reporting the outcome. The vote's own guards (revalidation, the
    # unanimity rule and settlement_quality_floor) decide whether those votes
    # are worth anything; the pool's usability is a different question and no
    # longer answers this one.
    #
    # It is also cheap to compute here: the decision reads no pooled quantity,
    # so hoisting it costs one pass over the settled flags on every pool.
    decision = settlement_decision(
        stances, weights, settled_flags,
        settlement_min_sources=settlement_min_sources,
        claim_direction=claim_direction,
        claim_deadline=claim_deadline,
        settlement_event_dates=settlement_event_dates,
        published_dates=published_dates,
        claim_created_at=claim_created_at,
        claim_archetype=claim_archetype,
        settlement_revalidate=settlement_revalidate,
        settlement_post_deadline_grace_days=settlement_post_deadline_grace_days,
        settlement_quality_floor=settlement_quality_floor,
        # The same assignment the downweight uses (inert until its exponent is
        # non-zero) — but the settlement COUNT spends it unconditionally
        # (retro#372): two rows echoing one report are one settling source.
        cluster_ids=cluster_ids,
        today=today,
    )

    if all_off_topic or no_usable_weight or no_decisive_signal:
        if decision.direction is not None:
            # The pin outranks the abstention. Nothing is pooled: the interval
            # is a function of settlement_stance and a sign, so there is no
            # pooled estimate for it to replace, and pooling a zero-weight set
            # here would fall through pool_sources' flat-weight fallback — the
            # very thing F14 abstains to avoid. insufficient_reason is None
            # because this result IS publishable; thin_evidence/evidence_mass
            # still report the pool honestly for anyone logging it.
            pinned_mean, pinned_lo, pinned_hi, pinned_std = _settlement_pin(
                settlement_stance, decision.direction,
            )
            return PoolAggregateResult(
                mean=pinned_mean, std=pinned_std, ci_low=pinned_lo, ci_high=pinned_hi,
                settled=True, n=len(stances), n_eff=n_eff, evidence_mass=evidence_mass,
                valve_mass=valve_mass, age_adjusted_mass=age_adjusted_mass,
                thin_evidence=thin_evidence, insufficient_reason=None,
                settled_sources=decision.settled_sources,
                settlement_suppressed=False,
                suppression_reason=None,
                settlement_demotions=decision.demotions,
                settlement_vote_indices=decision.vote_indices,
                evidence_window_outside_rows=window_outside,
                hazard_shadow_mean=_hazard(pinned_mean),
            )
        reason = (
            "all_articles_off_topic" if all_off_topic
            else "no_usable_weight" if no_usable_weight
            else "no_decisive_signal"
        )
        # The settlement diagnostics ride along even though nothing pinned: a
        # pin suppressed on an abstaining pool is exactly the case a reader of
        # this result needs to be able to tell apart from "no votes at all".
        return PoolAggregateResult(
            mean=0.0, std=0.0, ci_low=0.0, ci_high=0.0, settled=False,
            n=len(stances), n_eff=n_eff, evidence_mass=evidence_mass, valve_mass=valve_mass,
            age_adjusted_mass=age_adjusted_mass,
            thin_evidence=thin_evidence,
            insufficient_reason=reason, settled_sources=0,
            settlement_suppressed=decision.suppressed,
            suppression_reason=decision.suppression_reason,
            settlement_demotions=decision.demotions,
            settlement_vote_indices=(),
            evidence_window_outside_rows=window_outside,
            # Deliberately None rather than _hazard(0.0): this branch computed
            # no pooled mean at all (the placeholder zeros above), so there is
            # nothing for the hazard to drift. Decaying the placeholder would
            # manufacture a shadow estimate for a pool that abstained.
            hazard_shadow_mean=None,
        )

    n = len(stances)
    mean, std, ci_low, ci_high = pool_sources(stances, weights, clamp_eps=logit_clamp)
    # Measured on the raw pooled weights, before the thin-evidence/dispersion
    # widening below (those touch the CI, not the mean) and before the
    # settlement override further down (see the field's docstring on
    # PoolAggregateResult for why pre-override is the right lane).
    max_swing, dominant_source = leave_one_source_out_sensitivity(
        stances, weights, source_ids, clamp_eps=logit_clamp,
    )

    # Reads the valve mass for the same reason `thin_evidence` does: §6.1's
    # intended consequence is that an aging pool's CI widens toward "we barely
    # know", and a deficit computed off the floored mass asymptotes to a
    # constant instead of continuing to open.
    if decisiveness_floor > 0 and valve_mass < decisiveness_floor:
        deficit = (decisiveness_floor - valve_mass) / decisiveness_floor
        ci_low, ci_high, std = widen_ci_for_thin_evidence(
            mean, ci_low, ci_high, std,
            deficit=deficit,
            max_inflation=thin_evidence_ci_inflation,
            clamp_eps=logit_clamp,
        )

    # F16: last, so it composes as a floor on whatever the pooled + thin path
    # produced, and BEFORE the settlement pin, which replaces the interval
    # outright with its own policy band.
    # The floor's divisor is min(n_eff, k) (retro#382): Kish alone is exactly
    # the row count for equal weights, so equal-weight volume — fifty rows at
    # w=0.02 — buys a fifty-row-tight band on one row's worth of evidence,
    # while k alone overcounts a pool one heavy row dominates. The min is
    # conservative in both failure modes. Falls back to n_eff alone when
    # decisiveness_floor is switched off (k needs a positive cap).
    floor_n = n_eff
    if decisiveness_floor > 0:
        floor_n = min(floor_n, capped_weight_count(weights, decisiveness_floor))
    ci_low, ci_high, std = widen_ci_for_unresolved_dispersion(
        mean, ci_low, ci_high, std,
        min_dispersion=pool_dispersion_floor,
        n_eff=floor_n,
        clamp_eps=logit_clamp,
    )

    # Concave excess-information extremizing (inert when diversity_extremize_eta <= 0.0).
    delta_i_eff: Optional[float] = None
    extremize_alpha: Optional[float] = None
    if diversity_extremize_eta > 0.0 and mechanism_categories is not None:
        corr = compute_excess_corroboration(
            stances,
            weights,
            active_collapse_ids,
            mechanism_categories,
            eta=diversity_extremize_eta,
            scale_s0=diversity_scale_s0,
            alpha_max=diversity_alpha_max,
            mass_floor=decisiveness_floor if decisiveness_floor > 0.0 else 0.5,
            clamp_eps=logit_clamp,
        )
        delta_i_eff = corr.delta_i_eff
        extremize_alpha = corr.alpha
        mean, ci_low, ci_high, std = extremize_pooled_estimate(
            mean, ci_low, ci_high, std,
            alpha=corr.alpha,
            clamp_eps=logit_clamp,
        )

    # Settlement override: pooling is bounded by its most confident member, so
    # a decided event can never read as decided from averaging alone (the
    # Knicks "82% the day after the title" case). settled_flags[i] is already
    # the settlement-grade-filtered value (bool(settled_preds) in the live
    # loop) — its direction is simply the sign of that same source's stance,
    # which the live loop also already computed preferentially from
    # settled_preds when present.
    # settled_flags[i] is already the settlement-grade-filtered value
    # (bool(settled_preds) in the live loop) — its direction is simply the sign
    # of that same source's stance, which the live loop also already computed
    # preferentially from settled_preds when present. The decision itself was
    # taken above, before the abstention gate (retro#396); all that is left
    # here is applying it on top of the pooled interval it replaces.
    settled = decision.direction is not None
    if decision.direction is not None:
        mean, ci_low, ci_high, std = _settlement_pin(settlement_stance, decision.direction)

    return PoolAggregateResult(
        mean=mean, std=std, ci_low=ci_low, ci_high=ci_high, settled=settled,
        n=n, n_eff=n_eff, evidence_mass=evidence_mass, valve_mass=valve_mass,
        age_adjusted_mass=age_adjusted_mass,
        thin_evidence=thin_evidence,
        insufficient_reason=None, settled_sources=decision.settled_sources,
        settlement_suppressed=decision.suppressed,
        suppression_reason=decision.suppression_reason,
        settlement_demotions=decision.demotions,
        settlement_vote_indices=decision.vote_indices,
        evidence_window_outside_rows=window_outside,
        hazard_shadow_mean=_hazard(mean),
        max_swing=max_swing,
        dominant_source=dominant_source,
        n_eff_event=n_eff_event,
        echo_ratio=echo_ratio,
        delta_i_eff=delta_i_eff,
        extremize_alpha=extremize_alpha,
    )
