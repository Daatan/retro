"""Which Oracul build the batch lane is running (retro#744).

Vault extraction JSONs record ``prompt_version`` and the two model ids, but
until now not the *code* that produced them. The API tree stamps this on every
response (``forecast_api._build``); the batch tree is a separate checkout that
self-commits (docs/ORACLE_DEPLOY.md), so it resolves its own identity here,
from its own repo root, once per process.

Composed the same way as ``/version``: ``"{base}+build.{n}"`` where base is
the ``forecast-api`` package version (single-sourced from ``api/pyproject.toml``)
and n is :func:`build_number`. Never raises — ``"unknown"`` / ``None`` on any
failure, because a stamp must not be able to stop an extraction.

The build number is HEAD's committer time, UTC, as the integer YYYYMMDDHHMMSS
(retro#1116). It was ``git rev-list --count HEAD``, and ~99% of those commits are
the batch loop's ``atlas:`` data commits, so moving or rewriting them (retro#889)
would have sent it backwards. Committer time along ``main`` has never gone
backwards (0 of 86,047 first-parent commits on 2026-11-29), it costs one ``git
show``, and its values (14 digits) sit above every commit-count build ever
written (< 87,000), so old and new numbers never collide. This module is the
one definition: ``forecast_api._build`` (the ``/version`` git fallback) calls
:func:`build_from_commit_time`, and ``infra/deploy_oracle.sh`` mirrors it in
bash (``test_build_info.py`` pins the two together).

NOT a skip key: ``_negative_marker_is_current`` and the runner's cache key
compare ``prompt_version`` + models only. A redeploy must not re-extract.
"""
from __future__ import annotations

import re
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[3]  # tm -> src -> pipeline -> repo
_API_PYPROJECT = _REPO_ROOT / "api" / "pyproject.toml"

# HEAD's committer time as a Unix timestamp; mirrored in infra/deploy_oracle.sh.
BUILD_GIT_ARGS = ("show", "-s", "--format=%ct", "HEAD")
# Rendered in UTC, so the commit's own timezone offset never changes the number.
BUILD_TIME_FORMAT = "%Y%m%d%H%M%S"


def _git(*args: str) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", *args], cwd=_REPO_ROOT, capture_output=True, text=True, timeout=2, check=True,
        ).stdout.strip()
        return out or None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _base_version() -> str:
    try:
        return _pkg_version("forecast-api")
    except PackageNotFoundError:
        pass
    try:
        m = re.search(r'^version\s*=\s*"([^"]+)"', _API_PYPROJECT.read_text(), re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "unknown"


@lru_cache(maxsize=1)
def git_sha() -> Optional[str]:
    """Full HEAD sha of the tree this process runs from, or None."""
    return _git("rev-parse", "HEAD")


def build_from_commit_time(committer_time: Optional[str]) -> Optional[int]:
    """The build number for a commit whose ``%ct`` (Unix seconds) is given:
    its UTC time as the integer YYYYMMDDHHMMSS. ``None`` for anything else."""
    if not committer_time or not committer_time.strip().isdigit():
        return None
    when = datetime.fromtimestamp(int(committer_time), tz=timezone.utc)
    return int(when.strftime(BUILD_TIME_FORMAT))


def build_number() -> Optional[int]:
    """HEAD's build number (see the module docstring), or None without git."""
    return build_from_commit_time(_git(*BUILD_GIT_ARGS))


@lru_cache(maxsize=1)
def oracle_version() -> str:
    """``"{base}+build.{n}"`` like ``/version``; ``"{base}"`` alone when the
    build number is unavailable; ``"unknown"`` when nothing resolves."""
    base = _base_version()
    n = build_number()
    if n is not None:
        return f"{base}+build.{n}"
    return base
