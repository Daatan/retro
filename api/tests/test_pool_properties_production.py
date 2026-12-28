"""Properties of the whole pool in production's configuration (retro#1220).

``test_pool_properties.py`` holds ``pool_sources`` and ``settlement_decision`` on their own.
Here the same kinds of claim are made of ``aggregate_pool`` with every setting filled the way
``/pool/aggregate`` fills it (``pool_kwargs_for_ids``): the evidence window, the event-key
collapse, the valves and the pin together.

Three things a reader might expect do not hold, by design:

- **A repeated row moves the mean unless it shares an event key.** The pool counts rows it
  cannot tell are one report; copies are removed before it (``syndication dedupe``).
  ``cluster_downweight_exponent`` is 0, so the text clusters discount nothing here.
- **A copy of one report of a shared event can move the mean.** The event-key collapse keeps
  the group's total weight at its heaviest row and takes the group's *weighted average*
  stance (``event_key_collapse_factors``), so a second copy of one side shifts that average.
  What holds: the pool gains no weight, and the mean stays put when the copied report is the
  only one of its event or agrees with every other one.
- **A stance is not monotone once a row is settled.** A settled row's sign is the direction it
  votes, and one vote the other way removes a pin: crossing zero can move the number from the
  pooled mean to a pin or back. Monotonicity is claimed for pools with no settled row.
"""
from __future__ import annotations

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from forecast_api.aggregation import aggregate_pool
from forecast_api.forecaster import pool_kwargs_for_ids

TODAY, CREATED, DEADLINE = "2025-05-15", "2025-04-01", "2025-06-01"

row = st.fixed_dictionaries({
    "stance": st.floats(-1.0, 1.0, allow_nan=False),
    "weight": st.floats(0.001, 3.0, allow_nan=False),
    "relevance": st.floats(0.3, 1.0, allow_nan=False),
    "settled": st.booleans(),
    "cluster": st.integers(0, 5),
    "event": st.integers(0, 3),
    # One date before the window opens, so some rows are dropped by it.
    "published": st.sampled_from([None, "2025-01-10", "2025-04-20", "2025-05-12"]),
    "event_date": st.sampled_from([None, "2025-05-01", "2025-05-10"]),
})
pools = st.lists(row, min_size=1, max_size=12)
unsettled_pools = st.lists(row.map(lambda r: {**r, "settled": False}), min_size=1, max_size=12)


def run(rows):
    weights = [r["weight"] for r in rows]
    kwargs = pool_kwargs_for_ids(
        cluster_ids=[r["cluster"] for r in rows], event_key_ids=[r["event"] for r in rows],
        claim_direction="arrival", claim_deadline=DEADLINE, claim_created_at=CREATED,
        claim_archetype=None, today=TODAY,
        settlement_event_dates=[r["event_date"] for r in rows],
        published_dates=[r["published"] for r in rows],
        valve_weights=weights, age_adjusted_weights=weights,
        source_ids=[None] * len(rows),
    )
    return aggregate_pool(
        [r["stance"] for r in rows], weights, [r["relevance"] for r in rows],
        [r["settled"] for r in rows], **kwargs,
    )


def published(result):
    return (result.mean, result.ci_low, result.ci_high, result.std)


class TestAggregatePool:
    @given(pools)
    def test_bounds(self, rows):
        r = run(rows)
        # A pin carries its own policy band, which reaches 0.99; a pooled interval stops at
        # the logit clamp, 0.98.
        limit = 0.99 if r.settled else 0.98
        assert -limit - 1e-9 <= r.ci_low <= r.mean + 1e-9
        assert r.mean - 1e-9 <= r.ci_high <= limit + 1e-9
        assert r.std >= 0 and 0 <= r.n_eff <= len(rows) + 1e-9

    @given(pools, st.randoms(use_true_random=False))
    def test_the_order_of_rows_does_not_matter(self, rows, rnd):
        shuffled = list(rows)
        rnd.shuffle(shuffled)
        a, b = run(rows), run(shuffled)
        assert (a.settled, a.insufficient_reason) == (b.settled, b.insufficient_reason)
        assert published(b) == pytest.approx(published(a), abs=1e-6)

    @given(pools, st.data())
    def test_a_copy_of_a_report_adds_no_weight(self, rows, data):
        copied = data.draw(st.sampled_from(rows))
        a, b = run(rows), run(rows + [dict(copied)])
        assert (a.settled, a.insufficient_reason) == (b.settled, b.insufficient_reason)
        assert b.evidence_mass == pytest.approx(a.evidence_mass, abs=1e-6)

    @given(pools, st.data())
    def test_a_copy_that_agrees_with_its_event_does_not_move_the_mean(self, rows, data):
        copied = data.draw(st.sampled_from(rows))
        rows = [{**r, "stance": copied["stance"]} if r["event"] == copied["event"] else r
                for r in rows]
        a, b = run(rows), run(rows + [{**copied, "stance": copied["stance"]}])
        # An unsettled copy dilutes a settled report of its event, which can drop a pin
        # below the settlement quality floor. Same before and after retro#1220.
        assume(a.settled == b.settled)
        assert b.mean == pytest.approx(a.mean, abs=1e-6)

    def test_a_copy_of_a_report_never_narrows_the_interval(self):
        one = {"stance": 0.0, "weight": 1.0, "relevance": 1.0, "settled": False,
               "cluster": 0, "event": 0, "published": None, "event_date": None}
        a, b = run([one]), run([one, dict(one)])
        assert b.ci_high - b.ci_low >= a.ci_high - a.ci_low - 1e-6

    @given(pools, st.data())
    def test_a_copy_that_agrees_with_its_event_keeps_the_interval(self, rows, data):
        copied = data.draw(st.sampled_from(rows))
        rows = [{**r, "stance": copied["stance"]} if r["event"] == copied["event"] else r
                for r in rows]
        a, b = run(rows), run(rows + [dict(copied)])
        # A thin pool is widened by its valve mass, and that still counts every row.
        assume(not a.thin_evidence and a.settled == b.settled)
        assert (b.ci_low, b.ci_high) == pytest.approx((a.ci_low, a.ci_high), abs=1e-6)
        assert b.n_eff == pytest.approx(a.n_eff, abs=1e-6)

    @given(unsettled_pools, st.data())
    def test_a_higher_stance_never_lowers_the_mean(self, rows, data):
        i = data.draw(st.integers(0, len(rows) - 1))
        raised = [dict(r) for r in rows]
        raised[i]["stance"] = data.draw(st.floats(rows[i]["stance"], 1.0))
        a, b = run(rows), run(raised)
        assert b.mean >= a.mean - 1e-9

    @given(pools, row)
    def test_one_more_report_never_turns_a_pin_to_the_other_side(self, rows, extra):
        a, b = run(rows), run(rows + [extra])
        if a.settled and b.settled:
            assert (a.mean > 0) == (b.mean > 0)
