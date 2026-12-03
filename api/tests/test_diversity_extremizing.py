"""Mandatory mathematical invariants & integration tests for unified burst collapse
and concave excess-information extremizing (Delta I_eff).
"""

from __future__ import annotations

import math

import pytest

from forecast_api import forecaster
from forecast_api.aggregation import (
    MECH_OBSERVED_FACT,
    MECH_OFFICIAL_VOICE,
    MECH_QUANT,
    MECH_REPORTING,
    aggregate_pool,
    classify_evidence_mechanism,
    compute_excess_corroboration,
)
from forecast_api.clustering import (
    cluster_burst_and_parent,
    extract_parent_signature,
)
from forecast_api.config import settings as api_settings
from forecast_api.models import ClaimDetail, PoolAggregateRequest, PoolSourceInput, Voice


def _base_agg_kwargs() -> dict:
    return dict(
        relevance_weight_floor=0.05,
        decisiveness_floor=0.5,
        thin_evidence_ci_inflation=0.5,
        defer_on_thin_evidence=False,
        settlement_min_sources=2,
        settlement_stance=0.94,
        logit_clamp=0.01,
        pool_dispersion_floor=0.05,
    )


def test_default_eta_zero_bit_identical():
    """With diversity_extremize_eta=0.0 and burst_collapse_enabled=False, output is bit-identical."""
    stances = [0.6, 0.5, -0.2, 0.7]
    weights = [1.0, 0.8, 0.4, 1.5]
    relevances = [0.9, 0.8, 0.7, 0.9]
    settled = [False, False, False, False]
    event_keys = [0, 0, 1, 2]

    baseline = aggregate_pool(
        stances, weights, relevances, settled,
        event_key_ids=event_keys,
        event_key_dependence_collapse=True,
        **_base_agg_kwargs(),
    )
    with_inert_flags = aggregate_pool(
        stances, weights, relevances, settled,
        event_key_ids=event_keys,
        event_key_dependence_collapse=True,
        burst_cluster_ids=(0, 0, 1, 2),
        burst_collapse_enabled=False,
        mechanism_categories=[MECH_OBSERVED_FACT, MECH_OBSERVED_FACT, MECH_REPORTING, MECH_QUANT],
        diversity_extremize_eta=0.0,
        diversity_scale_s0=1.0,
        diversity_alpha_max=2.2,
        **_base_agg_kwargs(),
    )
    assert baseline is not None and with_inert_flags is not None
    assert baseline.mean == with_inert_flags.mean
    assert baseline.std == with_inert_flags.std
    assert baseline.ci_low == with_inert_flags.ci_low
    assert baseline.ci_high == with_inert_flags.ci_high
    assert baseline.evidence_mass == with_inert_flags.evidence_mass
    assert with_inert_flags.n_eff_event is None
    assert with_inert_flags.echo_ratio is None


@pytest.mark.parametrize("weight", [0.25, 1.0, 4.0, 10.0])
def test_single_cluster_zero_lift(weight: float):
    """A single cluster of ANY weight yields Delta I_eff == 0.0 and alpha == 1.0."""
    res = compute_excess_corroboration(
        stances=[0.5],
        post_collapse_weights=[weight],
        cluster_ids=[0],
        mechanism_categories=[MECH_QUANT],
        eta=0.35,
        scale_s0=1.0,
        alpha_max=2.2,
    )
    assert res.delta_i_eff == 0.0
    assert res.alpha == 1.0
    assert res.n_ev_clusters == 1


