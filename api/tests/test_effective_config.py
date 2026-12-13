"""retro#1118: the effective-config startup log. One line per setting off its default with its
source, and a secret value never reaches the log, whichever way it was set."""
import json
import logging
from typing import Optional

from fastapi.testclient import TestClient
from pydantic import BaseModel, SecretStr

from forecast_api import main
from forecast_api.config import ApiSettings
from forecast_api.effective_config import (
    _SECRET_NAME,
    NOT_SECRET,
    effective_config_lines,
    format_value,
    log_effective_config,
    parse_dropins,
    secret_fields,
)
from tm.config import Settings as PipelineSettings

# Fake values: long enough to be masked inside other values too, and plainly not keys
# (low entropy), so secret scanners do not flag the test.
SECRET_API = "SENTINEL_API_SECRET_VALUE"
SECRET_KEYS = "SENTINEL_KEYS_SECRET_VALUE"
SECRET_TM = "SENTINEL_TM_SECRET_VALUE"
SECRET_DROPIN = "SENTINEL_DROPIN_SECRET_VALUE"
SECRET_URL = "SENTINEL_URL_PASSWORD_VALUE"
SENTINELS = (SECRET_API, SECRET_KEYS, SECRET_TM, SECRET_DROPIN, SECRET_URL)


def _log(caplog, scoped, dropin_dir, environ=None):
    with caplog.at_level(logging.INFO, logger="effective-config-test"):
        log_effective_config(
            logging.getLogger("effective-config-test"), scoped, environ=environ, dropin_dir=dropin_dir
        )
    return [r.getMessage() for r in caplog.records if r.name == "effective-config-test"]


def test_a_secret_value_never_appears_in_the_log(monkeypatch, tmp_path, caplog):
    dropins = tmp_path / "oracle-api.service.d"
    dropins.mkdir()
    (dropins / "model-key.conf").write_text(f"[Service]\nEnvironment=MODEL_API_KEY={SECRET_DROPIN}\n")
    monkeypatch.setenv("TYPESAFE_API_KEY", SECRET_API)
    monkeypatch.setenv("ORACLE_API_KEYS", json.dumps({"client": SECRET_KEYS}))
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET_TM)
    monkeypatch.setenv("MODEL_API_KEY", SECRET_DROPIN)  # what systemd sets from the drop-in
    # Secrets where they do not belong: URL userinfo, a URL query, a non-secret field.
    monkeypatch.setenv("JEV_SHADOW_API_URL", f"https://u:{SECRET_URL}@example.invalid/v1?key={SECRET_URL}")
    monkeypatch.setenv("JEV_MODEL", f"model-{SECRET_TM}")
    monkeypatch.setenv("MODEL_API_BASE", f"https://example.invalid/{SECRET_API}/v1")
    scoped = [("api", ApiSettings(_env_file=None)), ("tm", PipelineSettings(_env_file=None))]

    messages = _log(caplog, scoped, dropins)

    text = "\n".join(messages) + caplog.text
    for sentinel in SENTINELS:
        assert sentinel not in text
    assert "event=effective_config scope=api name=typesafe_api_key source=env secret=1" in messages
    assert "event=effective_config scope=api name=oracle_api_keys source=env secret=1" in messages
    assert "event=effective_config scope=tm name=openrouter_api_key source=env secret=1" in messages
    assert (
        "event=effective_config scope=tm name=model_api_key source=dropin:model-key.conf secret=1"
        in messages
    )
    # The non-secret lines are still there, masked rather than dropped.
    assert any("name=jev_shadow_api_url" in m and "https://***@example.invalid" in m for m in messages)
    assert any("name=jev_model" in m and "model-***" in m for m in messages)


def test_secret_classification_is_pinned():
    # A field joining these sets is fine; leaving one means its value would be logged.
    assert secret_fields(ApiSettings) == {"oracle_api_key", "oracle_api_keys", "typesafe_api_key"}
    assert secret_fields(PipelineSettings) == {"openrouter_api_key", "brave_api_key", "model_api_key"}


def test_new_secret_shaped_fields_are_secret_without_being_listed():
    class Probe(BaseModel):
        webhook_token: str = ""
        db_password: str = ""
        signing_secret: str = ""
        opaque: SecretStr = SecretStr("")
        maybe_opaque: Optional[SecretStr] = None
        plain_flag: bool = False

    assert secret_fields(Probe) == {"webhook_token", "db_password", "signing_secret", "opaque", "maybe_opaque"}


def test_not_secret_entries_are_real_fields_the_rule_would_catch():
    fields = set(ApiSettings.model_fields) | set(PipelineSettings.model_fields)
    assert NOT_SECRET <= fields
    assert all(_SECRET_NAME.search(name) for name in NOT_SECRET)


