"""retro#1198: the pre-registered tests of rows 4 and 9 (scripts/score_mechanism_rows.py)."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "score_mechanism_rows.py"
_spec = importlib.util.spec_from_file_location("score_mechanism_rows", _PATH)
smr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = smr
_spec.loader.exec_module(smr)

T0 = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def row(hours=0.0, stance=0.8, outlet="a", age=1.0, superseded=None, updated=None):
    added = T0 + timedelta(hours=hours)
    return {
        "added": added.isoformat(), "published": (added - timedelta(hours=age)).isoformat(),
        "superseded": (T0 + timedelta(hours=superseded)).isoformat() if superseded is not None else None,
        "updated": (T0 + timedelta(hours=updated)).isoformat() if updated is not None else None,
        "stance": stance, "outlet": outlet, "title": "t", "url": "u", "claims": ["c"],
    }


def three(**kw):
    return [row(hours=i, outlet=o, **kw) for i, o in enumerate("abc")]


def forecast(id="f", topics=(), numbers=(), rows=(), deadline="2026-12-31T00:00:00"):
    return {"id": id, "slug": id, "claim": id, "deadline": deadline, "topics": list(topics),
            "numbers": [list(n) for n in numbers], "rows": list(rows)}


def points(n, yes=True, before=0.5, after=0.4, topic=None):
    return [smr.Point(f"{yes}{i}", topic or f"{yes}{i}", yes, before, after) for i in range(n)]


# --- row 4: when the rule fires

def test_fires_when_the_third_outlet_arrives():
    firing = smr.first_firing(three())
    assert firing.at == T0 + timedelta(hours=2) and firing.yes and len(firing.rows) == 3


def test_no_direction():
    assert smr.first_firing(three(stance=-0.7)).yes is False


@pytest.mark.parametrize("rows", [
    [],
    [row(outlet="a"), row(hours=1, outlet="A "), row(hours=2, outlet="b")],
    [row(outlet=""), row(hours=1, outlet=None), row(hours=2, outlet="b"), row(hours=3, outlet="c")],
    [*three(), row(hours=1.5, stance=-0.6, outlet="d")][:4],
    [row(hours=0, outlet="a"), row(hours=80, outlet="b"), row(hours=160, outlet="c")],
], ids=["none", "two outlets", "unnamed outlets", "other sign", "spread over a week"])
def test_does_not_fire(rows):
    firing = smr.first_firing(rows)
    # A contradicting row leaves the window together with the rows it contradicts.
    assert firing is None


def test_a_superseded_contradiction_stops_blocking():
    firing = smr.first_firing([*three(), row(hours=0.5, stance=-0.9, outlet="d", superseded=5)])
    assert firing.at == T0 + timedelta(hours=5)


def test_an_expired_contradiction_stops_blocking():
    old = row(hours=0, stance=-0.9, outlet="d", age=71)
    firing = smr.first_firing([*three(), old])
    assert firing.at == T0 + timedelta(hours=2)
    firing = smr.first_firing([*three(), row(hours=0, stance=-0.9, outlet="d", age=60)])
    assert timedelta(hours=12) < firing.at - T0 < timedelta(hours=12, minutes=1)


def test_a_superseded_row_does_not_count():
    rows = three()
    rows[0]["superseded"] = (T0 + timedelta(hours=1)).isoformat()
    assert smr.first_firing(rows) is None


def test_rows_changed_after_the_cut_are_counted():
    assert smr.first_firing([row(updated=9), row(hours=1, outlet="b", updated=1), row(hours=2, outlet="c")]).changed_after == 1


def test_undated_and_future_rows_are_not_used():
    rows = three()
    rows[1]["published"] = "last week"
    assert smr.first_firing(rows) is None
    assert smr.first_firing([row(), row(hours=1, outlet="b"), row(hours=2, outlet="c", age=-30)]) is None


@pytest.mark.parametrize("p,yes,want", [(0.6, True, 0.85), (0.9, True, 0.9), (0.4, False, 0.15), (0.1, False, 0.1)])
def test_floor(p, yes, want):
    assert smr.floored(p, yes) == pytest.approx(want)


@pytest.mark.parametrize("n,needed", [(10, None), (15, 15), (20, 19), (25, 23), (30, 27)])
def test_right_needed_matches_the_design(n, needed):
    assert smr.right_needed(n) == needed


def test_row4_verdicts():
    good = points(20, before=0.6, after=0.85)
    assert smr.row4_verdict(good, 19) == "PASS"
    assert smr.row4_verdict(good, 18).startswith("FAIL")
    assert smr.row4_verdict(good[:14], 14).startswith("inconclusive")
    assert smr.row4_verdict(points(20, before=0.85, after=0.85), 20).startswith("FAIL")


# --- row 9

@pytest.mark.parametrize("p,days,want", [(0.9, 30, 0.7), (0.1, 30, 0.3), (0.5, 90, 0.5), (0.9, 0, 0.9), (0.9, -5, 0.9)])
def test_shrink(p, days, want):
    assert smr.shrink(p, days) == pytest.approx(want)


def test_shrink_at_seven_days_keeps_81_percent():
    assert smr.shrink(1.0, 7) == pytest.approx(0.5 + 0.5 * 0.81, abs=0.001)


def test_number_at_takes_the_last_one_before_the_moment():
    f = forecast(numbers=[("2026-12-01T00:00:00", 40, False, False), ("2026-12-10T00:00:00", 97, True, True),
                          ("2026-12-12T00:00:00", 60, True, True)])
    at = lambda day: smr.number_at(f, datetime(2026, 12, day, 1, tzinfo=timezone.utc))
    assert smr.number_at(f, datetime(2026, 11, 1, tzinfo=timezone.utc)) is None
    assert at(5) == smr.Number(0.4, False, False)
    assert at(11).pinned
    assert not at(13).pinned  # a settling pool whose published number is not a pin


def test_horizon_point_counts_from_the_earliest_end_and_shrinks_by_the_deadline():
    f = forecast(numbers=[("2026-11-01T00:00:00", 90, False, True)])
    out = {"yes": True, "cutoff_at": "2026-12-21T00:00:00", "resolved_at": "2026-12-28T00:00:00"}
    point, _ = smr.horizon_point(f, "t", out, 30)
    # Cut 2026-11-21, 40 days before the deadline.
    assert point.after == pytest.approx(0.5 + 0.4 / (1 + 40 / 30))
    assert smr.horizon_point(f, "t", out, 60) is None


def test_a_pin_is_not_shrunk():
    f = forecast(numbers=[("2026-11-01T00:00:00", 97, True, True)])
    point, _ = smr.horizon_point(f, "t", {"yes": True, "cutoff_at": None, "resolved_at": "2026-12-28T00:00:00"}, 30)
    assert point.before == point.after == 0.97


def test_balanced_diff_weighs_the_two_outcomes_equally():
    many_no = points(9, yes=False, before=0.5, after=0.4)   # better by 0.09
    one_yes = points(1, yes=True, before=0.5, after=0.4)    # worse by 0.11
    assert smr.balanced_diff([*many_no, *one_yes]) == pytest.approx((0.11 - 0.09) / 2)
    assert smr.plain_diff([*many_no, *one_yes]) == pytest.approx((0.11 - 9 * 0.09) / 10)
    assert smr.balanced_diff(many_no) is None


def test_interval_resamples_topics_not_forecasts():
    split = [*points(20, True, 0.5, 0.7), *points(20, True, 0.5, 0.3)]
    one_story = [smr.Point(x.id, "s" if x.after > 0.5 else "r", x.yes, x.before, x.after) for x in split]
    wide, narrow = smr.interval(one_story, smr.plain_diff, 500), smr.interval(split, smr.plain_diff, 500)
    assert wide[1] - wide[0] > 2 * (narrow[1] - narrow[0])
    assert smr.interval(points(5, topic="one"), smr.plain_diff, 10) is None


def test_row9_verdicts():
    better = [*points(20, True, 0.5, 0.6), *points(20, False, 0.5, 0.4)]
    worse = [*points(20, True, 0.5, 0.4), *points(20, False, 0.5, 0.6)]
    assert smr.row9_verdict(better, better) == "PASS"
    assert smr.row9_verdict(better, worse) != "PASS"
    assert smr.row9_verdict(worse, better) == "FAIL: drop it"
    assert smr.row9_verdict(points(5), points(5)).startswith("not scorable")


# --- topics, files, queries

def test_topic_is_the_most_specific_shared_tag():
    crowd = [forecast(f"g{i}", ["Geopolitics"]) for i in range(8)]
    story = [forecast(f"e{i}", ["Geopolitics", "Election"]) for i in range(5)]
    topics = smr.main_topics([*crowd, *story, forecast("rare", ["Chess"]), forecast("own")])
    assert topics["g0"] == "Geopolitics" and topics["e0"] == "Election"
    assert topics["rare"] == "rare" and topics["own"] == "own"


def test_the_first_export_does_not_carry_outcomes():
    for word in ("resolutionOutcome", "outcome_cutoffs", "RESOLVED_"):
        assert word not in smr.ROWS_SQL
    for sql in (smr.ROWS_SQL, smr.OUTCOMES_SQL):
        assert sql.startswith("SET default_transaction_read_only = on;")
        assert "2026-12-27" in sql


def test_commands_run_end_to_end(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(smr, "BOOTSTRAPS", 50)
    f = forecast("f1", numbers=[("2026-11-01T00:00:00", 60, False, True)], rows=three())
    late = forecast("f2", numbers=[("2026-11-01T00:00:00", 60, False, True)], rows=three())
    rows, out = tmp_path / "rows.jsonl", tmp_path / "out.jsonl"
    rows.write_text("SET\n" + "\n".join(json.dumps(x) for x in (f, late)), encoding="utf-8")
    out.write_text("\n".join(json.dumps(x) for x in (
        {"id": "f1", "yes": False, "cutoff_at": None, "resolved_at": "2026-12-28T00:00:00"},
        {"id": "f2", "yes": True, "cutoff_at": "2026-12-01T00:00:00", "resolved_at": "2026-12-28T00:00:00"},
    )), encoding="utf-8")
    for argv in (["count", rows], ["firings", rows], ["score", rows, out]):
        monkeypatch.setattr(sys, "argv", ["x", *map(str, argv)])
        assert smr.main() == 0
    text = capsys.readouterr().out
    assert "row 4: fires on 2" in text
    assert "wrong firing, read its rows: f1" in text
    assert "row 4: firings 1 in 1 topics, right 0, needed None; after the outcome was known, not used: 1" in text
