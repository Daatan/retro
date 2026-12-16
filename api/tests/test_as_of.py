"""retro#1077: ``ForecastRequest.as_of`` answers a question as of a past date.

Every "today" the /forecast path reads must follow it: recency decay, the
premise verifier (its trigger and its prompt's TODAY line), the settlement
timing guards and the glide. Live requests (no ``as_of``) are unchanged.
``PoolAggregateRequest.as_of`` does the same for a recompute over stored rows.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from forecast_api import forecaster
from forecast_api.aggregation import settlement_decision
from forecast_api.config import settings as api_settings
from forecast_api.forecaster import build_claim_meta
from forecast_api.models import ArticleInput, ForecastRequest, PoolAggregateRequest, PoolSourceInput
from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction

_AS_OF = "2026-11-08"
_Q = "Will the fixture event happen by November 30, 2026?"
_ARTICLE = ArticleInput(
    url="https://source.example.test/as-of-story",
    title="Fixture headline",
    snippet="Fixture snippet long enough to be usable.",
    source="source",
    published_date="2026-11-01",
    text="Fixture body for the as-of wiring suite; gate and extractor are stubbed. " * 3,
)


class TestRequestField:
    def test_normalises_timestamp_to_date(self):
        r = ForecastRequest(question=_Q, articles=[_ARTICLE], as_of="2026-11-08T13:00:00Z")
        assert r.as_of == _AS_OF

    def test_rejects_garbage(self):
        with pytest.raises(ValidationError):
            ForecastRequest(question=_Q, articles=[_ARTICLE], as_of="last tuesday")

    def test_requires_supplied_articles(self):
        # Oracul's own search is not date-bounded: as_of without articles would
        # silently mix post-as_of evidence into a "pre-as_of" answer.
        with pytest.raises(ValidationError):
            ForecastRequest(question=_Q, as_of=_AS_OF)

    def test_absent_by_default(self):
        assert ForecastRequest(question=_Q).as_of is None


class TestCacheKey:
    def test_as_of_discriminates(self):
        live = ForecastRequest(question=_Q, articles=[_ARTICLE], claim_deadline="2026-11-30")
        retro = ForecastRequest(question=_Q, articles=[_ARTICLE], claim_deadline="2026-11-30", as_of=_AS_OF)
        assert build_claim_meta(live) == "|2026-11-30"  # unchanged for live callers
        assert build_claim_meta(retro) == f"|2026-11-30|as_of={_AS_OF}"


class TestSettlementTiming:
    """A NO pin on an arrival claim is only coherent after its deadline."""

    def _decide(self, today):
        return settlement_decision(
            [-0.9, -0.9], [1.0, 1.0], [True, True],
            settlement_min_sources=2,
            claim_direction="arrival",
            claim_deadline="2026-11-30",
            today=today,
        )

    def test_before_deadline_as_of_suppresses_no_pin(self):
        assert self._decide("2026-11-08").suppression_reason == "settlement_direction"

    def test_after_deadline_as_of_allows_no_pin(self):
        d = self._decide("2026-12-05")
        assert d.direction == -1.0 and not d.suppressed


async def test_run_forecast_threads_as_of(monkeypatch):
    async def fake_gate(**kwargs):
        return (GatekeeperOutput(is_prediction=True, reason="fixture", relevance_score=1.0), {"total_tokens": 0})

    async def fake_extract(**kwargs):
        return (ExtractionOutput(predictions=[PredictionExtraction(
            quote="Officials said the step is planned.", claim="The step is planned.",
            stance=0.4, certainty=0.6, settled=False,
        )]), {"total_tokens": 0})

    premise_today: list = []

    async def fake_verify(*a, **kw):
        premise_today.append(kw.get("today"))
        from forecast_api.premise_verifier import Verdict
        return Verdict(dead=False, reason="fixture")

    ref_dates: list = []
    real_recency = forecaster.recency_weight

    def spy_recency(published, ref, *a, **kw):
        ref_dates.append(ref)
        return real_recency(published, ref, *a, **kw)

    monkeypatch.setattr(forecaster, "check_is_prediction", fake_gate)
    monkeypatch.setattr(forecaster, "extract_predictions", fake_extract)
    monkeypatch.setattr(forecaster, "verify_premise", fake_verify)
    monkeypatch.setattr(forecaster, "recency_weight", spy_recency)
    monkeypatch.setattr(api_settings, "premise_verifier_enabled", True)

    await forecaster.run_forecast(ForecastRequest(
        question="Will the as-of wiring step happen by November 30, 2026?",
        articles=[_ARTICLE], claim_deadline="2026-11-30", claim_archetype="scheduled",
        claim_created_at=_AS_OF, as_of=_AS_OF,
    ))
    assert premise_today == [_AS_OF]
    assert ref_dates and set(ref_dates) == {_AS_OF}


def _row(stance: float, published: str, **over) -> PoolSourceInput:
    return PoolSourceInput(**{
        "stance": stance, "certainty": 0.8, "credibility_weight": 1.0, "relevance_score": 1.0,
        "evidence_weight": 0.8, "published_date": published, "settled": False, **over,
    })


class TestPoolAggregate:
    """The recompute path: same rows, pooled as of a past date."""

    def test_field_is_normalised_and_rejects_garbage(self):
        assert PoolAggregateRequest(sources=[], as_of="2026-11-08T13:00:00Z").as_of == _AS_OF
        assert PoolAggregateRequest(sources=[]).as_of is None
        with pytest.raises(ValidationError):
            PoolAggregateRequest(sources=[], as_of="last tuesday")

    async def test_evidence_age_is_counted_from_as_of(self):
        rows = [_row(0.6, "2026-11-01"), _row(0.4, "2026-11-01")]
        resp = await forecaster.run_pool_aggregate(PoolAggregateRequest(sources=rows, as_of=_AS_OF))
        assert resp.mean_evidence_age_days == pytest.approx(7.0)

    async def test_recency_decay_follows_as_of(self):
        # The stale NO row loses weight only as the reference date moves away from it.
        rows = [_row(0.8, "2026-11-07"), _row(-0.8, "2026-06-01")]
        near = await forecaster.run_pool_aggregate(PoolAggregateRequest(sources=rows, as_of="2026-11-08"))
        far = await forecaster.run_pool_aggregate(PoolAggregateRequest(sources=rows, as_of="2027-11-08"))
        assert near.mean != far.mean

    @pytest.mark.parametrize("as_of, pinned", [("2026-11-08", False), ("2026-12-05", True)])
    async def test_settlement_timing_follows_as_of(self, monkeypatch, as_of, pinned):
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", False)
        rows = [
            _row(-0.95, "2026-11-07", settled=True, source_id=f"s{i}", url=f"https://s{i}.example.test/a")
            for i in range(4)
        ]
        resp = await forecaster.run_pool_aggregate(PoolAggregateRequest(
            sources=rows, claim_direction="arrival", claim_deadline="2026-11-30",
            claim_created_at="2026-10-01", as_of=as_of,
        ))
        assert bool(resp.settled) is pinned
