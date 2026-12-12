"""Daatan/platform#69: the judge's move from Bedrock to Vertex AI keeps every cached decision.

The settlement verdict store, the subject card store and the event decomposition store hash the
model id into their keys. ``cache_model_id`` maps the Vertex id of Claude Haiku 4.5 to the Bedrock
id those entries were stored under, so installing vertex-claude-judge.conf does not re-decide
cached verdicts against daatan's one-way `settled` latch (retro#532).
"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from forecast_api.cache_model_id import CACHE_MODEL_ALIASES, cache_model_id
from forecast_api.config import ApiSettings
from forecast_api.effective_config import parse_dropins
from forecast_api.event_decomposition_store import decomposition_key
from forecast_api.settlement_verdict_store import get_verdict, put_verdict, verdict_key
from forecast_api.subject_card_store import subject_card_key

BEDROCK_HAIKU_45 = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
VERTEX_HAIKU_45 = "vertex_ai/claude-haiku-4-5@20251001"
JUDGE_DROPIN = Path(__file__).resolve().parents[2] / "infra" / "oracle-api.service.d" / "vertex-claude-judge.conf"


def _keys(model: str) -> tuple[str, str, str]:
    return (
        verdict_key("prompt", model=model, samples=3, config_fingerprint="fp"),
        subject_card_key("Will X happen?", "criteria", model=model),
        decomposition_key("Will X happen?", "criteria", model=model),
    )


def test_the_judge_on_vertex_hits_the_bedrock_judges_entries():
    assert _keys(VERTEX_HAIKU_45) == _keys(BEDROCK_HAIKU_45)


def test_a_different_model_still_re_decides():
    """The alias is for the same model under another provider's id, never for a model change."""
    for other in ("bedrock/us.anthropic.claude-haiku-5-5", "vertex_ai/claude-haiku-5-5@default",
                  "bedrock/amazon.nova-lite-v1:0"):
        assert all(a != b for a, b in zip(_keys(other), _keys(BEDROCK_HAIKU_45))), other


def test_existing_bedrock_keys_are_unchanged():
    """The alias target passes through as-is, so the 2026-08..11 entries on the box still hit."""
    legacy = hashlib.sha256("\x1f".join((BEDROCK_HAIKU_45, "3", "fp", "prompt")).encode("utf-8")).hexdigest()
    assert verdict_key("prompt", model=BEDROCK_HAIKU_45, samples=3, config_fingerprint="fp") == legacy


def test_alias_targets_are_final():
    """No chains: a target is never itself aliased, and nothing maps to itself."""
    for src, dst in CACHE_MODEL_ALIASES.items():
        assert src != dst
        assert cache_model_id(dst) == dst


def test_alias_matches_the_judge_dropin_and_the_judge_default(tmp_path, monkeypatch):
    """If either id drifts (a new Vertex version in the drop-in, a new judge_model default), the
    alias silently stops matching and every verdict is re-rolled. Fail here instead. Since
    retro#1102 step 5 the default is the Vertex id too, and still keys as the Bedrock id the
    entries were stored under."""
    d = tmp_path / "oracle-api.service.d"
    d.mkdir()
    shutil.copy(JUDGE_DROPIN, d / JUDGE_DROPIN.name)
    env, unreadable = parse_dropins(d)
    assert unreadable == []
    assert env["JUDGE_MODEL"][0] == VERTEX_HAIKU_45
    monkeypatch.delenv("JUDGE_MODEL", raising=False)
    default = ApiSettings(_env_file=None).judge_model
    assert default == VERTEX_HAIKU_45
    assert cache_model_id(default) == BEDROCK_HAIKU_45
    assert cache_model_id(VERTEX_HAIKU_45) == BEDROCK_HAIKU_45


@pytest.mark.asyncio
async def test_a_bedrock_verdict_is_read_by_the_vertex_judge_and_new_entries_keep_the_real_model(tmp_path):
    store = tmp_path / "settlement_verdict_cache"
    old_key = verdict_key("prompt", model=BEDROCK_HAIKU_45, samples=3, config_fingerprint="fp")
    await put_verdict(store, old_key, settles=False, reason="veto", model=BEDROCK_HAIKU_45, agree=3, samples=3)

    new_key = verdict_key("prompt", model=VERTEX_HAIKU_45, samples=3, config_fingerprint="fp")
    cached = await get_verdict(store, new_key)
    assert cached is not None and cached["settles"] is False

    other_key = verdict_key("prompt 2", model=VERTEX_HAIKU_45, samples=3, config_fingerprint="fp")
    await put_verdict(store, other_key, settles=True, reason="ok", model=VERTEX_HAIKU_45, agree=3, samples=3)
    assert (await get_verdict(store, other_key))["model"] == VERTEX_HAIKU_45
