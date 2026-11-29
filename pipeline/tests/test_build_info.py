"""Oracul build stamp on vault extraction records — retro#744.

Every vault JSON (positive extraction AND negative marker) carries
``oracle_version`` + ``git_sha`` so a record can be attributed to the code that
wrote it, not only to the prompt version. The resolver must never raise, and
the stamp must not become a re-extraction key.
"""

import json
import os
import subprocess

import pytest

import tm.build_info as bi
import tm.orchestrator as orch_mod
from tm.config import settings as tm_settings
from tm.models import ExtractionOutput, PredictionExtraction
from tm.orchestrator import EXTRACTION_PROMPT_VERSION, Orchestrator, SearchMode
from tm.runner import PipelineResult


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_settings, "data_dir", tmp_path)
    monkeypatch.setattr(tm_settings, "vault_dir", tm_settings.__class__.model_fields["vault_dir"].default)
    monkeypatch.delenv("VAULT_DIR", raising=False)
    bi.git_sha.cache_clear()
    bi.oracle_version.cache_clear()
    yield
    bi.git_sha.cache_clear()
    bi.oracle_version.cache_clear()


# ── resolver ─────────────────────────────────────────────


class TestResolver:
    def test_in_repo_composes_like_version_endpoint(self):
        v = bi.oracle_version()
        assert v != "unknown"
        base, _, build = v.partition("+build.")
        assert base[0].isdigit()
        assert build.isdigit()
        sha = bi.git_sha()
        assert sha and len(sha) == 40

    def test_outside_git_never_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bi, "_REPO_ROOT", tmp_path)
        monkeypatch.setattr(bi, "_API_PYPROJECT", tmp_path / "nope.toml")
        monkeypatch.setattr(bi, "_pkg_version", lambda name: (_ for _ in ()).throw(bi.PackageNotFoundError(name)))
        assert bi.git_sha() is None
        assert bi.oracle_version() == "unknown"

    def test_git_failure_falls_back_to_base(self, monkeypatch):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired("git", 2)
        monkeypatch.setattr(bi.subprocess, "run", boom)
        assert bi.git_sha() is None
        assert "+build." not in bi.oracle_version()
        assert bi.oracle_version() != ""

    def test_pyproject_fallback_when_package_missing(self, tmp_path, monkeypatch):
        (tmp_path / "api").mkdir()
        (tmp_path / "api" / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "9.9.9"\n')
        monkeypatch.setattr(bi, "_API_PYPROJECT", tmp_path / "api" / "pyproject.toml")
        monkeypatch.setattr(bi, "_pkg_version", lambda name: (_ for _ in ()).throw(bi.PackageNotFoundError(name)))
        assert bi.oracle_version().startswith("9.9.9")


# ── build number (retro#1116) ────────────────────────────


class TestBuildNumber:
    """The build number is HEAD's committer time, UTC, as YYYYMMDDHHMMSS. It was
    the commit count, which the batch loop's atlas: commits dominate (retro#889)."""

    def test_committer_time_in_utc_digits(self):
        # 2026-11-29T14:56:09Z
        assert bi.build_from_commit_time("1795964169") == 20261129145609
        assert bi.build_from_commit_time("1795964169\n") == 20261129145609

    def test_not_a_timestamp_gives_none(self):
        for bad in (None, "", "abc", "-5", "12.5"):
            assert bi.build_from_commit_time(bad) is None

    def test_monotonic_in_commit_time(self):
        times = [1795964169, 1795964170, 1795964169 + 86_400, 1830000000]
        builds = [bi.build_from_commit_time(str(t)) for t in times]
        assert builds == sorted(builds) and len(set(builds)) == len(builds)

    def test_never_collides_with_a_commit_count_build(self):
        # Commit-count builds stopped below 87,000 (prod was build 86198 on
        # 2026-11-29). Any commit this repo can have is far above that.
        assert bi.build_from_commit_time("1767225600") > 87_000  # 2026-01-01T00:00:00Z

    def test_head_of_a_repo_with_a_non_utc_committer_date(self, tmp_path, monkeypatch):
        env = {**os.environ,
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_DATE": "2026-11-29T16:56:09+02:00"}
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
        subprocess.run(["git", "-C", str(tmp_path), "-c", "commit.gpgsign=false",
                        "commit", "-q", "--allow-empty", "-m", "c"], check=True, env=env)
        monkeypatch.setattr(bi, "_REPO_ROOT", tmp_path)
        assert bi.build_number() == 20261129145609
        assert bi.oracle_version().endswith("+build.20261129145609")

    def test_deploy_script_mirrors_the_formula(self):
        # infra/deploy_oracle.sh writes the build number /version serves; it must
        # compute the same thing as build_from_commit_time (its behaviour is pinned
        # in infra/tests/test_deploy_oracle.sh with the same commit date as above).
        script = (bi._REPO_ROOT / "infra" / "deploy_oracle.sh").read_text()
        line = next(ln for ln in script.splitlines() if ln.strip().startswith("build=$("))
        assert f"git {' '.join(bi.BUILD_GIT_ARGS)}" in line
        assert "date -u -d" in line and f"+{bi.BUILD_TIME_FORMAT}" in line


# ── vault records ────────────────────────────────────────


def _event():
    return {"id": "E1", "name": "Test Event", "llm_referee_criteria": "crit", "outcome_date": "2024-12-08"}


def _raw_art():
    return {"text": "x" * 600, "published_at": "2024-12-01", "author": "Jane", "url": "https://ynet.com/a", "headline": "H"}


async def _write(tmp_path, monkeypatch, result_factory):
    orch = Orchestrator(tmp_path, mode=SearchMode.local_file)

    async def fake_runner(article, **kwargs):
        return result_factory(article)

    monkeypatch.setattr(orch_mod, "run_article", fake_runner)
    monkeypatch.setattr(orch_mod, "oracle_version", lambda: "1.4.0+build.123")
    monkeypatch.setattr(orch_mod, "git_sha", lambda: "a" * 40)
    await orch.process_article(_raw_art(), _event(), {"id": "ynet", "name": "Ynet"})
    art_hash = orch.get_article_hash(_raw_art()["text"])
    return json.loads((orch.vault_dir / "extractions" / f"{art_hash}_E1_{EXTRACTION_PROMPT_VERSION}.json").read_text())


class TestVaultStamp:
    async def test_positive_extraction_is_stamped(self, tmp_path, monkeypatch):
        pred = PredictionExtraction(quote="q", claim="c", stance=0.5, certainty=0.8)
        data = await _write(tmp_path, monkeypatch, lambda a: PipelineResult(
            article=a, is_prediction=True, gatekeeper_reason="ok",
            extraction=ExtractionOutput(predictions=[pred])))
        assert data["status"] == "done"
        assert data["oracle_version"] == "1.4.0+build.123"
        assert data["git_sha"] == "a" * 40

    async def test_negative_marker_is_stamped(self, tmp_path, monkeypatch):
        data = await _write(tmp_path, monkeypatch, lambda a: PipelineResult(
            article=a, is_prediction=False, gatekeeper_reason="not predictive"))
        assert data["status"] == "gate_rejected"
        assert data["oracle_version"] == "1.4.0+build.123"
        assert data["git_sha"] == "a" * 40

    def test_stamp_is_not_a_skip_key(self):
        """A marker from an older build with the same prompt + models still
        suppresses re-extraction — a redeploy must not re-run the LLM."""
        marker = {"status": "gate_rejected", "prompt_version": EXTRACTION_PROMPT_VERSION,
                  "extractor_model": tm_settings.extractor_model,
                  "gatekeeper_model": tm_settings.gatekeeper_model,
                  "oracle_version": "0.0.1+build.1", "git_sha": "0" * 40}
        assert Orchestrator._negative_marker_is_current(marker, tm_settings.extractor_model)
