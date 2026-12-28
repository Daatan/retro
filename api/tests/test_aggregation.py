"""Unit tests for :mod:`forecast_api.aggregation`.

These are pure-function tests — no LLM, no network. They lock in the behaviour
that fixes the "73% on a decided series" dilution bug:
  * logit pooling extremizes toward consensus (vs the old arithmetic mean),
  * recency weighting decays older articles,
  * within-article claim aggregation weights decisive claims, and
  * a lone weak dissenter cannot drag a confident forecast back to the middle.
"""
from __future__ import annotations

import pytest

from forecast_api.aggregation import (
    cap_source_mass,
    capped_weight_count,
    claim_weighted_stance,
    conditional_attenuation_coefficient,
    effective_sample_size,
    event_group_weights,
    event_key_collapse_factors,
    evidence_class_weight,
    harmonic_source_discount_factors,
    leave_one_source_out_sensitivity,
    logit,
    pool_sources,
    prob_to_stance,
    recency_weight,
    resolve_stance_certainty,
    sigmoid,
    source_lineage_stratum_factors,
    stance_to_prob,
    weighted_mean,
    widen_ci_for_thin_evidence,
)
from forecast_api.config import settings as api_settings

# `aggregate_pool` over `BARE_POOL` (tests/pool_call.py): every optional rule off unless a test turns it on.
from .pool_call import aggregate_bare as aggregate_pool


def _aggregate_kwargs(**overrides):
    kw = dict(
        relevance_weight_floor=api_settings.relevance_weight_floor,
        decisiveness_floor=api_settings.decisiveness_floor,
        thin_evidence_ci_inflation=api_settings.thin_evidence_ci_inflation,
        defer_on_thin_evidence=False,
        settlement_min_sources=api_settings.settlement_min_sources,
        settlement_stance=api_settings.settlement_stance,
        logit_clamp=api_settings.logit_clamp,
        pool_dispersion_floor=api_settings.pool_dispersion_floor,
    )
    kw.update(overrides)
    return kw


class TestWidenCiForThinEvidence:
    def test_noop_when_no_deficit(self):
        out = widen_ci_for_thin_evidence(0.2, 0.1, 0.3, 0.05, deficit=0.0, max_inflation=0.45, clamp_eps=0.01)
        assert out == (0.1, 0.3, 0.05)

    def test_noop_when_inflation_zero(self):
        out = widen_ci_for_thin_evidence(0.2, 0.1, 0.3, 0.05, deficit=1.0, max_inflation=0.0, clamp_eps=0.01)
        assert out == (0.1, 0.3, 0.05)

    def test_widens_band_and_brackets_mean(self):
        ci_low, ci_high, std = widen_ci_for_thin_evidence(
            0.2, 0.15, 0.25, 0.05, deficit=0.5, max_inflation=0.45, clamp_eps=0.01
        )
        assert ci_low < 0.15
        assert ci_high > 0.25
        assert ci_low <= 0.2 <= ci_high
        assert std >= 0.05

    def test_full_deficit_spans_nearly_everything(self):
        ci_low, ci_high, _std = widen_ci_for_thin_evidence(
            0.0, -0.1, 0.1, 0.1, deficit=1.0, max_inflation=0.45, clamp_eps=0.01
        )
        assert (ci_high - ci_low) > 1.5

    def test_widening_grows_monotonically_with_deficit(self):
        widths = []
        for d in (0.1, 0.4, 0.8):
            lo, hi, _ = widen_ci_for_thin_evidence(0.0, -0.1, 0.1, 0.1, deficit=d, max_inflation=0.45, clamp_eps=0.01)
            widths.append(hi - lo)
        assert widths[0] < widths[1] < widths[2]


def _prob(mean_stance: float) -> float:
    """Convert a pooled stance back to the displayed probability."""
    return (mean_stance + 1.0) / 2.0


class TestLogitSigmoidRoundTrip:
    @pytest.mark.parametrize("p", [0.01, 0.1, 0.5, 0.73, 0.9, 0.99])
    def test_round_trip(self, p):
        assert sigmoid(logit(p)) == pytest.approx(p, abs=1e-9)

    def test_stance_prob_round_trip(self):
        for s in (-1.0, -0.5, 0.0, 0.4521, 1.0):
            assert prob_to_stance(stance_to_prob(s)) == pytest.approx(s, abs=1e-12)

    def test_sigmoid_stable_for_large_inputs(self):
        assert sigmoid(1000) == pytest.approx(1.0, abs=1e-9)
        assert sigmoid(-1000) == pytest.approx(0.0, abs=1e-9)


class TestRecencyWeight:
    def test_today_is_full_weight(self):
        assert recency_weight("2026-06-15", "2026-06-15", 7.0) == pytest.approx(1.0)

    def test_one_half_life_halves_weight(self):
        assert recency_weight("2026-06-08", "2026-06-15", 7.0) == pytest.approx(0.5, abs=1e-9)

    def test_old_article_decays_toward_floor(self):
        # 30 days at 7d half-life ≈ 0.0517, above the 0.02 floor
        w = recency_weight("2026-05-16", "2026-06-15", 7.0, floor=0.02)
        assert w == pytest.approx(0.5 ** (30 / 7), abs=1e-6)

    def test_floor_is_respected(self):
        # 120 days is well past where decay < floor
        assert recency_weight("2026-02-15", "2026-06-15", 7.0, floor=0.02) == 0.02

    def test_missing_article_date_decays_to_the_floor(self):
        # R3/F13: an undated article is treated as maximally stale, not maximally
        # fresh. It used to return a neutral 1.0 — the best multiplier the term can
        # produce — so knowing less about a source made it worth more.
        assert recency_weight(None, "2026-06-15", 7.0, floor=0.02) == 0.02
        assert recency_weight("", "2026-06-15", 7.0, floor=0.02) == 0.02
        assert recency_weight("not-a-date", "2026-06-15", 7.0, floor=0.02) == 0.02

    def test_undated_never_outweighs_a_dated_article(self):
        # The invariant behind F13, stated directly: whatever date an article
        # carries, having one can only help it relative to having none.
        undated = recency_weight(None, "2026-06-15", 7.0, floor=0.02)
        for dated in ("2026-06-15", "2026-06-08", "2026-05-16", "2026-02-15"):
            assert recency_weight(dated, "2026-06-15", 7.0, floor=0.02) >= undated

    def test_recency_disabled_stays_neutral_for_everyone(self):
        # A missing REFERENCE date, or a non-positive half-life, means the caller
        # has switched recency off — that is not an article-level absence, and it
        # must not be confused with one.
        assert recency_weight("2026-06-15", None, 7.0) == 1.0
        assert recency_weight(None, None, 7.0) == 1.0
        assert recency_weight("2026-06-08", "2026-06-15", 0.0) == 1.0

    def test_future_article_is_not_boosted(self):
        # age is floored at 0, so a future date is treated as "today"
        assert recency_weight("2026-07-01", "2026-06-15", 7.0) == pytest.approx(1.0)


class TestClaimWeightedStance:
    def test_decisive_high_certainty_claim_dominates(self):
        # One decisive claim (stance +1, certainty 1) + three tangential hedged
        # claims (stance 0.2, certainty 0.1). Flat mean ≈ 0.4; certainty-weighted
        # should sit much closer to the decisive claim.
        stances = [1.0, 0.2, 0.2, 0.2]
        certainties = [1.0, 0.1, 0.1, 0.1]
        flat = sum(stances) / len(stances)
        weighted = claim_weighted_stance(stances, certainties)
        assert weighted > flat
        assert weighted > 0.7

    def test_falls_back_to_plain_mean_when_all_certainty_zero(self):
        assert claim_weighted_stance([0.2, 0.8], [0.0, 0.0]) == pytest.approx(0.5)

    def test_specificity_multiplies_weight(self):
        # Equal certainty, but the +1 claim is far more specific → pulls up.
        stances = [1.0, -1.0]
        certainties = [1.0, 1.0]
        specificities = [1.0, 0.0]
        assert claim_weighted_stance(stances, certainties, specificities) == pytest.approx(1.0)

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            claim_weighted_stance([], [])

    def test_conditional_coefficient_multiplies_weight(self):
        # Equal stance/certainty/specificity; only the coefficient differs —
        # mirrors test_specificity_multiplies_weight above.
        stances = [1.0, -1.0]
        certainties = [1.0, 1.0]
        coefficients = [1.0, 0.0]
        assert claim_weighted_stance(stances, certainties, None, coefficients) == pytest.approx(1.0)

    def test_conditional_coefficients_none_preserves_old_behavior(self):
        stances = [1.0, 0.2, 0.2, 0.2]
        certainties = [1.0, 0.1, 0.1, 0.1]
        without = claim_weighted_stance(stances, certainties)
        with_none_list = claim_weighted_stance(stances, certainties, None, [None] * 4)
        assert without == with_none_list

    def test_all_conditional_zero_falls_back_to_plain_mean(self):
        # A coefficient of 0.0 for every claim (e.g. every stated_probability is a
        # real 0.0, not "unset") collapses total weight to 0 — this must hit
        # weighted_mean's existing zero-total fallback, not raise.
        stances = [0.2, 0.8]
        certainties = [1.0, 1.0]
        coefficients = [0.0, 0.0]
        assert claim_weighted_stance(stances, certainties, None, coefficients) == pytest.approx(0.5)