def test_parse_dropins_follows_systemd_order_and_sections(tmp_path):
    (tmp_path / "10-a.conf").write_text(
        "[Unit]\nEnvironment=IGNORED=1\n[Service]\n# Environment=COMMENTED=1\n"
        'Environment=A=1 "B=two words"\nEnvironment=C=from-a\n'
    )
    (tmp_path / "20-b.conf").write_text("[Service]\nEnvironment=C=from-b\n")
    (tmp_path / "notes.txt").write_text("[Service]\nEnvironment=D=1\n")

    env, unreadable = parse_dropins(tmp_path)

    assert env == {"A": ("1", "10-a.conf"), "B": ("two words", "10-a.conf"), "C": ("from-b", "20-b.conf")}
    assert unreadable == []


def test_an_empty_environment_line_clears_earlier_assignments(tmp_path):
    (tmp_path / "10-a.conf").write_text("[Service]\nEnvironment=A=1\n")
    (tmp_path / "20-b.conf").write_text("[Service]\nEnvironment=\nEnvironment=B=2\n")
    assert parse_dropins(tmp_path)[0] == {"B": ("2", "20-b.conf")}


def test_a_missing_dropin_dir_is_no_dropins(tmp_path):
    assert parse_dropins(tmp_path / "absent") == ({}, [])


def _lines(settings, environ, dropins=None):
    return effective_config_lines("tm", settings, environ=environ, dropins=dropins or {}, secrets=[])


def test_source_attribution(monkeypatch):
    for name in ("EXTRACTOR_MODEL", "AGGREGATOR_MODEL", "GATEKEEPER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    environ = {"EXTRACTOR_MODEL": "m-dropin", "AGGREGATOR_MODEL": "m-env", "GATEKEEPER_MODEL": "m-dotenv-loser"}
    monkeypatch.setenv("EXTRACTOR_MODEL", "m-dropin")
    monkeypatch.setenv("AGGREGATOR_MODEL", "m-env")
    monkeypatch.setenv("GATEKEEPER_MODEL", "m-dotenv-loser")
    settings = PipelineSettings(_env_file=None)
    dropins = {"EXTRACTOR_MODEL": ("m-dropin", "extractor-model.conf"), "GATEKEEPER_MODEL": ("m-dropin-value", "g.conf")}

    lines = _lines(settings, environ, dropins)

    assert 'event=effective_config scope=tm name=extractor_model source=dropin:extractor-model.conf value="m-dropin"' in lines
    assert 'event=effective_config scope=tm name=aggregator_model source=env value="m-env"' in lines
    # The env value differs from the drop-in's: EnvironmentFile outranks Environment=.
    assert (
        'event=effective_config scope=tm name=gatekeeper_model source=env dropin_overridden=g.conf '
        'value="m-dotenv-loser"' in lines
    )


def test_fields_at_their_default_are_not_logged_unless_set(monkeypatch):
    monkeypatch.setenv("EXTRACTOR_MAX_TOKENS", "32000")  # pinned at the default
    settings = PipelineSettings(_env_file=None)
    lines = _lines(settings, {"EXTRACTOR_MAX_TOKENS": "32000"})
    assert "event=effective_config scope=tm name=extractor_max_tokens source=env value=32000 same_as_default=1" in lines
    assert not any("name=extractor_thinking " in line for line in lines)


def test_values_set_outside_the_process_env(monkeypatch, tmp_path):
    monkeypatch.delenv("EXTRACTOR_THINKING", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text("EXTRACTOR_THINKING=false\n")
    settings = PipelineSettings(_env_file=dotenv)
    settings.aws_region = "eu-central-1"

    lines = _lines(settings, {})

    assert "event=effective_config scope=tm name=extractor_thinking source=set value=false" in lines
    assert 'event=effective_config scope=tm name=aws_region source=set value="eu-central-1"' in lines


def test_values_are_one_line_and_bounded():
    text = format_value("a\nb" + "x" * 500, [])
    assert "\n" not in text and len(text) <= 170


def test_summary_line_per_scope(tmp_path, caplog):
    messages = _log(caplog, [("tm", PipelineSettings(_env_file=None))], tmp_path / "absent", environ={})
    assert any(m.startswith("event=effective_config_summary scope=tm fields=") for m in messages)


def test_a_failing_config_log_does_not_stop_startup(monkeypatch, caplog):
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "log_effective_config", boom)
    with caplog.at_level(logging.ERROR), TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
    assert "effective config log failed" in caplog.text


def test_startup_logs_the_effective_config(monkeypatch, tmp_path, caplog):
    real = main.log_effective_config
    monkeypatch.setattr(
        main, "log_effective_config", lambda logger, scoped: real(logger, scoped, dropin_dir=tmp_path)
    )
    with caplog.at_level(logging.INFO), TestClient(main.app):
        pass
    assert "event=effective_config_summary scope=api" in caplog.text
    assert "event=effective_config_summary scope=tm" in caplog.text
