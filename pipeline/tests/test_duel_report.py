"""The TruthMachine against Polymarket report (retro#1220). No network."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tm import duel_report as duel


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def event(eid="E1", **extra):
    return {"id": eid, "name": f"Event {eid}", "outcome": True, "outcome_date": "2026-05-15",
            "oracle_question": "Will it happen?",
            "polymarket": {"url": "https://example.com/m"}, **extra}


PRICES = [{"date": "2026-05-01", "probability": 0.4}, {"date": "2026-05-08", "probability": 0.7},
          {"date": "2026-05-14", "probability": 0.99}]


def test_only_events_with_a_market_and_prices_are_compared(tmp_path):
    for ev in (event("A"), event("B", polymarket={}), event("C"), event("D")):
        write(tmp_path / "events" / f"{ev['id']}.json", ev)
    write(tmp_path / "polymarket" / "A.json", {"prices": PRICES})
    write(tmp_path / "polymarket" / "B.json", {"prices": PRICES})
    write(tmp_path / "polymarket" / "C.json", {"prices": []})
    assert [e["id"] for e in duel.load_events_with_pm(tmp_path)] == ["A"]
    assert {e["id"]: "_pm" in e for e in duel.load_all_events(tmp_path)} == {
        "A": True, "B": True, "C": False, "D": False}


@pytest.mark.parametrize("t_days,invert,expected", [
    (7, False, 0.7),   # the last price on or before outcome - 7 days
    (8, False, 0.4),
    (7, True, 0.3),
    (30, False, 0.4),  # nothing that early: the earliest price there is
])
def test_the_market_price_is_the_one_known_at_t(t_days, invert, expected):
    ev = event(polymarket={"url": "u", "invert": invert}, _pm={"prices": PRICES})
    assert duel.pm_probability(ev, t_days) == expected


def test_vault_articles_stop_at_the_cutoff_and_skip_what_cannot_be_dated(tmp_path):
    def article(h, date, marker=False, **extra):
        write(tmp_path / "vault2" / "extractions" / f"{h}_E1_v1.json",
              {"status": "gate_rejected"} if marker else {"predictions": []})
        write(tmp_path / "vault2" / "articles" / f"{h}.json",
              {"published_at": date, "url": f"https://www.example.com/{h}", "headline": h,
               "text": "t", **extra})

    article("kept", "2026-05-08")
    article("late", "2026-05-09")
    article("undated", "2026-05-01", estimated_date=True)
    article("marker", "2026-05-01", marker=True)
    got = duel._load_vault2_articles(tmp_path, "E1", "2026-05-08")
    assert [(a["title"], a["source"]) for a in got] == [("kept", "example.com")]


@pytest.fixture
def oracle(monkeypatch, tmp_path):
    replies: list = []
    posts: list = []

    def post(url, **kwargs):
        posts.append(kwargs["json"])
        status, body = replies.pop(0)
        return SimpleNamespace(status_code=status, json=lambda: body, text="")

    monkeypatch.setenv("ORACLE_API_KEY", "dummy")
    monkeypatch.setattr(duel.httpx, "post", post)
    monkeypatch.setattr(duel.time, "sleep", lambda s: None)
    monkeypatch.setattr(duel, "_load_vault2_articles", lambda *a: [{
        "url": "u", "title": "t", "snippet": "", "source": "s",
        "published_date": "2026-05-01", "text": ""}])
    return SimpleNamespace(replies=replies, posts=posts, data=tmp_path)


def test_a_forecast_is_retried_converted_and_cached(oracle):
    oracle.replies.extend([(503, {}), (200, {"mean": 0.5, "articles_used": 1})])
    got = duel.fetch_tm_probabilities_oracle(oracle.data, [event()], 7)
    assert (got["E1"]["probability"], got["E1"]["cutoff_date"]) == (0.75, "2026-05-08")
    again = duel.fetch_tm_probabilities_oracle(oracle.data, [event()], 7)
    assert again == got and len(oracle.posts) == 2


def test_a_placeholder_answer_has_no_probability_and_an_error_no_entry(oracle):
    oracle.replies.extend([(200, {"placeholder": True}), (400, {})])
    got = duel.fetch_tm_probabilities_oracle(oracle.data, [event("A"), event("B")], 7)
    assert got["A"]["probability"] is None and got["A"]["placeholder"]
    assert "B" not in got


def test_without_a_key_nothing_is_asked(oracle, monkeypatch):
    monkeypatch.delenv("ORACLE_API_KEY")
    assert duel.fetch_tm_probabilities_oracle(oracle.data, [event()], 7) == {}
    assert oracle.posts == []


def tm(p):
    return {"probability": p, "articles_used": 2, "mean_stance": 2 * p - 1}


def test_rows_score_both_sides_and_name_the_winner():
    events = [event("A", _pm={"prices": PRICES}), event("B", _pm={"prices": PRICES})]
    rows = duel.build_rows(events, {"A": tm(0.9)}, 7)
    assert (rows[0]["tm_brier"], rows[0]["pm_brier"], rows[0]["winner"]) == (0.01, 0.09, "tm")
    assert (rows[1]["tm_brier"], rows[1]["winner"], rows[1]["pm_price_days"]) == (None, None, 7)
    assert duel.avg_brier(rows, "tm_brier") == 0.01
    assert duel.avg_brier([], "tm_brier") is None


def test_the_interval_of_a_mean():
    assert duel.bootstrap_ci([0.2]) == (None, None)
    low, high = duel.bootstrap_ci([0.1, 0.2, 0.3], n_boot=500)
    assert 0.1 <= low <= 0.2 <= high <= 0.3
    assert duel.bootstrap_ci([0.1, 0.2, 0.3], n_boot=500) == (low, high)


def sweep(tmp_path, present: dict[int, list[str]]):
    events = [event(e, _pm={"prices": PRICES}) for e in ("A", "B")]
    for t, ids in present.items():
        for eid in ids:
            write(tmp_path / "duel_oracle" / f"{eid}_T{t}.json",
                  {"t_days": t, "probability": 0.8, "articles_used": 1, "mean_stance": 0.6})
    return duel.run_sweep(tmp_path, events, sorted(present), html_only=True)


def test_a_sweep_averages_only_events_present_at_every_horizon(tmp_path):
    out = sweep(tmp_path, {1: ["A", "B"], 7: ["A"]})
    assert [r["id"] for r in out[1]["common"]] == ["A"]
    assert out[1]["n_common"] == out[7]["n_common"] == 1


@pytest.mark.xfail(strict=True, reason=(
    "an empty intersection is read as 'not started yet', so the next horizon refills it"))
def test_horizons_with_no_event_in_common_average_nothing(tmp_path):
    out = sweep(tmp_path, {1: ["A"], 7: ["B"], 14: ["A"]})
    assert [out[t]["n_common"] for t in (1, 7, 14)] == [0, 0, 0]


def test_the_page_renders(tmp_path):
    events = [event("A", _pm={"prices": PRICES, "question": "Q?"})]
    rows = duel.build_rows(events, {"A": tm(0.9)}, 7)
    coverage = [{"id": "A", "name": "Event A", "category": "", "outcome_date": "2026-05-15",
                 "has_pm": True, "has_tm": True}]
    out = tmp_path / "duel.html"
    duel.render_html(rows, 7, out, coverage, horizon_data=sweep(tmp_path, {1: ["A"], 7: ["A"]}))
    html = out.read_text()
    assert "Event A" in html and html.rstrip().endswith("</html>")
