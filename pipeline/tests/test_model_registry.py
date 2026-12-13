"""pipeline/models.yaml, its loader and the roles' settings (retro#1102, umbrella Daatan/platform#60).

The loader is news-indexer's, copied (decision Q7): its generic checks below mirror
news-indexer's tests/test_model_registry.py on a fixture with made-up ids. Only the first block
reads the repo's models.yaml.
"""
import copy
import os
from pathlib import Path

import pytest
import yaml

from tm import model_registry as mr
from tm import model_roles
from tm.config import Settings


# The id of every role with a setting. Step 2 of retro#1102 moved the code defaults into
# models.yaml unchanged; step 5 wrote the live (drop-in) values over extractor, aggregator and
# judge. The other three have no single live value that differs: the gatekeeper is split (the
# batch's drop-in runs Gemini, /forecast's gate runs this id), and no drop-in sets jev_gate_ab or
# calibrate_edges. A change here is a model change: make it on purpose, with the goldens.
REGISTRY_MODELS = {
    "gatekeeper": "bedrock/us.amazon.nova-micro-v1:0",
    "extractor": "vertex_ai/gemini-3.8-flash",  # retro#1180, 2026-12-13 (was Haiku 5.5)
    "aggregator": "vertex_ai/claude-haiku-4-5@20251001",
    "judge": "vertex_ai/claude-haiku-4-5@20251001",
    "jev_gate_ab": "bedrock/us.amazon.nova-micro-v1:0",
    "calibrate_edges": "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
}

FIXTURE = {
    "models": {},
    "roles": {name: {"provider": "litellm", "model": f"test/{name}"} for name in sorted(mr.ROLES)},
}
FIXTURE["roles"]["judge"].update({
    "params": {"temperature": 0.0, "max_tokens": 1024},
    "eval": "scripts/eval_judge.py",
    "eval_result": {"model": "test/judge", "ref": "ref"},
})
# extractor_max_tokens takes its default from here, so every Settings() built on FIXTURE needs it.
FIXTURE["roles"]["extractor"]["params"] = {"max_tokens": 4321}


def _base() -> dict:
    return copy.deepcopy(FIXTURE)


def _error(data: dict) -> str:
    with pytest.raises(mr.RegistryError) as e:
        mr.parse(data)
    return str(e.value)


@pytest.fixture
def fixture_registry(monkeypatch):
    """model_roles (and so every setting default) reads FIXTURE instead of the repo's file, and
    no role's env var leaks in from the developer's shell."""
    for _scope, setting in model_roles.SETTINGS.values():
        monkeypatch.delenv(setting.upper(), raising=False)
    reg = mr.parse(_base())
    monkeypatch.setattr(model_roles, "registry", lambda: reg)
    return reg


# ---- the repo's registry ---------------------------------------------------------------------

def test_the_repo_registry_loads():
    reg = mr.registry()
    assert set(reg.roles) == mr.ROLES
    assert reg == mr.parse(yaml.safe_load(mr.find_file().read_text(encoding="utf-8")))


def test_the_file_is_the_one_in_pipeline():
    """Under pipeline/, so a registry-only PR runs the tests and the deploy (pipeline/** is in
    both path filters); a copy at the repo root would match neither."""
    path = mr.find_file()
    assert (path.parent.name, path.name) == ("pipeline", "models.yaml")


def test_the_registry_holds_the_pinned_models():
    reg = mr.registry()
    assert {name: reg.role(name).model for name in REGISTRY_MODELS} == REGISTRY_MODELS


def test_a_stage_role_has_its_parents_model():
    """Until step 7 of retro#1102 no code reads a stage role's model: its call site still takes
    its own optional setting, else the parent's. A stage role that differed would claim a model
    nothing sends, and step 7 would move that call site silently. Change the parent instead (it
    is what runs), or do the swap in step 5 with the goldens."""
    reg = mr.registry()
    wrong = {stage: (reg.role(stage).model, reg.role(parent).model)
             for stage, parent in model_roles.STAGE_PARENT.items()
             if reg.role(stage).model != reg.role(parent).model}
    assert wrong == {}, f"stage role model != its parent's (stage, parent): {wrong}"


