"""A quoted betting price is arithmetic, not a "favourite" (retro#1252)."""
import pytest

from tm.betting_odds import implied_probability, quote_states_price
from tm.extractor import enforce_betting_price
from tm.guards import GuardContext, Lane, apply_guard_chain
from tm.models import PredictionExtraction

SPURS = "with the San Antonio Spurs and Oklahoma City Thunder tied atop the odds board at +270."


def _pred(price, quote=SPURS, outcome_is="related_event", **kw):
    bet = price and {"outcome": "Spurs win the title", "outcome_is": outcome_is, "price": price}
    fields = {"claim": "The Spurs are co-favorites at +270.", "stance": 0.3, "claim_strength": 0.4,
              "evidence_class": "reporting", **kw}
    return PredictionExtraction(quote=quote, betting_price=bet, **fields)


@pytest.mark.parametrize("price, probability", [
    ("+270", 0.270), ("-210", 0.677), ("+165", 0.377), ("+340", 0.227), ("+850", 0.105),
    ("+15000", 0.0066), ("+15,000", 0.0066), ("+100", 0.5), ("\u2212210", 0.677),
    ("210-", 0.677), ("\u200e-210\u200e", 0.677),
    ("5/2", 0.286), ("5-2", 0.286), ("5 to 2", 0.286), ("1/3", 0.75),
    ("3.70", 0.270), ("3,70", 0.270),
])
def test_implied_probability(price, probability):
    assert implied_probability(price) == pytest.approx(probability, abs=0.001)


@pytest.mark.parametrize("price", [
    None, "", "270", "+50", "-7.5", "27%", "0/5", "5/0", "1.00", "0.45", "favorite", "+270 or so",
])
def test_unreadable_prices_are_refused(price):
    assert implied_probability(price) is None


@pytest.mark.parametrize("quote, price, stated", [
    (SPURS, "+270", True),
    (SPURS, "-270", False),
    (SPURS, "+27", False),
    ("Co-Leaders: Luka Doncic (+145), Victor Wembanyama (+165)", "+165", True),
    ("1. \u05d5\u05d5\u05de\u05d1\u05e0\u05d9\u05d0\u05de\u05d4 (210-)", "-210", True),
    ("priced at +15,000", "+15000", True),
    ("won the season series 100-210", "-210", False),
    ("the 5/2 favourite", "5/2", True),
    ("the 15/2 outsider", "5/2", False),
    ("a price of 3,70 for the win", "3.70", True),
    ("a price of 13.70", "3.70", False),
    ("the clear favorites", "+270", False),
    (None, "+270", False),
])
def test_quote_states_price(quote, price, stated):
    assert quote_states_price(quote, price) is stated


def test_price_sets_the_stance_and_nothing_else():
    before = _pred("+270")
    (after,) = enforce_betting_price([before.model_copy()])
    assert after.stance == pytest.approx(-0.459, abs=0.001)
    assert after.model_dump(exclude={"stance"}) == before.model_dump(exclude={"stance"})


@pytest.mark.parametrize("pred", [
    _pred(None),
    _pred("270"),
    _pred("+270", quote="the clear favorites to win the NBA Finals"),
    _pred("+270", settled=True, stance=1.0),
    _pred("+270", outcome_is="something_else"),
])
def test_left_alone(pred):
    stance = pred.stance
    assert enforce_betting_price([pred])[0].stance == stance


def test_price_on_the_opposite_outcome_is_mirrored():
    """"The Spurs will NOT win the title": +270 on the title supports it at 73%."""
    (p,) = enforce_betting_price([_pred("+270", outcome_is="its_opposite", stance=-0.3)])
    assert p.stance == pytest.approx(0.459, abs=0.001)


@pytest.mark.parametrize("bad", ["+270", {"price": "+270"}, 270, {"outcome": "x", "outcome_is": "?", "price": "+270"}])
def test_malformed_price_costs_the_price_not_the_article(bad):
    p = PredictionExtraction(quote=SPURS, claim="c", stance=0.3, claim_strength=0.4, betting_price=bad)
    assert p.betting_price is None and p.stance == 0.3


@pytest.mark.parametrize("lane", list(Lane))
def test_runs_in_both_lanes(lane):
    ctx = GuardContext(article_date="2026-10-20", event_name="Spurs win the 2026/27 NBA title",
                       event_description="", url=None, text=SPURS)
    (p,) = apply_guard_chain([_pred("+270")], ctx, lane=lane)
    assert p.stance == pytest.approx(-0.459, abs=0.001)
