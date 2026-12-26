"""The read-only funnel measurement script (retro#849), on a synthetic export."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

API = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "measure_first_pass_relevance", API / "scripts" / "measure_first_pass_relevance.py"
)
assert SPEC and SPEC.loader
mfp = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mfp)

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "first_pass_relevance" / "synthetic_export.jsonl"


def scored():
    return [r for r in mfp.read_export(SAMPLE) if r["max_noul"] is not None]


def test_agreement_cells():
    out = mfp.measure(scored(), 0.15)
    assert (out["both_pass"], out["first_pass_drops"]) == (3, 2)
    assert (out["both_reject"], out["first_pass_admits"]) == (2, 1)
    assert [r["url"] for r in out["lost_with_claims"]] == ["https://example.test/article-3"]


def test_auc():
    assert mfp.auc([0.9, 0.1], [True, False]) == 1.0
    assert mfp.auc([0.5, 0.5], [True, False]) == 0.5
    assert mfp.auc([0.5], [True]) is None


def test_report(capsys):
    assert mfp.main([str(SAMPLE)]) == 0
    text = capsys.readouterr().out
    assert "pairs: 10 (judge rejected 4)" in text
    assert "with a first-pass score from gemini-decision: 8 (judge rejected 3)" in text
    assert "NOT ANSWERABLE" not in text
    assert "article-3" in text


def test_says_when_rejected_pairs_have_no_score():
    rows = [r for r in mfp.read_export(SAMPLE) if r["judge_relevant"]]
    assert "NOT ANSWERABLE" in mfp.report(rows)


def test_two_score_scales_are_not_mixed():
    rows = mfp.read_export(SAMPLE)
    rows[0] = {**rows[0], "provider": "openrouter"}
    with pytest.raises(SystemExit):
        mfp.report(rows)
    assert "from openrouter: 1 " in mfp.report(rows, "openrouter")
