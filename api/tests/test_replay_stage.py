"""The stage harnesses replay the live functions against stored labels (retro#1218, #1225).

The provider is faked: these tests record a run and replay it, with no model call.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from forecast_api import v2_playground
from forecast_api.config import settings
from tm import llm

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "replay_stage.py"
_spec = importlib.util.spec_from_file_location("replay_stage", _SCRIPT)
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)

#: One plausible reply per stage: the text a text call answers, or the fields of a structured one.
REPLIES = {
    "gatekeeper": {"is_prediction": True, "relevance_score": 0.9, "reason": "r"},
    "premise_verifier": '{"dead": true, "reason": "r", "citation": null}',
    "subject_card": {"actors": [{"name_en": "Orvel Tal", "type": "person"}]},
    "query_distill": "Nimbus Freight bankruptcy 2027",
    "event_decomposition": "WHO: Orvel Tal. WHAT: resignation. SCOPE: before 2027-01-01.",
    "anchor_match": '{"same": true, "why": "w"}',
    "precursor_match": '{"relation_type": "alias", "reason": "r"}',
}


@pytest.fixture
def provider(monkeypatch):
    sent: list[dict] = []
    replies: dict = {}

    async def text(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=replies["value"]))], usage=None)

    async def structured(**kwargs):
        sent.append(kwargs)
        return kwargs["response_model"].model_validate(replies["value"]), None

    monkeypatch.setattr(llm.litellm, "acompletion", text)
    monkeypatch.setattr(llm, "client", SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create_with_completion=structured))))
    return SimpleNamespace(sent=sent, replies=replies)


def _replay(stage, cases, recording, *, record=False, run=None, baseline=None):
    return asyncio.run(harness.replay(
        stage, cases, run or harness.STAGES[stage].live(), recording,
        record=record, baseline=baseline))


@pytest.mark.parametrize("stage", sorted(harness.STAGES))
def test_a_recorded_run_replays_without_a_call(provider, tmp_path, stage):
    provider.replies["value"] = REPLIES[stage]
    cases = harness.load_cases(stage)[:2]
    path = tmp_path / "r.jsonl"
    recorded = _replay(stage, cases, path, record=True)
    assert (recorded["failed"], recorded["unsaved"]) == ([], [])
    sent = len(provider.sent)
    replayed = _replay(stage, cases, path)
    assert (replayed["failed"], len(provider.sent)) == ([], sent)
    assert [r["got"] for r in replayed["results"]] == [r["got"] for r in recorded["results"]]
    assert all(r["was"] == r["got"] for r in replayed["results"])


@pytest.mark.parametrize("stage", sorted(harness.STAGES))
def test_nothing_recorded_means_nothing_runs(provider, tmp_path, stage):
    cases = harness.load_cases(stage)
    out = _replay(stage, cases, tmp_path / "none.jsonl")
    assert (out["results"], len(out["failed"]), provider.sent) == ([], len(cases), [])


@pytest.mark.parametrize("stage", sorted(harness.STAGES))
def test_case_ids_are_unique(stage):
    ids = [c["id"] for c in harness.load_cases(stage)]
    assert len(ids) == len(set(ids))


def test_each_stage_asks_the_model_production_runs():
    models = {name: stage.live().model for name, stage in harness.STAGES.items()}
    for name in ("premise_verifier", "subject_card"):
        assert models[name] == "vertex_ai/gemini-3.8-flash"
    for name in ("gatekeeper", "query_distill"):
        assert models[name] == "vertex_ai/gemini-3.5-flash-lite"
    for name in ("event_decomposition", "anchor_match", "precursor_match"):
        assert models[name] == settings.judge_model


def test_a_candidate_is_compared_with_the_stored_verdicts(provider, tmp_path, capsys):
    cases = [c for c in harness.load_cases("anchor_match") if c["id"] == "same-words-differ"]
    current, candidate = tmp_path / "now.jsonl", tmp_path / "cand.jsonl"
    provider.replies["value"] = REPLIES["anchor_match"]
    _replay("anchor_match", cases, current, record=True)
    provider.replies["value"] = '{"same": false, "why": "w"}'
    run = harness.Run("vertex_ai/gemini-3.8-flash", 2000, "low")
    out = _replay("anchor_match", cases, candidate, record=True, run=run, baseline=current)
    sent = provider.sent[-1]
    assert (sent["model"], sent["max_tokens"], sent["reasoning_effort"]) == (
        "vertex_ai/gemini-3.8-flash", 2000, "low")
    text = harness.report(out, 1, "against now.jsonl")
    assert "agrees with the labels: 0 of 1" in text
    assert "same-words-differ: was True, now False" in text
    # The overrides do not outlive the run.
    assert v2_playground.role_params("anchor_match")["max_tokens"] == 200
    assert settings.anchor_match_model is None


def test_a_candidate_may_not_overwrite_productions_recording(provider):
    with pytest.raises(SystemExit):
        harness.main(["anchor_match", "--record", "--model", "vertex_ai/gemini-3.8-flash"])
    assert provider.sent == []


def test_a_replay_with_nothing_recorded_exits_2(provider, tmp_path, capsys):
    assert harness.main(["premise_verifier", "--recording", str(tmp_path / "n.jsonl")]) == 2
    assert "NOT RUN: 8 of 8 cases" in capsys.readouterr().out
    assert provider.sent == []


@pytest.mark.parametrize("got,label,agrees", [
    (["Dana Merrin", "Harbor Party"], ["Dana Merrin", "Harbor Party"], True),
    (["Dana Merrin"], ["Dana Merrin", "Harbor Party"], False),
    (["Orvel Tal", "Varnia"], ["Orvel Tal"], False),
    ([], [], True),
    ("errored", [], False),
])
def test_a_subject_card_agrees_when_the_actors_are_the_expected_ones(got, label, agrees):
    assert harness._same_actors(got, label, {}) is agrees


def test_case_files_are_json_lists():
    for path in harness.CASES_DIR.glob("*.json"):
        assert isinstance(json.loads(path.read_text(encoding="utf-8")), list)
