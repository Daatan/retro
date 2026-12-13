"""Daatan/platform#69, Nova part: the two drop-ins that move Nova Micro stages to Gemini parse as intended.

- infra/oracle-api.service.d/query-distill-vertex.conf: /forecast's query distillation only.
- infra/truthmachine.service.d/gatekeeper-vertex-batch.conf: the batch lane's gatekeeper only.
- infra/oracle-api.service.d/gatekeeper-shadow-vertex.conf: a log-only shadow of /forecast's live
  gatekeeper, which ran while the live gate was still on Nova.
- infra/oracle-api.service.d/gatekeeper-vertex-forecast.conf: /forecast's live gatekeeper only
  (2026-12-13).

Both are hand-synced, so a quoting or scope mistake would surface only on the box. These read the
committed files the way systemd does (`effective_config.parse_dropins`) and feed the result to the
real settings classes, as test_vertex_claude_dropins.py does for the Claude files.
"""

import importlib.util
import shutil
from pathlib import Path

from forecast_api.config import ApiSettings
from forecast_api.effective_config import parse_dropins
from tm.config import Settings as PipelineSettings

ROOT = Path(__file__).resolve().parents[2]
API_DIR = ROOT / "infra" / "oracle-api.service.d"
BATCH_DIR = ROOT / "infra" / "truthmachine.service.d"
DISTILL_FILE = "query-distill-vertex.conf"
GATE_FILE = "gatekeeper-vertex-batch.conf"
LIVE_GATE_FILE = "gatekeeper-vertex-forecast.conf"
SHADOW_FILE = "gatekeeper-shadow-vertex.conf"
RELEVANCE_FILE = "relevance-model-vertex.conf"
FLASH_LITE = "vertex_ai/gemini-3.5-flash-lite"
NOVA_MICRO = "bedrock/us.amazon.nova-micro-v1:0"


def _env_of(tmp_path: Path, src: Path, names) -> dict[str, tuple[str, str]]:
    d = tmp_path / src.name
    d.mkdir()
    for name in names:
        shutil.copy(src / name, d / name)
    env, unreadable = parse_dropins(d)
    assert unreadable == []
    return env


def _apply(monkeypatch, env: dict[str, tuple[str, str]]) -> None:
    for k, (v, _f) in env.items():
        monkeypatch.setenv(k, v)


def test_distill_file_sets_only_the_distill_model(tmp_path, monkeypatch):
    env = _env_of(tmp_path, API_DIR, [DISTILL_FILE])
    assert set(env) == {"QUERY_DISTILL_MODEL"}
    _apply(monkeypatch, env)
    assert ApiSettings(_env_file=None).query_distill_model == FLASH_LITE
    # The live gatekeeper is untouched: /forecast's gate stays on its code default.
    assert PipelineSettings(_env_file=None).gatekeeper_model == NOVA_MICRO


def test_distill_runs_on_the_model_relevance_already_runs(tmp_path):
    """One Gemini model on the live process: the distiller borrows /relevance's Vertex variables."""
    env = _env_of(tmp_path, API_DIR, [RELEVANCE_FILE])
    (tmp_path / "distill").mkdir()
    distill = _env_of(tmp_path / "distill", API_DIR, [DISTILL_FILE])
    assert distill["QUERY_DISTILL_MODEL"][0] == env["RELEVANCE_MODEL"][0]


def test_live_gate_file_moves_the_live_gatekeeper_and_nothing_else(tmp_path, monkeypatch):
    """Mark's go (2026-12-13), after eight days of live shadow and blind labels on the
    disagreements: /forecast's gate runs Gemini 3.5 Flash-Lite. The file sets the model only."""
    env = _env_of(tmp_path, API_DIR, [LIVE_GATE_FILE])
    assert set(env) == {"GATEKEEPER_MODEL"}
    _apply(monkeypatch, env)
    assert PipelineSettings(_env_file=None).gatekeeper_model == FLASH_LITE
    # The distiller has its own variable, so it does not follow the gate.
    assert not ApiSettings(_env_file=None).query_distill_model


