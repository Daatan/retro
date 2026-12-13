"""Daatan/platform#69: the committed vertex-claude-*.conf drop-ins parse as intended.

That covers the three oracle-api ones and the batch lane's
infra/truthmachine.service.d/vertex-claude-batch.conf.

They are hand-synced to the box, so a quoting or ordering mistake would surface only when someone
installs one on production. These tests read the committed files the way systemd does
(`effective_config.parse_dropins`: lexical order, last assignment wins, shlex quoting) and feed the
result to the real settings classes.
"""

import importlib.util
import shutil
from pathlib import Path

import pytest

from forecast_api.config import ApiSettings
from forecast_api.effective_config import parse_dropins
from tm.config import Settings as PipelineSettings

DROPIN_DIR = Path(__file__).resolve().parents[2] / "infra" / "oracle-api.service.d"
VERTEX_FILES = ("vertex-claude-extractor.conf", "vertex-claude-judge.conf", "vertex-claude-sonnet.conf")
WIF_CONFIG = "/home/ubuntu/.config/gcloud/oracul-wif.json"
# The batch lane's drop-in lives under its own unit's directory, so oracle-api's lexical-order and
# deploy drift checks (deploy_oracle.sh) never see it.
BATCH_DROPIN_DIR = Path(__file__).resolve().parents[2] / "infra" / "truthmachine.service.d"
BATCH_FILE = "vertex-claude-batch.conf"
SHARED_VERTEX_VARS = ("CLAUDE_VERTEX_LOCATION", "VERTEXAI_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS")


def _env_of(tmp_path: Path, names, src: Path = DROPIN_DIR) -> dict[str, tuple[str, str]]:
    d = tmp_path / "oracle-api.service.d"
    d.mkdir()
    for name in names:
        shutil.copy(src / name, d / name)
    env, unreadable = parse_dropins(d)
    assert unreadable == []
    return env


@pytest.mark.parametrize("name", VERTEX_FILES)
def test_each_file_parses_and_carries_the_vertex_env(tmp_path, name):
    env = _env_of(tmp_path, [name])
    assert env["CLAUDE_VERTEX_LOCATION"][0]
    assert env["VERTEXAI_PROJECT"][0]
    assert env["GOOGLE_APPLICATION_CREDENTIALS"][0] == WIF_CONFIG


@pytest.mark.parametrize("name", VERTEX_FILES)
def test_no_file_sets_the_process_wide_vertex_location(tmp_path, name):
    """VERTEXAI_LOCATION moves /relevance's Gemini too (relevance-model-vertex.conf sets `global`)."""
    assert "VERTEXAI_LOCATION" not in _env_of(tmp_path, [name])


def test_the_files_agree_on_the_shared_vertex_variables(tmp_path):
    """One process-wide value each, and the lexically last installed file wins: if the files
    differed, installing a second one would silently change the first one's location. The batch
    lane's file is a different process but the same project, credential and location, so the
    live and batch lanes cannot drift apart either."""
    values = set()
    for src, name in [(DROPIN_DIR, n) for n in VERTEX_FILES] + [(BATCH_DROPIN_DIR, BATCH_FILE)]:
        (tmp_path / name).mkdir()
        env = _env_of(tmp_path / name, [name], src)
        values.add(tuple(env[k][0] for k in SHARED_VERTEX_VARS))
    assert len(values) == 1


def test_batch_file_moves_both_batch_claude_stages_and_nothing_else(tmp_path, monkeypatch):
    env = _env_of(tmp_path, [BATCH_FILE], BATCH_DROPIN_DIR)
    assert set(env) == {"EXTRACTOR_MODEL", "AGGREGATOR_MODEL", *SHARED_VERTEX_VARS}
    assert env["GOOGLE_APPLICATION_CREDENTIALS"][0] == WIF_CONFIG
    for k, (v, _f) in env.items():
        monkeypatch.setenv(k, v)
    s = PipelineSettings(_env_file=None)
    assert s.extractor_model == "vertex_ai/gemini-3.8-flash"
    assert s.aggregator_model == "vertex_ai/claude-haiku-4-5@20251001"
    assert s.claude_vertex_location == env["CLAUDE_VERTEX_LOCATION"][0]
    assert s.threshold_extractor_model == ""


def test_batch_and_live_lanes_run_the_same_extractor(tmp_path):
    """The two lanes converged on one extractor (retro CLAUDE.md); moving them to Vertex keeps it."""
    (tmp_path / "batch").mkdir()
    (tmp_path / "live").mkdir()
    batch = _env_of(tmp_path / "batch", [BATCH_FILE], BATCH_DROPIN_DIR)
    live = _env_of(tmp_path / "live", ["vertex-claude-extractor.conf"])
    assert batch["EXTRACTOR_MODEL"][0] == live["EXTRACTOR_MODEL"][0]


