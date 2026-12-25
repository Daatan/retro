"""retro#1218: recorded extractor responses, replayed through the code that runs after the model.

The committed file holds what the live model answered on the public A/B cases, and what the
guard chain made of each answer when it was last stamped. A guard change that moves any of
them fails here and names the cases. No model is called.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

import tm.extractor
from tm.models import PredictionExtraction

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "extractor_replay.py"
# scripts/ is not an importable package: load the module by path. Registered in sys.modules
# because its dataclasses look their module up there.
_spec = importlib.util.spec_from_file_location("extractor_replay", _SCRIPT)
er = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = er
_spec.loader.exec_module(er)


@pytest.fixture(scope="module")
def corpus():
    return er.read_corpus(er.DEFAULT_CORPUS)


@pytest.fixture(scope="module")
def cases():
    return er.all_cases()


def test_every_recorded_response_replays_to_its_stamp(corpus, cases):
    found = er.moves(corpus[1], cases)
    if found:
        pytest.fail(
            f"{len(found)} recorded claims no longer get their stamped result:\n{er.format_moves(found)}\n"
            "If the move is intended: `uv run python scripts/extractor_replay.py rebaseline`, "
            "and put its output in the PR.",
            pytrace=False,
        )


def test_the_responses_belong_to_the_committed_cases(corpus, cases):
    stale = [
        r.case_id for r in corpus[1]
        if r.case_id not in cases or r.input_hash != er.input_hash(cases[r.case_id])
    ]
    assert not stale, f"the text of these cases changed after their responses were recorded: {stale}"


def test_the_corpus_exercises_the_chain(corpus, cases):
    assert len(corpus[1]) >= 60
    # Without these the first test would pass on a chain that does nothing.
    assert {"enforce_precursor_cap", "enforce_decider_intent_stance_cap",
            "enforce_settlement_event_date"} <= set(er.step_coverage(corpus[1], cases))


def test_a_changed_guard_is_caught(corpus, cases, monkeypatch):
    monkeypatch.setattr(tm.extractor, "enforce_precursor_cap", lambda predictions: predictions)
    found = er.moves(corpus[1], cases)
    assert found
    assert any(m.before and "fact_signal" in m.before for m in found)


def test_a_dropped_claim_is_told_from_an_untouched_one(corpus, cases, monkeypatch):
    rec = next(r for r in corpus[1] if any(len(run) >= 2 for run in r.runs))
    run = next(run for run in rec.runs if len(run) >= 2)
    monkeypatch.setattr(er, "apply_guard_chain", lambda predictions, ctx, *, lane: predictions[1:])
    assert er.replay(run, cases[rec.case_id]) == [None] + [{}] * (len(run) - 1)


def test_replay_does_not_edit_the_recording(corpus, cases):
    rec = next(r for r in corpus[1] if any(any(c) for c in r.after))
    before = json.dumps(rec.runs)
    for run in rec.runs:
        er.replay(run, cases[rec.case_id])
    assert json.dumps(rec.runs) == before


def _arm(tmp_path, case, runs, **over) -> Path:
    fields = {k: getattr(case, k) for k in case.__dataclass_fields__}
    payload = {
        "label": "x", "model": "m", "thinking": True, "reasoning_effort": "low",
        "use_control_description": False,
        "cases": {case.id: {"case": {**fields, "tags": list(case.tags)}, "runs": runs}},
        **over,
    }
    path = tmp_path / "arm.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_an_outside_arm_is_compared_with_the_models_own_answer(tmp_path, corpus, cases):
    rec = next(r for r in corpus[1] if any(any(c) for c in r.after))
    _, records, arm_cases = er.read_arm(_arm(tmp_path, cases[rec.case_id], rec.runs))
    changed = sum(c != {} for run in rec.after for c in run)
    assert len(er.moves(records, arm_cases)) == changed


def test_build_refuses_text_that_is_not_a_committed_case(tmp_path, corpus, cases):
    rec = corpus[1][0]
    other = replace(cases[rec.case_id], article_text="A real article")
    path = _arm(tmp_path, other, rec.runs)
    with pytest.raises(SystemExit, match="is not the one in"):
        er.main(["build", str(path), "--prompt-version", er.locked_prompt()["version"],
                 "--recorded", "2026-12-22"])


def test_an_arm_with_failed_calls_is_refused(tmp_path, cases):
    case = next(iter(cases.values()))
    with pytest.raises(SystemExit, match="no recorded response"):
        er.read_arm(_arm(tmp_path, case, []))


def test_expectations_are_scored_on_the_models_answer_and_after_the_chain(corpus, cases, monkeypatch):
    rec = next(r for r in corpus[1] if "stance_sign" in cases[r.case_id].expect)
    raw, _after, n = er.expectations_met([rec], cases)[rec.case_id]

    def drop_all(predictions, ctx, *, lane) -> list[PredictionExtraction]:
        return []

    monkeypatch.setattr(er, "apply_guard_chain", drop_all)
    assert raw > 0
    assert er.expectations_met([rec], cases)[rec.case_id] == (raw, 0, n)
