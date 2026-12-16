"""retro#1120 — what /forecast (live) and /pool/aggregate (recompute) hand to ``aggregate_pool``.

A published number is reproducible only if a recompute over the stored pool calls
``aggregate_pool`` with the arguments the live run called it with. Both paths build those ~33
keyword arguments, so this suite spies on ``forecaster.aggregate_pool`` (calling through to the
real function) and pins the call three ways:

1. **Snapshot** (``fixtures/pool_kwargs/<scenario>.json``): every argument of the first call on
   each path, under a settings profile where each pool setting holds a distinct non-default
   value, since two settings sharing a default (``0.0``, ``False``) could be swapped or dropped
   unseen. Written only by ``UPDATE_GOLDENS=1``, like the model-request goldens. A refactor that
   claims no behaviour change must not touch these files.
2. **Cross-path**: the live run's ``sources``, replayed as recompute rows, must reach
   ``aggregate_pool`` with the same arguments, except the differences in ``_expected_differences``
   (current behaviour, kept on purpose).
3. **Side effect**: building ``cluster_ids`` logs ``event=evidence_clusters``, so each request
   must log exactly one such line on each path.

The clock is frozen: the two ``ref_date`` lines in forecaster.py are the only wall-clock inputs to
the per-row weight arrays.
"""

from __future__ import annotations

import copy
import difflib
import inspect
import itertools
import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from forecast_api import aggregation, forecaster
from forecast_api.config import settings as api_settings
from forecast_api.models import ArticleInput, ForecastRequest, PoolAggregateRequest, PoolSourceInput
from forecast_api.settlement_verifier import Verdict
from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction

SNAPSHOT_DIR = Path(__file__).parent / "fixtures" / "pool_kwargs"
UPDATE = os.environ.get("UPDATE_GOLDENS") == "1"

_REAL_AGGREGATE_POOL = aggregation.aggregate_pool
_SIG = inspect.signature(_REAL_AGGREGATE_POOL)
_POSITIONAL = ("stances", "weights", "relevances", "settled_flags")
_KEYWORD_ONLY = frozenset(n for n, p in _SIG.parameters.items() if p.kind is p.KEYWORD_ONLY)
_PER_ROW = ("settlement_event_dates", "published_dates", "cluster_ids", "event_key_ids",
            "valve_weights", "age_adjusted_weights", "source_ids")
_STRATA = "<forecaster._SOURCE_STRATA>"
_MISSING = "<not passed>"

_FROZEN_NOW = datetime(2026, 8, 1, 12, 0, 0)
_AS_OF = "2026-08-01"  # the frozen date, so recency matches the recompute's wall clock
_SEQ = itertools.count()

# Every setting the pool-kwargs blocks read, each at a distinct non-default value.
_SENTINEL_SETTINGS: dict[str, Any] = {
    "relevance_weight_floor": 0.031,
    "decisiveness_floor": 0.437,
    "thin_evidence_ci_inflation": 0.523,
    "defer_on_thin_evidence": True,
    "settlement_min_sources": 3,
    "settlement_stance": 0.91,
    "logit_clamp": 0.017,
    "pool_dispersion_floor": 0.061,
    "hazard_shadow_half_life_fraction": 0.37,
    "settlement_revalidate": False,
    "settlement_post_deadline_grace_days": 9,
    "settlement_event_agreement_days": 5,
    "settlement_quality_floor": 0.13,
    "cluster_downweight_exponent": 0.29,
    "event_key_dependence_collapse": False,
    "max_source_share": 0.83,
    "harmonic_source_discount": True,
    "min_stratum_share": 0.07,
    "source_lineage_stratum_balance": True,
    "evidence_window_lookback_days": 45,
}
_SENTINEL_HAZARD_RATE = 0.137


# ── fixtures: articles, claims, scenarios ────────────────────────────────────

