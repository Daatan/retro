"""Daatan/platform#69: gatekeeper model shadow on /forecast — log-only, fail-safe, same inputs."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from forecast_api import forecaster
from forecast_api import gatekeeper_shadow as gs
from forecast_api.config import settings as api_settings
import tm.extractor as tm_extractor
from forecast_api.models import ArticleDebug
from tm.models import GatekeeperOutput, PredictionExtraction
from tm.web_search import SearchResult

_QUESTION = "Will Knesset elections be held by 2026-12-31?"
_BODY = "Coalition sources said the Knesset is expected to dissolve before the spring session. " * 4


def _gate(passed, rel=0.8, reason="judged"):
    return GatekeeperOutput(is_prediction=passed, reason=reason, relevance_score=rel)


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if "event=gatekeeper_shadow " in r.getMessage()]


def _fields(line):
    return dict(tok.split("=", 1) for tok in line.split(" ") if "=" in tok)


class TestPure:
    def test_live_error_counts_as_a_reject(self):
        """A live gate error drops the article (fail-closed), so a shadow pass disagrees."""
        assert gs.agree(None, {"pass": True, "rel": 0.7, "reason": ""}) is False
        assert gs.agree(None, {"pass": False, "rel": 0.1, "reason": ""}) is True

    def test_no_shadow_verdict_is_not_comparable(self):
        assert gs.agree({"pass": True, "rel": 0.8, "reason": ""}, None) is None

    def test_line_values_carry_no_spaces(self):
        line = gs.format_line(
            url="http://x/a", prediction_id=None, live_model="bedrock/nova micro",
            shadow_model="vertex_ai/g", live=gs.verdict(_gate(True)), live_err=None,
            shadow=gs.verdict(_gate(False, 0.2)), usage={"prompt_tokens": 9}, ms=12.3,
            err="Boom:a b", short_form=True, language="Hebrew (he)", n_chars=42, h="abc",
            stored=True,
        )
        f = _fields(line)
        assert all(" " not in v for v in f.values())
        assert f["live_pass"] == "1" and f["shadow_pass"] == "0" and f["agree"] == "0"
        assert f["live_rel"] == "0.800" and f["shadow_rel"] == "0.200"
        assert f["short_form"] == "1" and f["lang"] == "Hebrew_(he)" and f["stored"] == "1"


@pytest.mark.asyncio
class TestRunShadow:
    async def _run(self, caplog, check, *, live_gate=None, live_err=None, store_path=None, timeout_s=5):
        caplog.set_level(logging.INFO, logger=gs.logger.name)
        await gs.run_shadow(
            check=check, shadow_model="vertex_ai/shadow", live_model="bedrock/live",
            live_gate=live_gate, live_err=live_err,
            call_kwargs={"article_text": _BODY, "source_name": "s", "article_date": "2026-12-01",
                         "event_name": _QUESTION, "short_form": False, "language": None},
            url="http://x/a", prediction_id="p1", timeout_s=timeout_s, store_path=store_path,
        )
        return _lines(caplog)

    async def test_agreement_is_logged_and_not_stored(self, caplog, tmp_path):
        check = AsyncMock(return_value=(_gate(True, 0.7), {"prompt_tokens": 100, "completion_tokens": 20}))
        lines = await self._run(caplog, check, live_gate=_gate(True), store_path=tmp_path)
        f = _fields(lines[0])
        assert f["agree"] == "1" and f["stored"] == "0" and f["err"] == ""
        assert f["shadow_prompt_tokens"] == "100"
        assert gs.dump(tmp_path) == []
        assert check.await_args.kwargs["model"] == "vertex_ai/shadow"

    async def test_disagreement_stores_the_inputs(self, caplog, tmp_path):
        check = AsyncMock(return_value=(_gate(False, 0.1, "off topic"), {}))
        lines = await self._run(caplog, check, live_gate=_gate(True), store_path=tmp_path)
        assert _fields(lines[0])["stored"] == "1"
        [row] = gs.dump(tmp_path)
        assert row["article_text"] == _BODY and row["event_name"] == _QUESTION
        assert row["live"]["pass"] is True and row["shadow"]["pass"] is False
        assert row["shadow"]["reason"] == "off topic"

    async def test_shadow_failure_is_swallowed(self, caplog, tmp_path):
        check = AsyncMock(side_effect=RuntimeError("quota exceeded"))
        lines = await self._run(caplog, check, live_gate=_gate(True), store_path=tmp_path)
        f = _fields(lines[0])
        assert f["err"].startswith("RuntimeError:quota") and f["shadow_pass"] == "none"
        assert f["agree"] == "none" and gs.dump(tmp_path) == []

    async def test_timeout(self, caplog):
        async def slow(**_):
            await asyncio.sleep(1)
        lines = await self._run(caplog, slow, live_gate=_gate(True), timeout_s=0.01)
        assert _fields(lines[0])["err"] == "timeout"

    async def test_live_error_with_a_shadow_pass_is_stored(self, caplog, tmp_path):
        check = AsyncMock(return_value=(_gate(True), {}))
        lines = await self._run(caplog, check, live_err="ThrottlingException", store_path=tmp_path)
        f = _fields(lines[0])
        assert f["live_pass"] == "none" and f["live_err"] == "ThrottlingException" and f["agree"] == "0"
        assert len(gs.dump(tmp_path)) == 1

    async def test_store_failure_still_logs(self, caplog, monkeypatch, tmp_path):
        monkeypatch.setattr(gs, "_get_store", Mock(side_effect=OSError("disk full")))
        check = AsyncMock(return_value=(_gate(False), {}))
        lines = await self._run(caplog, check, live_gate=_gate(True), store_path=tmp_path)
        assert _fields(lines[0])["stored"] == "0"


@pytest.mark.asyncio
class TestForecastWiring:
    """The live call and the shadow call must differ only by ``model``, and nothing the shadow
    produces may reach the request."""

    async def _run(self, monkeypatch, *, shadow_model, live, body=_BODY, url="https://example.com/a"):
        fired: list[dict] = []
        monkeypatch.setattr(forecaster, "fire_gatekeeper_shadow", lambda **kw: fired.append(kw))
        monkeypatch.setattr(api_settings, "gatekeeper_shadow_model", shadow_model)
        for flag in ("jev_gate_enabled", "jev_shadow_enabled", "jev_class_enabled",
                     "jev_gate_ab_enabled", "extraction_memo_enabled"):
            monkeypatch.setattr(api_settings, flag, False)
        monkeypatch.setattr(api_settings, "extractor_shadow_model", "")
        gk = AsyncMock(side_effect=live) if isinstance(live, Exception) else AsyncMock(return_value=live)
        monkeypatch.setattr(forecaster, "check_is_prediction", gk)
        monkeypatch.setattr(forecaster, "extract_predictions", AsyncMock(return_value=(SimpleNamespace(
            predictions=[PredictionExtraction(
                quote="q", claim="The elections were held.", stance=0.6, certainty=0.8,
                specificity=1.0, settled=None,
            )],
            author_lean=None, author_lean_certainty=None, consensus_view=None,
            claim_actor=None, claim_predicate=None, claim_scope=None,
        ), {})))
        monkeypatch.setattr(tm_extractor, "enforce_deadline_arithmetic", lambda p, dl, d: p)
        monkeypatch.setattr(forecaster, "_fetch_article_text", Mock(return_value=body))
        sr = SearchResult(title="A detailed report on the elections", url=url,
                          snippet="A snippet comfortably over twenty characters long.",
                          source="example.com", published_date="2026-12-01")
        usage: list[dict] = []
        debugs: list[ArticleDebug] = []
        await forecaster._process_article(
            sr, _QUESTION, max_article_chars=4000, timings=[], article_debugs=debugs,
            usage_events=usage, prediction_id="pid-1",
        )
        return fired, gk, usage

    async def test_off_by_default(self, monkeypatch):
        fired, gk, _ = await self._run(monkeypatch, shadow_model="", live=(_gate(True), {}))
        gk.assert_awaited_once()
        assert fired == []

    async def test_shadow_gets_the_live_kwargs_verbatim(self, monkeypatch):
        fired, gk, usage = await self._run(
            monkeypatch, shadow_model="vertex_ai/x", live=(_gate(True), {"total_tokens": 7}))
        [kw] = fired
        assert kw["call_kwargs"] == gk.await_args.kwargs
        assert "model" not in gk.await_args.kwargs
        assert kw["shadow_model"] == "vertex_ai/x" and kw["live_err"] is None
        assert kw["live_gate"].is_prediction is True and kw["prediction_id"] == "pid-1"
        assert kw["store_path"] == api_settings.data_dir / "gatekeeper_shadow"
        assert usage == [{"total_tokens": 7}]  # the live call's usage only

    async def test_live_reject_still_fires(self, monkeypatch):
        fired, _, _ = await self._run(monkeypatch, shadow_model="vertex_ai/x", live=(_gate(False), {}))
        assert len(fired) == 1 and fired[0]["live_gate"].is_prediction is False

    async def test_live_error_fires_with_the_error(self, monkeypatch):
        fired, _, _ = await self._run(monkeypatch, shadow_model="vertex_ai/x", live=RuntimeError("down"))
        [kw] = fired
        assert kw["live_gate"] is None and kw["live_err"] == "RuntimeError"

    async def test_content_free_input_is_skipped(self, monkeypatch):
        fired, gk, _ = await self._run(monkeypatch, shadow_model="vertex_ai/x",
                                       live=(_gate(False), {}), body="!!! ??? ... ---")
        gk.assert_awaited_once()  # the article did reach the live gate
        assert fired == []
