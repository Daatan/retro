"""retro#850 — the Jev skip-gate inside _process_article.

Pass 1 is faked at the `fire_jev_pass1` seam (the HTTP layer has its own tests in
test_jev_shadow.py); what these tests pin is the wiring: shadow never touches the
extractor and logs its verdict next to Haiku's count, enforce skips the extractor only
on a real below-threshold verdict, and every failure path — Jev down, timeout, flag
off — extracts exactly as before.
"""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock


from forecast_api import forecaster
import tm.extractor as tm_extractor
from forecast_api.config import settings as api_settings
from tm.models import GatekeeperOutput, PredictionExtraction
from tm.web_search import SearchResult

QUESTION = "Will the event happen by 2026-12-31?"


def _sr(url="http://x.com/1"):
    return SearchResult(
        title="A clear title about the event", url=url,
        snippet="A snippet long enough to clear the twenty-char fallback guard.",
        source="x.com", published_date="2026-07-15",
        _prefetched_text="Analysts expect the event to happen in October. The weather was sunny.",
    )


def _extractor_spy(n_preds=1):
    async def _extract(**kwargs):
        preds = [PredictionExtraction(quote="q", claim="c", stance=0.6, certainty=0.8,
                                      specificity=1.0, settled=None) for _ in range(n_preds)]
        return SimpleNamespace(predictions=preds, author_lean=None, author_lean_certainty=None,
                               consensus_view=None, claim_actor=None, claim_predicate=None,
                               claim_scope=None), {}
    return AsyncMock(side_effect=_extract)


def _fake_pass1(result, *, delay=0.0):
    """A fire_jev_pass1 stand-in: schedules a task that resolves to `result`."""
    seen: list = []

    def fire(**kwargs):
        seen.append(kwargs)

        async def go():
            if delay:
                await asyncio.sleep(delay)
            return result
        return asyncio.get_running_loop().create_task(go())
    fire.seen = seen
    return fire


async def _process(monkeypatch, *, enabled, enforce, pass1, extractor, threshold=0.15,
                   timeout=8.0, shadow_wait=0.5, timings=None, debugs=None, question=QUESTION):
    monkeypatch.setattr(api_settings, "jev_gate_enabled", enabled)
    monkeypatch.setattr(api_settings, "jev_gate_enforce", enforce)
    monkeypatch.setattr(api_settings, "jev_gate_threshold", threshold)
    monkeypatch.setattr(api_settings, "jev_gate_timeout_seconds", timeout)
    monkeypatch.setattr(api_settings, "jev_gate_shadow_wait_seconds", shadow_wait)
    monkeypatch.setattr(api_settings, "jev_shadow_enabled", False)
    monkeypatch.setattr(forecaster, "fire_jev_pass1", pass1)
    monkeypatch.setattr(forecaster, "check_is_prediction", AsyncMock(return_value=(
        GatekeeperOutput(is_prediction=True, reason="judged", relevance_score=0.9), {})))
    monkeypatch.setattr(forecaster, "extract_predictions", extractor)
    monkeypatch.setattr(tm_extractor, "enforce_deadline_arithmetic", lambda preds, dl, direction: preds)
    return await forecaster._process_article(
        _sr(), question, max_article_chars=4000,
        timings=[] if timings is None else timings,
        article_debugs=[] if debugs is None else debugs,
        prediction_id="pid-1",
    )


LOW = {"nouls": [0.05, 0.02], "max_noul": 0.05, "sentences": ["a", "b"], "ms": 40, "neg": 0.03, "tok_in": 50}
HIGH = {"nouls": [0.9, 0.02], "max_noul": 0.9, "sentences": ["a", "b"], "ms": 40, "neg": 0.03, "tok_in": 50}


def _gate_line(caplog):
    return next(r.getMessage() for r in caplog.records if "event=jev_gate " in r.getMessage())


