"""Golden snapshots of every outgoing LLM request, per role (retro#1102, PR 0 of platform#60).

The model-registry refactor (platform#60) moves model ids and call parameters out of the call
sites into one registry. That refactor must change nothing on the wire. These goldens were
captured from the code as it stood before the refactor, and they are the proof that it did not.

**What is captured.** Each covered role is driven through the code line that picks its model. The
test never re-implements a fallback chain such as ``settings.x_model or settings.judge_model``,
because that line is exactly what the refactor moves. Capture happens at the lowest point where
kwargs leave our code:

* the structured path: ``tm.llm.client.chat.completions.create_with_completion``, i.e. the
  instructor client. ``instructor_mode`` is recorded next to the kwargs.
* the text path: ``litellm.acompletion``.
* Jev: the httpx request, through ``httpx.MockTransport``.

**Every kwarg is recorded, not an allowlist**, so a kwarg the refactor adds or drops shows up
as a diff. Three things are normalised:

* ``messages``: roles, content block types and ``cache_control`` only. Prompt text is pinned
  elsewhere (``pipeline/tests/test_rendered_schema.py`` and the prompt-version locks), and some
  prompts embed today's date.
* ``response_model``: the class name.
* ``api_key``: whether it is set, never its value.
* ``temperature``: written as a float. Call sites mix ``0`` and ``0.0``, which is the same request.

The number of calls per role is pinned too (the length of each list).

**Model ids.** Repo defaults: the roles in ``pipeline/models.yaml``, the model registry
(retro#1102). The one exception is ``RELEVANCE_MODEL``: its ``relevance`` role is not read
until step 7 (its default still falls back to the gatekeeper's), so it takes the value of its
committed drop-in (``infra/oracle-api.service.d/``). Until retro#1102 step 2 the
extractor had such a constant too, equal to its default; it now reads the registry, so a
changed ``extractor`` role fails its golden. ``VERTEXAI_LOCATION`` is read by litellm from the
environment and never passes through our kwargs, so no golden shows it. Every setting a request
reads is reset to its class default first, so a developer's shell or ``.env`` cannot leak in.

**Live profile.** Those defaults are not what prod sends: the drop-ins move most roles to Vertex
AI, many of them through a fallback chain onto ``judge_model``. The goldens under ``live/`` run the
same drivers on top of one service's committed drop-ins (``infra/<service>.service.d/`` plus
``infra/gce/``), read the way systemd reads them, so they pin what ``oracle-api`` and
``truthmachine`` send today. Every drop-in key is either applied or listed in
``_LIVE_NOT_APPLIED`` with its reason; ``test_live_dropins_are_classified`` fails on a new one.
Regenerate them like the others; a refactor that claims no wire change touches neither set.

**Not covered here.** The extractor shadow call (``extractor_shadow_model``, off by default) and
the gatekeeper shadow call (``gatekeeper_shadow_model``, off by default; its kwargs are the live
gate's plus ``model=``, pinned in ``test_gatekeeper_shadow.py``).
Jev requests other than pass 1: the per-sentence scoring and date requests in ``run_jev_shadow``
and the evidence_class corrector in ``jev_class.py`` (off by default). They share ``_ask``/``_post``
with pass 1, so URL, headers and model are pinned; their question shapes are not. Offline A/B,
eval, labelling and smoke scripts (``api/scripts/ab_settled_decision.py``,
``api/scripts/label_settlement_candidates.py``, ``pipeline/eval_*.py``,
``pipeline/smoke_test_prompt_cache.py``, ``pipeline/scripts/ab_extractor_prompt.py``). The batch
orchestrator itself: the threshold-routing goldens start at ``run_article``, fed by the same
``select_extractor_model`` call the orchestrator makes. The two lane drivers fail on any
LLM call made outside the stages they spy on, so a new unlabelled call does not go unseen.

**Regenerating.** A golden is written only by ``UPDATE_GOLDENS=1 uv run pytest
tests/test_model_request_goldens.py``. Without the flag, a missing golden fails rather than
being created. Regenerate deliberately: when a request change is the point of the PR, say so in
the PR and show the golden diff. A refactor PR that claims to change nothing must not touch
``tests/fixtures/model_requests/``.
"""
from __future__ import annotations

import asyncio
import contextvars
import difflib
import functools
import importlib.util
import json
import logging
import os
import re
import shlex
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from forecast_api import forecaster
from forecast_api import main as main_module
from forecast_api import jev_shadow as js
from forecast_api import v2_playground as pg
from forecast_api.config import settings as api_settings
from forecast_api.limiter import limiter
from forecast_api.main import app
from forecast_api.models import ArticleInput, ForecastRequest
from forecast_api.settlement_verifier import SettlementVote
from forecast_api.subject_card import SubjectCard
from tm import llm
from tm import runner as tm_runner
from tm.aggregator import aggregate_article_predictions
from tm.archetype import is_threshold_shaped, select_extractor_model
from tm import model_registry as mr
from tm import model_roles
from tm.config import settings as tm_settings
from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "model_requests"
UPDATE = os.environ.get("UPDATE_GOLDENS") == "1"
REPO = Path(__file__).resolve().parents[2]

# Live prod override (committed drop-in relevance-model-vertex.conf): nothing reads the
# `relevance` role's model until step 7 of retro#1102, and its default would fall back to the
# gatekeeper's model.
PROD_RELEVANCE_MODEL = "vertex_ai/gemini-3.5-flash-lite"
# The value the threshold_extractor_model comment in tm/config.py documents for turning it on.
THRESHOLD_EXTRACTOR_EXAMPLE = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"

HEADERS = {"x-api-key": "test-key"}
QUESTION = "Will the central bank cut its policy rate before the end of 2026?"
CRITERIA = "Resolves Yes if the central bank announces a policy-rate cut before 2027-01-01."
THRESHOLD_EVENT = "Inflation exceeds 4% by December 2026"
ARTICLE = (
    "The central bank's governor said on Monday that inflation had eased for a third month. "
    "Two members of the monetary committee told reporters they expect a rate cut in December. "
    "Analysts at three banks now forecast the policy rate falling by a quarter point this year. "
) * 3
_FRESH = (date.today() - timedelta(days=1)).isoformat()

# ── capture ──────────────────────────────────────────────────────────────────

_ROLE: contextvars.ContextVar[str | None] = contextvars.ContextVar("golden_role", default=None)
_TEXT_REPLY = '{"settles": true, "dead": false, "reason": "fixture reply"}'
_CACHED_REPLY = ('```json\n{"reason": "fixture", "is_prediction": true, "relevance_score": 1.0, '
                 '"prediction_count_estimate": 1}\n```')


def _canned(response_model):
    """A valid instance of whatever the caller asked for, so every caller's post-processing runs."""
    name = response_model.__name__
    if name == "GatekeeperOutput":
        return GatekeeperOutput(is_prediction=True, reason="fixture", relevance_score=1.0,
                                prediction_count_estimate=1)
    if name == "ExtractionOutput":
        return ExtractionOutput(predictions=[])
    if name == "PredictionExtraction":
        return _claim(0.5)
    if name == "SubjectCard":
        return SubjectCard(actors=[])
    raise AssertionError(f"no canned output for {name}: add one")


def _claim(stance: float) -> PredictionExtraction:
    return PredictionExtraction(
        quote="Two members of the monetary committee told reporters they expect a rate cut.",
        claim="The central bank will cut its policy rate in December.",
        stance=stance, certainty=0.6, settled=False,
    )


def _shape_messages(messages) -> list[dict]:
    shaped = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            blocks: object = "str"
        else:
            blocks = [
                {"type": b.get("type"), **({"cache_control": b["cache_control"]} if "cache_control" in b else {})}
                for b in content
            ]
        shaped.append({"role": m.get("role"), "content": blocks})
    return shaped


