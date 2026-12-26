"""The paid replay of the settlement verifier must measure what production runs (retro#1218)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from forecast_api import forecaster
from forecast_api.config import settings
from forecast_api.settlement_verifier import Verdict
from tm import llm

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "replay_settlement_verifier.py"


@pytest.fixture
def replay(monkeypatch):
    # The script puts the drop-in's values in the environment; keep that inside the test.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    spec = importlib.util.spec_from_file_location("replay_settlement_verifier", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(settings, "settlement_verdict_cache_enabled", True)
    monkeypatch.setattr(settings, "settlement_verifier_votes", 3)  # the shipped default
    return module


def test_settings_come_from_the_drop_in_production_runs(replay):
    live = replay.live_settings()
    assert set(live) == {
        "SETTLEMENT_VERIFIER_MODEL", "SETTLEMENT_VERIFIER_MAX_TOKENS",
        "SETTLEMENT_VERIFIER_REASONING_EFFORT",
    }
    assert "bedrock" not in live["SETTLEMENT_VERIFIER_MODEL"]


@pytest.mark.parametrize("status,answer,right", [
    ("RESOLVED_CORRECT", "YES", True), ("RESOLVED_CORRECT", "NO", False),
    ("RESOLVED_WRONG", "NO", True), ("RESOLVED_WRONG", "YES", False),
    ("ACTIVE", "YES", None), (None, "YES", None),
])
def test_a_pin_is_right_when_its_answer_is_the_outcome(replay, status, answer, right):
    assert replay.pin_was_right(status, answer) is right


def _run(replay, monkeypatch, tmp_path, answers):
    replies = iter(answers)

    async def fake(question, votes, **kwargs):
        return next(replies)

    async def no_store(*args, **kwargs):
        raise AssertionError("a replay must not touch the verdict store")

    monkeypatch.setattr(forecaster, "verify_settlement", fake)
    monkeypatch.setattr(forecaster, "put_verdict", no_store)
    cases = tmp_path / "pins.json"
    cases.write_text(json.dumps([{
        "q": "Will X happen?", "status": "RESOLVED_WRONG", "m": 97,
        "votes": [{"o": "a.com", "d": "2026-01-01", "c": [{"claim": "X happened", "quote": "x"}]}],
    }]), encoding="utf-8")
    out = tmp_path / "out.json"
    code = asyncio.run(replay.main([str(cases), "--model", "m", "--json-out", str(out)]))
    return code, json.loads(out.read_text(encoding="utf-8"))[0]


def test_the_majority_decides_and_nothing_is_remembered(replay, monkeypatch, tmp_path, capsys):
    yes, no = Verdict(True, "y"), Verdict(False, "n")
    code, row = _run(replay, monkeypatch, tmp_path, [yes, no, no])
    assert code == 0
    assert (row["settles"], row["agree"], row["samples"], row["right"]) == (False, 2, 3, False)
    assert "refused 1 of 1 wrong ones" in capsys.readouterr().out


def test_a_run_where_every_call_failed_is_not_a_result(replay, monkeypatch, tmp_path):
    code, _ = _run(replay, monkeypatch, tmp_path, [Verdict(True, "timeout", errored=True)] * 3)
    assert code == 1


def test_a_recording_replays_for_free_and_compares_with_stored_verdicts(
    replay, monkeypatch, tmp_path, capsys,
):
    """retro#1225: a Gemini candidate against the verdicts another model stored."""
    sent = []

    async def provider(**kwargs):
        sent.append(kwargs)
        message = SimpleNamespace(content='{"settles": false, "reason": "not the event"}')
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    monkeypatch.setattr(llm.litellm, "acompletion", provider)
    cases = tmp_path / "pins.json"
    cases.write_text(json.dumps([{
        "q": "Will X happen?", "m": 97, "stored": True,
        "votes": [{"o": "a.com", "d": "2026-01-01", "c": [{"claim": "X happened", "quote": "x"}]}],
    }]), encoding="utf-8")
    args = [str(cases), "--model", "vertex_ai/gemini-3.8-flash"]

    assert asyncio.run(replay.main(args)) == 2  # replay is the default: nothing recorded yet
    assert sent == [] and "no recorded answer" in capsys.readouterr().out

    assert asyncio.run(replay.main([*args, "--record"])) == 0
    assert len(sent) == 3
    capsys.readouterr()

    assert asyncio.run(replay.main(args)) == 0
    assert len(sent) == 3
    out = capsys.readouterr().out
    assert "agrees with the stored verdicts: 0 of 1" in out and "keep → veto" in out
