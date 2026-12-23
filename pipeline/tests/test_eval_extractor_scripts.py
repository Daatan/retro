"""The extractor evals must not read failed calls as a good result (retro#1218)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import eval_extractor_adjacent_events as adjacent  # noqa: E402
import eval_extractor_stability as stability  # noqa: E402


@pytest.mark.parametrize(
    ("results", "verdict"),
    [
        ([], "NO VERDICT (100 of 100 runs failed)"),
        ([False] * 89, "NO VERDICT (11 of 100 runs failed)"),
        ([False] * 90, "GO"),
        ([True] * 20 + [False] * 80, "ESCALATE TO HUMAN CALL"),
        ([True] * 30 + [False] * 70, "HARD NO-GO"),
    ],
)
def test_verdict_needs_answered_runs(results, verdict):
    assert adjacent._verdict(results, 100) == verdict


def test_stability_shows_no_number_without_two_stances():
    assert stability._cell({}, "stance_stdev") == "n/a"
    assert stability._cell({"n_stances": 1, "stance_stdev": 0.0}, "stance_stdev") == "n/a"
    assert stability._cell({"n_stances": 8, "stance_stdev": 0.0}, "stance_stdev") == "0.000"


def test_default_model_is_the_one_in_use():
    from tm.config import settings

    assert adjacent.MODELS == stability.MODELS == [settings.extractor_model]
