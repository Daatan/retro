"""The record/replay layer of the offline harnesses (retro#1218). No model is called."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from tm import llm, recorded_calls

_ROOT = Path(__file__).resolve().parents[2]


class Out(BaseModel):
    ok: bool


@pytest.fixture
def provider(monkeypatch):
    """The provider behind both seams; ``provider.calls`` counts what really went out."""
    calls: list[dict] = []
    fail: list[Exception] = []

    async def text(**kwargs):
        calls.append(kwargs)
        if fail:
            raise fail.pop(0)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))], usage=None)

    async def structured(**kwargs):
        calls.append(kwargs)
        if fail:
            raise fail.pop(0)
        return Out(ok=True), None

    monkeypatch.setattr(llm.litellm, "acompletion", text)
    monkeypatch.setattr(llm, "client", SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create_with_completion=structured))))
    return SimpleNamespace(calls=calls, fail=fail)


async def _text(prompt="hello", model="vertex_ai/gemini-3.5-flash-lite", max_tokens=10):
    return await llm.complete_text_once(model, prompt, max_tokens=max_tokens, temperature=0.0)


def _run(path, coro_fn, *, record=False, version="v1", case="c1"):
    async def go():
        with recorded_calls.session(path, record=record, prompt_version=version) as calls:
            with calls.case(case):
                return await coro_fn()
    return asyncio.run(go())


def test_record_then_replay_calls_the_model_once(provider, tmp_path):
    path = tmp_path / "r.jsonl"
    assert _run(path, _text, record=True) == "answer"
    assert _run(path, _text) == "answer"
    assert len(provider.calls) == 1
    call = recorded_calls.load(path)["c1"]["calls"][0]
    assert (call["model"], call["prompt_version"]) == ("vertex_ai/gemini-3.5-flash-lite", "v1")
    assert call["params"]["max_tokens"] == 10 and call["params"]["temperature"] == 0.0


def test_structured_answers_come_back_as_the_response_model(provider, tmp_path):
    path = tmp_path / "r.jsonl"

    async def ask():
        out, _ = await llm.complete_structured(
            "vertex_ai/gemini-3.5-flash-lite", Out, "q", max_tokens=10, timeout=5)
        return out

    _run(path, ask, record=True)
    assert _run(path, ask) == Out(ok=True)
    assert len(provider.calls) == 1


def test_replay_is_the_default_and_a_missing_answer_fails(provider, tmp_path):
    with pytest.raises(recorded_calls.ReplayError, match="no recorded answer"):
        _run(tmp_path / "none.jsonl", _text)
    assert provider.calls == []
    assert not (tmp_path / "none.jsonl").exists()


@pytest.mark.parametrize("change,says", [
    ({"prompt": "hello, edited"}, "prompt changed since the recording.*version v1, now v2"),
    ({"model": "vertex_ai/gemini-3.8-flash"}, "recorded for model"),
    ({"max_tokens": 11}, "call parameters changed"),
])
def test_a_recording_that_no_longer_fits_says_what_moved(provider, tmp_path, change, says):
    path = tmp_path / "r.jsonl"
    _run(path, _text, record=True)
    with pytest.raises(recorded_calls.ReplayError, match=says):
        _run(path, lambda: _text(**change), version="v2")
    assert len(provider.calls) == 1


def test_the_error_reaches_the_harness_through_a_stage_that_fails_open(provider, tmp_path):
    async def fail_open():
        try:
            return await _text()
        except Exception:  # noqa: BLE001 - what every stage does
            return "fallback"

    with pytest.raises(recorded_calls.ReplayError):
        _run(tmp_path / "none.jsonl", fail_open)


def test_a_failed_recording_call_keeps_the_earlier_answer(provider, tmp_path):
    path = tmp_path / "r.jsonl"
    _run(path, _text, record=True)
    provider.fail.append(RuntimeError("boom"))

    async def go():
        with recorded_calls.session(path, record=True) as calls:
            with calls.case("c1"):
                try:
                    await _text("another prompt")
                except RuntimeError:
                    pass
        return calls.unsaved

    assert "boom" in asyncio.run(go())[0]
    assert _run(path, _text) == "answer"


def test_a_throttle_that_the_stage_retried_is_not_a_failure(provider, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "RATE_LIMIT_BACKOFF", [0.001])
    provider.fail.append(RuntimeError("429 rate limit"))
    path = tmp_path / "r.jsonl"

    async def ask():
        return await llm.complete_structured("vertex_ai/x", Out, "q", max_tokens=10, timeout=5)

    _run(path, ask, record=True)
    assert len(recorded_calls.load(path)["c1"]["calls"]) == 1


def test_the_refusal_is_not_read_as_a_throttle():
    assert not llm.is_rate_limit_error(recorded_calls._Refused())


def test_prompt_caching_does_not_read_as_a_changed_prompt():
    flat = [{"role": "user", "content": "ab"}]
    split = [{"role": "user", "content": [{"type": "text", "text": "a"},
                                          {"type": "text", "text": "b"}]}]
    assert recorded_calls.fingerprint(flat) == recorded_calls.fingerprint(split)


def test_the_seams_are_restored(provider, tmp_path):
    before = (llm.litellm.acompletion, llm.client)
    with recorded_calls.session(tmp_path / "r.jsonl"):
        assert llm.litellm.acompletion is not before[0]
    assert (llm.litellm.acompletion, llm.client) == before


def test_no_service_module_imports_the_recorder():
    """It is for the harnesses: the live path must never answer from a file."""
    found = []
    for package in ("pipeline/src/tm", "api/src/forecast_api"):
        for path in (_ROOT / package).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                    if any("recorded_calls" in n for n in names):
                        found.append(str(path))
    assert found == []
