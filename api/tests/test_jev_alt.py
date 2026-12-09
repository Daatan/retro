"""retro#1188 — a second Jev-API provider, log-only (jev_alt.py), and its wiring in
_process_article. The HTTP layer has its own tests (test_jev_provider.py); these pin the log
lines, the key and status handling, and that the live path never waits on the second provider."""
import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from forecast_api import forecaster
from forecast_api import jev_alt as ja
from forecast_api import jev_shadow as js
from forecast_api.config import settings as api_settings
import tm.extractor as tm_extractor
from tm.models import GatekeeperOutput, PredictionExtraction
from tm.web_search import SearchResult

ARTICLE = "Analysts expect the event to happen in October. The weather was sunny."
QUESTION = "Will the event happen by 2026-12-31?"
QUOTE = "Analysts expect the event to happen in October."


def _messages(caplog, event):
    return [r.getMessage() for r in caplog.records if f"event={event} " in r.getMessage()]


@pytest.fixture
def key(monkeypatch):
    asked: list = []
    monkeypatch.setattr(ja, "resolve_api_key", lambda key, provider: asked.append(provider.name) or "gk")
    return asked


# ---------------------------------------------------------------- the gate line

async def test_gate_alt_logs_beside_the_live_verdict(monkeypatch, caplog, key):
    seen: list = []

    async def pass1(**kw):
        seen.append(kw)
        return {"nouls": [0.31, 0.02], "max_noul": 0.31, "sentences": ["a", "b"], "ms": 410, "tok_in": 900}
    monkeypatch.setattr(ja, "jev_pass1", pass1)
    with caplog.at_level(logging.INFO, logger="forecast_api.jev_alt"):
        await ja.fire_jev_gate_alt(text=ARTICLE, question=QUESTION, url="http://x/1", n_preds=2,
                                   live_max_noul=0.05, provider="gemini-decision", timeout_s=8.0)
    (line,) = _messages(caplog, "jev_gate_alt")
    assert ("provider=gemini-decision max_noul=0.310 live_max_noul=0.050 n_preds=2 status=ok "
            "script=latin n_sents=2 alt_ms=410 tok_in=900 q8=") in line
    assert line.endswith("url=http://x/1")
    p = js.PROVIDERS["gemini-decision"]
    assert key == ["gemini-decision"]
    assert seen[0]["api_key"] == "gk" and seen[0]["api_url"] == p.url and seen[0]["model"] == p.model
    assert seen[0]["with_neg"] is False and seen[0]["timeout_s"] == 8.0


async def test_gate_alt_blocked_skipped_and_late(monkeypatch, caplog, key):
    async def pass1(**kw):
        return {"sentences": ["a"], "err": repr(js.JevBlocked("prohibited_content")), "ms": 90}
    monkeypatch.setattr(ja, "jev_pass1", pass1)
    with caplog.at_level(logging.INFO, logger="forecast_api.jev_alt"):
        await ja.fire_jev_gate_alt(text=ARTICLE, question=QUESTION, url="u", n_preds=None,
                                   live_max_noul=None, provider="gemini-decision", timeout_s=8.0)
    (line,) = _messages(caplog, "jev_gate_alt")
    assert "max_noul=none live_max_noul=none n_preds=skipped status=blocked" in line


@pytest.mark.parametrize("provider,key_value,status", [
    ("gemini-decision", None, "no_key"),
    ("nope", "gk", "unknown_provider"),
])
async def test_gate_alt_without_a_target_logs_why(monkeypatch, caplog, provider, key_value, status):
    monkeypatch.setattr(ja, "resolve_api_key", lambda key, p: key_value)
    pass1 = AsyncMock()
    monkeypatch.setattr(ja, "jev_pass1", pass1)
    with caplog.at_level(logging.INFO, logger="forecast_api.jev_alt"):
        await ja.fire_jev_gate_alt(text=ARTICLE, question=QUESTION, url="u", n_preds=1,
                                   live_max_noul=0.2, provider=provider, timeout_s=8.0)
    pass1.assert_not_awaited()
    (line,) = _messages(caplog, "jev_gate_alt")
    assert f"status={status} " in line


async def test_gate_alt_never_raises(monkeypatch, key):
    async def pass1(**kw):
        raise RuntimeError("boom")
    monkeypatch.setattr(ja, "jev_pass1", pass1)
    await ja.fire_jev_gate_alt(text=ARTICLE, question=QUESTION, url="u", n_preds=1,
                               live_max_noul=0.2, provider="gemini-decision", timeout_s=8.0)