class TestJevGate:
    async def test_flag_off_never_fires_pass1(self, monkeypatch, caplog):
        fire = _fake_pass1(LOW)
        ex = _extractor_spy()
        out = await _process(monkeypatch, enabled=False, enforce=False, pass1=fire, extractor=ex)
        assert out is not None and fire.seen == []
        ex.assert_awaited_once()
        assert not any("event=jev_gate" in r.getMessage() for r in caplog.records)

    async def test_shadow_extracts_and_logs_would_skip(self, monkeypatch, caplog):
        fire = _fake_pass1(LOW)
        ex = _extractor_spy(n_preds=0)
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=False, pass1=fire, extractor=ex)
        ex.assert_awaited_once()                     # shadow: Haiku still runs
        assert out is None                           # no_predictions, as before
        line = _gate_line(caplog)
        assert "would_skip=True enforce=False max_noul=0.050 threshold=0.15 n_preds=0" in line
        assert "status=ok late=False script=latin" in line and "prediction_id=pid-1" in line
        assert fire.seen[0]["question"] == QUESTION and fire.seen[0]["timeout_s"] == 8.0

    async def test_gate_line_carries_stable_question_fingerprint(self, monkeypatch, caplog):
        """retro#849: `prediction_id` is empty on most lines, so the per-article question
        fan-out could not be measured. `q8` is derived from the question text, which is
        always present, and is stable for the same question."""
        import hashlib
        expected = hashlib.sha256(QUESTION.encode("utf-8")).hexdigest()[:8]
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False,
                           pass1=_fake_pass1(HIGH), extractor=_extractor_spy(2))
        assert f"q8={expected} url=" in _gate_line(caplog)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False,
                           pass1=_fake_pass1(HIGH), extractor=_extractor_spy(2))
        assert f"q8={expected} url=" in _gate_line(caplog)   # same question -> same fingerprint

    async def test_gate_line_carries_served_model_and_pass1_gets_the_pin(self, monkeypatch, caplog):
        """retro#863: the version the API reported serving rides the gate line — last, so
        existing field parsers are unaffected. retro#901: the model (and URL) are no longer
        passed by the caller; pass 1 takes them from the live Jev provider."""
        fire = _fake_pass1({**HIGH, "jev_model": "jev-1.13.0"})
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False, pass1=fire, extractor=_extractor_spy(1))
        assert "model" not in fire.seen[0] and "api_url" not in fire.seen[0]
        assert _gate_line(caplog).endswith("prediction_id=pid-1 jev_model=jev-1.13.0")
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False, pass1=_fake_pass1({"err": "boom"}),
                           extractor=_extractor_spy(1))
        assert _gate_line(caplog).endswith("jev_model=")          # no answer -> empty, not a crash

    async def test_shadow_logs_keep_next_to_haiku_count(self, monkeypatch, caplog):
        fire = _fake_pass1(HIGH)
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=False, pass1=fire, extractor=_extractor_spy(2))
        assert out is not None and out.predictions
        assert "would_skip=False enforce=False max_noul=0.900 threshold=0.15 n_preds=2" in _gate_line(caplog)

    async def test_shadow_never_waits_for_a_slow_pass1(self, monkeypatch, caplog):
        # Shadow adds no latency: a pass 1 still in flight after Haiku is logged later,
        # from a done-callback, with Haiku's count captured at return time.
        import time
        ex = _extractor_spy(n_preds=3)
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            t0 = time.perf_counter()
            out = await _process(monkeypatch, enabled=True, enforce=False, shadow_wait=0.01,
                                 pass1=_fake_pass1(LOW, delay=0.3), extractor=ex)
            elapsed = time.perf_counter() - t0
            assert out is not None and elapsed < 0.25          # returned before pass 1 landed
            assert not any("event=jev_gate " in r.getMessage() for r in caplog.records)
            await asyncio.sleep(0.4)                           # let the task finish
        line = _gate_line(caplog)
        assert "would_skip=True enforce=False max_noul=0.050 threshold=0.15 n_preds=3" in line
        assert "status=ok late=True" in line

    async def test_enforce_skips_the_extractor_below_threshold(self, monkeypatch, caplog):
        fire = _fake_pass1(LOW)
        ex = _extractor_spy()
        timings, debugs = [], []
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=True, pass1=fire, extractor=ex,
                                 timings=timings, debugs=debugs)
        ex.assert_not_awaited()                      # the whole point: no Haiku call
        assert out is None
        assert timings[-1]["outcome"] == "jev_gated" and timings[-1]["jev_ms"] == 40
        assert debugs[-1].outcome == "jev_gated" and debugs[-1].gate_passed is True
        assert "would_skip=True enforce=True max_noul=0.050 threshold=0.15 n_preds=skipped" in _gate_line(caplog)
        assert any("event=article_outcome outcome=jev_gated" in r.getMessage() for r in caplog.records)

    async def test_enforce_extracts_a_low_article_for_a_negated_question(self, monkeypatch, caplog):
        """retro#1213: 48% of the articles on this question were skipped, among them the one
        that answers it. The low score is still logged."""
        ex = _extractor_spy()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(
                monkeypatch, enabled=True, enforce=True, pass1=_fake_pass1(LOW), extractor=ex,
                question="The next Israeli government will not include any ministers without portfolio.")
        ex.assert_awaited_once()
        assert out is not None
        assert "would_skip=False enforce=True max_noul=0.050 threshold=0.15" in _gate_line(caplog)
        assert not any("outcome=jev_gated" in r.getMessage() for r in caplog.records)

    async def test_uncalibrated_provider_never_skips(self, monkeypatch, caplog):
        """retro#901: with an uncalibrated provider (Clef) the gate only logs, even when the
        provider is first resolved by this very pass 1 (fresh worker, or right after a switch)."""
        from forecast_api import jev_shadow as js
        clef = js.JevProvider("clef-flash", "https://cf/x", "clef-flash", "K", False)
        seen: list = []

        def fire(**kwargs):
            seen.append(kwargs)

            async def go():
                js._PROVIDER.update(p=clef)   # what resolve_target does
                return LOW
            return asyncio.get_running_loop().create_task(go())
        ex = _extractor_spy()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=True, pass1=fire, extractor=ex)
        ex.assert_awaited_once()
        assert out is not None
        assert "would_skip=True enforce=False max_noul=0.050" in _gate_line(caplog)
        assert not any("outcome=jev_gated" in r.getMessage() for r in caplog.records)

    async def test_enforce_extracts_above_threshold(self, monkeypatch, caplog):
        ex = _extractor_spy()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=True, pass1=_fake_pass1(HIGH), extractor=ex)
        ex.assert_awaited_once()
        assert out is not None
        assert "would_skip=False enforce=True max_noul=0.900" in _gate_line(caplog)

    async def test_enforce_fails_open_when_jev_errors(self, monkeypatch, caplog):
        ex = _extractor_spy()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=True,
                                 pass1=_fake_pass1({"err": "HTTPStatusError(500)", "sentences": ["a"], "ms": 12}),
                                 extractor=ex)
        ex.assert_awaited_once()
        assert out is not None
        assert "would_skip=False enforce=True max_noul=none" in _gate_line(caplog)
        assert "status=HTTPStatusError(500)" in _gate_line(caplog)

    async def test_enforce_fails_open_on_timeout(self, monkeypatch, caplog):
        ex = _extractor_spy()
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            out = await _process(monkeypatch, enabled=True, enforce=True, timeout=0.01,
                                 pass1=_fake_pass1(LOW, delay=0.5), extractor=ex)
        ex.assert_awaited_once()                     # a slow Jev never blocks extraction
        assert out is not None
        assert "status=gate_timeout" in _gate_line(caplog)

    async def test_enforce_fails_open_without_a_key(self, monkeypatch):
        ex = _extractor_spy()
        out = await _process(monkeypatch, enabled=True, enforce=True,
                             pass1=_fake_pass1({"skip": "no_key", "sentences": ["a"], "ms": 0}), extractor=ex)
        ex.assert_awaited_once()
        assert out is not None

    async def test_threshold_is_configurable(self, monkeypatch):
        ex = _extractor_spy()
        out = await _process(monkeypatch, enabled=True, enforce=True, threshold=0.95,
                             pass1=_fake_pass1(HIGH), extractor=ex)
        ex.assert_not_awaited()                      # 0.9 < 0.95 → skipped
        assert out is None

    async def test_shadow_passes_pass1_into_the_jev_shadow(self, monkeypatch):
        # Both flags on: the shadow must reuse pass 1, not re-ask the selection questions.
        captured = {}
        monkeypatch.setattr(forecaster, "fire_jev_shadow", lambda **kw: captured.update(kw))
        monkeypatch.setattr(api_settings, "jev_shadow_enabled", True)
        monkeypatch.setattr(api_settings, "jev_gate_enabled", True)
        monkeypatch.setattr(api_settings, "jev_gate_enforce", False)
        monkeypatch.setattr(forecaster, "fire_jev_pass1", _fake_pass1(HIGH))
        monkeypatch.setattr(forecaster, "check_is_prediction", AsyncMock(return_value=(
            GatekeeperOutput(is_prediction=True, reason="judged", relevance_score=0.9), {})))
        monkeypatch.setattr(forecaster, "extract_predictions", _extractor_spy())
        monkeypatch.setattr(tm_extractor, "enforce_deadline_arithmetic", lambda preds, dl, direction: preds)
        await forecaster._process_article(_sr(), QUESTION, max_article_chars=4000, timings=[], article_debugs=[])
        assert captured["pass1"] is HIGH


