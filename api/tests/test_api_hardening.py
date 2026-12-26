"""retro#1082: the model allow-list, the short-key warning, OAuth route limits and nginx headers."""

import json
import logging
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

from forecast_api import main, mcp_dcr
from forecast_api.auth import MIN_API_KEY_LENGTH, ApiKeyClient, short_key_clients
from forecast_api.config import settings
from forecast_api.forecaster import resolve_request_model
from forecast_api.limiter import limiter
from forecast_api.model_allowlist import allowed_models, check_request_model
from tm.config import settings as pipeline_settings
from tm.model_registry import registry

ROOT = Path(__file__).resolve().parents[2]
UNKNOWN = "bedrock/some.model-nobody-runs"


@pytest.fixture(autouse=True)
def _fresh_limits():
    limiter.reset()
    yield
    limiter.reset()


def _refuse(monkeypatch, on: bool = True):
    monkeypatch.setattr(settings, "request_model_allowlist_refuse", on)


# ── model allow-list ─────────────────────────────────────────────────────────

def test_allowed_set_comes_from_the_registry_the_settings_and_the_map(monkeypatch):
    monkeypatch.setattr(settings, "relevance_model", "vertex_ai/from-api-setting")
    monkeypatch.setattr(settings, "pool_digest_shadow_models", "vertex_ai/list-a, vertex_ai/list-b")
    monkeypatch.setattr(pipeline_settings, "extractor_model", "vertex_ai/from-pipeline-setting")
    monkeypatch.setattr(settings, "request_model_map", {"caller/asks": "vertex_ai/runs"})
    allowed = allowed_models()
    assert {r.model for r in registry().roles.values() if r.model} <= allowed
    assert {
        "vertex_ai/from-api-setting", "vertex_ai/list-a", "vertex_ai/list-b",
        "vertex_ai/from-pipeline-setting", "caller/asks", "vertex_ai/runs",
    } <= allowed
    assert UNKNOWN not in allowed


def test_off_by_default_logs_and_passes_the_model_through(caplog):
    assert settings.request_model_allowlist_refuse is False
    with caplog.at_level(logging.WARNING):
        assert resolve_request_model(UNKNOWN, route="forecast") == UNKNOWN
    assert f"reason=not_allowed refusing=False model='{UNKNOWN}'" in caplog.text


def test_switched_on_refuses_only_what_is_not_allowed(monkeypatch, caplog):
    _refuse(monkeypatch)
    known = registry().role("extractor").model
    with caplog.at_level(logging.WARNING):
        assert resolve_request_model(known, route="forecast") == known
        assert resolve_request_model(None, route="forecast") is None
    assert "request_model_refused" not in caplog.text
    with pytest.raises(Exception) as refused:
        resolve_request_model(UNKNOWN, route="forecast")
    assert refused.value.status_code == 400


def test_a_capped_key_may_not_choose_a_model(monkeypatch):
    capped = ApiKeyClient(name="staging", max_articles=3)
    known = registry().role("extractor").model
    check_request_model(known, route="forecast", client=capped)   # off: logged only
    _refuse(monkeypatch)
    check_request_model(None, route="forecast", client=capped)
    with pytest.raises(Exception) as refused:
        check_request_model(known, route="forecast", client=capped)
    assert refused.value.status_code == 400


def test_the_logged_name_cannot_forge_a_line_and_is_cut(caplog):
    with caplog.at_level(logging.WARNING):
        check_request_model("x\nevent=forged " + "y" * 500, route="llm")
    assert "\nevent=forged" not in caplog.records[-1].getMessage()
    assert len(caplog.records[-1].getMessage()) < 400