class TestConditionalAttenuationCoefficient:
    def test_not_conditional_returns_none_regardless_of_strength(self):
        assert conditional_attenuation_coefficient(False, "unlikely", None) is None
        assert conditional_attenuation_coefficient(None, "certain", None) is None

    @pytest.mark.parametrize(
        "strength,expected",
        [("certain", 0.9), ("likely", 0.7), ("possible", 0.5), ("unlikely", 0.3)],
    )
    def test_strength_table(self, strength, expected):
        assert conditional_attenuation_coefficient(True, strength, None) == pytest.approx(expected)

    def test_missing_strength_is_neutral(self):
        assert conditional_attenuation_coefficient(True, None, None) == pytest.approx(0.5)

    def test_unrecognised_strength_falls_to_neutral(self):
        assert conditional_attenuation_coefficient(True, "garbage", None) == pytest.approx(0.5)

    def test_stated_probability_overrides_strength(self):
        assert conditional_attenuation_coefficient(True, "unlikely", 0.85) == pytest.approx(0.85)

    def test_stated_probability_zero_is_a_real_value_not_unset(self):
        assert conditional_attenuation_coefficient(True, "certain", 0.0) == pytest.approx(0.0)


class TestPoolSources:
    def test_more_decisive_than_arithmetic_for_one_sided_consensus(self):
        # 5 sources ~80% YES (stance 0.6), 1 says 40% (stance -0.2), equal weights.
        stances = [0.6, 0.6, 0.6, 0.6, 0.6, -0.2]
        weights = [1.0] * 6
        arithmetic = weighted_mean(stances, weights)  # the OLD behaviour
        mean, std, ci_low, ci_high = pool_sources(stances, weights)
        # logit pool is at least as decisive as the arithmetic mean and stays
        # bounded by the inputs (it can't be flipped by, nor overshoot, members).
        assert _prob(mean) >= _prob(arithmetic)
        assert 0.4 < _prob(mean) <= 0.8 + 1e-9  # within [min, max] member probs
        assert ci_low <= mean <= ci_high

    def test_lone_weak_dissenter_cannot_flip_confident_consensus(self):
        # Five confident YES sources + one weak NO source.
        stances = [0.9, 0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0, 1.0, 1.0, 1.0, 1.0, 0.1]
        mean, _std, _lo, _hi = pool_sources(stances, weights)
        assert _prob(mean) > 0.9

    def test_unanimous_high_certainty_is_near_certain(self):
        stances = [0.95, 0.97, 0.96]
        weights = [1.0, 1.0, 1.0]
        mean, _std, ci_low, ci_high = pool_sources(stances, weights, clamp_eps=0.01)
        assert _prob(mean) > 0.95
        assert ci_high <= 1.0 and ci_low >= -1.0

    def test_single_source(self):
        mean, std, ci_low, ci_high = pool_sources([0.8], [2.0])
        assert _prob(mean) == pytest.approx(0.9, abs=1e-6)
        assert std == pytest.approx(0.0, abs=1e-9)

    def test_zero_total_weight_falls_back_to_equal(self):
        mean, _std, _lo, _hi = pool_sources([0.5, -0.5], [0.0, 0.0])
        assert mean == pytest.approx(0.0, abs=1e-9)

    def test_clamp_bounds_output(self):
        mean, _std, ci_low, ci_high = pool_sources([1.0, 1.0], [1.0, 1.0], clamp_eps=0.01)
        # p clamped to 0.99 → stance 0.98
        assert mean <= 0.98 + 1e-9
        assert ci_high <= 0.98 + 1e-9

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            pool_sources([], [])


class TestResolveStanceCertainty:
    def test_unchanged_when_no_estimate(self):
        assert resolve_stance_certainty(
            0.3, 0.5, None, evidence_class="cited_probability"
        ) == (0.3, 0.5)

    def test_overrides_stance_to_match_estimate(self):
        stance, _certainty = resolve_stance_certainty(
            0.3, 0.5, 0.1883, evidence_class="cited_probability"
        )
        assert stance == pytest.approx(prob_to_stance(0.1883))
        assert stance < 0  # correctly flips the misaligned positive stance

    def test_raises_certainty_to_floor(self):
        _stance, certainty = resolve_stance_certainty(
            0.3, 0.5, 0.1883, evidence_class="cited_probability"
        )
        assert certainty == 0.9

    def test_does_not_lower_an_already_high_certainty(self):
        _stance, certainty = resolve_stance_certainty(
            0.3, 0.97, 0.1883, evidence_class="cited_probability"
        )
        assert certainty == 0.97

    def test_estimate_of_zero_still_overrides(self):
        # 0.0 is a valid cited probability (not falsy-None) — must still apply.
        stance, certainty = resolve_stance_certainty(
            0.8, 0.2, 0.0, evidence_class="cited_probability"
        )
        assert stance == pytest.approx(-1.0)
        assert certainty == 0.9

    # retro#362 — the rewrite is a category error for any figure that is not a
    # probability of the event itself, so every class except cited_probability
    # (and unclassified) must pass through untouched.

    def test_cited_share_is_never_rewritten(self):
        # "Likud polls at 22 seats" → qe 0.183: a seat SHARE. 2×0.183−1 = −0.63
        # at certainty 0.9 would be a fabricated probability judgment.
        assert resolve_stance_certainty(
            -0.4, 0.6, 0.183, evidence_class="cited_share"
        ) == (-0.4, 0.6)

    def test_unclassified_is_never_rewritten(self):
        # Missing data must not increase influence: no class → no forced 0.9.
        assert resolve_stance_certainty(0.3, 0.5, 0.1883) == (0.3, 0.5)
        assert resolve_stance_certainty(
            0.3, 0.5, 0.1883, evidence_class=None
        ) == (0.3, 0.5)

    @pytest.mark.parametrize(
        "klass", ["reported_fact", "reporting", "opinion"]
    )
    def test_other_classes_are_never_rewritten(self, klass):
        assert resolve_stance_certainty(
            0.3, 0.5, 0.45, evidence_class=klass
        ) == (0.3, 0.5)


class TestQuantitativeMisalignmentRegression:
    """Reproduces the risk flagged in review of the fix-1/2 PR: the prompt tells
    the LLM to align stance/certainty with a cited quantitative_estimate, but
    nothing enforces it. An extractor that cites Opta's 18.83% correctly but
    leaves a stale positive stance (a plausible LLM inconsistency) would, under
    evidence_class_weight's cited_probability premium, amplify the
    overconfidence bug instead of fixing it — resolve_stance_certainty must
    close that gap.
    """

    # 5 qualitative "favorite" match-recap sources, unchanged from
    # TestFranceWorldCupRegression, plus one MISALIGNED quantitative source
    # (cites 18.83% but the extractor left stance positive).
    QUALITATIVE = [(0.30, 0.30), (0.40, 0.50), (0.46, 0.64), (0.61, 0.60), (0.43, 0.48)]
    MISALIGNED_STANCE, MISALIGNED_CERTAINTY, CITED_ESTIMATE = 0.3, 0.5, 0.1883

    def test_without_the_fix_misalignment_amplifies_overconfidence(self):
        stances = [s for s, _c in self.QUALITATIVE] + [self.MISALIGNED_STANCE]
        # cited_probability's class_weight applied to the misaligned *positive*
        # stance — exactly what evidence_class_weight does today without
        # resolution.
        weights = [c for _s, c in self.QUALITATIVE] + [
            api_settings.evidence_class_weight["cited_probability"],
        ]
        mean, *_ = pool_sources(stances, weights)
        assert _prob(mean) > 0.6  # bug amplified, not fixed

    def test_resolve_stance_certainty_prevents_the_amplification(self):
        resolved_stance, resolved_certainty = resolve_stance_certainty(
            self.MISALIGNED_STANCE, self.MISALIGNED_CERTAINTY, self.CITED_ESTIMATE,
            evidence_class="cited_probability",
        )
        assert resolved_stance < 0  # flipped to match the cited 18.83%

        stances = [s for s, _c in self.QUALITATIVE] + [resolved_stance]
        weights = [c for _s, c in self.QUALITATIVE] + [
            api_settings.evidence_class_weight["cited_probability"],
        ]
        mean, *_ = pool_sources(stances, weights)
        assert _prob(mean) < 0.5