# PARAM_ROLES whose call sends no timeout today, so the role sets none (step 3b moves params
# without changing what is sent).
_SENDS_NO_TIMEOUT = {"improve_keywords", "jev_gate_ab"}


def test_no_role_sets_what_the_code_does_not_read_yet():
    """Only the PARAM_ROLES' call sites read params and a timeout (retro#1102 step 3b). The other
    roles (gatekeeper, judge) have no call site of their own, and nothing reads `force` or
    `region`. One written where nothing reads it would claim a value nothing sends."""
    reg = mr.registry()
    assert model_roles.PARAM_ROLES <= mr.ROLES
    for role in reg.roles.values():
        assert (role.force, role.region) == ((), None), role.name
        if role.name in model_roles.PARAM_ROLES:
            assert role.params, role.name
            if role.name in _SENDS_NO_TIMEOUT:
                assert role.timeout_ms is None, role.name
            else:
                assert model_roles.role_timeout_s(role.name) * 1000 == role.timeout_ms, role.name
        else:
            assert (role.params, role.timeout_ms) == ({}, None), role.name


def test_eval_pins_match_their_models():
    assert mr.eval_problems(mr.registry()) == []


def test_a_broken_file_stops_the_import_even_when_the_env_sets_every_role(tmp_path):
    """The batch unit's drop-ins set all three of its roles, so no default factory runs there;
    tm.config reads the registry anyway. Run in a copy of the package, against a broken file."""
    import shutil
    import subprocess
    import sys

    src = tmp_path / "pipeline" / "src"
    shutil.copytree(Path(mr.__file__).parent, src / "tm",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "pipeline" / "models.yaml").write_text("roles: [unclosed\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(src), "GATEKEEPER_MODEL": "a", "EXTRACTOR_MODEL": "b",
           "AGGREGATOR_MODEL": "c"}
    run = subprocess.run([sys.executable, "-c", "import tm.config"], env=env, cwd=tmp_path,
                         capture_output=True, text=True)
    assert run.returncode != 0 and "RegistryError" in run.stderr, run.stderr[-500:]


def test_the_file_is_found_from_the_package_not_the_cwd(tmp_path, monkeypatch):
    """oracle-api starts in api/, the batch in the repo root, calibrate_edges anywhere."""
    monkeypatch.chdir(tmp_path)
    assert mr.load(mr.find_file()).role("gatekeeper").model


# ---- the settings take their defaults from it ----------------------------------------------

@pytest.mark.parametrize("role", ["gatekeeper", "extractor", "aggregator"])
def test_a_tm_setting_defaults_to_its_role(fixture_registry, role):
    scope, setting = model_roles.SETTINGS[role]
    assert scope == "tm"
    field = Settings.model_fields[setting]
    assert field.get_default(call_default_factory=True) == f"test/{role}"
    assert getattr(Settings(_env_file=None), setting) == f"test/{role}"


def test_extractor_max_tokens_defaults_to_the_roles_and_the_env_still_wins(fixture_registry,
                                                                           monkeypatch):
    """retro#1102 step 3b: a param that was already a setting keeps the step-2 pattern."""
    monkeypatch.delenv("EXTRACTOR_MAX_TOKENS", raising=False)
    field = Settings.model_fields["extractor_max_tokens"]
    assert field.get_default(call_default_factory=True) == 4321
    assert Settings(_env_file=None).extractor_max_tokens == 4321
    monkeypatch.setenv("EXTRACTOR_MAX_TOKENS", "777")
    assert Settings(_env_file=None).extractor_max_tokens == 777


def test_a_param_default_the_role_does_not_set_fails(monkeypatch):
    data = _base()
    del data["roles"]["extractor"]["params"]
    reg = mr.parse(data)
    monkeypatch.setattr(model_roles, "registry", lambda: reg)
    with pytest.raises(mr.RegistryError, match=r"roles\.extractor\.params\.max_tokens must be set"):
        model_roles.default_param("extractor", "max_tokens")()


