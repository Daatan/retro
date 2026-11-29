"""
Version & build provenance for the Oracul API.

Resolves *what code is running* once at import (no per-request shelling), in this
order — first hit wins for the commit fields:

  1. ``_build_info.json`` next to this module — written by infra/deploy_oracle.sh
     at deploy time (authoritative in production).
  2. runtime ``git`` in the repo checkout (covers local/dev where the file is absent).
  3. env vars ``GIT_SHA`` / ``GIT_BRANCH`` (CI / systemd injection).
  4. ``"unknown"`` fallback.

The semver always comes from the installed package metadata (single source =
pyproject ``[project].version``); ``source`` records which tier supplied the
commit info, for debugging "why does it say unknown".

The build number is the commit's committer time, UTC, as the integer
YYYYMMDDHHMMSS (retro#1116; it was the commit count). ``tm.build_info`` holds the
one definition; the deploy script mirrors it.
"""
from __future__ import annotations

import json
import os
import subprocess
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path
from typing import Literal, Optional

from tm.build_info import BUILD_GIT_ARGS, build_from_commit_time

from .models import Provenance, ProvenanceModels, ProvenanceOracle

_BUILD_FILE = Path(__file__).with_name("_build_info.json")
_REPO_ROOT = Path(__file__).resolve().parents[3]  # forecast_api -> src -> api -> repo


def _pkg_semver() -> str:
    try:
        return _pkg_version("forecast-api")
    except PackageNotFoundError:
        return "0.0.0+unknown"


def _coerce_build(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _from_file() -> dict | None:
    try:
        data = json.loads(_BUILD_FILE.read_text())
    except (OSError, ValueError):
        return None
    if not data.get("git_sha"):
        return None
    data.setdefault("source", "deploy")
    data["build"] = _coerce_build(data.get("build"))
    return data


def _from_git() -> dict | None:
    def _git(*args: str) -> str | None:
        try:
            out = subprocess.run(
                ["git", *args], cwd=_REPO_ROOT, capture_output=True,
                text=True, timeout=2, check=True,
            ).stdout.strip()
            return out or None
        except (OSError, subprocess.SubprocessError):
            return None

    sha = _git("rev-parse", "HEAD")
    if not sha:
        return None
    return {"git_sha": sha, "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "built_at": None, "build": build_from_commit_time(_git(*BUILD_GIT_ARGS)),
            "source": "git"}


def _from_env() -> dict | None:
    sha = os.environ.get("GIT_SHA")
    if not sha:
        return None
    return {"git_sha": sha, "git_branch": os.environ.get("GIT_BRANCH"),
            "built_at": os.environ.get("BUILT_AT"),
            "build": _coerce_build(os.environ.get("BUILD_NUMBER")), "source": "env"}


@lru_cache(maxsize=1)
def build_info() -> dict:
    """
    Return {version, base_version, build, git_sha, git_branch, built_at, source}.

    ``base_version`` is the human-set semver from pyproject; ``build`` is the
    commit's committer time as YYYYMMDDHHMMSS (UTC; monotonic along main);
    ``version`` composes them as ``"{base}+build.{n}"`` (PEP 440 local version)
    when a build number is known, else just the base. Never raises.
    """
    info = _from_file() or _from_git() or _from_env() or {
        "git_sha": "unknown", "git_branch": None, "built_at": None,
        "build": None, "source": "unknown",
    }
    base = _pkg_semver()  # single-sourced from package metadata, regardless of tier
    build = _coerce_build(info.get("build"))
    # Backfill the build number from git if the chosen tier didn't carry one
    # (e.g. a _build_info.json written by an older deploy script). Per-field
    # fallback so a build number still shows without waiting for a redeploy.
    if build is None and info.get("source") != "git":
        g = _from_git()
        if g:
            build = g.get("build")
    return {
        "version": f"{base}+build.{build}" if build is not None else base,
        "base_version": base,
        "build": build,
        "git_sha": info.get("git_sha", "unknown"),
        "git_branch": info.get("git_branch"),
        "built_at": info.get("built_at"),
        "source": info.get("source", "unknown"),
    }


def build_provenance(
    *,
    method: Literal["live", "pool", "propagated", "logical"],
    chain: Optional[list[str]] = None,
    max_articles: Optional[int] = None,
    gatekeeper_model: Optional[str] = None,
    extractor_model: Optional[str] = None,
    gatekeeper_prompt_version: Optional[str] = None,
    gatekeeper_prompt_hash: Optional[str] = None,
    extractor_prompt_version: Optional[str] = None,
    extractor_prompt_hash: Optional[str] = None,
    gatekeeper_schema_hash: Optional[str] = None,
    extractor_schema_hash: Optional[str] = None,
) -> Provenance:
    """One `provenance` block for a /forecast or /pool/aggregate response
    (retro#593) — consolidates what was three separate places (provider_chain
    on the response, git_sha/version on /health, relevance_bar on the
    response) into one, plus a real `schema_version`, which didn't exist at
    all before (the v1<->daatan contract was a raw `/version` prefix match).
    """
    bi = build_info()
    return Provenance(
        oracle=ProvenanceOracle(
            version=bi["version"], git_sha=bi["git_sha"], built_at=bi["built_at"],
        ),
        models=ProvenanceModels(
            gatekeeper=gatekeeper_model,
            extractor=extractor_model,
            gatekeeper_prompt_version=gatekeeper_prompt_version,
            gatekeeper_prompt_hash=gatekeeper_prompt_hash,
            extractor_prompt_version=extractor_prompt_version,
            extractor_prompt_hash=extractor_prompt_hash,
            gatekeeper_schema_hash=gatekeeper_schema_hash,
            extractor_schema_hash=extractor_schema_hash,
        ),
        method=method,
        chain=chain or [],
        max_articles=max_articles,
    )
