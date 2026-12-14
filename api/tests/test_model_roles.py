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
    roles = {name: {"provider": "litellm", "model": f"test/{name}"} for name in mr.ROLES}
    for i, name in enumerate(sorted(model_roles.PARAM_ROLES)):  # the stage timeouts' defaults
        roles[name]["timeout_ms"] = (i + 2) * 1000
    reg = mr.parse({"models": {}, "roles": roles})
    monkeypatch.setattr(model_roles, "registry", lambda: reg)
    return reg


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


# The judge stages' timeout settings (retro#1102 step 3b): registry default, env wins.
TIMEOUT_SETTINGS = {
    "settlement_verifier_timeout_seconds": "settlement_verifier",
    "subject_gate_timeout_seconds": "subject_card",
    "premise_verifier_timeout_seconds": "premise_verifier",
    "event_decomposition_timeout_seconds": "event_decomposition",
}


@pytest.mark.parametrize("setting,role", sorted(TIMEOUT_SETTINGS.items()))
def test_a_stage_timeout_defaults_to_its_role(fake_registry, monkeypatch, setting, role):
    expected = fake_registry.role(role).timeout_ms // 1000
    assert ApiSettings.model_fields[setting].get_default(call_default_factory=True) == expected
    monkeypatch.delenv(setting.upper(), raising=False)
    assert getattr(ApiSettings(_env_file=None, oracle_api_key="k"), setting) == expected
    monkeypatch.setenv(setting.upper(), "99")
    assert getattr(ApiSettings(_env_file=None, oracle_api_key="k"), setting) == 99


def test_a_timeout_that_is_not_whole_seconds_fails(monkeypatch):
    reg = mr.parse({"models": {}, "roles": {
        name: {"provider": "litellm", "model": "test/m", "timeout_ms": 1500} for name in mr.ROLES}})
    monkeypatch.setattr(model_roles, "registry", lambda: reg)
    with pytest.raises(mr.RegistryError, match="whole seconds"):
        model_roles.role_timeout_s("llm_proxy")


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


def test_stage_call_params_adds_only_what_is_set():
    """retro#1225: a stage's overrides for a Gemini model. Unset, the call is the role's own."""
    base = model_roles.role_params("settlement_verifier")
    assert model_roles.stage_call_params("settlement_verifier") == base
    assert model_roles.stage_call_params(
        "settlement_verifier", max_tokens=None, reasoning_effort="",
    ) == base
    assert model_roles.stage_call_params(
        "settlement_verifier", max_tokens=2000, reasoning_effort="low",
    ) == {**base, "max_tokens": 2000, "reasoning_effort": "low"}
    assert model_roles.role_params("settlement_verifier") == base, "the registry's dict is not mutated"