def test_the_env_still_wins(fixture_registry, monkeypatch):
    monkeypatch.setenv("GATEKEEPER_MODEL", "vertex_ai/env-model")
    s = Settings(_env_file=None)
    assert s.gatekeeper_model == "vertex_ai/env-model"
    assert s.extractor_model == "test/extractor"
    assert "gatekeeper_model" in s.model_fields_set and "extractor_model" not in s.model_fields_set


def test_every_role_is_a_setting_role_calibrate_edges_or_a_stage():
    """Three disjoint kinds: a role whose setting it defaults, calibrate_edges (its script reads
    it), and a stage role under one of the first kind."""
    kinds = [set(model_roles.SETTINGS), {"calibrate_edges"}, set(model_roles.STAGE_PARENT)]
    assert sum(len(k) for k in kinds) == len(set().union(*kinds)), "a role is in two kinds"
    assert set().union(*kinds) == mr.ROLES
    assert set(model_roles.STAGE_PARENT.values()) <= set(model_roles.SETTINGS)
    assert set(model_roles.API_ROLES) | set(model_roles.BATCH_ROLES) == set(model_roles.SETTINGS)


# ---- the startup line ------------------------------------------------------------------------

def test_the_startup_line(fixture_registry, monkeypatch):
    s = Settings(_env_file=None)
    monkeypatch.setattr(s, "gatekeeper_model", "vertex_ai/gemini-x")
    monkeypatch.setattr(s, "aggregator_model", "test/aggregator")
    lines = model_roles.model_config_lines(
        model_roles.BATCH_ROLES, {"tm": s}, {"tm": frozenset({"gatekeeper_model", "aggregator_model"})})
    assert lines == [
        "event=model_config role=gatekeeper provider=litellm setting=gatekeeper_model "
        "model=vertex_ai/gemini-x source=env registry_model=test/gatekeeper",
        "event=model_config role=extractor provider=litellm setting=extractor_model "
        "model=test/extractor source=registry",
        # Set by the env to the registry's own id: still the env's, and nothing to compare.
        "event=model_config role=aggregator provider=litellm setting=aggregator_model "
        "model=test/aggregator source=env",
    ]


def test_the_batch_prints_the_startup_line(fixture_registry, monkeypatch, capsys, tmp_path):
    from tm import orchestrator

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "events").mkdir()
    monkeypatch.setattr("sys.argv", ["tm.orchestrator", "mock"])
    monkeypatch.setattr(orchestrator, "Orchestrator", lambda *a, **k: None)
    import asyncio
    asyncio.run(orchestrator.main())
    out = [line for line in capsys.readouterr().out.splitlines() if line.startswith("event=model_config")]
    assert [line.split()[1] for line in out] == [f"role={r}" for r in model_roles.BATCH_ROLES]


# ---- malformed files (the shared loader's checks) --------------------------------------------

def test_the_fixture_is_valid():
    mr.parse(_base())


def test_unknown_top_level_key():
    assert "unknown key(s) ['model']" in _error(_base() | {"model": {}})


def test_roles_must_be_exactly_this_repos():
    data = _base()
    del data["roles"]["aggregator"]
    data["roles"]["aggregate"] = {"provider": "litellm", "model": "test/x"}
    msg = _error(data)
    assert "missing ['aggregator']" in msg and "unknown ['aggregate']" in msg


def test_unknown_role_key_names_the_role():
    data = _base()
    data["roles"]["judge"]["temperature"] = 0  # belongs under params
    assert "roles.judge: unknown key(s) ['temperature']" in _error(data)


def test_unknown_provider():
    """One provider: litellm routes on the id's prefix, so `bedrock` is part of the model id."""
    data = _base()
    data["roles"]["judge"]["provider"] = "bedrock"
    assert "roles.judge.provider: 'bedrock' is not one of ['litellm']" in _error(data)


def test_a_role_needs_a_model():
    data = _base()
    del data["roles"]["judge"]["model"]
    assert "roles.judge.model: must be a non-empty string" in _error(data)