def _claim(text: str, quote: str, *, stance: float, strength: float = 0.8,
           evidence_class: str = "reporting", settled: Optional[bool] = None,
           event_date: Optional[str] = None, actors: Optional[str] = None,
           target: Optional[str] = None, antecedent: Optional[str] = None) -> PredictionExtraction:
    return PredictionExtraction(
        quote=quote, claim=text, stance=stance, certainty=strength,
        evidence_class=evidence_class, settled=settled, event_date=event_date,
        event_actors=actors, event_target=target,
        is_conditional=True if antecedent else None,
        antecedent_text_en=antecedent, antecedent_polarity=True if antecedent else None,
    )


@dataclass
class _Article:
    host: str
    published: str
    claims: list[PredictionExtraction]
    relevance: float = 0.8
    credibility: float = 1.0


@dataclass
class _Scenario:
    name: str
    articles: list[_Article]
    claim: dict[str, Any] = field(default_factory=dict)  # claim_* fields, both requests
    as_of: Optional[str] = None  # live only: the recompute side of as_of is tested in test_as_of.py
    antecedent: Optional[str] = None
    veto: bool = False  # settlement verifier on + enforcing + vetoing, so the gate re-runs the pool


_SHARED_QUOTE = ("The interior ministry confirmed on Thursday that the border crossing at the northern "
                 "checkpoint will reopen to commercial freight traffic next week after repairs")

SCENARIOS = [
    _Scenario("ordinary", [
        _Article("alpha.example.test", "2026-07-20", [
            _claim("Talks are expected to resume before the deadline.",
                   "Negotiators said they expect to meet again within weeks.", stance=0.6),
        ], relevance=0.8, credibility=1.25),
        _Article("bravo.example.test", "2026-07-27", [
            _claim("A columnist doubts any agreement this year.",
                   "Nothing about this process suggests a deal is close.", stance=-0.3,
                   evidence_class="opinion"),
        ], relevance=0.5, credibility=0.75),
        _Article("charlie.example.test", "2026-07-31", [
            _claim("The minister announced a second round of talks.",
                   "The minister told parliament a second round is scheduled.", stance=0.45,
                   evidence_class="reported_fact", actors="minister", target="talks"),
        ], relevance=1.0),
    ]),
    _Scenario("claim_window", [
        _Article("delta.example.test", "2026-07-12", [
            _claim("Officials expect the vote to pass.",
                   "Party whips say they have the numbers for the vote.", stance=0.5),
        ]),
        _Article("echo.example.test", "2026-07-30", [
            _claim("The vote has been postponed again.",
                   "The speaker postponed the vote until after the recess.", stance=-0.4,
                   evidence_class="reported_fact", event_date="2026-07-29"),
        ], credibility=1.5),
    ], claim={"claim_direction": "arrival", "claim_deadline": "2026-12-31",
              "claim_created_at": "2026-07-01", "claim_archetype": "threshold"}, as_of=_AS_OF),
    _Scenario("echo", [
        _Article("foxtrot.example.test", "2026-07-29", [
            _claim("Lorries return soon, officials say.", _SHARED_QUOTE, stance=0.7,
                   evidence_class="reported_fact", actors="interior ministry", target="border crossing",
                   event_date="2026-07-30"),
        ]),
        _Article("golf.example.test", "2026-07-30", [
            _claim("Haulage resumes shortly according to government.", _SHARED_QUOTE,
                   stance=0.65, evidence_class="reported_fact", actors="interior ministry",
                   target="border crossing", event_date="2026-07-30"),
        ], credibility=0.5),
        _Article("hotel.example.test", "2026-07-25", [
            _claim("Hauliers fear further delays at the crossing.",
                   "Trucking associations warned that the queue could last for months.", stance=-0.2),
        ]),
    ]),
    _Scenario("single", [
        _Article("india.example.test", "2026-07-31", [
            _claim("The central bank is expected to cut rates.",
                   "Markets price a cut at the next meeting.", stance=0.4,
                   evidence_class="cited_probability"),
        ], credibility=1.5),  # clears the sentinel decisiveness floor, so live returns its source
    ]),
    _Scenario("settled", [
        # Three distinct settling votes (distinct text, so neither dedupe nor the cluster
        # count merges them) to reach the sentinel settlement_min_sources of 3.
        _Article(host, "2026-07-30", [
            _claim(text, quote, stance=1.0, strength=0.95, evidence_class="reported_fact",
                   settled=True, event_date="2026-07-29"),
        ]) for host, text, quote in (
            ("oscar.example.test", "The treaty was signed in Geneva on Tuesday.",
             "Delegates from both governments signed the accord at a ceremony in Geneva."),
            ("papa.example.test", "Both leaders put their names to the agreement.",
             "The two presidents formally concluded the pact, officials confirmed late that day."),
            ("quebec.example.test", "The accord is now formally in force.",
             "Foreign ministry spokespeople said the deal had been executed and deposited."),
        )
    ] + [
        _Article("juliet.example.test", "2026-07-28", [
            _claim("Ratification may still take months.",
                   "Parliament has not scheduled a ratification debate.", stance=-0.2),
        ]),
    ], claim={"claim_direction": "arrival", "claim_deadline": "2026-12-31",
              "claim_created_at": "2026-07-01", "claim_archetype": "scheduled"}, veto=True),
    _Scenario("antecedent", [
        _Article("kilo.example.test", "2026-07-26", [
            _claim("If the ceasefire holds, aid convoys will resume.",
                   "Convoys resume only once the ceasefire has held for a week.", stance=0.5,
                   antecedent="the ceasefire holds"),
        ]),
        _Article("lima.example.test", "2026-07-27", [
            _claim("If the port is blockaded, aid convoys will stop.",
                   "A blockade of the port would halt all convoy traffic.", stance=-0.6,
                   antecedent="the port is blockaded"),
        ]),
        _Article("mike.example.test", "2026-07-28", [
            _claim("Aid agencies are preparing convoys.",
                   "Agencies loaded the first trucks this morning.", stance=0.3),
        ]),
    ], antecedent="the ceasefire holds"),
]


