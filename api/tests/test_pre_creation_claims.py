"""retro#1070 item 2, option C (Mark 2026-12-18): a claim about an event dated before the
forecast was created leaves the pool on `/pool/aggregate`.

The founding case is the Bitcoin forecast "$100k by end of 2026", created 2026-02-13: Gemini
rows read the October 2025 all-time high as the outcome (+1) next to a correct claim about
today's price. Before this, `event_before_claim_window` only stopped such a claim from
settling; it still voted in the pooled mean with its full stance.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import pytest

from forecast_api import forecaster
from forecast_api.aggregation import claim_event_predates_creation
from forecast_api.config import settings as api_settings
from forecast_api.models import ClaimDetail, PoolAggregateRequest, PoolSourceInput

CREATED = "2026-02-13T09:30:00.000Z"
_FRESH = (date.today() - timedelta(days=1)).isoformat()


def _claim(**over) -> ClaimDetail:
    data = dict(claim="Bitcoin trades near $42,660.", stance=-0.7, certainty=0.9)
    data.update(over)
    return ClaimDetail(**data)


OLD_PEAK = dict(
    claim="Bitcoin reached an all-time high of $126,080 on October 6, 2025, above $100k.",
    stance=1.0, certainty=0.95, is_occurrence=True, event_date="2025-10-06",
)


def _row(claims: list[ClaimDetail], **over) -> PoolSourceInput:
    return PoolSourceInput(**{
        "stance": 0.22,
        "certainty": 0.88,
        "credibility_weight": 1.0,
        "relevance_score": 1.0,
        "evidence_weight": 0.6,
        "published_date": _FRESH,
        "settled": False,
        "claims_detail": claims,
        **over,
    })


class TestPredicate:
    @pytest.mark.parametrize("event_date, expected", [
        ("2026-02-12", True),     # the day before creation
        ("2026-02-13", False),    # creation day still counts, as in event_before_claim_window
        ("2026-02-20", False),
        ("2025-10-06", True),
        ("2025-10-01", True),     # "October 2025": month precision, still before
        ("2026-02-01", False),    # "February 2026": may be after the 13th, kept
        ("2026-01-01", False),    # 1 January = year precision: "2026" may be after creation
        ("2025-01-01", True),     # "2025": before
        (None, False),
        ("", False),
        ("not a date", False),
    ])
    def test_event_date_against_creation(self, event_date, expected):
        assert claim_event_predates_creation(event_date, CREATED) is expected

    def test_no_creation_date_fails_open(self):
        assert claim_event_predates_creation("2020-05-05", None) is False
        assert claim_event_predates_creation("2020-05-05", "garbage") is False


class TestDropFromRows:
    def test_wrong_claim_leaves_and_the_correct_one_stays(self):
        row = _row([_claim(**OLD_PEAK), _claim()])
        out, rows, claims, emptied = forecaster.drop_pre_creation_claims([row], CREATED)
        assert (rows, claims, emptied) == (1, 1, 0)
        [kept] = out
        assert [c.event_date for c in kept.claims_detail] == [None]
        assert kept.stance == pytest.approx(-0.7)
        assert kept.settled is False

    def test_row_with_only_pre_creation_claims_leaves_the_pool(self):
        row = _row([_claim(**OLD_PEAK)])
        out, rows, claims, emptied = forecaster.drop_pre_creation_claims([row], CREATED)
        assert out == []
        assert (rows, claims, emptied) == (1, 1, 1)

    def test_untouched_rows_are_the_same_objects(self):
        rows_in = [_row([_claim()]), _row(None), _row([])]
        out, rows, claims, emptied = forecaster.drop_pre_creation_claims(rows_in, CREATED)
        assert all(a is b for a, b in zip(out, rows_in)) and len(out) == 3
        assert (rows, claims, emptied) == (0, 0, 0)

    def test_without_creation_date_nothing_moves(self):
        row = _row([_claim(**OLD_PEAK), _claim()])
        out, rows, claims, emptied = forecaster.drop_pre_creation_claims([row], None)
        assert out == [row] and (rows, claims, emptied) == (0, 0, 0)

    def test_a_row_is_never_newly_settled(self):
        """A stored False stays False whatever the re-reduction says (the 11-14 unsettle
        backfill lives in that bit)."""
        settling = _claim(claim="It happened.", stance=1.0, certainty=1.0, settled=True,
                          event_date="2026-03-01", is_occurrence=True)
        row = _row([_claim(**OLD_PEAK), settling], settled=False)
        [kept], *_ = forecaster.drop_pre_creation_claims([row], CREATED)
        assert kept.settled is False

    def test_stored_settlement_date_follows_the_new_reduction(self):
        row = _row([_claim(**{**OLD_PEAK, "settled": True}), _claim()],
                   settled=True, settlement_event_date="2025-10-06")
        [kept], *_ = forecaster.drop_pre_creation_claims([row], CREATED)
        assert kept.settled is False
        assert kept.settlement_event_date is None


class TestThroughTheEndpoint:
    def _req(self) -> PoolAggregateRequest:
        return PoolAggregateRequest(
            question="Bitcoin will reach $100k by end of 2026",
            claim_created_at=CREATED,
            sources=[
                _row([_claim(**OLD_PEAK), _claim()]),
                _row([_claim(claim="ETF outflows continue.", stance=-0.3)], stance=-0.3),
            ],
        )

    async def test_on_by_default_and_lowers_the_mean(self, monkeypatch, caplog):
        assert api_settings.pool_drop_pre_creation_claims_enabled is True
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            on = await forecaster.run_pool_aggregate(self._req())
        monkeypatch.setattr(api_settings, "pool_drop_pre_creation_claims_enabled", False)
        off = await forecaster.run_pool_aggregate(self._req())
        assert on.mean < off.mean
        assert on.articles_used == off.articles_used == 2
        line = next(r.getMessage() for r in caplog.records
                    if "event=pre_creation_claims_dropped" in r.getMessage())
        assert "rows=1 claims=1 rows_emptied=0" in line
        assert "created=2026-02-13" in line

    async def test_switch_off_is_the_old_behaviour(self, monkeypatch, caplog):
        monkeypatch.setattr(api_settings, "pool_drop_pre_creation_claims_enabled", False)
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await forecaster.run_pool_aggregate(self._req())
        assert not any("pre_creation_claims_dropped" in r.getMessage() for r in caplog.records)