class TestJevGateAB:
    """retro#849: the second pass 1 on a rewritten question, log-only."""

    @staticmethod
    def _patch_ab(monkeypatch, *, enabled, simple="Likud wins the election", alt_max=0.62):
        monkeypatch.setattr(api_settings, "jev_gate_ab_enabled", enabled)

        async def fake_simplify(question, *, model, timeout_s=15.0, completer=None):
            return simple

        async def fake_pass1(**kwargs):
            fake_pass1.seen.append(kwargs["question"])
            return {"max_noul": alt_max, "nouls": [alt_max], "sentences": ["s"], "ms": 11}

        fake_pass1.seen = []
        monkeypatch.setattr(forecaster, "simplify_question", fake_simplify)
        monkeypatch.setattr(forecaster, "jev_pass1", fake_pass1)
        return fake_pass1

    async def test_logs_both_scores_next_to_haiku_count(self, monkeypatch, caplog):
        alt = self._patch_ab(monkeypatch, enabled=True)
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False,
                           pass1=_fake_pass1(HIGH), extractor=_extractor_spy(2))
            for _ in range(8):
                await asyncio.sleep(0)               # let the background A/B run
        line = next(r.getMessage() for r in caplog.records if "event=jev_gate_ab " in r.getMessage())
        assert "live_max_noul=0.900 simp_max_noul=0.620 n_preds=2" in line
        assert "Likud wins the election" in line
        assert alt.seen == ["Likud wins the election"]   # the SIMPLIFIED question, not the live one

    async def test_disabled_fires_nothing(self, monkeypatch, caplog):
        alt = self._patch_ab(monkeypatch, enabled=False)
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False,
                           pass1=_fake_pass1(HIGH), extractor=_extractor_spy(2))
            for _ in range(8):
                await asyncio.sleep(0)
        assert alt.seen == []
        assert not any("event=jev_gate_ab" in r.getMessage() for r in caplog.records)

    async def test_empty_rewrite_logs_nothing_and_skips_the_second_call(self, monkeypatch, caplog):
        alt = self._patch_ab(monkeypatch, enabled=True, simple="")
        with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
            await _process(monkeypatch, enabled=True, enforce=False,
                           pass1=_fake_pass1(HIGH), extractor=_extractor_spy(2))
            for _ in range(8):
                await asyncio.sleep(0)
        assert alt.seen == []
        assert not any("event=jev_gate_ab" in r.getMessage() for r in caplog.records)

    async def test_adds_no_latency(self, monkeypatch):
        """The A/B must never be on the request path."""
        monkeypatch.setattr(api_settings, "jev_gate_ab_enabled", True)

        async def slow_simplify(question, *, model, timeout_s=15.0, completer=None):
            await asyncio.sleep(0.3)
            return "slow rewrite"

        async def fake_pass1(**kwargs):
            return {"max_noul": 0.5, "nouls": [0.5], "sentences": ["s"], "ms": 1}

        monkeypatch.setattr(forecaster, "simplify_question", slow_simplify)
        monkeypatch.setattr(forecaster, "jev_pass1", fake_pass1)
        start = time.perf_counter()
        await _process(monkeypatch, enabled=True, enforce=False,
                       pass1=_fake_pass1(HIGH), extractor=_extractor_spy(2))
        assert time.perf_counter() - start < 0.25
