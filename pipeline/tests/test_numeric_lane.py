"""The offline numeric-threshold lane (retro#849), on synthetic series only."""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from tm.numeric_lane import (
    CROSSED_PROBABILITY,
    MAX_PROBABILITY,
    MIN_PROBABILITY,
    Observation,
    estimate,
    observations_from_rows,
)
from tm.threshold_compare import QuestionThreshold

START = date(2030, 1, 1)
ABOVE_100 = QuestionThreshold(">", 100.0, "USD per barrel")


def series(*values: float, step: int = 1, unit: str = "USD per barrel") -> list[Observation]:
    return [
        Observation(START + timedelta(days=i * step), v, unit, f"https://example.test/{i}")
        for i, v in enumerate(values)
    ]


def run(observations, threshold=ABOVE_100, *, today=None, days_left=30, window="at_deadline", **kw):
    newest = max((o.day for o in observations), default=START)
    today = today or newest
    return estimate(
        observations, threshold, deadline=newest + timedelta(days=days_left),
        today=today, window=window, **kw,
    )


def test_hand_computed_value():
    # Moves of ±2 a day: s = 2. x = 96, N = 100, h = 4 days: z = -1.
    out = run(series(96, 94, 96, 94, 96), days_left=4)
    assert out.status == "ok"
    assert out.daily_move == pytest.approx(2.0)
    assert out.probability == pytest.approx(0.1587, abs=1e-4)
    # Reaching the bar at any time before the deadline is twice as likely.
    assert run(series(96, 94, 96, 94, 96), days_left=4, window="ever").probability == pytest.approx(
        0.3173, abs=1e-4
    )


def test_more_time_moves_a_short_value_toward_the_middle():
    obs = series(96, 94, 96, 94, 96)
    assert run(obs, days_left=1).probability < run(obs, days_left=100).probability < 0.5


def test_below_bar_mirrors_above():
    above = run(series(96, 94, 96, 94, 96), days_left=4).probability
    below = run(
        series(104, 106, 104, 106, 104), QuestionThreshold("<", 100.0, "USD per barrel"), days_left=4
    ).probability
    assert below == pytest.approx(above)


def test_between():
    bar = QuestionThreshold("between", 90.0, "USD per barrel", value_hi=100.0)
    out = run(series(95, 93, 95, 93, 95), bar, days_left=4)
    assert out.status == "ok" and 0.7 < out.probability < 1.0
    assert run(series(95, 93, 95, 93, 95), bar, window="ever").status == "unsupported_bar"


def test_equality_bar_is_unsupported():
    assert run(series(1, 2, 3, 4), QuestionThreshold("=", 4.0, "seats")).status == "unsupported_bar"


def test_output_is_bounded():
    assert run(series(10, 11, 10, 11), days_left=1).probability == MIN_PROBABILITY
    assert run(series(200, 201, 200, 201), days_left=1).probability == MAX_PROBABILITY


@pytest.mark.parametrize("values", [(96,), (96, 94), (96, 94, 96)])
def test_few_points_abstain(values):
    out = run(series(*values))
    assert (out.status, out.probability) == ("too_few_points", None)


def test_no_observations():
    assert run([]).status == "no_observations"


def test_many_articles_on_one_day_are_one_point():
    obs = [Observation(START, 96.0, "USD per barrel", f"https://example.test/{i}") for i in range(9)]
    out = run(obs)
    assert (out.status, out.n_days, out.n_observations) == ("too_few_points", 1, 9)


def test_stale_last_point_abstains():
    obs = series(96, 94, 96, 94, 96)
    newest = obs[-1].day
    out = estimate(
        obs, ABOVE_100, deadline=newest + timedelta(days=90),
        today=newest + timedelta(days=31), window="at_deadline",
    )
    assert (out.status, out.probability) == ("stale", None)


def test_an_older_last_point_counts_the_time_since_it():
    obs = series(96, 94, 96, 94, 96)
    newest = obs[-1].day
    deadline = newest + timedelta(days=30)
    fresh = estimate(obs, ABOVE_100, deadline=deadline, today=newest, window="at_deadline")
    later = estimate(
        obs, ABOVE_100, deadline=deadline, today=newest + timedelta(days=20), window="at_deadline"
    )
    assert later.days_left == fresh.days_left == 30
    assert later.probability == fresh.probability