def _normalise(path: str, kwargs: dict) -> dict:
    rec: dict = {"path": path}
    for key, value in kwargs.items():
        if key == "messages":
            rec[key] = _shape_messages(value)
        elif key == "response_model":
            rec[key] = value.__name__
        elif key == "api_key":
            rec[key] = "<set>" if value else value
        elif key == "temperature" and isinstance(value, int):
            rec[key] = float(value)  # call sites mix 0 and 0.0; the request is the same
        else:
            rec[key] = value
    if path == "structured":
        rec["instructor_mode"] = llm.client.mode.value
    # Snapshot now: a caller may reuse and mutate its kwargs dict after the call.
    return json.loads(json.dumps(rec, default=repr))


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, dict]] = []
        self.fail_flex = False
        self.fail_cached = False

    def role(self, role: str | None) -> list[dict]:
        return [rec for r, rec in self.calls if r == role]

    def all(self) -> list[dict]:
        return [rec for _, rec in self.calls]

    def take(self) -> list[dict]:
        out = self.all()
        self.calls.clear()
        return out


@pytest.fixture
def rec(monkeypatch) -> Recorder:
    recorder = Recorder()

    async def fake_create(**kwargs):
        recorder.calls.append((_ROLE.get(), _normalise("structured", kwargs)))
        flex = bool(kwargs.get("extra_headers"))
        if flex and recorder.fail_flex:
            raise RuntimeError("fixture: Flex capacity unavailable")
        completion = SimpleNamespace(usage=None, _hidden_params={
            "provider_specific_fields": {"traffic_type": "ON_DEMAND_FLEX" if flex else "ON_DEMAND"}})
        return _canned(kwargs["response_model"]), completion

    async def fake_acompletion(**kwargs):
        if "cached_content" in kwargs:
            # retro#1099: the explicit-cache structured call goes to litellm directly.
            recorder.calls.append((_ROLE.get(), _normalise("cached", kwargs)))
            flex = bool(kwargs.get("extra_headers"))
            if recorder.fail_cached:
                exc = RuntimeError("fixture: Invalid resource state for cache content 1.")
                exc.status_code = 400  # type: ignore[attr-defined]
                raise exc
            if flex and recorder.fail_flex:
                raise RuntimeError("fixture: Flex capacity unavailable")
            message = SimpleNamespace(content=_CACHED_REPLY)
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None, _hidden_params={
                "provider_specific_fields": {"traffic_type": "ON_DEMAND_FLEX" if flex else "ON_DEMAND"}})
        recorder.calls.append((_ROLE.get(), _normalise("text", kwargs)))
        message = SimpleNamespace(content=_TEXT_REPLY)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
    monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
    return recorder


def _spy(role: str, fn):
    """Pass-through wrapper that labels every LLM call made underneath it with ``role``."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        token = _ROLE.set(role)
        try:
            return await fn(*args, **kwargs)
        finally:
            _ROLE.reset(token)
    return wrapper


# ── settings: repo defaults, then the two prod overrides ─────────────────────

_TM_FIELDS = re.compile(
    r"_model$|^extractor_|^enable_prompt_cache$|^prompt_cache_ttl$|^model_api_|^aws_region$|^claude_vertex_location$"
)
_API_FIELDS = re.compile(
    r"_model$|_timeout_seconds$|^relevance_flex_|^jev_provider$|^jev_shadow_api_url$"
    r"|^settlement_verifier_votes$|^subject_gate_languages$|^request_model_map$"
    r"|_verifier_max_tokens$|_verifier_reasoning_effort$"
    r"|^subject_gate_(max_tokens|reasoning_effort)$"
)


_SETTINGS = ((tm_settings, _TM_FIELDS), (api_settings, _API_FIELDS))


def _reset_to_class_defaults(monkeypatch) -> None:
    for obj, pattern in _SETTINGS:
        for name, field in type(obj).model_fields.items():
            if pattern.search(name):
                monkeypatch.setattr(obj, name, field.get_default(call_default_factory=True))


@pytest.fixture(autouse=True)
def _hermetic_settings(monkeypatch):
    _reset_to_class_defaults(monkeypatch)
    monkeypatch.setattr(api_settings, "relevance_model", PROD_RELEVANCE_MODEL)
    monkeypatch.setattr(limiter, "enabled", False)
    forecaster.forecast_cache.clear()


# ── live profile: the committed systemd drop-ins (retro#1102) ────────────────
#
# The goldens at the top level run on the repo defaults. Prod does not. The GCE VM's drop-ins move
# the extractor, judge and aggregator to Claude on Vertex AI and the batch gatekeeper, /relevance
# and query distill to Gemini, and most API roles reach judge_model or gatekeeper_model through a
# fallback chain: the settlement verifier, the subject card, the premise verifier, decomposition,
# /llm and the v2 playground. The goldens under live/ replay one service's committed drop-ins, so
# they pin what that service sends today. A change to where a role gets its id must leave them as
# they are.
#
# The drop-ins are hand-synced to the VM. On 2026-12-10 every Environment= line installed under
# /etc/systemd/system/{oracle-api,truthmachine}.service.d/ on the VM `oracul` matched these files.
# Three oracle-api files differed only in comments. jev-alt-enabled.conf and jev-shadow-enabled.conf
# are committed but not installed, and neither sets a key the live profile applies. The service's
# EnvironmentFile (~/truthmachine/.env) outranks Environment= in systemd. That day it set no model
# key, only JEV_PROVIDER, and the jev/ goldens pin the request for each provider.

_DROPIN_ROOTS = (REPO / "infra", REPO / "infra" / "gce")
_SWITCH = "a stage switch or threshold: picks no model and no call parameter"
_PROCESS_ENV = "read from the process env by litellm or google-auth, never passed in our kwargs"
# Drop-in keys the live profile leaves alone, and why. Every other key must name a field that
# _hermetic_settings resets, or test_live_dropins_are_classified fails, so a new model drop-in
# cannot bypass the live goldens.
_LIVE_NOT_APPLIED = {
    "GATEKEEPER_SHADOW_MODEL": "a log-only background shadow of the live gate; its request is the "
                               "live gate's plus model=, pinned in test_gatekeeper_shadow.py",
    "POOL_DIGEST_SHADOW_MODELS": "a log-only background shadow of the pool; its prompt and call "
                                 "arguments are pinned in test_digest_shadow.py",
    "RELEVANCE_CACHE_ENABLED": "read once at startup to build the cache handle; test_relevance "
                               "drives the cached request through _StubCache",
    "VERTEXAI_PROJECT": _PROCESS_ENV,
    "VERTEXAI_LOCATION": _PROCESS_ENV,
    "GOOGLE_APPLICATION_CREDENTIALS": _PROCESS_ENV,
    **dict.fromkeys(("JEV_ALT_ENABLED", "JEV_CLASS_ENABLED", "JEV_CLASS_ENFORCE", "JEV_GATE_ENABLED",
                     "JEV_GATE_ENFORCE", "JEV_GATE_THRESHOLD", "JEV_SEGMENT_V2", "JEV_SHADOW_ENABLED",
                     "POOL_DIGEST_SHADOW_ENABLED", "POOL_DIGEST_SHADOW_DAILY_CAP",
                     "POOL_SHADOW_A_ENABLED", "PRECURSOR_MATCH_ENABLED", "RESOLUTION_SHADOW_CREDIBILITY_ENABLED",
                     "RETRY_RELAXED_SEARCH_ENABLED"),
                    _SWITCH),
}


def _dropin_files(service: str) -> list[Path]:
    """Drop-in files in systemd's order: sorted by file name across both directories."""
    files = [p for root in _DROPIN_ROOTS for p in (root / f"{service}.service.d").glob("*.conf")]
    assert files, f"no committed drop-in for {service}"
    return sorted(files, key=lambda p: p.name)