class TestEvidenceClassWeight:
    WEIGHTS = {
        "cited_probability": 4.0,
        "reported_fact": 1.0,
        "cited_share": 1.5,
        "reporting": 0.6,
        "opinion": 0.25,
    }

    def test_unclassified_falls_back_to_certainty_under_a_cap(self):
        # evidence_class omitted by the extractor — still fall back to certainty so
        # partial classifier coverage doesn't flatten everything, but cap it (R3/F10):
        # certainty and the class table are different scales sharing one slot.
        assert evidence_class_weight(None, 0.73, weights=self.WEIGHTS, unclassified_cap=0.25) == 0.25
        # Below the cap the fallback is unchanged — the conservative direction is
        # preserved, not flattened.
        assert evidence_class_weight(None, 0.1, weights=self.WEIGHTS, unclassified_cap=0.25) == 0.1
        assert evidence_class_weight(None, 0.0, weights=self.WEIGHTS, unclassified_cap=0.25) == 0.0

    def test_unclassified_never_outweighs_any_classified_claim(self):
        # The invariant behind F10, stated directly, at the prod cap.
        cap = api_settings.evidence_class_weight_unclassified_cap
        weakest = min(self.WEIGHTS.values())
        assert cap <= weakest
        for certainty in (0.0, 0.25, 0.6, 0.9, 1.0):
            unclassified = evidence_class_weight(None, certainty, weights=self.WEIGHTS, unclassified_cap=cap)
            for cls in self.WEIGHTS:
                assert unclassified <= evidence_class_weight(cls, certainty, weights=self.WEIGHTS)

    def test_known_classes_use_the_lookup_table(self):
        for cls, expected in self.WEIGHTS.items():
            # certainty is ignored once evidence_class is known.
            assert evidence_class_weight(cls, 0.05, weights=self.WEIGHTS) == expected

    def test_unrecognized_class_uses_the_default(self):
        # Defensive only — PredictionExtraction.evidence_class is a Literal of
        # the WEIGHTS keys, so pydantic already rejects anything else.
        assert evidence_class_weight("mystery", 0.05, weights=self.WEIGHTS, default=0.42) == 0.42

    def test_matches_the_configured_production_defaults(self):
        # Locks in that config.py's ApiSettings.evidence_class_weight is what
        # actually ships, not a value that drifted from this test's WEIGHTS.
        assert api_settings.evidence_class_weight == self.WEIGHTS


class TestFranceWorldCupRegression:
    """Reproduces the pooled-overconfidence bug and proves the fix.

    Five match-recap articles frame France as the "favorite"/"strong candidate"
    entering later knockout rounds (stance +0.3 to +0.6, per the multi-stage
    guidance in extractor.py), pooling to ~75% — while one of those very articles
    also cites an explicit Opta model estimate of 18.83% for the tournament
    outcome itself. Without evidence-class weighting, the quantitative source is
    just one of six equal-weight votes and gets outvoted by the qualitative
    majority.
    """

    # (stance, certainty, evidence_class) — unclassified qualitative "favorite"
    # framing vs. the one explicit cited_probability claim (S2, retro
    # docs/ORACLE_VARIABLES.md §5).
    SOURCES = [
        (0.30, 0.30, None),    # "favorite entering the Round of 16"
        (0.40, 0.50, None),    # "beats Paraguay to reach the quarter-finals"
        (0.46, 0.64, None),    # "strongest candidate to win the title"
        (0.61, 0.60, None),    # "superior head-to-head record"
        (0.43, 0.48, None),    # "historical coincidences" narrative piece
        (-0.62, 0.85, "cited_probability"),  # cites Opta: 18.83% to win the tournament
    ]

    def _pool(self, *, classify: bool):
        stances = [s for s, _c, _e in self.SOURCES]
        weights = [
            evidence_class_weight(
                cls if classify else None, cert,
                weights=api_settings.evidence_class_weight,
            )
            for _s, cert, cls in self.SOURCES
        ]
        return pool_sources(stances, weights)

    def test_without_classification_reproduces_overconfidence(self):
        mean, *_ = self._pool(classify=False)
        # The bug: qualitative volume pools well above the cited 18.83% baseline
        # (roughly 3x higher — the real incident pooled all the way to 75%).
        assert _prob(mean) > 0.55

    def test_classification_pulls_pooled_estimate_toward_the_cited_baseline(self):
        without_mean, *_ = self._pool(classify=False)
        with_mean, *_ = self._pool(classify=True)
        assert _prob(with_mean) < _prob(without_mean)
        # Still not literally 18.83% (qualitative sources retain some pull), but
        # materially closer to the cited baseline than the unclassified pool.
        assert _prob(with_mean) < 0.5


class TestKnicksRegression:
    """Reproduces the full two-stage dilution and proves the fix.

    The stored snapshot read ≈73% on a decided series. Two compounding causes:
      1. Within-article flat mean — a decisive "they won" claim averaged with
         tangential hedged claims, so even a confirming source scored only ~0.5.
      2. No recency — stale pre-clinch "anyone's series" articles weighted the
         same as today's "they clinched it" report.

    Layer A (certainty-weighted claims) + Layer B (recency) + Layer C (logit
    pooling) together must lift the probability into the decisive range.

    Each source is modelled as raw per-claim ``(stance, certainty)`` pairs plus a
    credibility and an article date, so both stages of the fix are exercised.
    """

    SOURCES = [
        # (claims=[(stance, certainty)], credibility, article_date)
        ([(0.98, 0.97), (0.30, 0.30), (0.20, 0.25)], 1.2, "2026-06-14"),  # "clinched" + tangents
        ([(0.95, 0.95), (0.10, 0.20)], 1.0, "2026-06-14"),                # verbatim confirmation + aside
        ([(0.90, 0.85)], 0.9, "2026-06-13"),                              # recent, decisive
        ([(0.30, 0.50)], 1.0, "2026-05-20"),                              # stale speculation
        ([(0.20, 0.45)], 0.8, "2026-05-10"),                              # stale
        ([(-0.10, 0.40)], 0.7, "2026-05-01"),                            # stale doubt
    ]
    REF_DATE = "2026-06-15"

    def _old_prob(self) -> float:
        # OLD: per-source flat claim mean, weight = credibility×certainty, no recency.
        stances, weights = [], []
        for claims, cr, _d in self.SOURCES:
            flat = sum(s for s, _c in claims) / len(claims)
            cert = sum(c for _s, c in claims) / len(claims)
            stances.append(flat)
            weights.append(cr * cert)
        return _prob(weighted_mean(stances, weights))

    def _new(self):
        stances, weights = [], []
        for claims, cr, d in self.SOURCES:
            stance = claim_weighted_stance(
                [s for s, _c in claims], [c for _s, c in claims]
            )
            cert = sum(c for _s, c in claims) / len(claims)
            rw = recency_weight(d, self.REF_DATE, 7.0, floor=0.02)
            stances.append(stance)
            weights.append(cr * cert * rw)
        return pool_sources(stances, weights)

    def test_old_path_reproduces_dilution(self):
        assert self._old_prob() < 0.78  # the wishy-washy ~73-78% result

    def test_fix_climbs_into_decisive_range(self):
        mean, _std, ci_low, ci_high = self._new()
        assert _prob(mean) > 0.90
        assert _prob(mean) > self._old_prob() + 0.15  # substantial improvement
        assert ci_low <= mean <= ci_high


