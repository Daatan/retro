"""`tm.reaggregate`: which atlas entries it picks and what it writes back (retro#1220)."""

import json

import pytest

from tm import reaggregate
from tm.models import PredictionExtraction


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(reaggregate.asyncio, "sleep", no_sleep)


def _pred(stance):
    return {"quote": f"q{stance}", "claim": "c", "stance": stance, "certainty": 0.5}


def _entry(tmp_path, name, *stances, event="E1", source="s1"):
    path = tmp_path / "atlas" / event / source / f"entry_{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "headline": f"H {name}", "article_date": "2025-05-20", "article_url": "https://a.test/כתבה",
        "predictions": [_pred(s) for s in stances],
    }, ensure_ascii=False))
    return path


def _aggregator(monkeypatch, fail_on=None):
    calls = []

    async def fake(preds, *, event_name, source_name, article_date):
        calls.append((event_name, source_name, article_date, [p.stance for p in preds]))
        if event_name == fail_on:
            raise RuntimeError("model down")
        return PredictionExtraction(**_pred(0.3))

    monkeypatch.setattr(reaggregate, "aggregate_article_predictions", fake)
    return calls


class TestFindProblematicEntries:
    def test_only_a_spread_above_the_threshold_widest_first(self, tmp_path):
        _entry(tmp_path, "at_limit", 0.0, 0.5)
        _entry(tmp_path, "single", 0.9)
        _entry(tmp_path, "wide", -0.5, 0.0, 0.5)
        _entry(tmp_path, "wider", -1.0, 1.0, event="E2", source="s2")
        found = reaggregate.find_problematic_entries(tmp_path / "atlas", 0.5)
        assert [(e["event_id"], e["source_id"], e["n"], e["spread"]) for e in found] == [
            ("E2", "s2", 2, 2.0), ("E1", "s1", 3, 1.0),
        ]

    def test_an_unreadable_entry_is_skipped(self, tmp_path):
        good = _entry(tmp_path, "good", -1.0, 1.0)
        good.with_name("entry_bad.json").write_text("{")
        good.with_name("entry_nostance.json").write_text('{"predictions": [{}, {}]}')
        found = reaggregate.find_problematic_entries(tmp_path / "atlas", 0.4)
        assert [e["path"] for e in found] == [good]


class TestReaggregate:
    async def test_the_entry_becomes_one_prediction_and_keeps_the_rest(self, monkeypatch, tmp_path):
        path = _entry(tmp_path, "a", -1.0, 1.0)
        for kind, name in (("events", "E1"), ("sources", "s1")):
            (tmp_path / kind).mkdir()
            (tmp_path / kind / f"{name}.json").write_text(json.dumps({"name": f"Name of {name}"}))
        calls = _aggregator(monkeypatch)
        await reaggregate.reaggregate(tmp_path, 0.4, dry_run=False)
        assert calls == [("Name of E1", "Name of s1", "2025-05-20", [-1.0, 1.0])]
        after = json.loads(path.read_text())
        assert [p["stance"] for p in after["predictions"]] == [0.3]
        assert (after["aggregated"], after["original_prediction_count"]) == (True, 2)
        assert (after["headline"], after["article_url"]) == ("H a", "https://a.test/כתבה")
        assert reaggregate.find_problematic_entries(tmp_path / "atlas", 0.4) == []

    async def test_a_dry_run_calls_no_model_and_writes_nothing(self, monkeypatch, tmp_path):
        path = _entry(tmp_path, "a", -1.0, 1.0)
        before, calls = path.read_text(), _aggregator(monkeypatch)
        await reaggregate.reaggregate(tmp_path, 0.4, dry_run=True)
        assert (path.read_text(), calls) == (before, [])

    async def test_a_failed_call_leaves_its_entry_and_the_next_one_runs(self, monkeypatch, tmp_path):
        bad = _entry(tmp_path, "a", -1.0, 1.0)
        good = _entry(tmp_path, "b", -0.5, 0.5, event="E2")
        before, calls = bad.read_text(), _aggregator(monkeypatch, fail_on="E1")
        await reaggregate.reaggregate(tmp_path, 0.4, dry_run=False)
        assert [c[0] for c in calls] == ["E1", "E2"]  # no name file: the id stands in
        assert bad.read_text() == before
        assert json.loads(good.read_text())["aggregated"] is True
