"""Digest shadow (retro#1201): the digest and prompt are the backtest's, the lane is bounded,
and nothing it does reaches the response."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from forecast_api import digest_shadow as ds
from forecast_api.config import settings as api_settings
from forecast_api.models import ClaimDetail, PoolAggregateRequest, PoolSourceInput

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


def _claim(text: str) -> ClaimDetail:
    return ClaimDetail.model_construct(claim=text)


def _src(date, outlet, *claims) -> PoolSourceInput:
    return PoolSourceInput.model_construct(
        stance=0.2, certainty=0.5, credibility_weight=1.0, relevance_score=1.0,
        published_date=date, outlet=outlet, claims_detail=[_claim(c) for c in claims] or None,
    )


def _req(sources, **over) -> PoolAggregateRequest:
    base = dict(sources=sources, question="X will happen by Dec 31", claim_deadline="2026-12-31T00:00:00Z",
                claim_created_at="2026-10-01T00:00:00Z", prediction_id="p1", resolution_rules=None)
    return PoolAggregateRequest.model_construct(**{**base, **over})


def test_digest_is_newest_first_two_claims_a_row_and_carries_no_numbers():
    n, lines = ds.build_digest([
        _src("2026-11-01", "Old Post", "an old\nclaim"),
        _src("2026-12-09", "New Times", "first", "second", "third"),
        _src("2026-12-05", None, "mid"),
        _src("2026-12-08", "Empty", ),
    ])
    assert n == 3
    assert lines == [
        "2026-12-09 | New Times | first ; second",
        "2026-12-05 | ? | mid",
        "2026-11-01 | Old Post | an old claim",
    ]


def test_digest_shows_at_most_max_rows_and_counts_all():
    n, lines = ds.build_digest([_src(f"2026-01-{1 + i % 28:02d}", "O", f"c{i}") for i in range(150)])
    assert (n, len(lines)) == (150, ds.MAX_ROWS)


def test_prompt_is_the_backtested_text():
    prompt = ds.build_prompt(question="Q?", rules=None, created="2026-10-01T00:00:00Z",
                             deadline="2026-12-31T00:00:00Z", today="2026-12-10", n_rows=5, lines=["a", "b"])
    assert prompt == (
        "You are an expert forecaster. Today is 2026-12-10. Estimate the probability that the statement below resolves YES.\n\n"
        "Statement: Q?\nResolution rules: (none given)\nAsked on: 2026-10-01. Deadline: 2026-12-31.\n\n"
        "Below are claims extracted from 5 news articles collected for this question (newest first; 2 shown). "
        "They can repeat one another, and a few may be misread or off-topic. Weigh what has actually happened, "
        "what is formally scheduled, who decides, how much time is left, and how often such things happen. "
        "A recent decisive fact outweighs many older moderate reports.\n\n"
        "Use only what was knowable on 2026-12-10. Do not use knowledge of later events.\n\n"
        "a\nb\n\n"
        'Answer with JSON only: {"probability": <integer 1-99>, "reason": "<one sentence>"}'
    )
    assert ds.PROMPT_VERSION == "digest-v1"


@pytest.mark.parametrize("text,expected", [
    ('{"probability": 7, "reason": "the vote failed"}', (7, "the vote failed")),
    ('```json\n{"probability": 93, "reason": "a \\"quoted\\" word"}\n```', (93, 'a \\"quoted\\" word')),
    ('{"probability": 0, "reason": "x"}', (None, "x")),
    ('{"probability": 100}', (None, "")),
    ("I cannot say", (None, "")),
    ("", (None, "")),
])
def test_parse_answer(text, expected):
    assert ds.parse_answer(text) == expected


def test_read_pool_writes_one_ledger_row_per_model_and_an_error_row_for_no_number(tmp_path):
    async def completer(model, prompt, **kw):
        assert kw == {"max_tokens": ds.MAX_TOKENS, "timeout": 30}
        if model == "m-broken":
            raise TimeoutError("slow")
        return ('{"probability": 12, "reason": "r"}' if model == "m-a" else "no idea"), {"input_tokens": 9}

    ledger = tmp_path / "l.jsonl"
    req = _req([_src("2026-12-0%d" % d, "O", "c") for d in (1, 2, 3)], resolution_rules="Rules.")
    answered = asyncio.run(ds.read_pool(req, pool_mean_pct=31.0, models=["m-a", "m-b", "m-broken"],
                                        ledger=ledger, timeout_s=30, now=NOW, completer=completer))
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert answered == 1
    assert [(r["model"], r["probability"], r.get("error")) for r in rows] == [
        ("m-a", 12, None), ("m-b", None, "no_number"), ("m-broken", None, "TimeoutError('slow')"),
    ]
    assert rows[0] == {
        "ts": "2026-12-10T09:00:00+00:00", "q8": ds.question_fingerprint(req.question), "prediction_id": "p1",
        "question": req.question, "model": "m-a", "prompt_version": "digest-v1", "pool_mean_pct": 31.0,
        "n_rows": 3, "n_shown": 3, "rules_present": True, "probability": 12, "reason": "r",
        "usage": {"input_tokens": 9},
    }


def _settings(tmp_path, **over):
    base = dict(pool_digest_shadow_models="m-a,m-b", pool_digest_shadow_daily_cap=300,
                pool_digest_shadow_timeout_seconds=30,
                resolved_pool_digest_shadow_path=tmp_path / "slots",
                resolved_pool_digest_shadow_ledger=tmp_path / "l.jsonl")
    return SimpleNamespace(**{**base, **over})


def _fire(req, settings, monkeypatch, answer='{"probability": 40, "reason": "r"}'):
    calls = []

    async def completer(model, prompt, **kw):
        calls.append(model)
        return answer, {}

    monkeypatch.setattr(ds, "complete_text_once_with_usage", completer)

    async def run():
        ds.maybe_fire(req, pool_mean_pct=30.0, settings=settings)
        await asyncio.gather(*list(ds._tasks))

    asyncio.run(run())
    return calls


def test_one_reading_per_question_per_day(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_one_at_a_time", asyncio.Semaphore(1))
    s = _settings(tmp_path)
    req = _req([_src("2026-12-01", "O", "c")] * 3)
    assert _fire(req, s, monkeypatch) == ["m-a", "m-b"]
    assert _fire(req, s, monkeypatch) == []
    assert _fire(_req([_src("2026-12-01", "O", "c")] * 3, question="Another one"), s, monkeypatch) == ["m-a", "m-b"]


def test_daily_cap_stops_a_sweep_and_releases_the_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_one_at_a_time", asyncio.Semaphore(1))
    s = _settings(tmp_path, pool_digest_shadow_daily_cap=3)
    rows = [_src("2026-12-01", "O", "c")] * 3
    assert len(_fire(_req(rows, question="q1"), s, monkeypatch)) == 2
    assert _fire(_req(rows, question="q2"), s, monkeypatch) == []  # 2 + 2 > 3


def test_a_day_with_no_usable_answer_frees_the_slot_for_a_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_one_at_a_time", asyncio.Semaphore(1))
    s = _settings(tmp_path)
    req = _req([_src("2026-12-01", "O", "c")] * 3)
    assert len(_fire(req, s, monkeypatch, answer="no idea")) == 2
    assert len(_fire(req, s, monkeypatch)) == 2


def test_does_nothing_without_models_a_question_or_three_rows_with_claims(tmp_path, monkeypatch):
    rows = [_src("2026-12-01", "O", "c")] * 3
    assert _fire(_req(rows), _settings(tmp_path, pool_digest_shadow_models=" "), monkeypatch) == []
    assert _fire(_req(rows, question=None), _settings(tmp_path), monkeypatch) == []
    assert _fire(_req(rows[:2] + [_src("2026-12-01", "O")]), _settings(tmp_path), monkeypatch) == []


def test_answer_budget_is_the_gemini_backtests():
    # Thinking comes out of it; 1500 would cut answers the backtest got at 4000.
    assert ds.MAX_TOKENS == 4000


def test_off_by_default_and_never_raises():
    assert api_settings.pool_digest_shadow_enabled is False
    assert api_settings.pool_digest_shadow_models == ""
    ds.maybe_fire(object(), pool_mean_pct=None, settings=object())  # malformed inputs: swallowed