def test_extractor_file_sets_the_vertex_extractor(tmp_path, monkeypatch):
    env = _env_of(tmp_path, ["vertex-claude-extractor.conf"])
    for k, (v, _f) in env.items():
        monkeypatch.setenv(k, v)
    s = PipelineSettings(_env_file=None)
    assert s.extractor_model == "vertex_ai/gemini-3.8-flash"
    assert s.claude_vertex_location == env["CLAUDE_VERTEX_LOCATION"][0]


@pytest.mark.parametrize("service,dropin_dir", [
    ("oracle-api", DROPIN_DIR), ("truthmachine", BATCH_DROPIN_DIR)])
def test_each_lane_gives_the_gemini_extractor_a_global_location(tmp_path, service, dropin_dir):
    """retro#1180: a vertex_ai/gemini-* extractor reads VERTEXAI_LOCATION, which no
    vertex-claude-*.conf may set. Each lane's committed Gemini gatekeeper drop-in sets it to
    `global`, the location 3.8 Flash is served from; installed beside it, the extractor gets it."""
    committed = sorted(p.name for p in dropin_dir.glob("*.conf"))
    env = _env_of(tmp_path, committed, dropin_dir)
    assert env["EXTRACTOR_MODEL"][0].startswith("vertex_ai/gemini-")
    assert env["VERTEXAI_LOCATION"][0] == "global"


def test_judge_file_sets_a_vertex_claude_judge(tmp_path, monkeypatch):
    env = _env_of(tmp_path, ["vertex-claude-judge.conf"])
    for k, (v, _f) in env.items():
        monkeypatch.setenv(k, v)
    assert ApiSettings(_env_file=None).judge_model == "vertex_ai/claude-haiku-4-5@20251001"


def test_sonnet_file_map_is_valid_json_that_settings_accept(tmp_path, monkeypatch):
    env = _env_of(tmp_path, ["vertex-claude-sonnet.conf"])
    for k, (v, _f) in env.items():
        monkeypatch.setenv(k, v)
    assert ApiSettings(_env_file=None).request_model_map == {
        "bedrock/us.anthropic.claude-sonnet-5-5": "vertex_ai/claude-sonnet-5-5@default",
    }


def test_installed_beside_every_committed_dropin_the_vertex_values_win(tmp_path):
    """Lexical order: vertex-claude-extractor.conf must sort after extractor-model.conf (the
    Bedrock pin) so its EXTRACTOR_MODEL is the one systemd applies; and adding all three must
    leave relevance-model-vertex.conf's VERTEXAI_LOCATION and RELEVANCE_MODEL as they were."""
    committed = sorted(p.name for p in DROPIN_DIR.glob("*.conf"))
    (tmp_path / "before").mkdir()
    (tmp_path / "after").mkdir()
    without = _env_of(tmp_path / "before", [n for n in committed if n not in VERTEX_FILES])
    with_all = _env_of(tmp_path / "after", committed)

    assert with_all["EXTRACTOR_MODEL"] == ("vertex_ai/gemini-3.8-flash", "vertex-claude-extractor.conf")
    assert with_all["JUDGE_MODEL"][1] == "vertex-claude-judge.conf"
    for key in ("VERTEXAI_LOCATION", "RELEVANCE_MODEL"):
        assert with_all[key] == without[key]
    # The shared project / credential values agree with the relevance drop-in's.
    for key in ("VERTEXAI_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert with_all[key][0] == without[key][0]


def test_the_smoke_script_applies_the_gce_unset(tmp_path):
    """retro#1180: the drop-in headers run the smoke with zz-gce-adc.conf last, so the GCE VM's
    smoke uses the VM's service account, as the service does, not the WIF path."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "smoke_claude_vertex.py"
    spec = importlib.util.spec_from_file_location("smoke_claude_vertex", path)
    assert spec is not None and spec.loader is not None
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    gce = Path(__file__).resolve().parents[2] / "infra" / "gce" / "oracle-api.service.d" / "zz-gce-adc.conf"
    assert smoke.load_dropin(gce) == {"GOOGLE_APPLICATION_CREDENTIALS": None}
    mixed = tmp_path / "mixed.conf"
    mixed.write_text("[Service]\nUnsetEnvironment=A\nEnvironment=A=1 B=2\n", encoding="utf-8")
    assert smoke.load_dropin(mixed) == {"A": None, "B": "2"}


def test_the_smoke_script_reads_each_file_as_systemd_does(tmp_path):
    """scripts/smoke_claude_vertex.py has its own one-file parser (it runs before any settings
    import); it must agree with parse_dropins, or the smoke test checks a different config."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "smoke_claude_vertex.py"
    spec = importlib.util.spec_from_file_location("smoke_claude_vertex", path)
    assert spec is not None and spec.loader is not None
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    for src, name in [(DROPIN_DIR, n) for n in VERTEX_FILES] + [(BATCH_DROPIN_DIR, BATCH_FILE)]:
        (tmp_path / name).mkdir()
        expected = {k: v for k, (v, _f) in _env_of(tmp_path / name, [name], src).items()}
        assert smoke.load_dropin(src / name) == expected
