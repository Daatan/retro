"""Exact output of the published-number formulas built on unrecorded constants (retro#1219).

The expected values were produced by the code as it was before those constants got
names, so a change to any of them fails here.
"""

import pytest
from forecast_api import forecaster, leaderboard
from forecast_api.aggregation import _settlement_pin
from forecast_api.config import settings
from forecast_api.models import PoolAggregateRequest


@pytest.mark.parametrize(
    "stance, direction, expected",
    [
        (0.94, 1.0, (0.94, 0.82, 0.99, 0.06)),
        (0.94, -1.0, (-0.94, -0.99, -0.82, 0.06)),
        (0.5, 1.0, (0.5, 0.38, 0.55, 0.06)),
        (0.5, -1.0, (-0.5, -0.55, -0.38, 0.06)),
    ],
)
def test_settlement_pin(stance, direction, expected):
    assert _settlement_pin(stance, direction) == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize(
    "entry, expected",
    [
        ({"skill_conservative": 10.0}, 1.4),
        ({"skill_conservative": -5.0}, 0.8),
        ({"skill_conservative": -40.0}, 0.1),
        ({"elo": 1280.0, "brier_score": 0.05}, 1280.0 / 1210.0),
        ({}, 0.96),
    ],
)
def test_legacy_credibility_weight(monkeypatch, entry, expected):
    monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", False)
    monkeypatch.setattr(leaderboard, "_cache", {"s": entry})
    assert leaderboard.get_credibility_weight("s") == pytest.approx(expected, abs=1e-12)


def test_placeholder_interval_of_an_empty_forecast():
    resp = forecaster._empty_response("q?")
    assert (resp.mean, resp.std, resp.ci_low, resp.ci_high) == (0.0, 0.0, -0.2, 0.2)


@pytest.mark.asyncio
async def test_placeholder_interval_of_an_empty_pool():
    resp = await forecaster.run_pool_aggregate(PoolAggregateRequest(question="q?", sources=[]))
    assert (resp.mean, resp.std, resp.ci_low, resp.ci_high) == (0.0, 0.0, -0.2, 0.2)
    assert resp.reason == "no_sources"