def _body(a: _Article) -> str:
    return (f"Fixture article body for {a.host}, retro#1120 pool-kwargs suite. The gatekeeper and "
            "extractor are stubbed, so no model reads this text; it only clears the non-empty "
            "checks. ") * 3


def _article_input(a: _Article) -> ArticleInput:
    return ArticleInput(
        url=f"https://{a.host}/story", title=f"Distinct headline from {a.host}",
        snippet="A snippet long enough to clear the twenty-char fallback guard.",
        source=a.host, published_date=a.published, text=_body(a),
    )


def _pool_row(s) -> PoolSourceInput:
    """A live ``SourceSignal`` as a recompute row: every field the two models share, plus
    ``outlet`` from ``source_name`` (an assumption of this suite about how a caller persists
    the pool; daatan's evidence-pool store is the real one)."""
    dumped = s.model_dump()
    row = {k: v for k, v in dumped.items() if k in PoolSourceInput.model_fields}
    row["outlet"] = s.source_name
    row["settled"] = bool(s.settled)
    return PoolSourceInput(**row)


# ── harness ──────────────────────────────────────────────────────────────────

class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _FROZEN_NOW if tz is None else _FROZEN_NOW.replace(tzinfo=tz)


class _Spy:
    """Records every ``aggregate_pool`` call (deep-copied), then calls the real function."""

    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []

    def __call__(self, *args, **kwargs):
        _SIG.bind(*args, **kwargs)
        assert len(args) == len(_POSITIONAL), "both paths pass the four row arrays positionally"
        self.calls.append(SimpleNamespace(
            args={n: copy.deepcopy(v) for n, v in zip(_POSITIONAL, args)},
            kwargs={k: (_STRATA if v is forecaster._SOURCE_STRATA else copy.deepcopy(v))
                    for k, v in kwargs.items()},
        ))
        return _REAL_AGGREGATE_POOL(*args, **kwargs)

    def take(self) -> list[SimpleNamespace]:
        calls, self.calls = self.calls, []
        return calls