def test_twenty_echoed_copies_zero_lift():
    """20 echoed copies within Delta_burst (or sharing voice.attributed_to) collapse to G_ev=1, alpha=1.0."""
    n = 20
    stances = [0.5] * n
    weights = [1.0] * n
    relevances = [0.9] * n
    settled = [False] * n
    dates = [f"2026-07-01T{h:02d}:00:00Z" for h in range(n)]
    emb = [1.0, 0.0, 0.0, 0.0]
    claims = [
        [ClaimDetail(
            claim="Poll shows 75%",
            stance=0.5,
            certainty=0.9,
            claim_strength=0.9,
            evidence_class="cited_probability",
            voice=Voice(kind="wire", attributed_to="Reuters"),
        )]
        for _ in range(n)
    ]
    parent_sigs = [extract_parent_signature(c) for c in claims]
    mechs = [classify_evidence_mechanism(c) for c in claims]
    burst_ids, stats = cluster_burst_and_parent(
        stances,
        dates,
        parent_signatures=parent_sigs,
        event_keys=[None] * n,
        categories=mechs,
        embeddings=[emb] * n,
        semantic_threshold=0.82,
        burst_window_hours=48.0,
    )
    assert stats.clusters == 1
    assert len(set(burst_ids)) == 1

    agg = aggregate_pool(
        stances, weights, relevances, settled,
        burst_cluster_ids=burst_ids,
        burst_collapse_enabled=True,
        mechanism_categories=mechs,
        diversity_extremize_eta=0.35,
        diversity_scale_s0=1.0,
        diversity_alpha_max=2.2,
        **_base_agg_kwargs(),
    )
    assert agg is not None
    assert agg.delta_i_eff == 0.0
    assert agg.extremize_alpha == 1.0
    assert agg.n_eff_event == pytest.approx(1.0)
    assert agg.echo_ratio == pytest.approx(19.0 / 20.0)
    assert agg.mean == pytest.approx(0.5, abs=1e-6)


def test_strict_monotonicity_poll_vs_report():
    """Starting from [QUANT=4.0, FACT=1.0, OFFICIAL=1.0]:
    - Adding a 2nd independent QUANT=4.0 strictly increases Delta I_eff MORE than adding a 1st REPORTING=0.6.
    - Adding ANY positive corroborating cluster in ANY bucket strictly increases Delta I_eff
      (including when the new cluster is heavier than the previous anchor).
    """
    base_res = compute_excess_corroboration(
        stances=[0.5, 0.5, 0.5],
        post_collapse_weights=[4.0, 1.0, 1.0],
        cluster_ids=[0, 1, 2],
        mechanism_categories=[MECH_QUANT, MECH_OBSERVED_FACT, MECH_OFFICIAL_VOICE],
        eta=0.35,
    )
    assert base_res.delta_i_eff == pytest.approx(math.log(2.0) + math.log(2.0), rel=1e-6)

    plus_report = compute_excess_corroboration(
        stances=[0.5, 0.5, 0.5, 0.5],
        post_collapse_weights=[4.0, 1.0, 1.0, 0.6],
        cluster_ids=[0, 1, 2, 3],
        mechanism_categories=[MECH_QUANT, MECH_OBSERVED_FACT, MECH_OFFICIAL_VOICE, MECH_REPORTING],
        eta=0.35,
    )
    plus_poll = compute_excess_corroboration(
        stances=[0.5, 0.5, 0.5, 0.5],
        post_collapse_weights=[4.0, 1.0, 1.0, 4.0],
        cluster_ids=[0, 1, 2, 3],
        mechanism_categories=[MECH_QUANT, MECH_OBSERVED_FACT, MECH_OFFICIAL_VOICE, MECH_QUANT],
        eta=0.35,
    )
    assert plus_report.delta_i_eff > base_res.delta_i_eff
    assert plus_poll.delta_i_eff > plus_report.delta_i_eff

    # New cluster heavier than previous anchor ([1.0, 1.0] -> [1.0, 1.0, 4.0]) must still strictly increase!
    two_facts = compute_excess_corroboration(
        stances=[0.5, 0.5],
        post_collapse_weights=[1.0, 1.0],
        cluster_ids=[0, 1],
        mechanism_categories=[MECH_OBSERVED_FACT, MECH_OBSERVED_FACT],
        eta=0.35,
    )
    two_facts_plus_heavy = compute_excess_corroboration(
        stances=[0.5, 0.5, 0.5],
        post_collapse_weights=[1.0, 1.0, 4.0],
        cluster_ids=[0, 1, 2],
        mechanism_categories=[MECH_OBSERVED_FACT, MECH_OBSERVED_FACT, MECH_OBSERVED_FACT],
        eta=0.35,
    )
    assert two_facts_plus_heavy.delta_i_eff > two_facts.delta_i_eff


