"""The api's model roles come from pipeline/models.yaml, and its startup says so (retro#1102).

The registry itself, its loader and the tm settings are tested in pipeline/tests/test_model_registry.py;
that the startup line names the model each role really sends is in test_model_request_goldens.py.
"""
import logging

import pytest
from fastapi.testclient import TestClient

from forecast_api import main
from forecast_api.config import ApiSettings
from tm import model_registry as mr
from tm import model_roles


@pytest.fixture
def fake_registry(monkeypatch):
    reg = mr.parse({"models": {}, "roles": {
        name: {"provider": "litellm", "model": f"test/{name}"} for name in mr.ROLES}})
    monkeypatch.setattr(model_roles, "registry", lambda: reg)


@pytest.mark.parametrize("role", ["judge", "jev_gate_ab"])
def test_an_api_setting_defaults_to_its_role(fake_registry, monkeypatch, role):
    scope, setting = model_roles.SETTINGS[role]
    assert scope == "api"
    assert ApiSettings.model_fields[setting].get_default(call_default_factory=True) == f"test/{role}"
    monkeypatch.delenv(setting.upper(), raising=False)
    built = ApiSettings(_env_file=None, oracle_api_key="k")
    assert getattr(built, setting) == f"test/{role}"
    monkeypatch.setenv(setting.upper(), "vertex_ai/env-model")
    assert getattr(ApiSettings(_env_file=None, oracle_api_key="k"), setting) == "vertex_ai/env-model"


def test_startup_logs_one_model_config_line_per_role(caplog):
    with caplog.at_level(logging.INFO), TestClient(main.app):
        pass
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("event=model_config ")]
    assert [line.split()[1] for line in lines] == [f"role={r}" for r in model_roles.API_ROLES]


def test_a_failing_model_config_log_does_not_stop_startup(monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "model_config_lines", boom)
    with caplog.at_level(logging.ERROR), TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
    assert "model config log failed" in caplog.text