def test_fire_outside_a_loop_returns_none():
    assert ja.fire_jev_gate_alt(text=ARTICLE, question=QUESTION, url="u", n_preds=1, live_max_noul=0.2,
                                provider="gemini-decision", timeout_s=8.0) is None


# ---------------------------------------------------------------- the class line

async def test_class_alt_rows_are_haiku_beside_alt(monkeypatch, caplog, key):
    seen: list = []

    async def classes(**kw):
        seen.append(kw)
        return {"classes": ["cited_share", None], "p": [0.7, 0.0], "tok_in": 300, "ms": 520,
                "err_n": 0, "blocked_n": 1}
    monkeypatch.setattr(ja, "jev_evidence_classes", classes)
    with caplog.at_level(logging.INFO, logger="forecast_api.jev_alt"):
        await ja.fire_jev_class_alt(text=ARTICLE, question=QUESTION, quotes=[QUOTE, "x"],
                                    haiku_classes=["reported_fact", "opinion"], url="http://x/1",
                                    provider="gemini-decision", timeout_s=8.0)
    (line,) = _messages(caplog, "jev_class_alt")
    payload = json.loads(line.split("payload=", 1)[1])
    assert payload == {"url": "http://x/1", "provider": "gemini-decision", "status": "ok",
                       "rows": [["reported_fact", "cited_share", 0.7], ["opinion", None, 0.0]],
                       "blocked_n": 1, "err_n": 0, "tok_in": 300, "ms": 520}
    assert seen[0]["model"] == "gemini-decision-1" and seen[0]["api_key"] == "gk"


async def test_class_alt_without_a_key_still_logs_rows(monkeypatch, caplog):
    monkeypatch.setattr(ja, "resolve_api_key", lambda key, p: None)
    with caplog.at_level(logging.INFO, logger="forecast_api.jev_alt"):
        await ja.fire_jev_class_alt(text=ARTICLE, question=QUESTION, quotes=[QUOTE],
                                    haiku_classes=["reporting"], url="u",
                                    provider="gemini-decision", timeout_s=8.0)
    payload = json.loads(_messages(caplog, "jev_class_alt")[0].split("payload=", 1)[1])
    assert payload["status"] == "no_key" and payload["rows"] == [["reporting", None, 0.0]]


# ---------------------------------------------------------------- wiring in _process_article

def _sr():
    return SearchResult(
        title="A clear title about the event", url="http://x.com/1",
        snippet="A snippet long enough to clear the twenty-char fallback guard.",
        source="x.com", published_date="2026-07-15", _prefetched_text=ARTICLE,
    )


def _extractor(n_preds=1):
    async def _extract(**kwargs):
        preds = [PredictionExtraction(quote=QUOTE, claim="c", stance=0.6, certainty=0.8, specificity=1.0,
                                      settled=None, evidence_class="reported_fact") for _ in range(n_preds)]
        return SimpleNamespace(predictions=preds, author_lean=None, author_lean_certainty=None,
                               consensus_view=None, claim_actor=None, claim_predicate=None,
                               claim_scope=None), {}
    return AsyncMock(side_effect=_extract)


def _pass1(result):
    def fire(**kwargs):
        async def go():
            return result
        return asyncio.get_running_loop().create_task(go())
    return fire


LOW = {"nouls": [0.05, 0.02], "max_noul": 0.05, "sentences": ["a", "b"], "ms": 40, "neg": 0.03, "tok_in": 50}
HIGH = {"nouls": [0.9, 0.02], "max_noul": 0.9, "sentences": ["a", "b"], "ms": 40, "neg": 0.03, "tok_in": 50}