def test_within_category_saturation():
    """After 4 independent QUANT=4.0 clusters, adding a 1st OBSERVED_FACT=1.0 yields
    strictly larger marginal Delta I_eff than adding a 5th QUANT=4.0.
    """
    four_polls = compute_excess_corroboration(
        stances=[0.5] * 4,
        post_collapse_weights=[4.0] * 4,
        cluster_ids=[0, 1, 2, 3],
        mechanism_categories=[MECH_QUANT] * 4,
        eta=0.35,
    )
    five_polls = compute_excess_corroboration(
        stances=[0.5] * 5,
        post_collapse_weights=[4.0] * 5,
        cluster_ids=[0, 1, 2, 3, 4],
        mechanism_categories=[MECH_QUANT] * 5,
        eta=0.35,
    )
    four_polls_plus_fact = compute_excess_corroboration(
        stances=[0.5] * 5,
        post_collapse_weights=[4.0, 4.0, 4.0, 4.0, 1.0],
        cluster_ids=[0, 1, 2, 3, 4],
        mechanism_categories=[MECH_QUANT, MECH_QUANT, MECH_QUANT, MECH_QUANT, MECH_OBSERVED_FACT],
        eta=0.35,
    )
    marginal_5th_poll = five_polls.delta_i_eff - four_polls.delta_i_eff
    marginal_1st_fact = four_polls_plus_fact.delta_i_eff - four_polls.delta_i_eff
    assert marginal_1st_fact > marginal_5th_poll


def test_opinion_never_extremizes():
    """20 independent opinion clusters yield Delta I_eff == 0.0 and alpha == 1.0."""
    n = 20
    mechs = [classify_evidence_mechanism([ClaimDetail(claim="Op", stance=0.6, certainty=0.7, evidence_class="opinion")]) for _ in range(n)]
    assert all(m is None for m in mechs)
    res = compute_excess_corroboration(
        stances=[0.6] * n,
        post_collapse_weights=[0.25] * n,
        cluster_ids=list(range(n)),
        mechanism_categories=mechs,
        eta=0.5,
    )
    assert res.delta_i_eff == 0.0
    assert res.alpha == 1.0
    assert res.n_ev_clusters == 0


def test_root_anchored_prevents_multiday_chaining():
    """Three identical-embedding rows spaced 30h apart: row 0 & 1 merge (30h <= 48h),
    row 2 (60h from t_root) starts a new cluster instead of chaining across days.
    """
    emb = [1.0, 0.0, 0.0]
    ids, _ = cluster_burst_and_parent(
        stances=[0.6, 0.6, 0.6],
        published_dates=[
            "2026-07-01T00:00:00Z",
            "2026-07-02T06:00:00Z",  # +30h from root
            "2026-07-03T12:00:00Z",  # +60h from root (> 48h)
        ],
        parent_signatures=[None, None, None],
        event_keys=[None, None, None],
        embeddings=[emb, emb, emb],
        semantic_threshold=0.82,
        burst_window_hours=48.0,
    )
    assert ids[0] == ids[1]
    assert ids[2] != ids[0]


