"""retro#1198: the plan's reference cases, each a real pool frozen at the moment of the
complaint (`scripts/reference_cases.py`).

They pin today's number, not a target: a change to pool arithmetic that moves one of them
fails here and names the case, the issue and the way the number was wanted to move. An
intended move is restamped with
``scripts/pool_whatif.py rebaseline --corpus tests/fixtures/pool_corpus/reference_cases.jsonl.gz``.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from forecast_api import pool_corpus as pc

FIXTURE = Path(__file__).parent / "fixtures" / "pool_corpus" / "reference_cases.jsonl.gz"

#: The plan's seven cases: four are held; the rest are named in the header with the
#: reason and the place that covers them.
EXPECTED = {
    "speaker-majority-filed", "unity-offer-stuck", "rotation-offer",
    "government-change-eve",
}
NOT_HELD = {"july-false-pin", "quiet-forecast", "five-article-pool", "government-change-night"}
#: Points between a rebuilt pool and the number production stored at that moment.
MAX_GAP = 1.5


@pytest.fixture(scope="module")
def cases() -> tuple[dict, list[dict]]:
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as fh:
        header, *records = [json.loads(line) for line in fh if line.strip()]
    return header, records


def test_the_file_is_a_pool_corpus_with_every_case(cases):
    header, records = cases
    _header, pools = pc.read_corpus(FIXTURE)
    assert len(pools) == len(records)
    assert {r["case"] for r in records} == EXPECTED
    assert {c["case"] for c in header["not_held"]} == NOT_HELD
    assert all(c["why"] for c in header["not_held"])
    assert header["text_settings"] == pc.text_settings()


def test_every_case_still_gives_its_number(cases):
    _header, records = cases
    moved = []
    for rec in records:
        now = pc.baseline_of(pc.replay_pool(pc.pool_from_record(rec)))
        if now != pytest.approx(rec["baseline"], abs=1e-6):
            moved.append(f"  {rec['case']} ({rec['issue']}): {rec['baseline']} -> {now}, wanted {rec['wanted']}")
    if moved:
        pytest.fail(
            "reference cases moved:\n" + "\n".join(moved) + "\nIf intended, rebaseline the file "
            "and put the moves in the PR.",
            pytrace=False,
        )


def test_a_rebuilt_case_is_the_pool_of_its_moment(cases):
    """A rebuilt pool must give the pool number production stored then, or it is not that
    pool. Checked on `rebuilt_percent`, stamped at build time: `baseline` is free to move
    when a change is meant to move the case."""
    _header, records = cases
    for rec in records:
        assert rec["wanted"] in ("higher", "lower")
        assert rec["issue"] and rec["note"]
        assert abs(rec["rebuilt_percent"] - rec["stored_percent"]) <= MAX_GAP, rec["case"]


def test_the_file_holds_no_article_text(cases):
    _header, records = cases
    for rec in records:
        for row in rec["rows"]:
            assert len(row) == len(pc.COLUMNS)
            for value in row:
                assert value is None or isinstance(value, (int, float)) or len(value) <= 80
