"""retro#1135 — an article cut off by a paywall casts no settlement vote."""

from tm.extractor import enforce_teaser_settlement
from tm.models import PredictionExtraction

TEASER = "Le Parlement a adopté le budget jeudi soir. " * 12 + "La suite est réservée aux abonnés."
FULL = "Le Parlement a adopté le budget jeudi soir. " * 12


def _pred(settled: bool) -> PredictionExtraction:
    return PredictionExtraction(quote="q", claim="the budget passed", stance=0.95, certainty=0.9,
                                settled=settled, event_date="2026-12-10")


def test_teaser_clears_the_vote_and_keeps_the_evidence(caplog):
    with caplog.at_level("WARNING", logger="tm.extractor"):
        [p, q] = enforce_teaser_settlement([_pred(True), _pred(False)], TEASER)
    assert p.settled is False and p.stance == 0.95 and p.event_date == "2026-12-10"
    assert q.settled is False
    assert caplog.text.count("reason=paywall_teaser") == 1


def test_full_article_still_settles():
    [p] = enforce_teaser_settlement([_pred(True)], FULL)
    assert p.settled is True


def test_no_predictions():
    assert enforce_teaser_settlement([], TEASER) == []
