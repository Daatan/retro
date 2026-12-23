"""retro#1118 — the live and batch lanes run one guard chain, with explicit exclusions.

The deterministic ``enforce_*``/``audit_*``/``flag_*`` guards in ``tm.extractor`` used to be
hand-copied into ``forecast_api.forecaster._process_article`` (live ``/forecast``) and
``tm.runner.run_article`` (batch). The copies drifted: retro#553 (a guard live on one lane only)
and PR#610, which wired ``audit_fact_signal_sign_mismatch`` into the batch lane only, though it
was sized on live rows. Both lanes now call ``tm.guards.apply_guard_chain``.

These tests spy on every guard through the REAL lane entry points and pin, per lane, which guards
run, in which order, and with which arguments. Each spy binds its call to the real function's
signature with defaults applied, so ``f(p, d)`` and ``f(p, d, None)`` record the same call.
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

import tm.extractor as tm_extractor
from forecast_api import forecaster
from forecast_api.config import settings as api_settings
from tm import guards
from tm import runner as tm_runner
from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction
from tm.web_search import SearchResult

_GUARD_RE = re.compile(r"^(enforce|audit|flag)_[a-z0-9_]+$")


def _extractor_guards() -> set[str]:
    """Every public guard function defined in tm.extractor."""
    return {
        name for name, obj in vars(tm_extractor).items()
        if _GUARD_RE.match(name) and inspect.isfunction(obj) and obj.__module__ == tm_extractor.__name__
    }


def _install_spies(monkeypatch, calls: list[tuple[str, dict[str, Any]]]) -> None:
    """Replace every chain guard with a pass-through recorder.

    Patched on tm.extractor (where tm.guards resolves them at call time) and, with
    raising=False, on both lane modules too, so the same test also runs against a lane that
    still imports a guard by name.
    """
    for name in sorted(_extractor_guards() - set(guards.ARTICLE_LEVEL_GUARDS)):
        sig = inspect.signature(getattr(tm_extractor, name))

        def spy(*args, _name=name, _sig=sig, **kwargs):
            bound = _sig.bind(*args, **kwargs)
            bound.apply_defaults()
            params = dict(bound.arguments)
            preds = params.pop("predictions")
            calls.append((_name, params))
            return preds

        monkeypatch.setattr(tm_extractor, name, spy)
        for mod in (tm_runner, forecaster):
            monkeypatch.setattr(mod, name, spy, raising=False)


def _pred() -> PredictionExtraction:
    return PredictionExtraction(quote="q", claim="c", stance=0.5, certainty=0.6)


# ── the lanes, driven through their real entry points ──────────────────────

BATCH_ARTICLE = tm_runner.ArticleInput(
    text="batch article text",
    source_id="src1",
    source_name="Source One",
    article_date="2026-08-01",
    event_id="E1",
    event_name="Event happens",
    event_description="Will the event happen?",
    article_url="https://example.com/news/batch-story",
)


async def _run_batch(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    _install_spies(monkeypatch, calls)
    gate = GatekeeperOutput(is_prediction=True, reason="looks predictive")
    monkeypatch.setattr(tm_runner, "check_is_prediction", AsyncMock(return_value=(gate, {})))
    monkeypatch.setattr(tm_runner, "extract_predictions",
                        AsyncMock(return_value=(ExtractionOutput(predictions=[_pred()]), {})))
    monkeypatch.setattr(tm_runner, "update_cell", Mock())
    result = await tm_runner.run_article(BATCH_ARTICLE)
    assert result.error is None and result.extraction is not None
    return calls


LIVE_QUESTION = "Will the coalition pass the budget by December 31, 2026?"
LIVE_CRITERIA = "Resolves YES if the Knesset passes the 2027 budget on or before 2026-12-31."
LIVE_URL = "https://example.com/politics/budget-story"
LIVE_TEXT = "The coalition said it would bring the budget to a final vote next week. " * 4
LIVE_KW = dict(
    claim_deadline="2026-12-31",
    claim_created_at="2026-11-01T09:00:00+00:00",
    claim_direction="by",
    claim_archetype="scheduled",
    resolution_criteria=LIVE_CRITERIA,
    prediction_id="pid-1118",
)


async def _run_live(monkeypatch, **overrides) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    _install_spies(monkeypatch, calls)
    for flag in ("jev_gate_enabled", "jev_shadow_enabled", "jev_class_enabled",
                 "jev_gate_ab_enabled", "extraction_memo_enabled"):
        monkeypatch.setattr(api_settings, flag, False)
    monkeypatch.setattr(api_settings, "extractor_shadow_model", "")
    monkeypatch.setattr(api_settings, "gatekeeper_shadow_model", "")
    monkeypatch.setattr(forecaster, "check_is_prediction", AsyncMock(return_value=(
        GatekeeperOutput(is_prediction=True, reason="judged", relevance_score=0.9), {})))
    monkeypatch.setattr(forecaster, "extract_predictions", AsyncMock(return_value=(
        SimpleNamespace(
            predictions=[_pred()], author_lean=None, author_lean_certainty=None,
            consensus_view=None, claim_actor=None, claim_predicate=None, claim_scope=None,
            article_card=None,
        ), {})))
    monkeypatch.setattr(forecaster, "_fetch_article_text", Mock(return_value=LIVE_TEXT))
    sr = SearchResult(title="Budget vote next week", url=LIVE_URL, snippet="The coalition said",
                      source="example.com", published_date="2026-11-20")
    kw = {**LIVE_KW, **overrides}
    out = await forecaster._process_article(
        sr, LIVE_QUESTION, max_article_chars=4000, timings=[], article_debugs=[], **kw,
    )
    assert out is not None, "the article must reach the end of _process_article"
    return calls


# ── expected chains: the current behaviour of each lane, pinned ────────────

def _expected_batch() -> list[tuple[str, dict[str, Any]]]:
    a = BATCH_ARTICLE
    return [
        ("flag_claim_stance_sign_conflicts", {}),
        ("enforce_relative_date_resolution", {"article_date": a.article_date}),
        ("enforce_betting_price", {}),
        ("enforce_settlement_event_date", {"article_date": a.article_date, "claim_created_at": None}),
        ("enforce_quantity_observed_date", {"article_date": a.article_date}),
        ("enforce_precursor_cap", {}),
        ("enforce_anchor_provenance", {}),
        ("enforce_interested_party_stance_cap", {}),
        ("enforce_interested_party_certainty", {}),
        ("enforce_decider_intent_stance_cap", {}),
        ("enforce_winner_entity_consistency", {"question": a.event_name}),
        ("enforce_settlement_fact_signal_agreement", {}),
        ("enforce_teaser_settlement", {"text": a.text}),
        ("audit_fact_signal_sign_mismatch", {}),
        ("audit_named_entity_dyad_mismatch", {"question": a.event_name}),
        ("audit_quote_provenance_mismatch",
         {"event_name": a.event_name, "event_description": a.event_description}),
        ("audit_settled_on_opinion_content", {"url": a.article_url}),
        ("audit_pushed_title_fragment", {"url": a.article_url, "text": a.text}),
    ]


def _expected_live(article_date: str, text: str, *, criteria: str = LIVE_CRITERIA):
    k = LIVE_KW
    return [
        ("flag_claim_stance_sign_conflicts", {}),
        ("enforce_relative_date_resolution", {"article_date": article_date}),
        ("enforce_betting_price", {}),
        ("enforce_deadline_arithmetic",
         {"claim_deadline": k["claim_deadline"], "claim_direction": k["claim_direction"]}),
        ("enforce_settlement_event_date",
         {"article_date": article_date, "claim_created_at": k["claim_created_at"]}),
        ("enforce_quantity_observed_date", {"article_date": article_date}),
        ("enforce_precursor_cap", {}),
        ("enforce_anchor_provenance", {}),
        ("enforce_interested_party_stance_cap", {}),
        ("enforce_interested_party_certainty", {}),
        ("enforce_decider_intent_stance_cap", {}),
        ("enforce_winner_entity_consistency", {"question": LIVE_QUESTION}),
        ("enforce_settlement_fact_signal_agreement", {}),
        ("enforce_teaser_settlement", {"text": text}),
        # retro#1118: the one behaviour change. Log-only; was batch-only since PR#610.
        ("audit_fact_signal_sign_mismatch", {}),
        ("audit_named_entity_dyad_mismatch", {"question": LIVE_QUESTION}),
        ("audit_quote_provenance_mismatch",
         {"event_name": LIVE_QUESTION, "event_description": criteria}),
        ("audit_settled_on_opinion_content", {"url": LIVE_URL}),
        ("audit_scheduled_deadline_unconfirmed",
         {"article_date": article_date, "claim_deadline": k["claim_deadline"],
          "claim_archetype": k["claim_archetype"], "today": None}),
        ("audit_pushed_title_fragment", {"url": LIVE_URL, "text": text}),
    ]


async def test_batch_lane_runs_the_pinned_chain(monkeypatch):
    assert await _run_batch(monkeypatch) == _expected_batch()


async def test_live_lane_runs_the_pinned_chain(monkeypatch):
    calls = await _run_live(monkeypatch)
    # article_date and the article text are derived inside _process_article; read them off the
    # first call that receives each and check every later call agrees.
    article_date = dict(calls)["enforce_relative_date_resolution"]["article_date"]
    text = dict(calls)["audit_pushed_title_fragment"]["text"]
    assert article_date and article_date.startswith("2026-11-20")
    assert LIVE_TEXT.strip()[:40] in text
    assert calls == _expected_live(article_date, text)


async def test_live_quote_provenance_falls_back_to_the_question(monkeypatch):
    """No resolution_criteria: the third argument is the question itself, as before."""
    calls = await _run_live(monkeypatch, resolution_criteria=None)
    assert dict(calls)["audit_quote_provenance_mismatch"] == {
        "event_name": LIVE_QUESTION, "event_description": LIVE_QUESTION,
    }


async def test_lanes_differ_only_by_the_declared_exclusions(monkeypatch):
    batch = [name for name, _ in await _run_batch(monkeypatch)]
    monkeypatch.undo()
    live = [name for name, _ in await _run_live(monkeypatch)]
    assert set(live) - set(batch) == set(guards.LANE_EXCLUSIONS[guards.Lane.BATCH])
    assert set(batch) - set(live) == set(guards.LANE_EXCLUSIONS[guards.Lane.LIVE])
    # Same relative order for everything both lanes run.
    assert [n for n in live if n in batch] == batch


async def test_live_lane_now_logs_fact_signal_sign_mismatch(monkeypatch, caplog):
    """The behaviour change, end to end with the real guards: a strong-stance claim whose
    fact_signal points the other way logs `event=fact_signal_sign_mismatch` on /forecast too.
    Log-only: the claim comes out of the chain with stance and fact_signal unchanged."""
    for flag in ("jev_gate_enabled", "jev_shadow_enabled", "jev_class_enabled",
                 "jev_gate_ab_enabled", "extraction_memo_enabled"):
        monkeypatch.setattr(api_settings, flag, False)
    monkeypatch.setattr(api_settings, "extractor_shadow_model", "")
    monkeypatch.setattr(api_settings, "gatekeeper_shadow_model", "")
    pred = PredictionExtraction(quote="q", claim="the vote failed", stance=0.9, certainty=0.9,
                                fact_signal=-0.8, verified=True)
    monkeypatch.setattr(forecaster, "check_is_prediction", AsyncMock(return_value=(
        GatekeeperOutput(is_prediction=True, reason="judged", relevance_score=0.9), {})))
    monkeypatch.setattr(forecaster, "extract_predictions", AsyncMock(return_value=(
        SimpleNamespace(
            predictions=[pred], author_lean=None, author_lean_certainty=None,
            consensus_view=None, claim_actor=None, claim_predicate=None, claim_scope=None,
            article_card=None,
        ), {})))
    monkeypatch.setattr(forecaster, "_fetch_article_text", Mock(return_value=LIVE_TEXT))
    sr = SearchResult(title="Budget vote next week", url=LIVE_URL, snippet="The coalition said",
                      source="example.com", published_date="2026-11-20")
    with caplog.at_level("WARNING", logger=tm_extractor.logger.name):
        out = await forecaster._process_article(
            sr, LIVE_QUESTION, max_article_chars=4000, timings=[], article_debugs=[],
            prediction_id="pid-1118",
        )
    assert out is not None
    assert "event=fact_signal_sign_mismatch" in caplog.text
    assert pred.stance == 0.9 and pred.fact_signal == -0.8


# ── the registry itself ────────────────────────────────────────────────────

def test_every_extractor_guard_is_in_the_chain_or_declared_article_level():
    """A new enforce_/audit_/flag_ in tm.extractor must be placed in GUARD_CHAIN (and then runs
    on both lanes unless excluded) or listed in ARTICLE_LEVEL_GUARDS. This is the check that
    would have caught PR#610."""
    chain = [step.name for step in guards.GUARD_CHAIN]
    assert len(chain) == len(set(chain))
    assert set(chain) | set(guards.ARTICLE_LEVEL_GUARDS) == _extractor_guards()
    assert not set(chain) & set(guards.ARTICLE_LEVEL_GUARDS)


def test_exclusions_name_real_chain_steps_and_say_why():
    chain = {step.name for step in guards.GUARD_CHAIN}
    for lane in guards.Lane:
        for name, why in guards.LANE_EXCLUSIONS[lane].items():
            assert name in chain, f"{lane.value} excludes unknown guard {name}"
            assert why.strip(), f"{lane.value} excludes {name} without a reason"


@pytest.mark.parametrize("path", [
    Path(forecaster.__file__),
    Path(tm_runner.__file__),
])
def test_lanes_do_not_call_chain_guards_directly(path):
    """The chain is reached only through apply_guard_chain — no hand-copied calls left over."""
    src = path.read_text(encoding="utf-8")
    assert "apply_guard_chain(" in src
    for step in guards.GUARD_CHAIN:
        assert not re.search(rf"\b{step.name}\(", src), f"{path.name} calls {step.name} directly"