def _install(monkeypatch, profile: str, scenario: _Scenario) -> _Spy:
    by_body = {_body(a): a for a in scenario.articles}

    async def fake_gate(*, article_text, **kwargs):
        rel = by_body[article_text].relevance
        return GatekeeperOutput(is_prediction=True, reason="fixture gate", relevance_score=rel), {}

    async def fake_extract(*, article_text, **kwargs):
        return ExtractionOutput(predictions=list(by_body[article_text].claims)), {}

    credibility = {a.host: a.credibility for a in scenario.articles}
    monkeypatch.setattr(forecaster, "check_is_prediction", fake_gate)
    monkeypatch.setattr(forecaster, "extract_predictions", fake_extract)
    monkeypatch.setattr(forecaster, "get_credibility_weight", lambda sid: credibility.get(sid, 1.0))
    monkeypatch.setattr(forecaster, "datetime", _FrozenDatetime)

    if scenario.veto:
        async def fake_verify(question, votes, **kwargs):
            return Verdict(settles=False, reason="fixture veto")
        monkeypatch.setattr(forecaster, "verify_settlement", fake_verify)
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_verifier_enforce", True)

    if profile == "sentinel":
        for key, value in _SENTINEL_SETTINGS.items():
            monkeypatch.setattr(api_settings, key, value)
        monkeypatch.setattr(api_settings, "hazard_shadow_enabled", True)
        monkeypatch.setattr(forecaster, "archetype_base_rate",
                            lambda *a, **k: (_SENTINEL_HAZARD_RATE, 40))

    spy = _Spy()
    monkeypatch.setattr(forecaster, "aggregate_pool", spy)
    return spy


def _cluster_lines(caplog) -> int:
    n = sum(1 for r in caplog.records
            if r.name == forecaster.logger.name and r.getMessage().startswith("event=evidence_clusters "))
    caplog.clear()
    return n


async def _live(scenario: _Scenario, *, antecedent: Optional[str]):
    return await forecaster.run_forecast(ForecastRequest(
        question=f"[1120-{scenario.name}-{next(_SEQ)}] Will the fixture event happen?",
        articles=[_article_input(a) for a in scenario.articles],
        as_of=scenario.as_of, antecedent_query=antecedent, **scenario.claim,
    ))


async def _run(monkeypatch, caplog, profile: str, scenario: _Scenario) -> SimpleNamespace:
    spy = _install(monkeypatch, profile, scenario)
    caplog.set_level("INFO", logger=forecaster.logger.name)
    caplog.clear()

    if scenario.antecedent:
        # Recompute rows come from an unfiltered live run, so the recompute's own antecedent
        # filter has the row the live mask drops.
        unfiltered = await _live(scenario, antecedent=None)
        rows = [_pool_row(s) for s in unfiltered.sources]
        spy.take()
        caplog.clear()
    live_resp = await _live(scenario, antecedent=scenario.antecedent)
    live, live_lines = spy.take(), _cluster_lines(caplog)
    if not scenario.antecedent:
        rows = [_pool_row(s) for s in live_resp.sources]

    pool_req = dict(sources=rows, antecedent_query=scenario.antecedent, **scenario.claim)
    pool_resp = await forecaster.run_pool_aggregate(PoolAggregateRequest(
        question=live_resp.question, **pool_req))
    pool, pool_lines = spy.take(), _cluster_lines(caplog)
    await forecaster.run_pool_aggregate(PoolAggregateRequest(question=None, **pool_req))
    pool_noq, pool_noq_lines = spy.take(), _cluster_lines(caplog)
    return SimpleNamespace(live=live, pool=pool, pool_noq=pool_noq, live_resp=live_resp,
                           pool_resp=pool_resp, lines=(live_lines, pool_lines, pool_noq_lines))


# ── comparison ───────────────────────────────────────────────────────────────

