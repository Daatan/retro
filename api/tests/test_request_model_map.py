"""Daatan/platform#69: `request_model_map` rewrites a caller's request-body `model`.

daatan's evidence second-opinion cron sends `model=bedrock/us.anthropic.claude-sonnet-5-5` on
/forecast. The map lets the Oracul run that request on Vertex AI without a daatan release. These
tests pin the two properties that matter: an empty map (the default) changes nothing, and a
mapped model is what every consumer sees (extractor, cache key, provenance, /llm).
"""

import asyncio
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from forecast_api import forecaster
from forecast_api.config import ApiSettings
from forecast_api.config import settings as api_settings
from forecast_api.forecaster import resolve_request_model, run_forecast
from forecast_api.main import app
from forecast_api.models import ArticleInput, ForecastRequest

BEDROCK_SONNET = "bedrock/us.anthropic.claude-sonnet-5-5"
VERTEX_SONNET = "vertex_ai/claude-sonnet-5-5@default"
MAP = {BEDROCK_SONNET: VERTEX_SONNET}


def test_default_map_is_empty():
    assert ApiSettings.model_fields["request_model_map"].get_default(call_default_factory=True) == {}


def test_env_json_parses_into_the_map(monkeypatch):
    """The drop-in sets REQUEST_MODEL_MAP as JSON; pydantic-settings must read it as a dict."""
    monkeypatch.setenv("REQUEST_MODEL_MAP", '{"%s": "%s"}' % (BEDROCK_SONNET, VERTEX_SONNET))
    assert ApiSettings().request_model_map == MAP


class TestResolveRequestModel:
    def test_empty_map_passes_everything_through(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", {})
        assert resolve_request_model(BEDROCK_SONNET, route="forecast") == BEDROCK_SONNET
        assert resolve_request_model(None, route="forecast") is None

    def test_mapped_model_is_rewritten(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        assert resolve_request_model(BEDROCK_SONNET, route="forecast") == VERTEX_SONNET

    def test_unmapped_model_and_none_pass_through(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        other = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
        assert resolve_request_model(other, route="forecast") == other
        assert resolve_request_model(None, route="forecast") is None
        assert resolve_request_model("", route="forecast") == ""

    def test_exact_match_only(self, monkeypatch):
        """No prefix or substring matching: a different profile of the same model is not mapped."""
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        eu = "bedrock/eu.anthropic.claude-sonnet-5-5"
        assert resolve_request_model(eu, route="forecast") == eu


def _forecast(monkeypatch, question: str, model: str | None):
    from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction

    captured: dict = {}

    async def _gate(**kw):
        return GatekeeperOutput(is_prediction=True, reason="on topic", prediction_count_estimate=1), {}

    async def _extract(**kw):
        captured["model"] = kw.get("model")
        return ExtractionOutput(predictions=[
            PredictionExtraction(quote="q", claim="c", stance=0.6, certainty=0.8)
        ]), {}

    make_key = forecaster.forecast_cache.make_key

    def _spy_key(*args):
        captured["cache_key_model"] = args[-1]
        return make_key(*args)

    monkeypatch.setattr(forecaster, "check_is_prediction", _gate)
    monkeypatch.setattr(forecaster, "extract_predictions", _extract)
    monkeypatch.setattr(forecaster.forecast_cache, "make_key", _spy_key)
    req = ForecastRequest(
        question=question,
        model=model,
        articles=[ArticleInput(
            url="https://example.com/platform-69",
            title="Detailed analysis of whether the measure will pass this session",
            snippet="Analysts weigh in on the vote.",
            published_date="2026-08-01",
            text="The measure is widely expected to pass given the coalition's majority. " * 4,
        )],
    )
    resp = asyncio.run(run_forecast(req))
    return resp, captured


class TestForecastRoute:
    def test_mapped_model_reaches_extractor_cache_key_and_provenance(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        resp, captured = _forecast(monkeypatch, "Request-model-map probe 1 — will it pass?", BEDROCK_SONNET)
        assert not resp.insufficient_data
        assert captured["model"] == VERTEX_SONNET
        assert captured["cache_key_model"] == VERTEX_SONNET
        assert resp.provenance.models.extractor == VERTEX_SONNET

    def test_empty_map_keeps_the_callers_model(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", {})
        resp, captured = _forecast(monkeypatch, "Request-model-map probe 2 — will it pass?", BEDROCK_SONNET)
        assert captured["model"] == BEDROCK_SONNET
        assert captured["cache_key_model"] == BEDROCK_SONNET
        assert resp.provenance.models.extractor == BEDROCK_SONNET

    def test_no_body_model_still_uses_the_configured_extractor(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        resp, captured = _forecast(monkeypatch, "Request-model-map probe 3 — will it pass?", None)
        assert captured["model"] == forecaster._pipeline_settings.extractor_model
        assert captured["cache_key_model"] is None


class TestLlmRoute:
    BODY = {"model": BEDROCK_SONNET, "messages": [{"role": "user", "content": "hi"}]}
    HEADERS = {"x-api-key": "test-key"}

    def _post(self, body):
        llm = AsyncMock(return_value=("hello", {}))
        with patch("forecast_api.main.complete_text_once_with_usage", new=llm):
            r = TestClient(app).post("/llm", json=body, headers=self.HEADERS)
        return r, llm

    def test_mapped_model_is_called_and_reported(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        r, llm = self._post(self.BODY)
        assert r.status_code == 200
        assert llm.await_args.args[0] == VERTEX_SONNET
        assert r.json()["model"] == VERTEX_SONNET

    def test_empty_map_keeps_the_callers_model(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", {})
        r, llm = self._post(self.BODY)
        assert llm.await_args.args[0] == BEDROCK_SONNET
        assert r.json()["model"] == BEDROCK_SONNET

    def test_no_body_model_falls_back_to_judge_model(self, monkeypatch):
        monkeypatch.setattr(api_settings, "request_model_map", MAP)
        r, llm = self._post({"messages": [{"role": "user", "content": "hi"}]})
        assert llm.await_args.args[0] == api_settings.judge_model


def test_article_timeout_is_longer_only_for_a_body_model_and_only_when_set(monkeypatch):
    """Daatan/daatan#2542: the second opinion's slower model gets its own per-article ceiling;
    every other request, and every request while the setting is unset, keeps the usual one."""
    from forecast_api import forecaster

    monkeypatch.setattr(forecaster.settings, "per_article_timeout_seconds", 35)
    monkeypatch.setattr(forecaster.settings, "request_model_article_timeout_seconds", None)
    assert forecaster._article_timeout_s(None) == 35
    assert forecaster._article_timeout_s(VERTEX_SONNET) == 35

    monkeypatch.setattr(forecaster.settings, "request_model_article_timeout_seconds", 75)
    assert forecaster._article_timeout_s(None) == 35
    assert forecaster._article_timeout_s(VERTEX_SONNET) == 75
