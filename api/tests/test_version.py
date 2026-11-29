"""Tests for version & build provenance (/version, /health, _build.build_info)."""
import json
import subprocess

from fastapi.testclient import TestClient
from tm.build_info import build_from_commit_time

from forecast_api import _build
from forecast_api.main import app
from forecast_api.models import PROVENANCE_SCHEMA_VERSION

client = TestClient(app)


def test_version_endpoint():
    r = client.get("/version")
    assert r.status_code == 200
    body = r.json()
    for key in ("version", "base_version", "build", "git_sha", "git_branch", "built_at", "source"):
        assert key in body
    assert body["version"]  # non-empty
    assert body["source"] in {"deploy", "git", "env", "unknown"}
    # when a build number is known, version composes base + build (autoincrement)
    if body["build"] is not None:
        assert body["version"] == f"{body['base_version']}+build.{body['build']}"
    else:
        assert body["version"] == body["base_version"]


def test_health_includes_provenance():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    # additive fields — existing consumers unaffected
    assert "git_sha" in body and "git_branch" in body and "built_at" in body
    assert body["version"]


def test_openapi_version_matches_build_info():
    assert app.version == _build.build_info()["version"]


def test_build_info_prefers_file_and_composes_build(tmp_path, monkeypatch):
    _build.build_info.cache_clear()
    f = tmp_path / "_build_info.json"
    f.write_text(json.dumps({"git_sha": "abc1234", "git_branch": "main", "build": 348,
                             "built_at": "2026-06-07T00:00:00Z", "source": "deploy"}))
    monkeypatch.setattr(_build, "_BUILD_FILE", f)
    info = _build.build_info()
    assert info["git_sha"] == "abc1234"
    assert info["source"] == "deploy"
    assert info["build"] == 348
    assert info["version"] == f"{info['base_version']}+build.348"
    _build.build_info.cache_clear()


def test_build_backfilled_from_git_when_file_lacks_it(tmp_path, monkeypatch):
    """A deploy file without a build number still gets one (git backfill),
    while keeping source/sha/built_at from the file."""
    _build.build_info.cache_clear()
    f = tmp_path / "_build_info.json"
    f.write_text(json.dumps({"git_sha": "1faa63e", "git_branch": "main",
                             "built_at": "2026-06-07T13:12:42Z", "source": "deploy"}))
    monkeypatch.setattr(_build, "_BUILD_FILE", f)
    info = _build.build_info()
    assert info["source"] == "deploy"
    assert info["git_sha"] == "1faa63e"
    assert isinstance(info["build"], int) and info["build"] > 0
    assert info["version"] == f"{info['base_version']}+build.{info['build']}"
    _build.build_info.cache_clear()


def test_git_fallback_build_is_head_committer_time(monkeypatch):
    """The git fallback's build number is HEAD's committer time, UTC, as
    YYYYMMDDHHMMSS (retro#1116; it was the commit count), the same value the
    batch lane stamps (tm.build_info is the one definition)."""
    _build.build_info.cache_clear()
    monkeypatch.setattr(_build, "_BUILD_FILE", _build._BUILD_FILE.with_name("nope.json"))
    info = _build.build_info()
    ct = subprocess.run(["git", "show", "-s", "--format=%ct", "HEAD"], cwd=_build._REPO_ROOT,
                        capture_output=True, text=True, check=True).stdout.strip()
    assert info["source"] == "git"
    assert info["build"] == build_from_commit_time(ct)
    assert len(str(info["build"])) == 14
    assert info["version"].endswith(f"+build.{info['build']}")
    _build.build_info.cache_clear()


def test_build_info_falls_back_gracefully(tmp_path, monkeypatch):
    """No file, no git, no env -> 'unknown', never raises; version still present."""
    _build.build_info.cache_clear()
    monkeypatch.setattr(_build, "_BUILD_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(_build, "_from_git", lambda: None)
    monkeypatch.delenv("GIT_SHA", raising=False)
    info = _build.build_info()
    assert info["git_sha"] == "unknown"
    assert info["source"] == "unknown"
    assert info["version"]  # semver still single-sourced from metadata
    _build.build_info.cache_clear()


def test_build_info_env_fallback(tmp_path, monkeypatch):
    _build.build_info.cache_clear()
    monkeypatch.setattr(_build, "_BUILD_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(_build, "_from_git", lambda: None)
    monkeypatch.setenv("GIT_SHA", "envsha9")
    monkeypatch.setenv("GIT_BRANCH", "feature/x")
    info = _build.build_info()
    assert info["git_sha"] == "envsha9"
    assert info["git_branch"] == "feature/x"
    assert info["source"] == "env"
    _build.build_info.cache_clear()


# ── build_provenance (retro#593) ────────────────────────────────────────────

def test_build_provenance_carries_build_info_into_oracle_block():
    p = _build.build_provenance(method="live", chain=["gdelt", "brave"])
    bi = _build.build_info()
    assert p.schema_version == PROVENANCE_SCHEMA_VERSION
    assert p.engine == "v1"
    assert p.oracle.version == bi["version"]
    assert p.oracle.git_sha == bi["git_sha"]
    assert p.method == "live"
    assert p.chain == ["gdelt", "brave"]
    assert p.inputs == [] and p.upstream == []  # v2-only, always empty on v1


def test_build_provenance_defaults_chain_to_empty():
    p = _build.build_provenance(method="pool")
    assert p.chain == []


def test_build_provenance_models_block_only_set_when_passed():
    p = _build.build_provenance(method="live", gatekeeper_model="nova-micro", extractor_model="nova-lite")
    assert p.models.gatekeeper == "nova-micro"
    assert p.models.extractor == "nova-lite"

    p2 = _build.build_provenance(method="pool")
    assert p2.models.gatekeeper is None
    assert p2.models.extractor is None


def test_build_provenance_prompt_version_and_hash_pass_through():
    """daatan#1604/retro#627: a caller persisting extraction results needs the
    prompt version/hash alongside the model name, so a since-fixed prompt bug
    doesn't stay invisible in stored data."""
    p = _build.build_provenance(
        method="live",
        gatekeeper_model="nova-micro",
        extractor_model="nova-lite",
        gatekeeper_prompt_version="v1",
        gatekeeper_prompt_hash="abc123",
        extractor_prompt_version="v1",
        extractor_prompt_hash="def456",
    )
    assert p.models.gatekeeper_prompt_version == "v1"
    assert p.models.gatekeeper_prompt_hash == "abc123"
    assert p.models.extractor_prompt_version == "v1"
    assert p.models.extractor_prompt_hash == "def456"

    p2 = _build.build_provenance(method="pool")
    assert p2.models.gatekeeper_prompt_version is None
    assert p2.models.gatekeeper_prompt_hash is None
    assert p2.models.extractor_prompt_version is None
    assert p2.models.extractor_prompt_hash is None
