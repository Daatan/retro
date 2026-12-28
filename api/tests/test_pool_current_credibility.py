"""A recompute weighs stored rows by their source's current record (retro#1312)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from forecast_api import forecaster, leaderboard
from forecast_api.config import settings
from forecast_api.leaderboard import current_source_weight, get_credibility_weight
from forecast_api.models import PoolAggregateRequest, PoolSourceInput

_FRESH = (date.today() - timedelta(days=1)).isoformat()


def _row(source, stance, stored=1.0, **over) -> PoolSourceInput:
    return PoolSourceInput(**{
        "stance": stance, "certainty": 0.6, "credibility_weight": stored, "relevance_score": 1.0,
        "evidence_weight": 0.6, "published_date": _FRESH, "source": source, **over,
    })


@pytest.fixture
def board(monkeypatch):
    """The flag on, over a board where one outlet is good and one is bad. Returns the board."""
    entries = {
        "ynet.co.il": {"id": "ynet.co.il", "brier_score": 0.05, "predictions": 40},
        "wrong.example": {"id": "wrong.example", "brier_score": 0.55, "predictions": 40},
    }
    monkeypatch.setattr(leaderboard, "_shadow_cache", entries)
    monkeypatch.setattr(
        leaderboard, "_shadow_total_resolutions", settings.resolution_shadow_min_global_predictions,
    )
    monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", True)
    return entries


async def _aggregate(rows, **over):
    return await forecaster.run_pool_aggregate(PoolAggregateRequest(sources=rows, **over))


class TestCurrentSourceWeight:
    def test_same_weight_a_fresh_reading_is_stamped_with(self, board):
        for name in ("ynet.co.il", "wrong.example", "never-seen"):
            assert current_source_weight(name) == round(get_credibility_weight(name), 3)

    def test_an_outlets_other_name_finds_its_record(self, board):
        assert current_source_weight("ynetnews.com") == current_source_weight("ynet.co.il") > 1.0

    def test_no_answer_with_the_flag_off(self, board, monkeypatch):
        monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", False)
        assert current_source_weight("ynet.co.il") is None

    def test_no_answer_from_an_unloaded_board(self, board, monkeypatch):
        monkeypatch.setattr(leaderboard, "_shadow_cache", {})
        assert current_source_weight("ynet.co.il") is None

    def test_no_answer_under_the_global_gate(self, board, monkeypatch):
        monkeypatch.setattr(leaderboard, "_shadow_total_resolutions", 0)
        assert current_source_weight("ynet.co.il") is None


class TestRecompute:
    async def test_a_changed_record_moves_the_number_with_the_same_rows(self, board):
        rows = [_row("ynet.co.il", 0.8), _row("wrong.example", -0.8)]
        before = await _aggregate(rows)
        # The outcome behind both records was reversed, and the board replayed.
        board["ynet.co.il"]["brier_score"], board["wrong.example"]["brier_score"] = 0.55, 0.05
        after = await _aggregate(rows)
        assert before.mean > 0 > after.mean
        assert after.mean == pytest.approx(-before.mean, abs=1e-3)

    async def test_stale_stored_weights_do_not_matter_when_the_name_is_sent(self, board):
        fresh = await _aggregate([_row("ynet.co.il", 0.8, 1.1), _row("wrong.example", -0.8, 0.9)])
        stale = await _aggregate([_row("ynet.co.il", 0.8, 0.5), _row("wrong.example", -0.8, 1.5)])
        assert stale.model_dump() == fresh.model_dump()

    async def test_the_response_lists_the_weights_used_by_the_name_sent(self, board):
        resp = await _aggregate([_row("ynetnews.com", 0.8), _row("never-seen", 0.5), _row(None, 0.4)])
        assert resp.credibility_weights == {
            "ynetnews.com": current_source_weight("ynet.co.il"), "never-seen": 1.0,
        }

    @pytest.mark.parametrize("case", ["no_name", "flag_off", "as_of"])
    async def test_the_stored_weight_stands(self, board, monkeypatch, case):
        named = [_row("ynet.co.il", 0.8, 0.7), _row("wrong.example", -0.8, 1.3)]
        bare = [r.model_copy(update={"source": None}) for r in named]
        over = {"as_of": date.today().isoformat()} if case == "as_of" else {}
        if case == "flag_off":
            monkeypatch.setattr(settings, "resolution_shadow_credibility_enabled", False)
        resp = await _aggregate(bare if case == "no_name" else named, **over)
        assert resp.credibility_weights == {}
        assert resp.mean == (await _aggregate(bare, **over)).mean < 0

    async def test_the_request_is_not_changed(self, board):
        rows = [_row("ynet.co.il", 0.8, 0.7)]
        req = PoolAggregateRequest(sources=rows)
        await forecaster.run_pool_aggregate(req)
        assert req.sources[0].credibility_weight == 0.7