def _dropin_env(service: str) -> dict[str, str]:
    """The env the committed drop-ins give ``service``. A later assignment wins, and systemd
    applies ``UnsetEnvironment=`` after every ``Environment=``."""
    env: dict[str, str] = {}
    unset: set[str] = set()
    for path in _dropin_files(service):
        for line in path.read_text(encoding="utf-8").splitlines():
            directive, sep, value = line.partition("=")
            if not sep:
                continue
            if directive == "Environment":
                for item in shlex.split(value):
                    key, _, val = item.partition("=")
                    env[key] = val
            elif directive == "UnsetEnvironment":
                unset.update(shlex.split(value))
    return {k: v for k, v in env.items() if k not in unset}


def _live_split(env: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """``env`` split into the keys the live profile applies and the keys nothing accounts for."""
    applied: dict[str, str] = {}
    unexplained: list[str] = []
    for key, value in env.items():
        if key in _LIVE_NOT_APPLIED:
            continue
        name = key.lower()
        patterns = [pattern for obj, pattern in _SETTINGS if name in type(obj).model_fields]
        if patterns and all(pattern.search(name) for pattern in patterns):
            applied[key] = value
        else:
            unexplained.append(key)
    return applied, unexplained


def _parse_env_value(field, raw: str):
    """``raw`` as the field's type, the way pydantic-settings reads it: lax for scalars, JSON for
    a dict such as REQUEST_MODEL_MAP."""
    adapter = TypeAdapter(field.annotation)
    try:
        return adapter.validate_python(raw)
    except ValidationError:
        return adapter.validate_json(raw)


def _apply_live(monkeypatch, service: str) -> None:
    """Class defaults, then ``service``'s committed drop-ins on top. The test constant
    PROD_RELEVANCE_MODEL plays no part here."""
    applied, unexplained = _live_split(_dropin_env(service))
    assert not unexplained, f"{service} drop-ins set {unexplained}: see _LIVE_NOT_APPLIED"
    _reset_to_class_defaults(monkeypatch)
    for key, raw in applied.items():
        for obj, _ in _SETTINGS:
            field = type(obj).model_fields.get(key.lower())
            if field is not None:
                monkeypatch.setattr(obj, key.lower(), _parse_env_value(field, raw))


@pytest.fixture
def profile(request, monkeypatch) -> str:
    """``defaults``: the repo defaults, goldens at the top level. A service name: that service's
    committed drop-ins, goldens under ``live/``. Parametrised indirectly per test."""
    if request.param != "defaults":
        _apply_live(monkeypatch, request.param)
    return request.param


def _golden_name(profile: str, name: str) -> str:
    return name if profile == "defaults" else f"live/{name}"


API_PROFILES = pytest.mark.parametrize("profile", ["defaults", "oracle-api"], indirect=True)
BATCH_PROFILES = pytest.mark.parametrize("profile", ["defaults", "truthmachine"], indirect=True)


# ── golden files ─────────────────────────────────────────────────────────────

def _render(payload) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _assert_golden(name: str, payload: dict) -> None:
    """Compare ``payload`` with ``fixtures/model_requests/<name>.json``; write it under UPDATE_GOLDENS=1."""
    empty = [k for k, v in payload.items() if isinstance(v, list) and not v]
    assert not empty, f"{name}: no LLM call captured for {empty}; refusing to pin an empty golden"
    path = GOLDEN_DIR / f"{name}.json"
    text = _render(payload)
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    if not path.exists():
        pytest.fail(f"missing golden {path.relative_to(REPO)}. Goldens are written only with "
                    "UPDATE_GOLDENS=1, deliberately; see this module's docstring.", pytrace=False)
    expected = path.read_text(encoding="utf-8")
    if text != expected:
        diff = "".join(difflib.unified_diff(
            expected.splitlines(keepends=True), text.splitlines(keepends=True),
            fromfile=f"golden {name}.json", tofile="captured now",
        ))
        pytest.fail(f"the outgoing LLM request for {name!r} changed:\n{diff}\nIf that is the intent of "
                    "this change, regenerate with UPDATE_GOLDENS=1 and explain the diff in the PR.",
                    pytrace=False)


# ── drivers ──────────────────────────────────────────────────────────────────

async def _batch_lane(monkeypatch, rec, event_name: str = QUESTION) -> None:
    """The batch pipeline from ``run_article`` down. The routing argument comes from the same
    ``select_extractor_model`` call the orchestrator makes; the orchestrator itself is not driven."""
    monkeypatch.setattr(tm_runner, "update_cell", lambda *a, **kw: None)
    monkeypatch.setattr(tm_runner, "check_is_prediction", _spy("gatekeeper", tm_runner.check_is_prediction))
    monkeypatch.setattr(tm_runner, "extract_predictions", _spy("extractor", tm_runner.extract_predictions))
    article = tm_runner.ArticleInput(
        text=ARTICLE, source_id="src-fixture", source_name="Fixture Times", article_date="2026-11-01",
        event_id="E-fixture", event_name=event_name, event_description=CRITERIA,
        article_url="https://news.example.test/story",
    )
    result = await tm_runner.run_article(article, extractor_model=select_extractor_model(event_name))
    assert result.error is None, result.error
    assert not rec.role(None), f"LLM call outside every spied stage: {rec.role(None)}"


async def _forecast_lane(monkeypatch, rec, **request_fields) -> None:
    """One live /forecast request over a supplied article, with the stage functions spied."""
    for name, role in (("check_is_prediction", "gatekeeper"), ("extract_predictions", "extractor"),
                       ("derive_subject_card", "subject_card"), ("decompose_event", "event_decomposition"),
                       ("verify_premise", "premise_verifier")):
        monkeypatch.setattr(forecaster, name, _spy(role, getattr(forecaster, name)))
    await forecaster.run_forecast(ForecastRequest(
        question=QUESTION, resolution_criteria=CRITERIA,
        articles=[ArticleInput(
            url="https://news.example.test/story", title="Central bank signals a cut",
            snippet="Two committee members expect a rate cut in December.",
            source="news.example.test", published_date=_FRESH, text=ARTICLE,
        )],
        **request_fields,
    ))
    assert not rec.role(None), f"LLM call outside every spied stage: {rec.role(None)}"


def _load_script(path: Path, name: str, monkeypatch):
    """Import a standalone script without letting its import-time side effects outlive the test."""
    monkeypatch.delenv("CALIBRATE_EDGES_MODEL", raising=False)
    env_before, path_before = dict(os.environ), list(sys.path)
    ws_logger = logging.getLogger("tm.web_search")
    level_before = ws_logger.level
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        os.environ.clear()
        os.environ.update(env_before)
        sys.path[:] = path_before
        ws_logger.setLevel(level_before)
    return module


# ── roles ────────────────────────────────────────────────────────────────────

async def test_gatekeeper(rec, monkeypatch):
    await _batch_lane(monkeypatch, rec)
    batch = rec.role("gatekeeper")
    rec.calls.clear()
    await _forecast_lane(monkeypatch, rec)
    _assert_golden("gatekeeper", {"batch_lane": batch, "forecast_lane": rec.role("gatekeeper")})


async def test_extractor(rec, monkeypatch):
    await _batch_lane(monkeypatch, rec)
    batch_on = rec.role("extractor")
    rec.calls.clear()
    await _forecast_lane(monkeypatch, rec)
    forecast_on = rec.role("extractor")
    rec.calls.clear()
    monkeypatch.setattr(tm_settings, "extractor_thinking", False)
    await _batch_lane(monkeypatch, rec)
    _assert_golden("extractor", {
        "batch_lane_thinking_on": batch_on,
        "forecast_lane_thinking_on": forecast_on,
        "batch_lane_thinking_off": rec.role("extractor"),
    })


async def test_threshold_extractor(rec, monkeypatch):
    """retro#688 routing: off by default (the event falls through to the default extractor)."""
    assert is_threshold_shaped(THRESHOLD_EVENT)
    await _batch_lane(monkeypatch, rec, THRESHOLD_EVENT)
    off = rec.role("extractor")
    rec.calls.clear()
    monkeypatch.setattr(tm_settings, "threshold_extractor_model", THRESHOLD_EXTRACTOR_EXAMPLE)
    await _batch_lane(monkeypatch, rec, THRESHOLD_EVENT)
    _assert_golden("threshold_extractor", {
        "off_repo_default": off,
        "on_documented_value": rec.role("extractor"),
    })


@BATCH_PROFILES
async def test_aggregator(rec, profile):
    await aggregate_article_predictions(
        [_claim(0.9), _claim(-0.9)], QUESTION, "Fixture Times", "2026-11-01",
    )
    _assert_golden(_golden_name(profile, "aggregator"), {"calls": rec.take()})


@API_PROFILES
async def test_relevance(rec, monkeypatch, profile):
    """/relevance via the endpoint: Flex on/off x short_form, plus a failed Flex attempt."""
    client = TestClient(app)
    body = {"claim": QUESTION, "article_text": ARTICLE, "source_name": "Fixture Times",
            "article_date": "2026-11-01"}
    payload: dict = {}
    for flex in (False, True):
        monkeypatch.setattr(api_settings, "relevance_flex_enabled", flex)
        for short_form in (False, True):
            r = client.post("/relevance", json={**body, "short_form": short_form}, headers=HEADERS)
            assert r.status_code == 200, r.text
            payload[f"flex_{'on' if flex else 'off'}_short_form_{str(short_form).lower()}"] = rec.take()
    rec.fail_flex = True
    r = client.post("/relevance", json={**body, "short_form": True}, headers=HEADERS)
    assert r.status_code == 200, r.text
    payload["flex_on_short_form_true_flex_attempt_fails"] = rec.take()
    rec.fail_flex = False
    # retro#1099: RELEVANCE_CACHE_ENABLED. short_form goes out citing the cache; the cosine lane
    # does not; a rejected handle is answered by the ordinary request on the standard tier.
    stub = _StubCache()
    stub.model = api_settings.relevance_model or tm_settings.gatekeeper_model
    monkeypatch.setattr(main_module, "_relevance_cache", stub)
    for flex in (False, True):
        monkeypatch.setattr(api_settings, "relevance_flex_enabled", flex)
        for short_form in (False, True):
            r = client.post("/relevance", json={**body, "short_form": short_form}, headers=HEADERS)
            assert r.status_code == 200, r.text
            payload[f"cache_on_flex_{'on' if flex else 'off'}_short_form_{str(short_form).lower()}"] = rec.take()
    rec.fail_cached = True
    r = client.post("/relevance", json={**body, "short_form": True}, headers=HEADERS)
    assert r.status_code == 200, r.text
    payload["cache_on_flex_on_short_form_true_cache_rejected"] = rec.take()
    _assert_golden(_golden_name(profile, "relevance"), payload)


class _StubCache:
    """A live cache handle without the network: the request shape is what is pinned here."""

    model = PROD_RELEVANCE_MODEL

    async def handle(self):
        return "projects/fixture/locations/global/cachedContents/1"

    def record_success(self):
        pass

    def record_failure(self, *, rejected):
        pass


@API_PROFILES
async def test_llm_proxy_default(rec, profile):
    """The raw /llm proxy with no model and no temperature in the body."""
    r = TestClient(app).post("/llm", json={"messages": [{"role": "user", "content": "Say hi."}]},
                             headers=HEADERS)
    assert r.status_code == 200, r.text
    _assert_golden(_golden_name(profile, "llm_proxy"), {"default": rec.take()})


@API_PROFILES
async def test_query_distill(rec, profile):
    await forecaster._distill_query(QUESTION)
    _assert_golden(_golden_name(profile, "query_distill"), {"calls": rec.take()})


@API_PROFILES
async def test_settlement_verifier(rec, monkeypatch, profile):
    monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
    monkeypatch.setattr(api_settings, "settlement_verdict_cache_enabled", False)
    vote = SettlementVote(outlet="news.example.test", claim="The central bank cut its policy rate.",
                          quote="The central bank cut its policy rate by a quarter point.",
                          event_date="2026-11-01")
    agg = SimpleNamespace(settled=True, settlement_vote_indices=[0], mean=1.0)
    await forecaster._apply_settlement_match_gate(
        agg, question=QUESTION, votes_for_index=lambda i: [vote], rerun=lambda flags: None,
        settled_flags=[True],
    )
    _assert_golden(_golden_name(profile, "settlement_verifier"), {"calls": rec.take()})


@API_PROFILES
async def test_subject_card(rec, monkeypatch, profile):
    monkeypatch.setattr(api_settings, "subject_gate_enabled", True)
    monkeypatch.setattr(api_settings, "subject_gate_cache_enabled", False)
    await _forecast_lane(monkeypatch, rec)
    _assert_golden(_golden_name(profile, "subject_card"), {"calls": rec.role("subject_card")})


@API_PROFILES
async def test_premise_verifier(rec, monkeypatch, profile):
    monkeypatch.setattr(api_settings, "premise_verifier_enabled", True)
    await _forecast_lane(monkeypatch, rec, claim_archetype="scheduled")
    _assert_golden(_golden_name(profile, "premise_verifier"), {"calls": rec.role("premise_verifier")})


@API_PROFILES
async def test_event_decomposition(rec, monkeypatch, profile):
    monkeypatch.setattr(api_settings, "inject_event_decomposition", True)
    monkeypatch.setattr(api_settings, "event_decomposition_cache_enabled", False)
    await _forecast_lane(monkeypatch, rec)
    _assert_golden(_golden_name(profile, "event_decomposition"), {"calls": rec.role("event_decomposition")})


@API_PROFILES
async def test_jev_ab_question_rewrite(rec, monkeypatch, profile):
    """retro#849: the Jev gate A/B rewrite. Its 15 s timeout is an outer asyncio.wait_for."""
    js._SIMPLIFIED.clear()

    async def no_second_pass(**kwargs):
        return None
    monkeypatch.setattr(forecaster, "jev_pass1", no_second_pass)
    forecaster._fire_jev_gate_ab(text=ARTICLE, question=QUESTION, url=None, n_preds=0, live_max_noul=None)
    await asyncio.gather(*list(forecaster._AB_TASKS))
    js._SIMPLIFIED.clear()
    _assert_golden(_golden_name(profile, "jev_ab_question_rewrite"), {"calls": rec.take()})


@API_PROFILES
async def test_v2_playground(rec, monkeypatch, profile):
    monkeypatch.setattr(pg, "_save", lambda job: None)
    job = {"id": "golden", "prompts": [], "calls": {"llm": 0}}
    node = {"id": "n0", "text": QUESTION}
    payload = {}
    await pg._decompose(job, node, pg.V2ForecastRequest(question=QUESTION))
    payload["decompose"] = rec.take()
    await pg._same_question(job, node, "Will the central bank cut rates in 2026?")
    payload["anchor_match"] = rec.take()
    await pg._classify_relation(job, node, "Will inflation fall below 2% in 2026?")
    payload["precursor_match"] = rec.take()
    _assert_golden(_golden_name(profile, "v2_playground"), payload)


def test_calibrate_edges(rec, monkeypatch):
    """bayesoracle's offline edge calibration (sync script: asyncio.run inside)."""
    module = _load_script(REPO / "bayesoracle" / "calibrate_edges.py", "golden_calibrate_edges", monkeypatch)
    module._llm("Estimate pY and pN for the fixture edge.")
    _assert_golden("calibrate_edges", {"calls": rec.take()})


async def test_improve_keywords(rec, monkeypatch):
    module = _load_script(REPO / "pipeline" / "scripts" / "improve_keywords.py", "golden_improve_keywords",
                          monkeypatch)
    await module.generate_keywords({"id": "A01", "name": QUESTION, "outcome_date": "2026-12-31"})
    _assert_golden("improve_keywords", {"calls": rec.take()})


# ── live profile: roles whose two lanes run in different services ────────────

async def test_live_gatekeeper(rec, monkeypatch):
    _apply_live(monkeypatch, "truthmachine")
    await _batch_lane(monkeypatch, rec)
    batch = rec.role("gatekeeper")
    rec.calls.clear()
    _apply_live(monkeypatch, "oracle-api")
    await _forecast_lane(monkeypatch, rec)
    _assert_golden("live/gatekeeper", {"batch_lane_truthmachine": batch,
                                       "forecast_lane_oracle_api": rec.role("gatekeeper")})


async def test_live_extractor(rec, monkeypatch):
    _apply_live(monkeypatch, "truthmachine")
    await _batch_lane(monkeypatch, rec)
    batch = rec.role("extractor")
    rec.calls.clear()
    _apply_live(monkeypatch, "oracle-api")
    await _forecast_lane(monkeypatch, rec)
    _assert_golden("live/extractor", {"batch_lane_truthmachine": batch,
                                      "forecast_lane_oracle_api": rec.role("extractor")})


async def test_live_request_model(rec, monkeypatch):
    """A caller-supplied id rewritten by REQUEST_MODEL_MAP (vertex-claude-sonnet.conf): the body
    ``model`` of daatan's twice-weekly /forecast cron and of /llm's fallback leg."""
    _apply_live(monkeypatch, "oracle-api")
    sonnet = "bedrock/us.anthropic.claude-sonnet-5-5"
    assert api_settings.request_model_map.get(sonnet), "the live map no longer rewrites this id"
    await _forecast_lane(monkeypatch, rec, model=sonnet)
    forecast = {role: rec.role(role) for role in ("gatekeeper", "extractor")}
    rec.calls.clear()
    r = TestClient(app).post("/llm", json={"model": sonnet, "messages": [{"role": "user", "content": "Say hi."}]},
                             headers=HEADERS)
    assert r.status_code == 200, r.text
    _assert_golden("live/request_model", {"forecast_lane": forecast, "llm_proxy": rec.take()})


@pytest.mark.parametrize("service", ["oracle-api", "truthmachine"])
def test_live_dropins_are_classified(service):
    """Every key a committed drop-in sets is applied by the live profile or listed in
    _LIVE_NOT_APPLIED with a reason."""
    applied, unexplained = _live_split(_dropin_env(service))
    assert not unexplained, (f"{service} drop-ins set {unexplained}. If it picks a model or a call "
                             "parameter, add its field to _TM_FIELDS/_API_FIELDS; else list it in "
                             "_LIVE_NOT_APPLIED with the reason.")
    assert applied, f"{service}: the live profile applies nothing, so live/ pins the repo defaults"


def test_live_not_applied_names_real_keys():
    """No stale _LIVE_NOT_APPLIED entry: each one is set or unset by some committed drop-in."""
    seen: set[str] = set()
    for service in ("oracle-api", "truthmachine"):
        for path in _dropin_files(service):
            for line in path.read_text(encoding="utf-8").splitlines():
                directive, _, value = line.partition("=")
                if directive in ("Environment", "UnsetEnvironment"):
                    seen.update(item.partition("=")[0] for item in shlex.split(value))
    assert set(_LIVE_NOT_APPLIED) <= seen, sorted(set(_LIVE_NOT_APPLIED) - seen)


def test_dropin_env_follows_systemd(tmp_path, monkeypatch):
    """Files sorted by name across both directories, later assignment wins, quotes and several
    assignments per line, comments ignored, UnsetEnvironment= last whatever its file's place."""
    infra, gce = tmp_path / "infra", tmp_path / "infra" / "gce"
    for root in (infra, gce):
        (root / "svc.service.d").mkdir(parents=True)
    (infra / "svc.service.d" / "a.conf").write_text(
        "[Service]\nEnvironment=X=1 Y=2\nEnvironment=CRED=/path\n", encoding="utf-8")
    (gce / "svc.service.d" / "b.conf").write_text(
        "[Service]\nUnsetEnvironment=CRED\n", encoding="utf-8")
    (infra / "svc.service.d" / "c.conf").write_text(
        "[Service]\n# Environment=X=9\nEnvironment='M={\"k\": \"v w\"}'\nEnvironment=X=3 CRED=/again\n",
        encoding="utf-8")
    monkeypatch.setitem(globals(), "_DROPIN_ROOTS", (infra, gce))
    assert _dropin_env("svc") == {"X": "3", "Y": "2", "M": '{"k": "v w"}'}


# ── the event=model_config startup line against the wire (retro#1102) ───────

# Per profile, the golden (name, key) that carries the request each role's setting feeds directly.
# The profile is one process: oracle-api logs API_ROLES, the batch BATCH_ROLES; `defaults` both.
_ROLE_WIRE = {
    "defaults": {
        "gatekeeper": ("gatekeeper", "forecast_lane"),
        "extractor": ("extractor", "forecast_lane_thinking_on"),
        "aggregator": ("aggregator", "calls"),
        "judge": ("llm_proxy", "default"),
        "jev_gate_ab": ("jev_ab_question_rewrite", "calls"),
    },
    "oracle-api": {
        "gatekeeper": ("live/gatekeeper", "forecast_lane_oracle_api"),
        "extractor": ("live/extractor", "forecast_lane_oracle_api"),
        "judge": ("live/llm_proxy", "default"),
        "jev_gate_ab": ("live/jev_ab_question_rewrite", "calls"),
    },
    "truthmachine": {
        "gatekeeper": ("live/gatekeeper", "batch_lane_truthmachine"),
        "extractor": ("live/extractor", "batch_lane_truthmachine"),
        "aggregator": ("live/aggregator", "calls"),
    },
}


# The `source` the line must show per live profile: `env` where a committed drop-in sets the role's
# setting. After a deploy this is the checklist for oracle_log.txt (oracle-api) and
# pipeline_log.txt (truthmachine).
_LIVE_SOURCE = {
    "oracle-api": {"gatekeeper": "env", "extractor": "env", "judge": "env",
                   "jev_gate_ab": "registry"},
    "truthmachine": {"gatekeeper": "env", "extractor": "env", "aggregator": "env"},
}

# The `env` lines that carry a `registry_model=`: the drop-in's id differs from the registry's.
# Since step 5 the registry holds the live extractor, judge and aggregator ids, so only the
# gatekeepers differ: Gemini by drop-in in both processes (batch since 2026-12-04, /forecast
# since 2026-12-13), Nova Micro in the registry.
_LIVE_DIFFERS_FROM_REGISTRY = {
    "oracle-api": {"gatekeeper"},
    "truthmachine": {"gatekeeper"},
}


def _golden_model(name: str, key: str) -> str:
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                found.add(v) if k == "model" and isinstance(v, str) else walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads((GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8"))[key])
    assert len(found) == 1, f"{name}.json[{key}] sends {sorted(found)}"
    return found.pop()


@pytest.mark.parametrize("profile", ["defaults", "oracle-api", "truthmachine"], indirect=True)
def test_the_model_config_line_names_the_model_each_role_sends(profile):
    """The startup line is what step 6 of retro#1102 checks on the box before a drop-in's model
    line is removed, so it must report the model the role's requests carry, per process."""
    roles = {"defaults": tuple(model_roles.SETTINGS), "oracle-api": model_roles.API_ROLES,
             "truthmachine": model_roles.BATCH_ROLES}[profile]
    assert set(_ROLE_WIRE[profile]) == set(roles)
    if profile == "defaults":
        set_at_start: frozenset[str] = frozenset()
        expected_source = {role: "registry" for role in roles}
        expected_differs = set()
    else:
        applied, _ = _live_split(_dropin_env(profile))
        set_at_start = frozenset(key.lower() for key in applied)
        expected_source = _LIVE_SOURCE[profile]
        expected_differs = _LIVE_DIFFERS_FROM_REGISTRY[profile]
    lines = model_roles.model_config_lines(
        roles, {"tm": tm_settings, "api": api_settings}, {"tm": set_at_start, "api": set_at_start})
    fields = [dict(kv.split("=", 1) for kv in line.split()[1:]) for line in lines]
    reported = {f["role"]: f["model"] for f in fields}
    assert reported == {role: _golden_model(*_ROLE_WIRE[profile][role]) for role in roles}
    assert {f["role"]: f["source"] for f in fields} == expected_source
    assert {f["role"] for f in fields if "registry_model" in f} == expected_differs


# ── one registry role per call site (retro#1102 step 3a) ─────────────────────

# Every default golden, key by key: the registry role its call site belongs to. A file maps to one
# role, or to one per key. Step 3b moves each call site's params into its role, so this is the
# table that says which role that is. tm/gatekeeper.py's one call line is three call sites
# (batch, /forecast, /relevance), told apart by caller.
_CALL_SITE_ROLE: dict[str, str | dict[str, str]] = {
    "gatekeeper": {"batch_lane": "gatekeeper_batch", "forecast_lane": "gatekeeper_forecast"},
    "relevance": "relevance",
    "query_distill": "query_distill",
    "improve_keywords": "improve_keywords",
    "settlement_verifier": "settlement_verifier",
    "subject_card": "subject_card",
    "premise_verifier": "premise_verifier",
    "event_decomposition": "event_decomposition",
    "llm_proxy": "llm_proxy",
    "v2_playground": {"decompose": "v2_decompose", "anchor_match": "anchor_match",
                      "precursor_match": "precursor_match"},
    "extractor": "extractor",
    # The extractor's call site; with threshold_extractor_model on, that setting's model.
    "threshold_extractor": "extractor",
    "aggregator": "aggregator",
    "jev_ab_question_rewrite": "jev_gate_ab",
    "calibrate_edges": "calibrate_edges",
}
# Default goldens whose model is not their role's: a test constant, not a repo default.
_CALL_SITE_MODEL_OVERRIDE = {
    ("relevance", None): PROD_RELEVANCE_MODEL,
    ("threshold_extractor", "on_documented_value"): THRESHOLD_EXTRACTOR_EXAMPLE,
}


def _default_golden_keys() -> list[tuple[str, str]]:
    return [(path.stem, key) for path in sorted(GOLDEN_DIR.glob("*.json"))
            for key in json.loads(path.read_text(encoding="utf-8"))]


def _call_site_role(name: str, key: str) -> str:
    entry = _CALL_SITE_ROLE[name]
    return entry if isinstance(entry, str) else entry[key]


def test_every_default_golden_call_site_has_one_role():
    keys = _default_golden_keys()
    unmapped = [(n, k) for n, k in keys
                if n not in _CALL_SITE_ROLE
                or (isinstance(_CALL_SITE_ROLE[n], dict) and k not in _CALL_SITE_ROLE[n])]
    assert unmapped == [], f"a default golden with no role: {unmapped}"
    stale = {n for n in _CALL_SITE_ROLE if n not in {n for n, _ in keys}} | {
        (n, k) for n, e in _CALL_SITE_ROLE.items() if isinstance(e, dict)
        for k in e if (n, k) not in keys}
    assert stale == set(), f"mapped but no such golden: {stale}"


def test_every_role_but_a_parent_has_a_call_site():
    """judge and gatekeeper are only parents now: each of their call sites has its own role."""
    from tm import model_registry as mr

    used = {_call_site_role(n, k) for n, k in _default_golden_keys()}
    assert used <= mr.ROLES
    assert mr.ROLES - used == set(model_roles.STAGE_PARENT.values())


def test_each_call_site_sends_its_roles_model():
    """On the repo defaults each call site sends its role's registry model, so a stage role filed
    under the wrong parent fails here (the parent-equality test alone cannot see that)."""
    wrong = {}
    for name, key in _default_golden_keys():
        expected = _CALL_SITE_MODEL_OVERRIDE.get(
            (name, key), _CALL_SITE_MODEL_OVERRIDE.get((name, None)))
        if expected is None:
            expected = model_roles.model(_call_site_role(name, key))
        sent = _golden_model(name, key)
        if sent != expected:
            wrong[(name, key)] = (sent, expected)
    assert wrong == {}, f"(golden, key): (sent, expected) {wrong}"


# ── call params from the registry (retro#1102 step 3b) ───────────────────────

# The params each PARAM_ROLES role lists, by name. Pinned because these stages fail open: a param
# their call cannot take (reasoning_budget, say) would raise inside the call's `try` and turn the
# stage off without a trace. `llm_proxy` has no temperature: the request's is sent.
_ROLE_PARAM_KEYS = {
    "settlement_verifier": {"max_tokens", "temperature"},
    "subject_card": {"max_tokens", "temperature"},
    "premise_verifier": {"max_tokens", "temperature"},
    "event_decomposition": {"max_tokens", "temperature"},
    "llm_proxy": {"max_tokens"},
    "v2_decompose": {"max_tokens", "temperature"},
    "anchor_match": {"max_tokens", "temperature"},
    "precursor_match": {"max_tokens", "temperature"},
    "gatekeeper_batch": {"max_tokens", "temperature"},
    "gatekeeper_forecast": {"max_tokens", "temperature"},
    "relevance": {"max_tokens", "temperature"},
    "query_distill": {"max_tokens", "temperature"},
    "improve_keywords": {"max_tokens"},
    "aggregator": {"max_tokens", "temperature"},
    "jev_gate_ab": {"max_tokens", "temperature"},
    "calibrate_edges": {"max_tokens", "temperature"},
    # Its max_tokens through extractor_max_tokens; no temperature (the call passes none).
    "extractor": {"max_tokens"},
}

# A Vertex Flex attempt (/relevance short_form, retro#1098) has its own timeout, the setting;
# the role's timeout is the standard tier's, which the fallback call after it sends.
_FLEX_TIMEOUT = type(api_settings).model_fields["relevance_flex_timeout_seconds"].default


def _is_flex(call: dict) -> bool:
    return bool(call.get("extra_headers"))


def test_each_param_role_lists_exactly_its_keys():
    assert set(_ROLE_PARAM_KEYS) == model_roles.PARAM_ROLES
    assert {r: set(model_roles.role_params(r)) for r in model_roles.PARAM_ROLES} == _ROLE_PARAM_KEYS


def test_each_param_role_call_site_sends_its_roles_params():
    """The default goldens of a PARAM_ROLES call site carry the role's params and timeout. With the
    wire goldens (which fail when the call site stops reading the role), this pins the values the
    role holds to the ones the call site always sent."""
    wrong = {}
    for name, key in _default_golden_keys():
        role = _call_site_role(name, key)
        if role not in model_roles.PARAM_ROLES:
            continue
        params = model_roles.role_params(role)
        calls = json.loads((GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8"))[key]
        for i, call in enumerate(calls):
            if _is_flex(call):
                timeout = _FLEX_TIMEOUT
            elif model_roles.registry().role(role).timeout_ms is None:
                timeout = None  # the call sends none (improve_keywords, jev_gate_ab)
            else:
                timeout = model_roles.role_timeout_s(role)
            expected = {**params, "timeout": timeout}
            sent = {k: call.get(k) for k in expected}
            if sent != expected or type(call.get("timeout")) is not type(timeout):
                wrong[(name, key, i)] = (sent, expected)
    assert wrong == {}, f"(golden, key, call): (sent, expected) {wrong}"


# ── llm.py quirk branches, per model id ──────────────────────────────────────

QUIRK_MODELS = [
    # Haiku 5.5: rejects temperature, thinking disabled unless opted in, prompt cache.
    "bedrock/us.anthropic.claude-haiku-5-5",
    "bedrock/eu.anthropic.claude-haiku-5-5",
    "bedrock/global.anthropic.claude-haiku-5-5",
    "bedrock/anthropic.claude-haiku-5-5",      # no profile prefix: the cache marker needs ".anthropic."
    "us.anthropic.claude-haiku-5-5",           # no provider prefix
    "openrouter/anthropic/claude-haiku-5-5",
    # Controls and the other temperature-rejecting families.
    "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "bedrock/us.anthropic.claude-sonnet-4-6",
    "bedrock/us.anthropic.claude-sonnet-5-5",
    "bedrock/global.anthropic.claude-opus-4-8",
    "bedrock/us.anthropic.claude-opus-5",
    # Nova: prompt cache with the profile prefix only.
    "bedrock/us.amazon.nova-micro-v1:0",
    "bedrock/amazon.nova-micro-v1:0",
    # Gemini: temperature allowlisted; Flex only under vertex_ai/.
    "vertex_ai/gemini-3.5-flash-lite",
    "gemini/gemini-3.5-flash-lite",
    "openrouter/google/gemini-3.5-flash-lite",
    # Neither cache nor any quirk (retro#650).
    "bedrock/qwen.qwen3-32b-v1:0",
    # Claude on Vertex AI (Daatan/platform#69): the ids the vertex-claude-*.conf drop-ins set. Same
    # quirks as their Bedrock twins, plus the prompt cache via the "vertex_ai/claude-" marker. No
    # vertex_location kwarg here: claude_vertex_location is empty by default.
    "vertex_ai/claude-haiku-5-5@default",
    "vertex_ai/claude-haiku-4-5@20251001",
    "vertex_ai/claude-sonnet-5-5@default",
]


def _slug(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "_", model)


@pytest.mark.parametrize("model", QUIRK_MODELS)
async def test_llm_quirk_matrix(rec, model):
    payload = {}
    for name, extra in (("structured", {}), ("structured_thinking", {"thinking": True}),
                        ("structured_flex", {"flex": True, "flex_timeout": 25})):
        await llm.complete_structured(model, GatekeeperOutput, "fixture prompt", max_tokens=100, timeout=30,
                                      cached_prefix="fixture prefix", **extra)
        payload[name] = rec.take()
    await llm.complete_text_once_with_usage(model, "fixture prompt", system="fixture system", max_tokens=100,
                                            temperature=0, timeout=30)
    payload["text"] = rec.take()
    _assert_golden(f"quirks/{_slug(model)}", payload)


# ── model quirks in the registry (retro#1102 step 4) ─────────────────────────

# The one quirk pipeline/models.yaml holds: `temperature`, `ok` or `ignore`, per normalised id.
# tm/llm.py decides by the entry when the called id has one (step 4b), and by its name lists for
# an id the registry does not list (a caller's /forecast or /llm `model`, REQUEST_MODEL_MAP's
# keys, an openrouter/ or gemini/ route), so the two must agree on every id, or one model is
# treated two ways depending on how it is named. Flipping an entry also changes what the goldens
# above send for that model, so they fail with it.
_TEMPERATURE_RULES = {"ok", "ignore"}


def _golden_model_ids(*subdirs: str) -> set[str]:
    """Every `model` the goldens send: "" is the default goldens, else a subdirectory. Never jev/:
    Jev's `model` is a Jev-API model name, not a litellm id."""
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                found.add(v) if k == "model" and isinstance(v, str) else walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for sub in subdirs:
        assert sub != "jev"
        for path in sorted((GOLDEN_DIR / sub).glob("*.json")):
            walk(json.loads(path.read_text(encoding="utf-8")))
    return found


# Not a chat model: Jev is a typed-judgment API (retro#840), its id is not a litellm route.
_NOT_CHAT_MODEL_KEYS = {"JEV_MODEL"}


def _dropin_model_ids() -> set[str]:
    """Every chat model a committed drop-in sets, applied in the live goldens or not
    (GATEKEEPER_SHADOW_MODEL is not): each `*_MODEL`, each id of a comma-separated `*_MODELS`
    (POOL_DIGEST_SHADOW_MODELS), and REQUEST_MODEL_MAP's values, the ids we send (its keys are
    the caller's)."""
    ids: set[str] = set()
    for service in ("oracle-api", "truthmachine"):
        for key, value in _dropin_env(service).items():
            if key in _NOT_CHAT_MODEL_KEYS:
                continue
            if key == "REQUEST_MODEL_MAP":
                ids |= set(json.loads(value).values())
            elif key.endswith("_MODEL"):
                ids.add(value)
            elif key.endswith("_MODELS"):
                ids |= {m.strip() for m in value.split(",") if m.strip()}
    return ids


def _role_and_live_model_ids() -> set[str]:
    """Each role's model, and every model the default and live/ goldens send or a drop-in sets."""
    roles = {role.model for role in mr.registry().roles.values() if role.model}
    return roles | _golden_model_ids("", "live") | _dropin_model_ids()


def test_the_live_model_ids_are_found():
    """Each id source finds something, so the checks below are not vacuous, and Jev stays out."""
    assert {role.model for role in mr.registry().roles.values() if role.model}
    assert _golden_model_ids("live") and _dropin_model_ids()
    jev = {_dropin_env(service).get(key)
           for service in ("oracle-api", "truthmachine") for key in _NOT_CHAT_MODEL_KEYS}
    assert jev - {None}, "no drop-in sets JEV_MODEL any more: is _NOT_CHAT_MODEL_KEYS stale?"
    assert not jev & _role_and_live_model_ids()


def test_every_role_and_live_model_has_a_temperature_rule():
    reg = mr.registry()
    missing = sorted(m for m in _role_and_live_model_ids()
                     if "temperature" not in reg.models.get(mr.normalize_model_id(m), {}))
    assert missing == [], (
        f"no temperature rule in pipeline/models.yaml for {missing}. Add one under `models:`, "
        "keyed by the normalised id (tm.model_registry.normalize_model_id): `rule: ignore` where "
        "tm/llm.py's _TEMPERATURE_REJECTING_MARKERS match the id, else `rule: ok`, with a `note` "
        "naming the evidence (a probe, or the calls already sent).")


def test_temperature_rules_are_ok_or_ignore():
    """`reject` would stop the service from starting once a role that sends a temperature points
    at the model; `rename` and `hook` have no meaning for it."""
    reg = mr.registry()
    other = {key: rules["temperature"]["rule"] for key, rules in reg.models.items()
             if "temperature" in rules and rules["temperature"]["rule"] not in _TEMPERATURE_RULES}
    assert other == {}


def test_the_registry_and_llm_agree_on_temperature():
    """A listed id `ignore`s temperature exactly where tm/llm.py's name lists drop it, and
    tm/llm.py's one decision point (`_set_temperature`) sends it exactly where the entry says,
    else where the name lists say. Checked on every entry and on every id a role, a drop-in or
    any golden (quirks/ included) names."""
    reg = mr.registry()
    ids = _role_and_live_model_ids() | _golden_model_ids("quirks") | set(reg.models)
    wrong = {}
    for model in sorted(ids):
        rule = reg.models.get(mr.normalize_model_id(model), {}).get("temperature")
        by_name = "omits" if llm._model_rejects_temperature(model) else "sends"
        kwargs: dict = {}
        llm._set_temperature(kwargs, model, 0)
        sent = "sends" if "temperature" in kwargs else "omits"
        wanted = by_name if rule is None else ("omits" if rule["rule"] == "ignore" else "sends")
        if sent != wanted or wanted != by_name:
            wrong[model] = {"entry": rule and rule["rule"], "name lists": by_name, "llm.py": sent}
    assert wrong == {}, f"models.yaml vs tm/llm.py: {wrong}"


# ── Jev (raw httpx, outside litellm) ─────────────────────────────────────────

def _question_shape(questions: dict) -> dict:
    """Question ids with their keys; the per-sentence selection ids collapse to one ``s<i>``."""
    return {re.sub(r"^s\d+$", "s<i>", qid): sorted(q) for qid, q in questions.items()}


JEV_CASES = ["typesafe", "openrouter", "clef-flash", "clef", "gemini-decision", "legacy",
             "legacy_openrouter_dropin"]
# Headers our code sets. httpx adds its own (user-agent, accept-encoding, ...), which an httpx bump
# may change with no change of ours, so those are left out.
_JEV_OWN_HEADERS = {"authorization", "content-type", "x-goog-api-key"}


def test_jev_cases_cover_every_provider():
    """A new PROVIDERS entry must come with a golden."""
    assert set(JEV_CASES) - {"legacy", "legacy_openrouter_dropin"} == set(js.PROVIDERS)


@pytest.mark.parametrize("provider", JEV_CASES)
async def test_jev_request(monkeypatch, provider):
    """One pass-1 call per provider: the selection request plus the per-question negation request."""
    if provider == "legacy_openrouter_dropin":  # infra/oracle-api.service.d/jev-openrouter.conf
        monkeypatch.setattr(api_settings, "jev_shadow_api_url", "https://openrouter.ai/api/v1/systemone")
        monkeypatch.setattr(api_settings, "jev_model", "typesafe/jev-1.13")
    elif provider != "legacy":
        monkeypatch.setattr(api_settings, "jev_provider", provider)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-fixture")
    js._NEG_CACHE.clear()
    js._SERVED.clear()
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append({
            "method": request.method,
            "url": f"{request.url.scheme}://{request.url.host}{request.url.path}",
            "header_names": sorted(h for h in request.headers.keys() if h in _JEV_OWN_HEADERS),
            "json_keys": sorted(body),
            "model": body.get("model"),
            "state_keys": sorted(body.get("state") or {}),
            "questions": _question_shape(body.get("questions") or {}),
            # Gemini Decision 1 (retro#1188) carries the state as a JSON string in `input`.
            **({"input_keys": sorted(json.loads(body["input"]))} if "input" in body else {}),
        })
        answers = {k: {"type": "noul", "noul": 0.5} for k in body.get("questions") or {}}
        return httpx.Response(200, json={"model": body.get("model"), "answers": answers,
                                         "usage": {"input_tokens": 1}})

    out = await js.jev_pass1(text=ARTICLE, question=QUESTION, api_key="k", transport=httpx.MockTransport(handler))
    js._NEG_CACHE.clear()
    assert "err" not in out and "skip" not in out, out
    _assert_golden(f"jev/{provider}", {"requests": sorted(seen, key=lambda s: json.dumps(s, sort_keys=True))})


# ── the gatekeeper's lanes each send their own role's params ─────────────────

# tm/gatekeeper.py's one call line serves three roles, named by the caller's `role`. They hold the
# same values today, so no golden (and no mutation of one role) can tell a swapped role from the
# right one. Here each role gets different values and each lane must send its own.
_DISTINCT = {"gatekeeper_batch": (201, 0.1, 91), "gatekeeper_forecast": (202, 0.2, 92),
             "relevance": (203, 0.3, 93)}


@pytest.fixture
def distinct_gate_params(monkeypatch):
    raw = yaml.safe_load(mr.find_file().read_text(encoding="utf-8"))
    for role, (max_tokens, temperature, timeout_s) in _DISTINCT.items():
        raw["roles"][role]["params"] = {"max_tokens": max_tokens, "temperature": temperature}
        raw["roles"][role]["timeout_ms"] = timeout_s * 1000
    reg = mr.parse(raw)
    monkeypatch.setattr(model_roles, "registry", lambda: reg)


def _sent(calls: list[dict]) -> set[tuple]:
    return {(c["max_tokens"], c["temperature"], c["timeout"]) for c in calls}


async def test_each_gatekeeper_lane_sends_its_own_roles_params(rec, monkeypatch, distinct_gate_params):
    batch, forecast, relevance = (_DISTINCT[r] for r in ("gatekeeper_batch", "gatekeeper_forecast",
                                                         "relevance"))
    await _batch_lane(monkeypatch, rec)
    assert _sent(rec.role("gatekeeper")) == {batch}
    rec.calls.clear()

    # /forecast, and its shadow, which sends the live gate's kwargs (role included) verbatim.
    shadowed: list[dict] = []
    monkeypatch.setattr(forecaster, "fire_gatekeeper_shadow",
                        lambda **kw: shadowed.append(kw["call_kwargs"]))
    monkeypatch.setattr(api_settings, "gatekeeper_shadow_model", "test/shadow-model")
    await _forecast_lane(monkeypatch, rec)
    assert _sent(rec.role("gatekeeper")) == {forecast}
    assert [kw["role"] for kw in shadowed] == ["gatekeeper_forecast"]
    rec.calls.clear()

    # /relevance: the ordinary call, a Flex attempt and its fallback, the cached call, and the
    # ordinary call after a rejected cache.
    client = TestClient(app)
    body = {"claim": QUESTION, "article_text": ARTICLE, "source_name": "Fixture Times",
            "article_date": "2026-11-01"}

    def post(short_form: bool) -> list[dict]:
        r = client.post("/relevance", json={**body, "short_form": short_form}, headers=HEADERS)
        assert r.status_code == 200, r.text
        return rec.take()

    flex_sent = (relevance[0], relevance[1], _FLEX_TIMEOUT)
    monkeypatch.setattr(api_settings, "relevance_flex_enabled", False)
    assert _sent(post(False) + post(True)) == {relevance}
    monkeypatch.setattr(api_settings, "relevance_flex_enabled", True)
    rec.fail_flex = True
    calls = post(True)
    rec.fail_flex = False
    assert [_sent([c]) for c in calls] == [{flex_sent}, {relevance}]
    monkeypatch.setattr(api_settings, "relevance_flex_enabled", False)
    stub = _StubCache()
    stub.model = api_settings.relevance_model or tm_settings.gatekeeper_model
    monkeypatch.setattr(main_module, "_relevance_cache", stub)
    calls = post(True)
    assert [c["path"] for c in calls] == ["cached"] and _sent(calls) == {relevance}
    rec.fail_cached = True
    calls = post(True)
    rec.fail_cached = False
    assert [c["path"] for c in calls] == ["cached", "structured"] and _sent(calls) == {relevance}