def _same(a: Any, b: Any) -> bool:
    """Exact, except floats compare at 1e-12 relative so a last-ulp libm difference can't flake."""
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-15)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return a == b


def _call_diff(a: SimpleNamespace, b: SimpleNamespace) -> dict[str, tuple[Any, Any]]:
    out: dict[str, tuple[Any, Any]] = {}
    for name in _POSITIONAL:
        if not _same(a.args[name], b.args[name]):
            out[name] = (a.args[name], b.args[name])
    for key in sorted(_KEYWORD_ONLY):
        av, bv = a.kwargs.get(key, _MISSING), b.kwargs.get(key, _MISSING)
        if not _same(av, bv):
            out[key] = (av, bv)
    return out


def _expected_differences(scenario: _Scenario) -> dict[str, tuple[Any, Any]]:
    """Live-vs-recompute differences that exist today and are kept on purpose.

    ``today``: live passes ``today=req.as_of`` (retro#1077); ``PoolAggregateRequest`` has no
    ``as_of``, and recompute does not pass ``today`` at all (``aggregate_pool``'s default
    ``None``, wall clock). On a live request without ``as_of`` the two are equivalent, but the
    live call still carries the key, so it shows up in a kwargs comparison either way.
    """
    return {"today": (scenario.as_of, _MISSING)}


def _encode(v: Any) -> Any:
    if isinstance(v, tuple):
        return {"tuple": [_encode(x) for x in v]}
    if isinstance(v, list):
        return [_encode(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _encode(x) for k, x in v.items()}
    return v


def _snapshot_payload(call: SimpleNamespace) -> dict[str, Any]:
    return {"args": _encode(call.args), "kwargs": _encode(call.kwargs)}


def _render(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _assert_snapshot(name: str, payload: dict[str, Any]) -> None:
    path = SNAPSHOT_DIR / f"{name}.json"
    text = _render(payload)
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    if not path.exists():
        pytest.fail(f"missing snapshot {path.name}; snapshots are written only with UPDATE_GOLDENS=1, "
                    "deliberately (see this module's docstring).", pytrace=False)
    expected_text = path.read_text(encoding="utf-8")
    if not _same(json.loads(expected_text), json.loads(text)):
        diff = "".join(difflib.unified_diff(
            expected_text.splitlines(keepends=True), text.splitlines(keepends=True),
            fromfile=f"snapshot {name}.json", tofile="captured now",
        ))
        pytest.fail(f"what {name!r} passes to aggregate_pool changed:\n{diff}\nIf that is the intent, "
                    "regenerate with UPDATE_GOLDENS=1 and explain the diff in the PR.", pytrace=False)


def _check_one_path(calls: list[SimpleNamespace], *, label: str, has_today: bool) -> None:
    assert calls, f"{label}: aggregate_pool was never called (forecast-cache hit or an early return?)"
    first = calls[0]
    expected_keys = set(_KEYWORD_ONLY) if has_today else set(_KEYWORD_ONLY) - {"today"}
    assert set(first.kwargs) == expected_keys, f"{label}: keyword set drifted"
    n = len(first.args["stances"])
    for name in _POSITIONAL:
        assert len(first.args[name]) == n, f"{label}: {name} misaligned"
    for key in _PER_ROW:
        if first.kwargs[key] is not None:
            assert len(first.kwargs[key]) == n, f"{label}: {key} misaligned with the rows"
    for later in calls[1:]:  # the settlement match gate's re-run
        assert _same(later.kwargs, first.kwargs), f"{label}: a re-run used different kwargs"


# ── tests ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("profile", ["defaults", "sentinel"])
@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.name for s in SCENARIOS])
async def test_live_and_recompute_hand_aggregate_pool_the_same_arguments(
    monkeypatch, caplog, profile, scenario,
):
    r = await _run(monkeypatch, caplog, profile, scenario)

    _check_one_path(r.live, label="live", has_today=True)
    _check_one_path(r.pool, label="recompute", has_today=False)
    _check_one_path(r.pool_noq, label="recompute without question", has_today=False)
    assert r.lines == (1, 1, 1), "one event=evidence_clusters line per request, on each path"

    # The recompute's `question` feeds only log lines and the match gate, never the arguments.
    assert _call_diff(r.pool[0], r.pool_noq[0]) == {}

    diff = _call_diff(r.live[0], r.pool[0])
    expected = _expected_differences(scenario)
    assert diff == expected, "live vs recompute: " + "; ".join(
        f"{k}: live={v[0]!r} recompute={v[1]!r}" for k, v in diff.items() if expected.get(k) != v)

    if scenario.veto:
        assert len(r.live) == 2 and len(r.pool) == 2, "the veto should make the match gate re-run"
        assert len(r.pool_noq) == 1, "no question, no match gate"
    if scenario.antecedent:
        assert len(r.live[0].args["stances"]) == len(scenario.articles) - 1


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.name for s in SCENARIOS])
async def test_snapshot_of_both_paths_under_distinct_settings(monkeypatch, caplog, scenario):
    r = await _run(monkeypatch, caplog, "sentinel", scenario)

    for label, call in (("live", r.live[0]), ("recompute", r.pool[0])):
        for key, value in _SENTINEL_SETTINGS.items():
            assert call.kwargs[key] == value, f"{label}: {key} does not carry its setting"
        assert call.kwargs["hazard_shadow_base_rate"] == _SENTINEL_HAZARD_RATE, label
        assert call.kwargs["source_strata_map"] == _STRATA, f"{label}: not the module's strata map"
        for key in ("claim_direction", "claim_deadline", "claim_created_at", "claim_archetype"):
            assert call.kwargs[key] == scenario.claim.get(key), f"{label}: {key}"
    assert r.live[0].kwargs["today"] == scenario.as_of

    _assert_snapshot(scenario.name, {
        "live": _snapshot_payload(r.live[0]),
        "recompute": _snapshot_payload(r.pool[0]),
    })