async def _process(monkeypatch, *, alt, enforce, pass1, cls=None, class_enabled=True, extractor=None,
                   live="openrouter"):
    monkeypatch.setattr(forecaster, "current_provider", lambda: js.PROVIDERS[live])
    monkeypatch.setattr(api_settings, "jev_alt_enabled", alt)
    monkeypatch.setattr(api_settings, "jev_alt_provider", "gemini-decision")
    monkeypatch.setattr(api_settings, "jev_gate_enabled", True)
    monkeypatch.setattr(api_settings, "jev_gate_enforce", enforce)
    monkeypatch.setattr(api_settings, "jev_gate_threshold", 0.07)
    monkeypatch.setattr(api_settings, "jev_gate_shadow_wait_seconds", 0.5)
    monkeypatch.setattr(api_settings, "jev_shadow_enabled", False)
    monkeypatch.setattr(api_settings, "jev_class_enabled", class_enabled)
    monkeypatch.setattr(api_settings, "jev_class_enforce", True)
    monkeypatch.setattr(forecaster, "fire_jev_pass1", pass1)
    monkeypatch.setattr(forecaster, "check_is_prediction", AsyncMock(return_value=(
        GatekeeperOutput(is_prediction=True, reason="judged", relevance_score=0.9), {})))
    ex = extractor or _extractor()
    monkeypatch.setattr(forecaster, "extract_predictions", ex)
    monkeypatch.setattr(tm_extractor, "enforce_deadline_arithmetic", lambda preds, dl, direction: preds)
    monkeypatch.setattr(forecaster, "jev_evidence_classes",
                        AsyncMock(return_value=cls or {"classes": ["cited_share"], "p": [0.9]}))
    gate, klass = [], []
    monkeypatch.setattr(forecaster, "fire_jev_gate_alt", lambda **kw: gate.append(kw))
    monkeypatch.setattr(forecaster, "fire_jev_class_alt", lambda **kw: klass.append(kw))
    out = await forecaster._process_article(_sr(), QUESTION, max_article_chars=4000, timings=[],
                                            article_debugs=[], prediction_id="pid-1")
    return out, gate, klass, ex


async def test_flag_off_fires_nothing(monkeypatch):
    _, gate, klass, _ = await _process(monkeypatch, alt=False, enforce=False, pass1=_pass1(HIGH))
    assert gate == [] and klass == []


async def test_gate_and_class_fire_with_haikus_raw_class(monkeypatch):
    """The class line gets Haiku's class from BEFORE the enforcing corrector rewrote it."""
    out, gate, klass, _ = await _process(monkeypatch, alt=True, enforce=False, pass1=_pass1(HIGH))
    assert out is not None
    (g,) = gate
    assert g["n_preds"] == 1 and g["live_max_noul"] == 0.9 and g["provider"] == "gemini-decision"
    assert g["question"] == QUESTION and g["url"] == "http://x.com/1"
    (k,) = klass
    assert k["haiku_classes"] == ["reported_fact"] and k["quotes"] == [QUOTE]
    assert k["provider"] == "gemini-decision" and k["timeout_s"] == api_settings.jev_alt_timeout_seconds


async def test_enforce_skip_still_fires_the_gate_alt(monkeypatch):
    out, gate, klass, ex = await _process(monkeypatch, alt=True, enforce=True, pass1=_pass1(LOW))
    assert out is None
    ex.assert_not_awaited()
    (g,) = gate
    assert g["n_preds"] is None and g["live_max_noul"] == 0.05
    assert klass == []


async def test_no_live_pass1_no_gate_alt(monkeypatch):
    """The gate line exists to sit beside a live verdict: no live pass 1, no alternative one."""
    _, gate, klass, _ = await _process(monkeypatch, alt=True, enforce=False,
                                       pass1=lambda **kw: None)
    assert gate == [] and len(klass) == 1


async def test_class_disabled_no_class_alt(monkeypatch):
    _, gate, klass, _ = await _process(monkeypatch, alt=True, enforce=False, pass1=_pass1(HIGH),
                                       class_enabled=False)
    assert len(gate) == 1 and klass == []


async def test_alt_that_is_the_live_provider_fires_nothing(monkeypatch):
    """After the switch to Decision 1 (retro#1188) the same request must not go out twice."""
    _, gate, klass, _ = await _process(monkeypatch, alt=True, enforce=False, pass1=_pass1(HIGH),
                                       live="gemini-decision")
    assert gate == [] and klass == []


async def test_blocked_live_pass1_fails_open_and_logs_blocked(monkeypatch, caplog):
    """Decision 1 live: a refused article is extracted anyway and its gate line says `blocked`."""
    caplog.set_level(logging.INFO, logger="forecast_api.forecaster")
    out, _, _, ex = await _process(monkeypatch, alt=False, enforce=True, live="gemini-decision",
                                   pass1=_pass1({"err": "JevBlocked('prohibited_content')", "ms": 30}))
    assert out is not None
    ex.assert_awaited()
    (line,) = [r.getMessage() for r in caplog.records if "event=jev_gate " in r.getMessage()]
    assert "would_skip=False" in line and " status=blocked " in line