class TestAggregatePool:
    """aggregate_pool() is every post-extraction-loop step of
    forecaster.run_forecast() extracted into a pure function, so a recompute
    over an already-extracted evidence pool can never drift from a fresh
    run. These tests exercise it directly, independent of the live pipeline —
    see test_forecaster_helpers.py / the endpoint's own tests for the wiring.
    """

    def test_empty_input_returns_none(self):
        assert aggregate_pool([], [], [], [], **_aggregate_kwargs()) is None

    def test_all_off_topic_returns_insufficient_reason(self):
        result = aggregate_pool(
            [0.5, 0.5], [1.0, 1.0], [0.05, 0.05], [False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason == "all_articles_off_topic"

    def test_zero_total_weight_abstains(self):
        # R3/F14: every source weighs nothing (blocked by credibility, zeroed by
        # relevance, or both). Pooling anyway would fall through pool_sources'
        # zero-total guard, which replaces the weights with a flat 1.0 each — the
        # answer would come, unweighted, from exactly the rows the weighting judged
        # worthless. Abstain instead.
        result = aggregate_pool(
            [0.9, 0.7], [0.0, 0.0], [1.0, 1.0], [False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason == "no_usable_weight"
        assert result.n == 2
        assert result.evidence_mass == 0.0

    def test_zero_total_weight_abstains_even_with_defer_off(self):
        # Distinct from thin evidence: defer_on_thin_evidence controls whether a
        # THIN pool answers with a wide CI, and it is off in prod. A pool with no
        # weight at all is not thin evidence, it is no evidence.
        result = aggregate_pool(
            [0.9], [0.0], [1.0], [False],
            **_aggregate_kwargs(defer_on_thin_evidence=False),
        )
        assert result is not None
        assert result.insufficient_reason == "no_usable_weight"

    def test_one_weighted_source_among_zeroes_still_pools(self):
        # The guard is for a pool with NO usable weight — a single surviving source
        # is thin, not absent, and must still produce an estimate.
        result = aggregate_pool(
            [0.9, -0.9], [0.0, 0.6], [1.0, 1.0], [False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason is None
        assert result.mean < 0

    def test_off_topic_takes_precedence_over_zero_weight(self):
        # Both conditions hold (relevance 0 zeroes the weights too); the off-topic
        # reason is the more informative one and is reported first.
        result = aggregate_pool(
            [0.5, 0.5], [0.0, 0.0], [0.0, 0.0], [False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason == "all_articles_off_topic"

    def test_thin_evidence_deferred_returns_insufficient_reason(self):
        result = aggregate_pool(
            [0.5], [0.01], [1.0], [False],
            **_aggregate_kwargs(defer_on_thin_evidence=True, decisiveness_floor=0.5),
        )
        assert result is not None
        assert result.insufficient_reason == "no_decisive_signal"

    def test_thin_evidence_not_deferred_still_pools_with_widened_ci(self):
        thin = aggregate_pool(
            [0.5], [0.01], [1.0], [False],
            **_aggregate_kwargs(defer_on_thin_evidence=False, decisiveness_floor=0.5),
        )
        solid = aggregate_pool(
            [0.5], [1.0], [1.0], [False],
            **_aggregate_kwargs(defer_on_thin_evidence=False, decisiveness_floor=0.5),
        )
        assert thin is not None and solid is not None
        assert thin.insufficient_reason is None
        assert thin.thin_evidence is True
        assert solid.thin_evidence is False
        assert (thin.ci_high - thin.ci_low) > (solid.ci_high - solid.ci_low)

    def test_matches_pool_sources_directly_when_no_settlement(self):
        stances = [0.3, -0.1, 0.6]
        weights = [0.8, 0.5, 1.2]
        relevances = [0.9, 0.8, 1.0]
        expected_mean, expected_std, expected_ci_low, expected_ci_high = pool_sources(
            stances, weights, clamp_eps=api_settings.logit_clamp,
        )
        result = aggregate_pool(
            stances, weights, relevances, [False, False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason is None
        assert result.mean == pytest.approx(expected_mean)
        assert result.std == pytest.approx(expected_std)
        assert result.ci_low == pytest.approx(expected_ci_low)
        assert result.ci_high == pytest.approx(expected_ci_high)
        assert result.settled is False

    def test_settlement_override_pins_when_enough_agreeing_sources(self):
        result = aggregate_pool(
            [0.9, 0.85, -0.2], [1.0, 1.0, 0.3], [1.0, 1.0, 0.5],
            [True, True, False],
            **_aggregate_kwargs(settlement_min_sources=2),
        )
        assert result is not None
        assert result.settled is True
        assert result.mean == pytest.approx(api_settings.settlement_stance)
        assert result.settled_sources == 2
        assert result.settlement_suppressed is False

    def test_settlement_tie_does_not_pin(self):
        result = aggregate_pool(
            [0.9, -0.9], [1.0, 1.0], [1.0, 1.0], [True, True],
            **_aggregate_kwargs(settlement_min_sources=1),
        )
        assert result is not None
        assert result.settled is False

    def test_settlement_respects_direction_guard(self):
        # Early "won't happen" settlement on an unexpired arrival claim (the
        # F-35 false-pin class) must be suppressed even with enough sources.
        result = aggregate_pool(
            [-0.95, -0.9], [1.0, 1.0], [1.0, 1.0], [True, True],
            **_aggregate_kwargs(
                settlement_min_sources=2,
                claim_direction="arrival",
                claim_deadline="2099-01-01",
            ),
        )
        assert result is not None
        assert result.settled is False
        assert result.settlement_suppressed is True

    def test_below_settlement_threshold_does_not_pin(self):
        result = aggregate_pool(
            [0.9], [1.0], [1.0], [True],
            **_aggregate_kwargs(settlement_min_sources=2),
        )
        assert result is not None
        assert result.settled is False


class TestSourceMassCap:
    """cap_source_mass() bounds how much of a pool's weight one source_id can
    supply (retro#458 Phase 1) — the seam a live pool at 87.4% single-
    aggregator mass motivated. Ships inert (max_source_share=1.0); these
    tests both pin that inert default and, separately, that the mechanism is
    correct once switched on, so enabling it later is not a fresh,
    unreviewed change.
    """

    # ── cap_source_mass() directly ──────────────────────────────────────

    def test_no_source_ids_is_the_identity(self):
        assert cap_source_mass([1.0, 2.0, 3.0], None, 0.3) == [1.0, 2.0, 3.0]

    def test_max_share_one_is_the_identity(self):
        weights = [1.0] * 100
        source_ids = ["a"] * 50 + [f"s{i}" for i in range(50)]
        assert cap_source_mass(weights, source_ids, 1.0) == weights

    def test_fifty_distinct_sources_are_unaffected(self):
        weights = [1.0] * 50
        source_ids = [f"s{i}" for i in range(50)]
        out = cap_source_mass(weights, source_ids, 0.3)
        assert out == pytest.approx(weights)

    def test_fifty_rows_from_one_source_cap_out_at_the_configured_share(self):
        # 50 rows from a single dominant source plus 50 rows each from a
        # distinct source — the shape of the prod finding (one aggregator at
        # 87.4%), scaled down to a clean round-number test.
        weights = [1.0] * 100
        source_ids = ["dominant"] * 50 + [f"s{i}" for i in range(50)]
        out = cap_source_mass(weights, source_ids, 0.3)
        dominant_total = sum(out[:50])
        other_total = sum(out[50:])
        assert dominant_total == pytest.approx(30.0)
        assert other_total == pytest.approx(70.0)
        # The freed mass is spread evenly over the 50 equal-weight survivors.
        assert out[50] == pytest.approx(out[99])

    def test_grand_total_weight_is_preserved(self):
        weights = [3.0, 1.0, 1.0, 1.0, 0.5, 2.0]
        source_ids = ["a", "a", "a", "b", "c", "c"]
        out = cap_source_mass(weights, source_ids, 0.4)
        assert sum(out) == pytest.approx(sum(weights))

    def test_a_capped_group_lands_exactly_on_the_share_boundary(self):
        weights = [10.0, 10.0, 10.0, 1.0, 1.0]
        source_ids = ["a", "a", "a", "b", "c"]
        out = cap_source_mass(weights, source_ids, 0.5)
        assert sum(out[:3]) / sum(out) == pytest.approx(0.5)

    def test_none_source_id_rows_are_singleton_groups_not_lumped_together(self):
        # Two anonymous rows must not be capped together as though they shared
        # an identity neither of them actually carries: combined they are 50%
        # of the pool (would trip a 30% cap if lumped), but each alone is
        # only 25%, under the bar.
        weights = [1.0, 1.0, 1.0, 1.0]
        source_ids = [None, None, "b", "c"]
        out = cap_source_mass(weights, source_ids, 0.3)
        assert out == pytest.approx(weights)

    def test_a_single_source_pool_cannot_be_capped_below_itself(self):
        # No surviving group exists to receive the freed mass, so enforcing
        # the cap would have to shrink the grand total — refused instead.
        weights = [1.0, 1.0, 1.0]
        source_ids = ["only", "only", "only"]
        out = cap_source_mass(weights, source_ids, 0.3)
        assert out == pytest.approx(weights)

    def test_a_mismatched_source_ids_length_is_ignored_rather_than_crashing(self):
        # Defensive: a caller bug must degrade to today's behaviour, not 500 a forecast.
        weights = [1.0, 1.0]
        out = cap_source_mass(weights, ["a"], 0.3)
        assert out == weights

    def test_binding_cap_logs_the_source_id_and_pre_cap_share(self, caplog):
        weights = [3.0, 3.0, 3.0, 1.0]
        source_ids = ["dominant", "dominant", "dominant", "other"]
        with caplog.at_level("INFO"):
            cap_source_mass(weights, source_ids, 0.5)
        assert "event=source_mass_capped" in caplog.text
        assert "source_id=dominant" in caplog.text

    # ── wired into aggregate_pool() ─────────────────────────────────────

    def test_ships_inert_default_moves_no_number_even_with_a_dominant_source(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["dominant"] * 4 + ["other"]
        baseline = aggregate_pool(stances, weights, relevances, settled, **_aggregate_kwargs())
        with_ids = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids,  # max_source_share defaults to 1.0 — still inert
            **_aggregate_kwargs(),
        )
        # max_swing/dominant_source (retro#783) populate from source_ids alone
        # (reporting-only, no separate flag) — see the harmonic-discount
        # version of this test for the full rationale.
        assert with_ids.max_swing is not None
        assert with_ids.dominant_source == "dominant"
        assert with_ids._replace(max_swing=None, dominant_source=None) == baseline

    def test_a_dominant_source_no_longer_swamps_a_minority_dissent_once_capped(self):
        # 4 agreeing rows from one dominant source vs one independent
        # dissenter from a different source, equal per-row weight.
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["dominant"] * 4 + ["other"]
        uncapped = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, **_aggregate_kwargs(),
        )
        capped = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, max_source_share=0.3,
            **_aggregate_kwargs(),
        )
        assert uncapped is not None and capped is not None
        assert capped.mean < uncapped.mean


class TestHarmonicSourceDiscount:
    """harmonic_source_discount_factors() bounds one outlet's influence by
    volume via a 1/i per-row discount (retro#781, source-dependence Rule 2,
    umbrella #779). Ships inert (harmonic_source_discount=False); these tests
    both pin that inert default and, separately, that the mechanism is
    correct once switched on.
    """

    # ── harmonic_source_discount_factors() directly ─────────────────────

    def test_disabled_is_the_identity(self):
        assert harmonic_source_discount_factors(["a", "a", "b"], None, False) is None

    def test_no_source_ids_is_the_identity(self):
        assert harmonic_source_discount_factors(None, None, True) is None

    def test_one_row_per_source_is_all_ones(self):
        source_ids = ["a", "b", "c"]
        assert harmonic_source_discount_factors(source_ids, None, True) == [1.0, 1.0, 1.0]

    def test_undated_rows_discount_by_pool_order(self):
        # No published_dates supplied: every row in the "dominant" group is
        # equally undated, so rank comes from position in the pool.
        source_ids = ["dominant", "dominant", "dominant", "other"]
        out = harmonic_source_discount_factors(source_ids, None, True)
        assert out == pytest.approx([1.0, 0.5, 1 / 3, 1.0])

    def test_most_recent_row_gets_full_weight_regardless_of_pool_order(self):
        source_ids = ["a", "a", "a"]
        # Oldest listed first in the pool, most recent listed last.
        published_dates = ["2026-01-01", "2026-06-01", "2026-09-01"]
        out = harmonic_source_discount_factors(source_ids, published_dates, True)
        assert out == pytest.approx([1 / 3, 0.5, 1.0])

    def test_none_source_id_rows_are_singleton_groups_not_lumped_together(self):
        source_ids = [None, None, "b"]
        out = harmonic_source_discount_factors(source_ids, None, True)
        assert out == pytest.approx([1.0, 1.0, 1.0])

    def test_bounded_influence_property_converges_as_n_grows(self):
        # A pool with N rows from one outlet and 1 row from another: the
        # single outlet's share of total weight must be <= H_N / (H_N + 1)
        # and must not diverge as N grows (the issue's own stated property).
        import math

        def harmonic_number(n: int) -> float:
            return sum(1.0 / i for i in range(1, n + 1))

        for n in (5, 20, 100):
            source_ids = ["dominant"] * n + ["other"]
            out = harmonic_source_discount_factors(source_ids, None, True)
            dominant_total = sum(out[:n])
            other_total = sum(out[n:])
            share = dominant_total / (dominant_total + other_total)
            h_n = harmonic_number(n)
            bound = h_n / (h_n + 1.0)
            assert share <= bound + 1e-9
            assert math.isclose(dominant_total, h_n, rel_tol=1e-9)

    # ── wired into aggregate_pool() ─────────────────────────────────────

    def test_ships_inert_default_moves_no_number_even_with_a_prolific_source(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["prolific"] * 4 + ["other"]
        baseline = aggregate_pool(stances, weights, relevances, settled, **_aggregate_kwargs())
        with_ids = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids,  # harmonic_source_discount defaults to False — still inert
            **_aggregate_kwargs(),
        )
        # max_swing/dominant_source (retro#783) are reporting-only and, unlike
        # harmonic_source_discount, need no separate flag — supplying
        # source_ids alone is enough to populate them, since nothing here
        # changes a weight or the published mean/std/ci. Compare those
        # explicitly rather than folding them into the blanket equality below.
        assert with_ids.max_swing is not None
        assert with_ids.dominant_source == "prolific"
        assert with_ids._replace(max_swing=None, dominant_source=None) == baseline

    def test_a_prolific_source_no_longer_swamps_a_minority_dissent_once_enabled(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["prolific"] * 4 + ["other"]
        off = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, **_aggregate_kwargs(),
        )
        on = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, harmonic_source_discount=True,
            **_aggregate_kwargs(),
        )
        assert off is not None and on is not None
        assert on.mean < off.mean


class TestSourceLineageStrata:
    """source_lineage_stratum_factors() balances pool mass across outlet
    lineage strata (retro#782, source-dependence Rule 3, umbrella #779).
    Ships inert (source_lineage_stratum_balance=False); these tests both pin
    that inert default and, separately, that the mechanism is correct once
    switched on.
    """

    # ── source_lineage_stratum_factors() directly ───────────────────────

    def test_disabled_is_the_identity(self):
        assert source_lineage_stratum_factors(
            ["a", "b"], [1.0, 1.0], {"a": "s1", "b": "s2"}, 0.0, False,
        ) is None

    def test_no_strata_map_is_the_identity(self):
        assert source_lineage_stratum_factors(["a", "b"], [1.0, 1.0], None, 0.0, True) is None

    def test_no_source_ids_is_the_identity(self):
        assert source_lineage_stratum_factors(None, [1.0, 1.0], {"a": "s1"}, 0.0, True) is None

    def test_single_stratum_pool_is_a_noop(self):
        weights = [1.0, 2.0, 3.0]
        source_ids = ["a", "b", "c"]
        strata_map = {"a": "s1", "b": "s1", "c": "s1"}
        out = source_lineage_stratum_factors(source_ids, weights, strata_map, 0.0, True)
        assert out == pytest.approx([1.0, 1.0, 1.0])

    def test_three_outlets_in_one_stratum_get_one_strata_worth_of_vote(self):
        # The issue's own worked example: three Qatari outlets in one stratum
        # vs one independent outlet in another must end up with equal total
        # stratum mass, not 3:1.
        weights = [1.0] * 4
        source_ids = ["qatar1", "qatar2", "qatar3", "other"]
        strata_map = {"qatar1": "QA:en", "qatar2": "QA:en", "qatar3": "QA:en", "other": "US:en"}
        out = source_lineage_stratum_factors(source_ids, weights, strata_map, 0.0, True)
        qatar_total = sum(out[:3])
        other_total = out[3]
        assert qatar_total == pytest.approx(other_total)

    def test_grand_total_weight_is_preserved(self):
        weights = [3.0, 1.0, 1.0, 1.0, 0.5, 2.0]
        source_ids = ["a", "a", "a", "b", "c", "c"]
        strata_map = {"a": "s1", "b": "s2", "c": "s2"}
        out = source_lineage_stratum_factors(source_ids, weights, strata_map, 0.0, True)
        adjusted = [w * f for w, f in zip(weights, out)]
        assert sum(adjusted) == pytest.approx(sum(weights))

    def test_sub_threshold_strata_merge_into_one_shared_other_bucket(self):
        # Two fringe strata each below min_stratum_share must be pooled into
        # ONE "other" bucket competing for a single stratum's worth of mass —
        # not each getting to sneak in as its own stratum.
        weights = [10.0, 10.0, 0.1, 0.1]
        source_ids = ["big1", "big2", "fringe1", "fringe2"]
        strata_map = {"big1": "s1", "big2": "s2", "fringe1": "s3", "fringe2": "s4"}
        out = source_lineage_stratum_factors(source_ids, weights, strata_map, 0.2, True)
        # 3 groups survive: s1, s2, and the merged "other" (s3+s4) -> each
        # gets 1/3 of total mass.
        total = sum(weights)
        assert sum(out[:1]) * weights[0] / total == pytest.approx(1.0 / 3)
        fringe_total = out[2] * weights[2] + out[3] * weights[3]
        assert fringe_total / total == pytest.approx(1.0 / 3)

    def test_unmapped_source_id_is_its_own_singleton_stratum(self):
        # cap_source_mass's convention for the same case: a source_id absent
        # from the map is not lumped in with other unmapped rows.
        weights = [1.0, 1.0, 1.0, 1.0]
        source_ids = ["mapped1", "mapped2", "unmapped1", "unmapped2"]
        strata_map = {"mapped1": "s1", "mapped2": "s1"}
        out = source_lineage_stratum_factors(source_ids, weights, strata_map, 0.0, True)
        # 3 strata present: s1 (mapped1+mapped2), {unmapped1}, {unmapped2}.
        total = sum(weights)
        n_strata = 3
        assert out[2] * weights[2] / total == pytest.approx(1.0 / n_strata)
        assert out[3] * weights[3] / total == pytest.approx(1.0 / n_strata)

    def test_none_source_id_rows_are_singleton_groups_not_lumped_together(self):
        weights = [1.0, 1.0, 1.0, 1.0]
        source_ids = [None, None, "b", "c"]
        strata_map = {"b": "s1", "c": "s2"}
        out = source_lineage_stratum_factors(source_ids, weights, strata_map, 0.0, True)
        total = sum(weights)
        n_strata = 4  # two None singletons + s1 + s2
        for i in range(4):
            assert out[i] * weights[i] / total == pytest.approx(1.0 / n_strata)

    def test_mismatched_source_ids_length_is_ignored_rather_than_crashing(self):
        weights = [1.0, 1.0]
        out = source_lineage_stratum_factors(["a"], weights, {"a": "s1"}, 0.0, True)
        assert out is None

    # ── wired into aggregate_pool() ─────────────────────────────────────

    def test_ships_inert_default_moves_no_number_even_with_a_lopsided_stratum(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["qatar1", "qatar2", "qatar3", "qatar4", "other"]
        strata_map = {"qatar1": "QA:en", "qatar2": "QA:en", "qatar3": "QA:en", "qatar4": "QA:en", "other": "US:en"}
        baseline = aggregate_pool(stances, weights, relevances, settled, **_aggregate_kwargs())
        with_map = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, source_strata_map=strata_map,
            # source_lineage_stratum_balance defaults to False — still inert
            **_aggregate_kwargs(),
        )
        # leave_one_source_out_sensitivity groups by exact source_id, not by
        # stratum — with four DISTINCT qatar source_ids, removing the lone
        # dissenting "other" row (not any single qatar outlet) swings the
        # mean the most, so it — not a qatar source — is reported dominant.
        assert with_map.max_swing is not None
        assert with_map.dominant_source == "other"
        assert with_map._replace(max_swing=None, dominant_source=None) == baseline

    def test_a_lopsided_stratum_no_longer_swamps_a_minority_dissent_once_enabled(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["qatar1", "qatar2", "qatar3", "qatar4", "other"]
        strata_map = {"qatar1": "QA:en", "qatar2": "QA:en", "qatar3": "QA:en", "qatar4": "QA:en", "other": "US:en"}
        off = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, source_strata_map=strata_map,
            **_aggregate_kwargs(),
        )
        on = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, source_strata_map=strata_map,
            source_lineage_stratum_balance=True,
            **_aggregate_kwargs(),
        )
        assert off is not None and on is not None
        assert on.mean < off.mean


class TestEventKeyDependenceCollapse:
    """event_key_collapse_factors() folds same-event echoes to one row's
    worth of weight (retro#780, source-dependence Rule 1, umbrella #779).
    Event-key-only: no attribution/text-Jaccard corroboration required, per
    Mark's 2026-09-03 decision. aggregate_pool()'s own default is off
    (event_key_dependence_collapse=False); Settings ships it on.
    """

    # ── event_key_collapse_factors() directly ───────────────────────────

    def test_disabled_is_the_identity(self):
        assert event_key_collapse_factors([0, 0, 1], [1.0, 1.0, 1.0], False) is None

    def test_no_event_ids_is_the_identity(self):
        assert event_key_collapse_factors(None, [1.0], True) is None
        assert event_key_collapse_factors([], [], True) is None

    def test_mismatched_lengths_is_the_identity(self):
        assert event_key_collapse_factors([0, 1], [1.0, 1.0, 1.0], True) is None

    def test_all_singleton_ids_is_all_ones(self):
        out = event_key_collapse_factors([0, 1, 2], [0.4, 0.9, 0.2], True)
        assert out == [1.0, 1.0, 1.0]

    def test_group_scales_to_max_over_sum(self):
        # Two rows share event 0 (weights 0.6, 0.3); one row is its own
        # event 1. Group 0's total weight (0.9) should shrink to its
        # loudest member's weight (0.6) -- factor 0.6 / 0.9 = 2/3 applied
        # uniformly to both members.
        out = event_key_collapse_factors([0, 0, 1], [0.6, 0.3, 1.0], True)
        assert out == pytest.approx([2 / 3, 2 / 3, 1.0])

    def test_uniform_scaling_preserves_the_groups_weighted_mean_stance(self):
        event_ids = [0, 0, 1]
        stances = [0.8, -0.4, 0.5]
        weights = [0.6, 0.3, 1.0]
        factors = event_key_collapse_factors(event_ids, weights, True)
        collapsed_weights = [w * f for w, f in zip(weights, factors)]
        before = weighted_mean(stances[:2], weights[:2])
        after = weighted_mean(stances[:2], collapsed_weights[:2])
        assert after == pytest.approx(before)
        # And the group's total weight now equals its loudest member's.
        assert sum(collapsed_weights[:2]) == pytest.approx(max(weights[:2]))

    def test_zero_weight_group_left_untouched(self):
        out = event_key_collapse_factors([0, 0], [0.0, 0.0], True)
        assert out == [1.0, 1.0]

    def test_three_way_echo_collapses_to_loudest_member(self):
        out = event_key_collapse_factors([0, 0, 0], [0.2, 0.5, 0.1], True)
        assert out[0] == out[1] == out[2] == pytest.approx(0.5 / 0.8)
        assert 0.2 * out[0] + 0.5 * out[1] + 0.1 * out[2] == pytest.approx(0.5)

    # ── event_group_weights(): how many reports there really are ─────────

    def test_group_weights_sum_per_event(self):
        assert event_group_weights([0, 0, 1], [0.4, 0.2, 1.0], True) == pytest.approx([0.6, 1.0])

    def test_group_weights_are_the_rows_when_the_collapse_does_nothing(self):
        assert event_group_weights([0, 0], [0.5, 0.5], False) == [0.5, 0.5]
        assert event_group_weights(None, [0.5, 0.5], True) == [0.5, 0.5]
        assert event_group_weights([0], [0.5, 0.5], True) == [0.5, 0.5]

    # ── wired into aggregate_pool() ───────────────────────────────────────

    def test_ships_inert_default_moves_no_number_even_with_an_echoing_pool(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        event_ids = [0, 0, 0, 0, 1]  # 4 rows echo one event, 1 is distinct
        baseline = aggregate_pool(stances, weights, relevances, settled, **_aggregate_kwargs())
        with_ids = aggregate_pool(
            stances, weights, relevances, settled,
            event_key_ids=event_ids,  # event_key_dependence_collapse defaults to False
            **_aggregate_kwargs(),
        )
        assert with_ids == baseline

    def test_echoing_pool_moves_toward_the_dissenter_once_enabled(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        event_ids = [0, 0, 0, 0, 1]
        off = aggregate_pool(
            stances, weights, relevances, settled,
            event_key_ids=event_ids, **_aggregate_kwargs(),
        )
        on = aggregate_pool(
            stances, weights, relevances, settled,
            event_key_ids=event_ids, event_key_dependence_collapse=True,
            **_aggregate_kwargs(),
        )
        assert off is not None and on is not None
        assert on.mean < off.mean

    def test_composes_with_harmonic_discount_rule_1_runs_first(self):
        # Once the four echoing rows collapse to one row's worth of weight,
        # the harmonic per-source discount (retro#781) has nothing left to
        # discount within that group -- it should see one already-collapsed
        # "voice" from `source_id="prolific"`, not four.
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        event_ids = [0, 0, 0, 0, 1]
        source_ids = ["prolific"] * 4 + ["other"]
        both_on = aggregate_pool(
            stances, weights, relevances, settled,
            event_key_ids=event_ids, event_key_dependence_collapse=True,
            source_ids=source_ids, harmonic_source_discount=True,
            **_aggregate_kwargs(),
        )
        collapse_only = aggregate_pool(
            stances, weights, relevances, settled,
            event_key_ids=event_ids, event_key_dependence_collapse=True,
            **_aggregate_kwargs(),
        )
        assert both_on is not None and collapse_only is not None
        # The harmonic discount composing on top still moves the mean
        # further toward the dissenter (each of the 4 collapsed-weight rows
        # is additionally ranked 1..4 by pool order within its source).
        assert both_on.mean <= collapse_only.mean


class TestLeaveOneSourceOutSensitivity:
    """leave_one_source_out_sensitivity() (retro#783, source-dependence Rule
    4, umbrella #779) — reporting only, the acceptance test for rules 1-3.
    Always-on (no feature flag): it never changes a weight or mean, so it
    carries no republish-sweep obligation."""

    # ── leave_one_source_out_sensitivity() directly ─────────────────────

    def test_no_source_ids_is_none(self):
        assert leave_one_source_out_sensitivity(
            [0.5, -0.5], [1.0, 1.0], None, clamp_eps=0.01,
        ) == (None, None)

    def test_mismatched_length_is_none(self):
        assert leave_one_source_out_sensitivity(
            [0.5, -0.5], [1.0, 1.0], ["a"], clamp_eps=0.01,
        ) == (None, None)

    def test_single_source_is_none_not_zero(self):
        # Zeroing the only source's weight would make pool_sources fall back
        # to flat weighting on that same lone row and reproduce the original
        # mean — reporting that as max_swing=0.0 would hide total dependence
        # on one outlet, the exact case this function exists to flag.
        result = leave_one_source_out_sensitivity(
            [0.9, 0.9], [1.0, 1.0], ["only", "only"], clamp_eps=0.01,
        )
        assert result == (None, None)

    def test_two_equal_sources_agreeing_have_zero_swing(self):
        max_swing, dominant = leave_one_source_out_sensitivity(
            [0.5, 0.5], [1.0, 1.0], ["a", "b"], clamp_eps=0.01,
        )
        assert max_swing == pytest.approx(0.0, abs=1e-9)
        assert dominant is None

    def test_one_dominant_dissenting_source_is_flagged(self):
        # Four rows from "a" all agreeing, one row from "b" dissenting: "a"
        # is not just prolific here but also unanimous, so removing it should
        # swing the needle the most and be named as dominant.
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        source_ids = ["a", "a", "a", "a", "b"]
        max_swing, dominant = leave_one_source_out_sensitivity(
            stances, weights, source_ids, clamp_eps=0.01,
        )
        full_mean, _, _, _ = pool_sources(stances, weights, clamp_eps=0.01)
        without_a_mean, _, _, _ = pool_sources(
            stances, [0.0, 0.0, 0.0, 0.0, 1.0], clamp_eps=0.01,
        )
        assert dominant == "a"
        assert max_swing == pytest.approx(abs(full_mean - without_a_mean))

    def test_zero_weight_rows_never_form_their_own_group(self):
        # A row with source_id set but weight already zeroed (e.g. by an
        # upstream gate) must not count toward "how many distinct sources
        # does this pool have" — it carries no voting influence to remove.
        max_swing, dominant = leave_one_source_out_sensitivity(
            [0.5, -0.5, 0.2], [1.0, 1.0, 0.0], ["a", "b", "c"], clamp_eps=0.01,
        )
        assert dominant in ("a", "b")

    # ── wired into aggregate_pool() ──────────────────────────────────────

    def test_none_on_an_abstained_result(self):
        result = aggregate_pool(
            [0.9, 0.7], [0.0, 0.0], [1.0, 1.0], [False, False],
            source_ids=["a", "b"], **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason == "no_usable_weight"
        assert result.max_swing is None
        assert result.dominant_source is None

    def test_none_without_source_ids(self):
        result = aggregate_pool(
            [0.9, 0.9, 0.9, 0.9, -0.9], [1.0] * 5, [0.7] * 5, [False] * 5,
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.max_swing is None
        assert result.dominant_source is None

    def test_populated_on_a_normal_pooled_result(self):
        stances = [0.9, 0.9, 0.9, 0.9, -0.9]
        weights = [1.0] * 5
        relevances = [0.7] * 5
        settled = [False] * 5
        source_ids = ["a", "a", "a", "a", "b"]
        result = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids, **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.dominant_source == "a"
        assert result.max_swing is not None and result.max_swing > 0.0

    def test_measured_before_the_settlement_override_not_after(self):
        # A pool that pools AND then pins (decision.direction is not None):
        # max_swing must describe the pre-pin estimation-lane needle, not the
        # pinned mean the settlement override replaces it with.
        stances = [0.9, 0.9, -0.9]
        weights = [1.0, 1.0, 1.0]
        relevances = [1.0, 1.0, 1.0]
        settled = [True, True, True]
        source_ids = ["a", "a", "b"]
        result = aggregate_pool(
            stances, weights, relevances, settled,
            source_ids=source_ids,
            **_aggregate_kwargs(settlement_min_sources=2, settlement_stance=1.0),
        )
        assert result is not None
        assert result.settled is True
        assert result.mean == pytest.approx(1.0)  # the pin
        assert result.max_swing is not None
        # The pinned mean is 1.0; a swing measured against the pin itself
        # would be ~0 for removing "b" (the dissenter already outvoted) —
        # measured pre-pin it must be strictly positive.
        assert result.max_swing > 0.0


class TestPoolReportingFields:
    """n_eff / age_adjusted_mass on PoolAggregateResult (retro#458 Phase 2) —
    reporting-only additions, nothing here feeds back into mean/std/ci."""

    def test_n_eff_matches_effective_sample_size_of_the_voting_weights(self):
        weights = [1.0, 0.5, 0.25]
        result = aggregate_pool(
            [0.5, 0.3, -0.1], weights, [1.0, 1.0, 1.0], [False, False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.n_eff == pytest.approx(effective_sample_size(weights))

    def test_n_eff_is_populated_on_an_abstained_result_too(self):
        # evidence_mass/thin_evidence ride along on an abstained result
        # (F14/no_usable_weight); n_eff does the same.
        result = aggregate_pool(
            [0.9, 0.7], [0.0, 0.0], [1.0, 1.0], [False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.insufficient_reason == "no_usable_weight"
        assert result.n_eff == pytest.approx(effective_sample_size([0.0, 0.0]))

    def test_age_adjusted_mass_falls_back_to_evidence_mass_without_the_param(self):
        result = aggregate_pool(
            [0.5, 0.3], [0.8, 0.6], [1.0, 1.0], [False, False],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.age_adjusted_mass == pytest.approx(result.evidence_mass)

    def test_age_adjusted_mass_uses_the_supplied_weights_when_given(self):
        result = aggregate_pool(
            [0.5, 0.3], [0.8, 0.6], [1.0, 1.0], [False, False],
            age_adjusted_weights=[1.2, 0.9],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.age_adjusted_mass == pytest.approx(2.1)
        # Independent of evidence_mass, which still reads the voting weights.
        assert result.evidence_mass == pytest.approx(1.4)

    def test_age_adjusted_mass_is_ge_evidence_mass_when_recency_decayed_the_pool(self):
        """The sanity invariant: removing recency decay can only ever increase
        weight relative to the recency-discounted sum, never decrease it.
        Exercised with a real decay gap (a half-life-scale-old article), not a
        same-day pool where the two would trivially tie."""
        credibility, evidence_weight, relevance = 1.0, 0.6, 1.0
        article_date = "2026-06-01"
        ref_date = "2026-08-08"  # well past one recency half-life
        rweight = recency_weight(
            article_date, ref_date, api_settings.recency_half_life_days,
            floor=api_settings.recency_floor,
        )
        assert rweight < 1.0, "fixture must actually exercise time decay"
        decayed_weight = credibility * evidence_weight * rweight
        undecayed_weight = credibility * evidence_weight  # recency forced to 1.0

        result = aggregate_pool(
            [0.6], [decayed_weight], [relevance], [False],
            age_adjusted_weights=[undecayed_weight],
            **_aggregate_kwargs(),
        )
        assert result is not None
        assert result.age_adjusted_mass >= result.evidence_mass
        assert result.age_adjusted_mass == pytest.approx(undecayed_weight)
        assert result.evidence_mass == pytest.approx(decayed_weight)


class TestEffectiveSampleSize:
    """Kish's n_eff — defect (a) of F16 / retro#365."""

    def test_equal_weights_give_exactly_n(self):
        assert effective_sample_size([0.6] * 4) == pytest.approx(4.0)

    def test_single_source_is_one(self):
        assert effective_sample_size([0.7]) == pytest.approx(1.0)

    def test_near_weightless_rows_buy_almost_nothing(self):
        # The attack (a) exists to stop: pad a real pool with rows that carry
        # no weight and the raw count would shrink the standard error by ~sqrt.
        padded = effective_sample_size([1.0, 1.0] + [1e-9] * 98)
        assert padded == pytest.approx(2.0, abs=1e-3)

    def test_a_blocked_row_does_not_count(self):
        # B15's shape: one real source, one zeroed by credibility.
        assert effective_sample_size([0.0, 0.6]) == pytest.approx(1.0)

    def test_never_exceeds_n_and_never_below_one(self):
        for weights in ([0.1, 0.2, 0.3], [5.0, 0.001], [1.0] * 7, [0.0, 0.0]):
            assert 1.0 <= effective_sample_size(weights) <= len(weights)

    def test_degenerate_inputs_fall_back_to_the_row_count(self):
        # Mirrors pool_sources' zero-total guard, which flattens to 1.0 each.
        assert effective_sample_size([0.0, 0.0, 0.0]) == pytest.approx(3.0)
        assert effective_sample_size([]) == 0.0


class TestCappedWeightCount:
    """k = Σ min(wᵢ, cap) / cap — the volume half of the floor divisor (retro#382)."""

    def test_equal_low_mass_rows_count_by_mass_not_by_row(self):
        # The C15 shape: fifty rows at w=0.02 carry one strong row's worth of
        # evidence, so they count as two capped rows — not fifty.
        assert capped_weight_count([0.02] * 50, 0.5) == pytest.approx(2.0)

    def test_a_row_at_or_above_the_cap_counts_as_exactly_one(self):
        assert capped_weight_count([5.0, 2.0, 0.5], 0.5) == pytest.approx(3.0)

    def test_unbounded_below_one_which_is_why_callers_take_the_min(self):
        # Not a sample size on its own: a single sub-cap row counts below 1,
        # and widen_ci_for_unresolved_dispersion's max(n_eff, 1.0) absorbs it.
        assert capped_weight_count([0.1], 0.5) == pytest.approx(0.2)

    def test_rejects_a_non_positive_cap(self):
        with pytest.raises(ValueError):
            capped_weight_count([0.5], 0.0)


class TestDispersionFloor:
    """The unanimity floor — defect (b) of F16 / retro#365."""

    def test_unanimous_pool_no_longer_publishes_a_point(self):
        result = aggregate_pool([0.4] * 4, [0.6] * 4, [1.0] * 4, [False] * 4,
                                **_aggregate_kwargs())
        assert result is not None
        assert result.ci_high - result.ci_low > 0.15
        assert result.ci_low < result.mean < result.ci_high

    def test_single_strong_source_pays_the_floor_undivided(self):
        one = aggregate_pool([0.75], [1.0], [1.0], [False], **_aggregate_kwargs())
        four = aggregate_pool([0.75] * 4, [1.0] * 4, [1.0] * 4, [False] * 4,
                              **_aggregate_kwargs())
        assert one is not None and four is not None
        # n_eff 1 vs 4 ⇒ the floor halves. This is the decay property; without
        # it the floor would be a flat minimum and unanimity would never pay off.
        assert (one.ci_high - one.ci_low) == pytest.approx(
            2.0 * (four.ci_high - four.ci_low), rel=1e-3
        )

    def test_the_floor_never_narrows_a_dispersed_pool(self):
        stances = [0.9, 0.1, -0.4, 0.6]
        floored = aggregate_pool(stances, [1.0] * 4, [1.0] * 4, [False] * 4,
                                 **_aggregate_kwargs())
        off = aggregate_pool(stances, [1.0] * 4, [1.0] * 4, [False] * 4,
                             **_aggregate_kwargs(pool_dispersion_floor=0.0))
        assert floored is not None and off is not None
        assert floored.ci_low == off.ci_low
        assert floored.ci_high == off.ci_high

    def test_widths_decay_monotonically_with_effective_n(self):
        widths = []
        for k in range(1, 9):
            r = aggregate_pool([0.4] * k, [0.6] * k, [1.0] * k, [False] * k,
                               **_aggregate_kwargs())
            assert r is not None
            widths.append(r.ci_high - r.ci_low)
        assert widths == sorted(widths, reverse=True)
        assert all(a > b for a, b in zip(widths, widths[1:]))

    def test_equal_weight_row_volume_no_longer_buys_floor_decay(self):
        """C15 / retro#382: N identical low-mass rows are perfectly equal-weight,
        so Kish n_eff is exactly N and the floor used to shrink by √N on volume
        alone. With min(n_eff, k) the band must match the pool carrying the same
        mass in honest full-weight rows."""
        spam = aggregate_pool([0.4] * 50, [0.02] * 50, [1.0] * 50, [False] * 50,
                              **_aggregate_kwargs())
        honest = aggregate_pool([0.4] * 2, [0.5] * 2, [1.0] * 2, [False] * 2,
                                **_aggregate_kwargs())
        assert spam is not None and honest is not None
        assert (spam.ci_high - spam.ci_low) == pytest.approx(
            honest.ci_high - honest.ci_low, rel=1e-6
        )

    def test_zero_disables_the_floor(self):
        r = aggregate_pool([0.4] * 4, [0.6] * 4, [1.0] * 4, [False] * 4,
                           **_aggregate_kwargs(pool_dispersion_floor=0.0))
        assert r is not None
        # The pre-F16 behaviour, ULP noise aside: unanimity reads as precision.
        assert r.ci_high - r.ci_low < 1e-9

    def test_the_floor_never_moves_the_mean(self):
        """The load-bearing safety property: F16 is an interval change only."""
        cases = [
            ([0.4] * 4, [0.6] * 4),
            ([0.75], [1.0]),
            ([-0.9, 0.6], [0.0, 0.6]),
            ([0.8, 0.8, 0.75, 0.8], [1.0] * 4),
            ([0.98, -0.98], [2.0, 0.001]),
            ([0.0] * 3, [0.3, 0.3, 0.3]),
        ]
        for stances, weights in cases:
            n = len(stances)
            on = aggregate_pool(stances, weights, [1.0] * n, [False] * n,
                                **_aggregate_kwargs())
            off = aggregate_pool(stances, weights, [1.0] * n, [False] * n,
                                 **_aggregate_kwargs(pool_dispersion_floor=0.0))
            assert on is not None and off is not None
            assert on.mean == off.mean, f"mean moved for {stances}/{weights}"

    def test_the_floor_does_not_stack_on_thin_evidence_widening(self):
        """A thin *and* unanimous pool must not be charged twice — the floor is
        a min/max against the widened band, not an addition to it."""
        thin = _aggregate_kwargs()
        r = aggregate_pool([0.4], [0.05], [1.0], [False], **thin)
        off = aggregate_pool([0.4], [0.05], [1.0], [False],
                             **_aggregate_kwargs(pool_dispersion_floor=0.0))
        assert r is not None and off is not None
        assert r.thin_evidence is True
        # Thin widening already dominates the floor here, so the band is
        # untouched by it.
        assert r.ci_low == off.ci_low
        assert r.ci_high == off.ci_high

    def test_widened_band_respects_the_pooling_clamp(self):
        """Defect (c): the widening term used to be the only path to a literal
        0%–100% interval, endpoints the estimator's own clamp calls unreachable."""
        r = aggregate_pool([0.0], [0.001], [1.0], [False], **_aggregate_kwargs())
        assert r is not None
        assert r.ci_low >= -0.98 - 1e-9
        assert r.ci_high <= 0.98 + 1e-9


# --- Relevance band weights (retro#394) -------------------------------------

class TestRelevanceBandWeights:
    """The gatekeeper emits four band EDGE LABELS, not a gradient — zero mass in
    (0.60, 0.70) across 84,254 judgments — so ``relevance ** 2`` was arithmetic on a
    categorical value. The table replaces the exponent; it must not move any number yet."""

    def test_is_a_strict_no_op_against_the_old_expression(self):
        # THE load-bearing property of this change. Every band the gatekeeper has ever
        # emitted must weigh exactly what squaring produced, or this "refactor" silently
        # re-weighted the live pool. Chosen weights need outcome data (retro#393: n=6),
        # so today the only defensible values are the current ones.
        from forecast_api.aggregation import RELEVANCE_BAND_WEIGHTS, relevance_weight

        for band, weight in RELEVANCE_BAND_WEIGHTS.items():
            assert weight == pytest.approx(band ** 2), f"band {band} would be re-weighted"
            assert relevance_weight(band) == pytest.approx(band ** 2)

    def test_covers_every_band_the_gatekeeper_actually_emits(self):
        # The 13 observed values, from the 84,254-judgment histogram in retro#394. A band
        # missing here falls through to the square — correct, but it would mean the table
        # is not actually the tuning surface it claims to be.
        from forecast_api.aggregation import RELEVANCE_BAND_WEIGHTS

        observed = [0.0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 1.0]
        assert sorted(RELEVANCE_BAND_WEIGHTS) == observed

    def test_off_band_values_fall_back_to_squaring_rather_than_rounding(self):
        # A model change (or a caller-supplied verdict from a different judge) can produce
        # a value the table has never seen. Snapping it to a neighbouring band would be a
        # quiet re-weighting; squaring is the documented, unchanged behaviour.
        from forecast_api.aggregation import relevance_weight

        assert relevance_weight(0.63) == pytest.approx(0.63 ** 2)
        assert relevance_weight(0.777) == pytest.approx(0.777 ** 2)

    def test_weights_are_monotone_in_the_band(self):
        # Whatever the numbers become, a more relevant article must never count less.
        from forecast_api.aggregation import RELEVANCE_BAND_WEIGHTS

        bands = sorted(RELEVANCE_BAND_WEIGHTS)
        weights = [RELEVANCE_BAND_WEIGHTS[b] for b in bands]
        assert weights == sorted(weights)


class TestEvidenceWindowShadow:
    """retro#545 slice (iii): the evidence window
    (``[claim_created_at − lookback, deadline]``, Gate-0 decision 2026-08-19,
    enforced 2026-08-26). A row dated outside the window has its weight
    zeroed in the pooled estimate; it is still reported (event log,
    ``evidence_window_outside_rows``) and still counted in ``n``.
    """

    def _outside(self, **kw):
        from forecast_api.aggregation import evidence_window_outside
        defaults = dict(
            n=3,
            settlement_event_dates=None,
            published_dates=["2026-05-01", "2026-06-01", "2026-07-01"],
            claim_created_at="2026-06-01",
            claim_deadline="2026-12-31",
            claim_archetype="diffuse",
            lookback_days=30,
        )
        defaults.update(kw)
        return evidence_window_outside(**defaults)

    def test_row_before_the_lookback_is_flagged(self):
        # created 06-01, lookback 30 ⇒ window opens 05-02; a 05-01 row is out,
        # 06-01 and 07-01 are in.
        assert self._outside() == ((0, "before_window"),)

    def test_row_inside_the_lookback_is_kept(self):
        # The lookback exists to keep precursor coverage: 05-15 is pre-creation
        # but inside the 30 days, so it is NOT the adjacent-event class.
        assert self._outside(published_dates=["2026-05-15"], n=1) == ()

    def test_event_date_outranks_published_date(self):
        # An in-window article reporting an out-of-window event is the
        # adjacent-event shape itself — the event date is the evidence's date.
        assert self._outside(
            n=1,
            settlement_event_dates=["2026-03-01"],
            published_dates=["2026-06-15"],
        ) == ((0, "before_window"),)

    def test_row_past_the_deadline_is_flagged(self):
        assert self._outside(published_dates=["2027-01-15"], n=1) == (
            (0, "after_deadline"),
        )

    def test_undated_row_is_skipped(self):
        # Fail-open on absent metadata: no date at all is not evidence against
        # the window.
        assert self._outside(published_dates=[None], n=1) == ()
        assert self._outside(published_dates=None, n=1) == ()

    def test_scheduled_archetype_is_out_of_scope(self):
        # The decision bounds non-scheduled archetypes only; scheduled already
        # consults claim_created_at in settlement_vote_validity.
        assert self._outside(claim_archetype="scheduled") == ()

    def test_missing_created_at_disables_the_check(self):
        assert self._outside(claim_created_at=None) == ()

    def test_negative_lookback_is_the_kill_switch(self):
        assert self._outside(lookback_days=-1) == ()

    def test_missing_deadline_leaves_the_upper_edge_open(self):
        assert self._outside(
            published_dates=["2027-06-01"], n=1, claim_deadline=None,
        ) == ()

    def _pool(self, weights=(1.0, 1.0), **kw):
        defaults = dict(
            relevance_weight_floor=0.0,
            decisiveness_floor=0.0,
            thin_evidence_ci_inflation=0.0,
            defer_on_thin_evidence=False,
            settlement_min_sources=2,
            settlement_stance=0.97,
            logit_clamp=0.02,
            pool_dispersion_floor=0.0,
            claim_created_at="2026-06-01",
            claim_deadline="2026-12-31",
            claim_archetype="diffuse",
            published_dates=["2026-01-01", "2026-07-01"],
        )
        defaults.update(kw)
        return aggregate_pool(
            [0.6, 0.4], list(weights), [0.8, 0.8], [False, False], **defaults,
        )

    def test_aggregate_pool_excludes_the_row_from_the_estimate(self):
        enforced = self._pool(evidence_window_lookback_days=30)
        baseline = self._pool()
        zeroed = self._pool(weights=(0.0, 1.0))
        assert enforced.evidence_window_outside_rows == ((0, "before_window"),)
        assert baseline.evidence_window_outside_rows == ()
        # Enforced: excluding row 0 via the window is equivalent to zeroing
        # its weight directly (R3 — missing/inapplicable data never
        # increases influence, same shape as F14's zero-weight rows).
        assert enforced._replace(evidence_window_outside_rows=()) == zeroed
        # And the estimate genuinely moved off the unfiltered baseline.
        assert enforced.mean != baseline.mean

    def test_aggregate_pool_reports_on_an_abstaining_pool(self):
        # Computed on every branch, like n_eff — an abstained pool still has a
        # window worth measuring.
        agg = self._pool(
            evidence_window_lookback_days=30,
            relevance_weight_floor=10.0,
        )
        assert agg.insufficient_reason == "all_articles_off_topic"
        assert agg.evidence_window_outside_rows == ((0, "before_window"),)