def test_parent_source_contradiction_prevents_merge():
    """Two distinct named parent sources never merge even with identical embeddings within 1h."""
    emb = [1.0, 0.0, 0.0]
    sig_a = extract_parent_signature([ClaimDetail(
        claim="YouGov poll", stance=0.6, certainty=0.8, evidence_class="cited_probability",
        voice=Voice(kind="institution", attributed_to="YouGov"),
    )])
    sig_b = extract_parent_signature([ClaimDetail(
        claim="Ipsos poll", stance=0.6, certainty=0.8, evidence_class="cited_probability",
        voice=Voice(kind="institution", attributed_to="Ipsos"),
    )])
    ids, _ = cluster_burst_and_parent(
        stances=[0.6, 0.6],
        published_dates=["2026-07-01T10:00:00Z", "2026-07-01T11:00:00Z"],
        parent_signatures=[sig_a, sig_b],
        event_keys=[None, None],
        embeddings=[emb, emb],
        semantic_threshold=0.82,
        burst_window_hours=48.0,
    )
    assert ids[0] != ids[1]


def test_circular_laundering_and_historical_window_guards():
    """Secondary media references demote OFFICIAL_VOICE -> REPORTING; out-of-window
    historical base-rate stats demote QUANT -> REPORTING.
    """
    laundered = classify_evidence_mechanism([ClaimDetail(
        claim="Spokesperson reacted",
        quote="Speaking amid reports of a draft deal, the minister declined comment.",
        stance=0.4,
        certainty=0.6,
        evidence_class="reporting",
        voice=Voice(kind="quoted_person", attributed_to="Minister X"),
    )])
    assert laundered == MECH_REPORTING

    historical_stat = classify_evidence_mechanism(
        [ClaimDetail(
            claim="In 67% of cases since 1975, Y followed X",
            stance=0.4,
            certainty=0.7,
            evidence_class="cited_share",
            event_date="1975-01-01",
        )],
        claim_created_at="2026-07-01",
        claim_deadline="2026-12-31",
    )
    assert historical_stat == MECH_REPORTING


async def test_pool_aggregate_as_of_and_diagnostics(monkeypatch):
    """as_of makes /pool/aggregate reproducible; diagnostics populate when burst_collapse_enabled=True."""
    sources = [
        PoolSourceInput(
            stance=0.6, certainty=0.8, credibility_weight=1.0, relevance_score=0.9,
            evidence_weight=1.0, published_date="2026-06-01T10:00:00Z",
            published_date_source="pushed",
            claims_detail=[ClaimDetail(
                claim="Wire report A", stance=0.6, certainty=0.9, claim_strength=0.9,
                evidence_class="reported_fact",
                voice=Voice(kind="wire", attributed_to="AP"),
            )],
        ),
        PoolSourceInput(
            stance=0.6, certainty=0.8, credibility_weight=1.0, relevance_score=0.9,
            evidence_weight=1.0, published_date="2026-06-01T12:00:00Z",
            published_date_source="pushed",
            claims_detail=[ClaimDetail(
                claim="Wire report B", stance=0.6, certainty=0.9, claim_strength=0.9,
                evidence_class="reported_fact",
                voice=Voice(kind="wire", attributed_to="AP"),
            )],
        ),
    ]
    req_early = PoolAggregateRequest(sources=sources, as_of="2026-06-02")
    req_late = PoolAggregateRequest(sources=sources, as_of="2026-08-01")
    resp_early = await forecaster.run_pool_aggregate(req_early)
    resp_late = await forecaster.run_pool_aggregate(req_late)
    assert resp_early.evidence_mass > resp_late.evidence_mass
    # Default off -> diagnostics stay null
    assert resp_early.diagnostics.n_eff_event is None
    assert resp_early.diagnostics.echo_ratio is None

    # Turn on burst_collapse_enabled -> diagnostics populate
    monkeypatch.setattr(api_settings, "burst_collapse_enabled", True)
    resp_enabled = await forecaster.run_pool_aggregate(req_early)
    assert resp_enabled.diagnostics.n_eff_event == pytest.approx(1.0, abs=1e-4)
    assert resp_enabled.diagnostics.echo_ratio == pytest.approx(0.5, abs=1e-4)