def _keyword_only_parameters() -> dict[str, inspect.Parameter]:
    from forecast_api.aggregation import aggregate_pool

    params = inspect.signature(aggregate_pool).parameters
    return {n: p for n, p in params.items() if p.kind is p.KEYWORD_ONLY}


def test_the_bridge_supplies_every_argument_of_aggregate_pool():
    """`aggregate_pool` has no defaults (retro#1219), and production reaches it through
    `**pool_kwargs_for_ids(...)`, a dict the type checker cannot see into. A parameter added
    to one side only would be a TypeError on a live request; this catches it here. `today`
    is the one optional argument: live `/forecast` leaves it out."""
    params = _keyword_only_parameters()
    assert {n for n, p in params.items() if p.default is not p.empty} == {"today"}

    per_call = dict(
        cluster_ids=None, event_key_ids=None, claim_direction=None, claim_deadline=None,
        claim_created_at=None, claim_archetype=None, settlement_event_dates=[],
        published_dates=[], valve_weights=[], age_adjusted_weights=[], source_ids=[],
    )
    with_today = forecaster.pool_kwargs_for_ids(today="2026-01-01", **per_call)
    without = forecaster.pool_kwargs_for_ids(today=forecaster.OMIT_TODAY, **per_call)
    assert set(with_today) == set(params)
    assert set(without) == set(params) - {"today"}


def test_bare_pool_names_every_optional_argument():
    """`tests/pool_call.BARE_POOL` (what a rule-by-rule test runs under) plus the eight
    arguments such a test always sets is the whole signature, so a new parameter cannot be
    left to an accident there either."""
    from .pool_call import BARE_POOL

    always_set = {
        "relevance_weight_floor", "decisiveness_floor", "thin_evidence_ci_inflation",
        "defer_on_thin_evidence", "settlement_min_sources", "settlement_stance",
        "logit_clamp", "pool_dispersion_floor",
    }
    assert set(BARE_POOL) | always_set | {"today"} == set(_keyword_only_parameters())
    assert not set(BARE_POOL) & always_set