def test_live_gate_runs_on_the_model_relevance_already_runs(tmp_path):
    """It borrows /relevance's Vertex variables, so the model must be the same one."""
    committed = sorted(p.name for p in API_DIR.glob("*.conf"))
    env = _env_of(tmp_path, API_DIR, committed)
    assert env["GATEKEEPER_MODEL"] == (FLASH_LITE, LIVE_GATE_FILE)
    assert env["GATEKEEPER_MODEL"][0] == env["RELEVANCE_MODEL"][0]
    assert env["QUERY_DISTILL_MODEL"] == (FLASH_LITE, DISTILL_FILE)
    # Adding the gate file leaves /relevance exactly as it was.
    (tmp_path / "without").mkdir()
    without = _env_of(tmp_path / "without", API_DIR, [n for n in committed if n != LIVE_GATE_FILE])
    for key in ("RELEVANCE_MODEL", "VERTEXAI_LOCATION", "VERTEXAI_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert env[key] == without[key]


def test_batch_gate_file_moves_the_batch_gatekeeper_and_nothing_else(tmp_path, monkeypatch):
    env = _env_of(tmp_path, BATCH_DIR, [GATE_FILE])
    assert set(env) == {"GATEKEEPER_MODEL", "VERTEXAI_LOCATION", "VERTEXAI_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"}
    _apply(monkeypatch, env)
    s = PipelineSettings(_env_file=None)
    assert s.gatekeeper_model == FLASH_LITE
    assert s.extractor_model != FLASH_LITE and s.aggregator_model != FLASH_LITE


def test_batch_gate_uses_relevance_model_and_vertex_values(tmp_path):
    """Same model, location, project and credential as /relevance's Gemini on the live process."""
    gate = _env_of(tmp_path, BATCH_DIR, [GATE_FILE])
    (tmp_path / "rel").mkdir()
    rel = _env_of(tmp_path / "rel", API_DIR, [RELEVANCE_FILE])
    assert gate["GATEKEEPER_MODEL"][0] == rel["RELEVANCE_MODEL"][0]
    for key in ("VERTEXAI_LOCATION", "VERTEXAI_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert gate[key][0] == rel[key][0]


def test_batch_files_together_keep_each_others_values(tmp_path):
    """Both batch drop-ins installed: each keeps its own models, and the shared project and
    credential agree, so removing either file alone leaves the other one working."""
    both = _env_of(tmp_path, BATCH_DIR, [GATE_FILE, "vertex-claude-batch.conf"])
    (tmp_path / "claude").mkdir()
    claude = _env_of(tmp_path / "claude", BATCH_DIR, ["vertex-claude-batch.conf"])
    (tmp_path / "gate").mkdir()
    gate = _env_of(tmp_path / "gate", BATCH_DIR, [GATE_FILE])
    assert both["GATEKEEPER_MODEL"] == (FLASH_LITE, GATE_FILE)
    assert both["EXTRACTOR_MODEL"] == claude["EXTRACTOR_MODEL"]
    assert both["AGGREGATOR_MODEL"] == claude["AGGREGATOR_MODEL"]
    for key in ("VERTEXAI_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert gate[key][0] == claude[key][0]


def test_the_smoke_script_reads_both_files_as_systemd_does(tmp_path):
    path = ROOT / "api" / "scripts" / "smoke_claude_vertex.py"
    spec = importlib.util.spec_from_file_location("smoke_claude_vertex", path)
    assert spec is not None and spec.loader is not None
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    assert {"gatekeeper", "gatekeeper_shadow", "distill"} <= set(smoke.ROLES)
    for src, name in ((API_DIR, DISTILL_FILE), (BATCH_DIR, GATE_FILE), (API_DIR, SHADOW_FILE)):
        (tmp_path / name).mkdir()
        expected = {k: v for k, (v, _f) in _env_of(tmp_path / name, src, [name]).items()}
        assert smoke.load_dropin(src / name) == expected


def test_shadow_file_sets_only_the_shadow_model(tmp_path, monkeypatch):
    """Mark's pick (2026-12-04): shadow + keep Nova. The file must not move the live gate."""
    env = _env_of(tmp_path, API_DIR, [SHADOW_FILE])
    assert set(env) == {"GATEKEEPER_SHADOW_MODEL"}
    _apply(monkeypatch, env)
    assert ApiSettings(_env_file=None).gatekeeper_shadow_model == FLASH_LITE
    assert PipelineSettings(_env_file=None).gatekeeper_model == NOVA_MICRO


def test_shadow_runs_on_the_model_relevance_already_runs(tmp_path):
    """It borrows /relevance's Vertex variables, so it must name the same model."""
    rel = _env_of(tmp_path, API_DIR, [RELEVANCE_FILE])
    (tmp_path / "shadow").mkdir()
    shadow = _env_of(tmp_path / "shadow", API_DIR, [SHADOW_FILE])
    assert shadow["GATEKEEPER_SHADOW_MODEL"][0] == rel["RELEVANCE_MODEL"][0]


def _smoke_module():
    path = ROOT / "api" / "scripts" / "smoke_claude_vertex.py"
    spec = importlib.util.spec_from_file_location("smoke_claude_vertex", path)
    assert spec is not None and spec.loader is not None
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    return smoke


def test_batch_gatekeeper_smoke_role_needs_no_forecast_api(monkeypatch):
    """apply_nova_gemini.sh batch runs `--roles gatekeeper` under pipeline/.venv, which has no
    forecast_api. A None entry in sys.modules makes any import of it raise."""
    import asyncio
    import sys

    smoke = _smoke_module()
    for name in [m for m in sys.modules if m == "forecast_api" or m.startswith("forecast_api.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "forecast_api", None)
    ok, why = asyncio.run(smoke.run_gatekeeper(smoke.CallLog(), "gatekeeper"))
    # No drop-in loaded: the role stops at the model check, after its imports, with no LLM call.
    assert ok is False and "GATEKEEPER_MODEL" in why


def test_shadow_smoke_role_reads_the_shadow_model():
    import asyncio

    smoke = _smoke_module()
    ok, why = asyncio.run(smoke.run_gatekeeper(smoke.CallLog(), "gatekeeper_shadow"))
    assert ok is False and "GATEKEEPER_SHADOW_MODEL" in why