@pytest.mark.parametrize("path, body", [
    ("/forecast", {"question": "Will it happen this year?", "model": UNKNOWN}),
    ("/llm", {"model": UNKNOWN, "messages": [{"role": "user", "content": "hi"}]}),
    ("/v2/forecast", {"question": "Will it happen this year?", "decompose_model": UNKNOWN}),
])
def test_the_three_routes_refuse_before_any_work(monkeypatch, path, body):
    _refuse(monkeypatch)
    llm = AsyncMock()
    monkeypatch.setattr(main, "complete_text_once_with_usage", llm)
    response = TestClient(main.app).post(path, json=body, headers={"x-api-key": settings.oracle_api_key})
    assert response.status_code == 400, response.text
    assert response.json() == {"detail": "Model not allowed"}
    llm.assert_not_called()


# ── short keys ───────────────────────────────────────────────────────────────

def test_short_keys_are_named_and_long_ones_are_not(monkeypatch):
    long_key = "k" * MIN_API_KEY_LENGTH
    monkeypatch.setattr(settings, "oracle_api_key", long_key)
    monkeypatch.setattr(settings, "oracle_api_keys", json.dumps(
        {"brief": {"key": "abc123"}, "fine": {"key": "f" * MIN_API_KEY_LENGTH}}
    ))
    assert short_key_clients() == ["brief"]
    monkeypatch.setattr(settings, "oracle_api_key", "shortone")
    assert short_key_clients() == ["default", "brief"]


def test_startup_warns_without_the_key_or_its_length_and_still_serves(monkeypatch, caplog):
    monkeypatch.setattr(settings, "oracle_api_key", "s3cr3t-k3y")
    with caplog.at_level(logging.WARNING), TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
    lines = [r.getMessage() for r in caplog.records if "short_api_key" in r.getMessage()]
    assert lines == [f"event=short_api_key client=default min_length={MIN_API_KEY_LENGTH}"]
    assert "s3cr3t-k3y" not in caplog.text


# ── OAuth route limits ───────────────────────────────────────────────────────

def _oauth_app() -> FastAPI:
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, main._rate_limit_handler)
    app.router.routes.extend(mcp_dcr.create_dcr_routes(settings))
    return app


@pytest.mark.parametrize("method, path, limit", [
    ("post", "/register", mcp_dcr.REGISTER_LIMIT),
    ("get", "/oauth2/authorize", mcp_dcr.AUTHORIZE_LIMIT),
    ("post", "/oauth2/token", mcp_dcr.TOKEN_LIMIT),
])
def test_oauth_routes_are_limited_per_client_address(monkeypatch, method, path, limit):
    monkeypatch.setattr(settings, "cognito_hosted_ui_domain", None)   # no upstream call
    app, per_minute = _oauth_app(), int(limit.split("/")[0])
    one = TestClient(app, client=("203.0.113.1", 1000))
    codes = [one.request(method, path).status_code for _ in range(per_minute + 1)]
    assert 429 not in codes[:-1] and codes[-1] == 429
    other = TestClient(app, client=("203.0.113.2", 1000))
    assert other.request(method, path).status_code != 429


# ── nginx ────────────────────────────────────────────────────────────────────

def _blocks(conf: str, opener: str) -> list[str]:
    """The bodies of every `<opener> ... {` block, braces matched, comments dropped."""
    text = re.sub(r"(?m)^\s*#.*$", "", conf)
    found = []
    for match in re.finditer(rf"(?m)^\s*{opener}\b[^\n{{]*\{{", text):
        depth, i = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        found.append(text[match.end():i - 1])
    return found


@pytest.mark.parametrize("name", ["oracle.conf", "bayes.conf"])
def test_nginx_hides_its_version_and_sends_hsts_everywhere_on_https(name):
    servers = _blocks((ROOT / "infra" / "nginx" / name).read_text(), "server")
    assert len(servers) == 2 and all("server_tokens off;" in s for s in servers)
    (https,) = [s for s in servers if "listen 443" in s]
    # Every block that sets a header of its own (server, location, if) must repeat HSTS.
    blocks = [https] + _blocks(https, "location") + _blocks(https, "if")
    for block in blocks:
        own = re.sub(r"(?s)(location|if)\b[^\n{]*\{.*?\n    \}", "", block) if block is https else block
        if "add_header" in own:
            assert 'add_header Strict-Transport-Security "max-age=31536000" always;' in own, block