def test_figures_after_today_are_ignored():
    obs = series(96, 94, 96, 94, 150)
    out = estimate(
        obs, ABOVE_100, deadline=START + timedelta(days=60),
        today=START + timedelta(days=3), window="at_deadline",
    )
    assert out.current == 94


def test_units_that_do_not_match_are_counted_and_left_out():
    obs = series(96, 94, 96, 94, unit="percent")
    out = run(obs)
    assert (out.status, out.unit_mismatches, out.n_observations) == ("no_observations", 4, 0)
    mixed = series(96, 94, 96, 94, 96) + series(5, 6, unit="percentage points")
    assert run(mixed).unit_mismatches == 2


def test_unit_scale_is_not_guessed():
    obs = series(1.0, 1.1, 1.0, 1.1, unit="thousand seats")
    assert run(obs, QuestionThreshold(">", 1000.0, "seats")).status == "no_observations"


def test_threshold_already_crossed_needs_two_articles():
    obs = series(96, 101, 98, 97, 96)
    one = run(obs, window="ever", window_start=START)
    assert (one.status, one.probability) == ("crossed_unconfirmed", None)
    obs.append(Observation(obs[1].day, 102.0, "USD per barrel", "https://example.test/second"))
    two = run(obs, window="ever", window_start=START)
    assert (two.status, two.probability) == ("crossed", CROSSED_PROBABILITY)


def test_a_crossing_before_the_window_does_not_settle():
    obs = series(101, 102, 98, 97, 96)
    out = run(obs, window="ever", window_start=START + timedelta(days=2))
    assert out.status == "ok"
    # No window start given: no past figure settles the question either.
    assert run(obs, window="ever").status == "ok"


def test_a_past_crossing_does_not_settle_a_value_on_the_deadline():
    out = run(series(101, 102, 98, 97, 96), window_start=START)
    assert out.status == "ok" and out.probability < 0.5


def test_a_lone_wild_latest_figure_is_held():
    obs = series(96, 94, 96, 94, 960)
    assert run(obs).status == "latest_jump_unconfirmed"
    obs.append(Observation(obs[-1].day, 958.0, "USD per barrel", "https://example.test/second"))
    assert run(obs).status == "ok"


def test_a_flat_series_abstains():
    assert run(series(96, 96, 96, 96)).status == "no_movement"


def test_deadline_passed():
    obs = series(96, 94, 96, 94)
    out = estimate(
        obs, ABOVE_100, deadline=obs[-1].day, today=obs[-1].day, window="at_deadline"
    )
    assert out.status == "deadline_passed"


def test_unknown_window():
    with pytest.raises(ValueError):
        run(series(1, 2, 3, 4), window="by")


def test_observations_from_rows():
    def claim(comparator="=", kind="level", value=96, as_of=None):
        return {
            "report_kind": kind,
            "quantity": {"value": value, "unit": "USD", "comparator": comparator, "as_of": as_of},
        }

    rows = [
        {
            "url": "https://example.test/a",
            "published_date": "2030-01-05T10:00:00Z",
            "claims_detail": [
                claim(), claim(as_of="2030-01-02"), claim(kind="change"), claim(kind=None),
                claim(comparator="<"), claim(value=None), {"report_kind": "level"},
            ],
        },
        {"url": "https://example.test/b", "published_date": None, "claims_detail": [claim()]},
        {"url": "https://example.test/c", "claims_detail": None},
    ]
    out = observations_from_rows(rows)
    assert [o.day for o in out.observations] == [date(2030, 1, 5), date(2030, 1, 2)]
    assert out.skipped == {"change": 1, "kind_unknown": 1, "bound": 1, "malformed": 1, "undated": 1}


def test_nothing_on_the_live_path_imports_it():
    root = Path(__file__).resolve().parents[2]
    imports = re.compile(r"^\s*(?:from|import)\b.*\bnumeric_lane\b", re.MULTILINE)
    offenders = [
        str(path.relative_to(root))
        for base in (root / "pipeline" / "src", root / "api" / "src")
        for path in base.rglob("*.py")
        if imports.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
