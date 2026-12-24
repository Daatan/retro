"""Properties the pool must hold for any input, not only the worked cases (retro#1220).

`pool_sources` (the published mean and its raw interval) and `settlement_decision` (the pin).
Weights stay in the range real rows have; the all-zero pool has its own tests
(`TestZeroWeightPool`).
"""
from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from forecast_api.aggregation import pool_sources, settlement_decision

stance = st.floats(-1.0, 1.0, allow_nan=False)
weight = st.floats(0.001, 10.0, allow_nan=False)
rows = st.lists(st.tuples(stance, weight), min_size=1, max_size=25)


def near(value):
    return pytest.approx(value, abs=1e-6)


def pool(pairs):
    return pool_sources([s for s, _ in pairs], [w for _, w in pairs])


class TestPoolSources:
    @given(rows)
    def test_bounds(self, pairs):
        mean, std, low, high = pool(pairs)
        stances = [max(-0.98, min(0.98, s)) for s, _ in pairs]  # clamp_eps 0.01 in probability
        assert min(stances) - 1e-9 <= mean <= max(stances) + 1e-9
        assert -0.98 - 1e-9 <= low <= mean + 1e-9 and mean - 1e-9 <= high <= 0.98 + 1e-9
        assert 0.0 <= std <= 1.96 + 1e-9

    @given(rows, st.randoms(use_true_random=False))
    def test_the_order_of_rows_does_not_matter(self, pairs, rnd):
        shuffled = list(pairs)
        rnd.shuffle(shuffled)
        assert pool(shuffled) == near(pool(pairs))

    @given(rows, st.floats(0.01, 100.0))
    def test_only_relative_weight_matters(self, pairs, k):
        assert pool([(s, w * k) for s, w in pairs]) == near(pool(pairs))

    @given(rows)
    def test_the_opposite_question_gets_the_opposite_answer(self, pairs):
        mean, std, low, high = pool(pairs)
        assert pool([(-s, w) for s, w in pairs]) == near((-mean, std, -high, -low))

    @given(rows, st.integers(2, 5))
    def test_repeating_the_whole_pool_keeps_the_mean_and_never_widens_the_interval(self, pairs, k):
        mean, std, low, high = pool(pairs)
        mean_k, std_k, low_k, high_k = pool(pairs * k)
        assert (mean_k, std_k) == near((mean, std))
        assert low_k >= low - 1e-6 and high_k <= high + 1e-6

    @given(rows, st.data())
    def test_a_row_split_into_two_halves_keeps_the_mean(self, pairs, data):
        i = data.draw(st.integers(0, len(pairs) - 1))
        s, w = pairs[i]
        split = pairs[:i] + [(s, w / 2), (s, w / 2)] + pairs[i + 1:]
        assert pool(split)[:2] == near(pool(pairs)[:2])

    @given(rows, st.data())
    def test_a_higher_stance_never_lowers_the_mean(self, pairs, data):
        i = data.draw(st.integers(0, len(pairs) - 1))
        s, w = pairs[i]
        raised = pairs[:i] + [(data.draw(st.floats(s, 1.0)), w)] + pairs[i + 1:]
        assert pool(raised)[0] >= pool(pairs)[0] - 1e-9

    @given(rows, st.data())
    def test_more_weight_pulls_the_mean_towards_its_row(self, pairs, data):
        i = data.draw(st.integers(0, len(pairs) - 1))
        s, w = pairs[i]
        heavier = pairs[:i] + [(s, w * data.draw(st.floats(1.0, 10.0)))] + pairs[i + 1:]
        target = max(-0.98, min(0.98, s))
        assert abs(pool(heavier)[0] - target) <= abs(pool(pairs)[0] - target) + 1e-9


# One row of the settlement count: stance, weight, settled flag, cluster, event date, published
# date. The claim is an open "arrival" question, so both kinds of vote can be valid or demoted.
vote = st.tuples(
    stance, weight, st.booleans(), st.integers(0, 5),
    st.sampled_from([None, "2025-05-01", "2025-05-03", "2025-05-10", "2025-07-01", "not a date"]),
    st.sampled_from([None, "2025-05-04", "2025-05-12", "2025-06-10"]),
)
votes = st.lists(vote, max_size=12)
min_sources = st.integers(1, 4)
today = st.sampled_from(["2025-05-15", "2025-06-05"])  # before and after the deadline


def decide(vs, need, day, **kw):
    return settlement_decision(
        [v[0] for v in vs], [v[1] for v in vs], [v[2] for v in vs],
        **{
            "settlement_min_sources": need, "settlement_revalidate": True,
            "cluster_ids": [v[3] for v in vs],
            "settlement_event_dates": [v[4] for v in vs], "published_dates": [v[5] for v in vs],
            "claim_direction": "arrival", "claim_deadline": "2025-06-01",
            "claim_created_at": "2025-04-01", "today": day, **kw,
        },
    )


class TestSettlementDecision:
    @given(votes, min_sources, today)
    def test_a_pin_rests_on_enough_independent_votes_of_one_direction(self, vs, need, day):
        d = decide(vs, need, day)
        if d.direction is None:
            assert (d.settled_sources, d.vote_indices) == (0, ())
            return
        assert d.direction in (1.0, -1.0)
        assert all(vs[i][2] and (vs[i][0] >= 0) == (d.direction > 0) for i in d.vote_indices)
        assert d.settled_sources == len({vs[i][3] for i in d.vote_indices}) >= need
        # Every other settled row was demoted: one valid vote the other way blocks the pin.
        demoted = {i for i, _ in d.demotions}
        assert {i for i, v in enumerate(vs) if v[2]} == set(d.vote_indices) | demoted
        assert not set(d.vote_indices) & demoted

    @given(votes, min_sources, today, st.randoms(use_true_random=False))
    def test_the_order_of_rows_does_not_matter(self, vs, need, day, rnd):
        shuffled = list(vs)
        rnd.shuffle(shuffled)
        a, b = decide(vs, need, day), decide(shuffled, need, day)
        assert (a.direction, a.settled_sources, a.suppressed, a.suppression_reason) == (
            b.direction, b.settled_sources, b.suppressed, b.suppression_reason)

    @given(votes, min_sources, today, st.integers(2, 4))
    def test_copies_of_the_same_reports_do_not_change_the_decision(self, vs, need, day, k):
        a, b = decide(vs, need, day), decide(vs * k, need, day)
        assert (a.direction, a.settled_sources) == (b.direction, b.settled_sources)

    @given(votes, min_sources, today)
    def test_asking_for_more_sources_never_creates_a_pin(self, vs, need, day):
        stricter = decide(vs, need + 1, day).direction
        assert stricter is None or stricter == decide(vs, need, day).direction

    @given(votes, min_sources, today, st.floats(0.0, 20.0))
    def test_a_quality_floor_only_removes_pins(self, vs, need, day, floor):
        floored = decide(vs, need, day, settlement_quality_floor=floor).direction
        assert floored is None or floored == decide(vs, need, day).direction

    @given(votes, min_sources, today)
    def test_rows_that_are_not_settled_change_nothing(self, vs, need, day):
        a, b = decide(vs, need, day), decide([v for v in vs if v[2]], need, day)
        assert (a.direction, a.settled_sources, a.suppressed) == (b.direction, b.settled_sources, b.suppressed)
