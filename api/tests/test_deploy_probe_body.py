"""The canned /relevance request `infra/deploy_oracle.sh` sends after every deploy (retro#1115).

The deploy rolls back when every probe attempt gets a 5xx or no response, and keeps the
deploy (with a warning) on anything else. These tests keep the committed body valid
against the real route, so a schema change can't quietly turn the probe into a 422
that checks nothing, and pin the two outcomes the script tells apart: 200 with a
`relevance_score`, and 502 when the LLM call raises (retro#1090). The LLM is mocked.
"""

import json
import pathlib
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from forecast_api.main import app
from tm.models import GatekeeperOutput

PROBE_BODY = pathlib.Path(__file__).resolve().parents[2] / "infra" / "deploy_probe_relevance.json"
HEADERS = {"x-api-key": "test-key"}

client = TestClient(app)


def _body() -> dict:
    return json.loads(PROBE_BODY.read_text(encoding="utf-8"))


def test_probe_body_stays_off_flex():
    # Flex is short_form-only and falls back to the standard tier on failure; the probe
    # exercises the standard tier, whose failure is the 502 the deploy acts on.
    assert _body()["short_form"] is False


def test_probe_body_gets_a_verdict():
    verdict = GatekeeperOutput(
        is_prediction=True, reason="rate guidance", prediction_count_estimate=1, relevance_score=0.6,
    )
    spy = AsyncMock(return_value=(verdict, {}))
    with patch("forecast_api.main.check_is_prediction", new=spy):
        r = client.post("/relevance", json=_body(), headers=HEADERS)
    assert r.status_code == 200
    assert "relevance_score" in r.text  # what deploy_oracle.sh matches on
    spy.assert_awaited_once()
    assert spy.await_args.kwargs["short_form"] is False


def test_probe_body_gets_502_when_the_llm_call_raises():
    # retro#1090: litellm raised UnsupportedParamsError client-side; the route answered 502.
    boom = AsyncMock(side_effect=RuntimeError("UnsupportedParamsError: vertex_ai does not support parameters"))
    with patch("forecast_api.main.check_is_prediction", new=boom):
        r = client.post("/relevance", json=_body(), headers=HEADERS)
    assert r.status_code == 502