@pytest.mark.parametrize("name,value,expect", [
    ("temperature", True, "must be a number"),
    ("temperature", -0.1, "must be >= 0"),
    ("max_tokens", 0, "> 0"),
    ("max_tokens", 4096.5, "whole number"),
    ("top_p", 0.9, "unknown param"),
])
def test_bad_params(name, value, expect):
    data = _base()
    data["roles"]["judge"]["params"][name] = value
    assert expect in _error(data)


def test_eval_result_needs_model_and_ref():
    data = _base()
    data["roles"]["judge"]["eval_result"] = {"model": "x"}
    assert "eval_result.ref: must be a non-empty string" in _error(data)


def test_unreadable_yaml(tmp_path):
    bad = tmp_path / "models.yaml"
    bad.write_text("roles: [unclosed", encoding="utf-8")
    with pytest.raises(mr.RegistryError, match="cannot read"):
        mr.load(bad)


# ---- quirks ----------------------------------------------------------------------------------

def _with_quirk(param: str, rule: dict, model_key: str = "test/judge") -> dict:
    data = _base()
    data["models"] = {model_key: {param: rule}}
    return data


def test_a_quirk_needs_a_note():
    assert "note: must be a non-empty string" in _error(_with_quirk("temperature", {"rule": "ignore"}))


def test_a_quirk_is_keyed_by_the_normalised_id():
    data = _with_quirk("temperature", {"rule": "ignore", "note": "n"}, "bedrock/us.vendor.m")
    assert "key by the normalised id ('vendor.m')" in _error(data)


def test_normalize_model_id():
    assert mr.normalize_model_id("bedrock/us.amazon.nova-micro-v1:0") == "amazon.nova-micro-v1:0"
    assert mr.normalize_model_id("vertex_ai/gemini-3.5-flash-lite") == "gemini-3.5-flash-lite"
    assert mr.normalize_model_id("vertex_ai/claude-haiku-4-5@20251001") == "claude-haiku-4-5@20251001"


def test_ignore_drops_the_param_unless_forced():
    data = _with_quirk("temperature", {"rule": "ignore", "note": "n"})
    reg = mr.parse(data)
    assert reg.call_params(reg.role("judge")) == {"max_tokens": 1024}
    data["roles"]["judge"]["force"] = ["temperature"]
    reg = mr.parse(data)
    assert reg.call_params(reg.role("judge")) == {"temperature": 0.0, "max_tokens": 1024}


def test_rename_moves_the_value():
    data = _with_quirk("max_tokens", {"rule": "rename", "to": "reasoning_budget", "note": "n"})
    reg = mr.parse(data)
    assert reg.call_params(reg.role("judge")) == {"temperature": 0.0, "reasoning_budget": 1024}


def test_a_rejected_param_fails_the_load_with_the_reason():
    data = _with_quirk("temperature", {"rule": "reject", "note": "answers HTTP 400"})
    assert "test/judge rejects 'temperature': answers HTTP 400" in _error(data)


def test_an_unknown_hook_fails():
    data = _with_quirk("temperature", {"rule": "hook", "hook": "nope", "note": "n"})
    assert "unknown hook 'nope'" in _error(data)


def test_eval_problems_name_the_stale_role():
    data = _base()
    data["roles"]["judge"]["model"] = "test/other"
    problems = mr.eval_problems(mr.parse(data))
    assert len(problems) == 1 and "judge: model is 'test/other'" in problems[0]


def test_the_shared_block_is_the_only_repo_specific_part():
    """The same check as news-indexer's: the copies differ only in the marked block."""
    src = open(mr.__file__, encoding="utf-8").read()
    head, _, rest = src.partition("# ---- This repo ")
    block, _, tail = rest.partition("# -----------------")
    for name in ("ROLES", "PROVIDERS", "MODELLESS_PROVIDERS", "REMOTE_PROVIDERS", "HOOKS"):
        assert f"\n{name}" in block, name
        assert f"\n{name} " not in head + tail and f"\n{name}:" not in head + tail, name
    assert os.path.basename(mr.__file__) == "model_registry.py"
