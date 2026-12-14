"""The settlement match gate (retro#388, retro#360) — shadow first, now enforcing.

Three things are under test, and the third is the one that matters.

**The prompt payload** must carry the verbatim quote, not just the claim
summary. That is the whole point: on the incident this gate exists for, the
claim summaries read as the outcome (*"The United States has agreed to grant
Ukraine a license…"*) while the quotes said the decider had *announced* it
(*"Trump said the US will grant Ukraine a licence"*). A gate that only sees
summaries sees nothing wrong.

**Parsing fails open.** An unreachable model, a timeout or an unparseable reply
must never suppress a pin — an LLM outage silently changing published numbers
is a worse failure than the one being fixed.

**Shadow means shadow.** With ``settlement_verifier_enforce`` off, a NO verdict
changes nothing at all. That is what made it safe to enable in prod and measure
against the pins we already have ground truth for, before it was allowed to
act. The measurement is in, ``enforce`` now defaults **on** (2026-08-03,
``docs/ORACLE_VARIABLES.md`` §2.1), and the shadow path stays under test because
it is still one env var away and is what a rollback returns to.

Both flag defaults are pinned below: they are the whole safety contract, and a
silent flip either way is exactly the change that should never pass review
unnoticed.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from forecast_api import forecaster
from forecast_api.config import settings as api_settings
from forecast_api.models import (
    ArticleInput,
    ClaimDetail,
    ForecastRequest,
    PoolAggregateRequest,
    PoolSourceInput,
)
from forecast_api.settlement_verifier import (
    SettlementVote,
    Verdict,
    build_prompt,
    parse_verdict,
)
from tm.models import ExtractionOutput, GatekeeperOutput, PredictionExtraction


_FRESH = (date.today() - timedelta(days=1)).isoformat()
_FRESH_EVENT = (date.today() - timedelta(days=2)).isoformat()
_BODY = (
    "Fixture article body for the match-gate suite; the gatekeeper and extractor "
    "are stubbed, so no model reads it. "
) * 3
_TITLES = [
    "Harbour quartz meridian dispatch",
    "Lantern cobalt thicket bulletin",
]


class TestPrompt:
    def test_the_quote_is_in_the_payload_not_just_the_claim(self):
        prompt = build_prompt(
            "Will the United States grant Ukraine a licence to produce Patriot systems?",
            [SettlementVote(
                outlet="pravda.com.ua",
                claim="The United States has agreed to grant Ukraine a license to produce Patriot systems.",
                quote="Trump said the US will grant Ukraine a licence to produce Patriot missiles.",
                event_date="2026-07-08",
            )],
        )
        assert "will grant" in prompt, (
            "the tense that makes this an announcement lives in the quote; a payload "
            "carrying only the claim summary cannot answer the question being asked"
        )
        assert "pravda.com.ua" in prompt
        assert "2026-07-08" in prompt

    def test_a_missing_quote_is_simply_absent(self):
        prompt = build_prompt("Will it happen?", [
            SettlementVote(outlet=None, claim="It happened.", quote=None, event_date=None),
        ])
        assert "It happened." in prompt
        assert "reported as" not in prompt


class TestParsing:
    def test_clean_json(self):
        v = parse_verdict('{"settles": false, "reason": "announcement, not the act"}')
        assert (v.settles, v.errored) == (False, False)
        assert "announcement" in v.reason

    def test_json_wrapped_in_prose_or_fences(self):
        v = parse_verdict('Here is my answer:\n```json\n{"settles": true, "reason": "reported as done"}\n```')
        assert (v.settles, v.errored) == (True, False)

    @pytest.mark.parametrize("text", ["", "no idea", '{"settles": "false"}', "{not json}"])
    def test_anything_unparseable_fails_open(self, text):
        v = parse_verdict(text)
        assert v.settles is True, "an unreadable verdict must never read as a veto"
        assert v.errored is True


def _patch(monkeypatch, claims, *, verdict: Verdict | None = None):
    async def fake_gate(**kwargs):
        return (GatekeeperOutput(
            is_prediction=True, reason="fixture gate",
            prediction_count_estimate=len(claims), relevance_score=1.0,
        ), {"total_tokens": 0})

    async def fake_extract(**kwargs):
        return (ExtractionOutput(predictions=list(claims)), {"total_tokens": 0})

    monkeypatch.setattr(forecaster, "check_is_prediction", fake_gate)
    monkeypatch.setattr(forecaster, "extract_predictions", fake_extract)
    monkeypatch.setattr(forecaster, "get_credibility_weight", lambda sid: 1.0)
    # Clustering out of scope: fake_extract hands BOTH articles the same claims
    # list, which the settlement count reads as syndication (one cluster = one
    # vote, retro#372) and the pin this suite needs would never fire. The
    # cluster count has its own coverage (test_settlement_revalidation
    # .TestClusterCountedVotes, matrix C19).
    monkeypatch.setattr(api_settings, "cluster_jaccard_threshold", 1.1)
    calls: list[tuple] = []
    if verdict is not None:
        async def fake_verify(question, votes, **kwargs):
            calls.append((question, list(votes)))
            return verdict
        monkeypatch.setattr(forecaster, "verify_settlement", fake_verify)
    return calls


def _settling_claim(i: int) -> PredictionExtraction:
    return PredictionExtraction(
        quote=f"Officials said the step will be taken, variant {i}.",
        claim=f"The step has been taken, variant {i}.",
        stance=1.0, certainty=0.95, settled=True, event_date=_FRESH_EVENT,
        evidence_class="reported_fact",
    )


async def _run(monkeypatch, question: str, *, verdict: Verdict | None = None, enforce: bool = False):
    calls = _patch(monkeypatch, [_settling_claim(1)], verdict=verdict)
    monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
    monkeypatch.setattr(api_settings, "settlement_verifier_enforce", enforce)
    resp = await forecaster.run_forecast(ForecastRequest(
        question=question,
        articles=[
            ArticleInput(
                url=f"https://source-{i}.example.test/story",
                title=_TITLES[i - 1],
                snippet=f"Fixture snippet long enough to be usable, variant {i}.",
                source=f"source-{i}", published_date=_FRESH, text=_BODY,
            )
            for i in (1, 2)
        ],
    ))
    return resp, calls


class TestShadowMode:
    async def test_a_no_verdict_changes_nothing(self, monkeypatch):
        resp, calls = await _run(
            monkeypatch, "[gate-shadow] Will the step be taken?",
            verdict=Verdict(settles=False, reason="the decider only announced it"),
        )
        assert resp.settled is True, "shadow mode must not act on the verdict"
        assert resp.mean == pytest.approx(api_settings.settlement_stance)
        assert len(calls) == 1, "…but it must still have asked"

    async def test_the_verifier_sees_the_settling_claims_and_their_quotes(self, monkeypatch):
        _resp, calls = await _run(
            monkeypatch, "[gate-payload] Will the step be taken?",
            verdict=Verdict(settles=True, reason="reported as done"),
        )
        _question, votes = calls[0]
        assert votes, "the settling votes must reach the verifier"
        assert all(v.quote for v in votes)


class TestEnforcement:
    async def test_a_no_verdict_suppresses_the_pin(self, monkeypatch):
        resp, _calls = await _run(
            monkeypatch, "[gate-enforce] Will the step be taken?",
            verdict=Verdict(settles=False, reason="announced, not carried out"),
            enforce=True,
        )
        assert resp.settled is False
        assert resp.mean != pytest.approx(api_settings.settlement_stance)

    async def test_the_vetoed_rows_still_vote_as_ordinary_evidence(self, monkeypatch):
        """A vetoed settlement is a demotion, not a deletion — the articles are
        still evidence about the claim, they just may not pin it."""
        resp, _calls = await _run(
            monkeypatch, "[gate-demote] Will the step be taken?",
            verdict=Verdict(settles=False, reason="adjacent event"),
            enforce=True,
        )
        assert resp.articles_used == 2
        assert resp.mean > 0, "two stance-1.0 rows still pool positive after the veto"

    async def test_an_errored_verdict_never_suppresses(self, monkeypatch):
        resp, _calls = await _run(
            monkeypatch, "[gate-errored] Will the step be taken?",
            verdict=Verdict(settles=True, reason="verifier call failed", errored=True),
            enforce=True,
        )
        assert resp.settled is True

    async def test_a_yes_verdict_leaves_the_pin_alone(self, monkeypatch):
        resp, _calls = await _run(
            monkeypatch, "[gate-yes] Will the step be taken?",
            verdict=Verdict(settles=True, reason="the outcome is reported as done"),
            enforce=True,
        )
        assert resp.settled is True
        assert resp.mean == pytest.approx(api_settings.settlement_stance)


class TestFallbackToGatesOnVerifierError:
    """retro#691 — the deterministic gates as a fail-open BACKSTOP, not a
    general override. Only reachable when every verifier sample errored;
    `_log_semantic_gate_shadow` itself is stubbed here since its own gate
    logic is covered by test_settlement_semantic_shadow.py — these tests are
    only about how `_apply_settlement_match_gate` uses its return value.
    """

    async def test_off_by_default_still_fails_open_on_error(self, monkeypatch):
        monkeypatch.setattr(forecaster, "_log_semantic_gate_shadow", lambda *a, **kw: True)
        resp, _calls = await _run(
            monkeypatch, "[gate-fallback-off] Will the step be taken?",
            verdict=Verdict(settles=True, reason="verifier call failed", errored=True),
            enforce=True,
        )
        assert resp.settled is True, "fallback flag defaults off — errors stay fail-open"

    async def test_on_and_gates_would_block_suppresses_the_pin(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_semantic_gates_fallback_enforce", True)
        monkeypatch.setattr(forecaster, "_log_semantic_gate_shadow", lambda *a, **kw: True)
        resp, _calls = await _run(
            monkeypatch, "[gate-fallback-block] Will the step be taken?",
            verdict=Verdict(settles=True, reason="verifier call failed", errored=True),
            enforce=True,
        )
        assert resp.settled is False

    async def test_on_but_gates_survive_still_fails_open(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_semantic_gates_fallback_enforce", True)
        monkeypatch.setattr(forecaster, "_log_semantic_gate_shadow", lambda *a, **kw: False)
        resp, _calls = await _run(
            monkeypatch, "[gate-fallback-survive] Will the step be taken?",
            verdict=Verdict(settles=True, reason="verifier call failed", errored=True),
            enforce=True,
        )
        assert resp.settled is True

    async def test_fallback_never_overrides_a_healthy_verifier(self, monkeypatch):
        """The gates disagree with a real (non-errored) verdict here — the
        verifier's own answer must still win. The fallback is scoped to the
        all-samples-errored case only, never a general gates-vs-verifier
        override (n=58 shows gates alone miss 73% of what the healthy
        verifier catches)."""
        monkeypatch.setattr(api_settings, "settlement_semantic_gates_fallback_enforce", True)
        monkeypatch.setattr(forecaster, "_log_semantic_gate_shadow", lambda *a, **kw: True)
        resp, _calls = await _run(
            monkeypatch, "[gate-fallback-healthy] Will the step be taken?",
            verdict=Verdict(settles=True, reason="reported as done", errored=False),
            enforce=True,
        )
        assert resp.settled is True

    async def test_fallback_is_inert_when_verifier_disabled(self, monkeypatch):
        """`settlement_verifier_enabled=False` skips the verifier call entirely
        (and the shadow log) before the fallback branch is ever reached."""
        monkeypatch.setattr(api_settings, "settlement_semantic_gates_fallback_enforce", True)
        monkeypatch.setattr(forecaster, "_log_semantic_gate_shadow", lambda *a, **kw: True)
        calls = _patch(monkeypatch, [_settling_claim(1)])
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", False)
        monkeypatch.setattr(api_settings, "settlement_verifier_enforce", True)
        resp = await forecaster.run_forecast(ForecastRequest(
            question="[gate-fallback-disabled] Will the step be taken?",
            articles=[
                ArticleInput(
                    url=f"https://source-{i}.example.test/story", title=_TITLES[i - 1],
                    snippet=f"Fixture snippet long enough to be usable, variant {i}.",
                    source=f"source-{i}", published_date=_FRESH, text=_BODY,
                )
                for i in (1, 2)
            ],
        ))
        assert resp.settled is True
        assert calls == []


class TestItSkipsRatherThanGuesses:
    async def test_disabled_means_no_call_at_all(self, monkeypatch):
        calls = _patch(monkeypatch, [_settling_claim(1)],
                       verdict=Verdict(settles=False, reason="would veto"))
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", False)
        resp = await forecaster.run_forecast(ForecastRequest(
            question="[gate-off] Will the step be taken?",
            articles=[
                ArticleInput(
                    url=f"https://source-{i}.example.test/story", title=_TITLES[i - 1],
                    snippet=f"Fixture snippet long enough to be usable, variant {i}.",
                    source=f"source-{i}", published_date=_FRESH, text=_BODY,
                )
                for i in (1, 2)
            ],
        ))
        assert resp.settled is True
        assert calls == []

    async def test_the_recompute_path_without_a_question_skips(self, monkeypatch):
        """`/pool/aggregate` had no reason to carry the claim text until now.
        Without it the gate cannot run — and must say so rather than guess."""
        called: list[int] = []

        async def fake_verify(*_a, **_kw):
            called.append(1)
            return Verdict(settles=False, reason="should never be reached")

        monkeypatch.setattr(forecaster, "verify_settlement", fake_verify)
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_verifier_enforce", True)

        resp = await forecaster.run_pool_aggregate(PoolAggregateRequest(
            sources=[
                PoolSourceInput(
                    stance=0.95, certainty=0.95, credibility_weight=1.0,
                    relevance_score=1.0, evidence_weight=1.0, published_date=_FRESH,
                    settled=True, settlement_event_date=_FRESH_EVENT,
                ),
                PoolSourceInput(
                    stance=0.9, certainty=0.95, credibility_weight=1.0,
                    relevance_score=1.0, evidence_weight=1.0, published_date=_FRESH,
                    settled=True, settlement_event_date=_FRESH_EVENT,
                ),
            ],
        ))
        assert resp.settled is True
        assert called == []

    async def test_a_row_with_no_claim_detail_skips(self, monkeypatch):
        """Legacy rows carry no per-claim data (F1/retro#364 is recent and was
        not backfilled). No claims means nothing to check, which is not the same
        as a failed check."""
        called: list[int] = []

        async def fake_verify(*_a, **_kw):
            called.append(1)
            return Verdict(settles=False, reason="should never be reached")

        monkeypatch.setattr(forecaster, "verify_settlement", fake_verify)
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_verifier_enforce", True)

        resp = await forecaster.run_pool_aggregate(PoolAggregateRequest(
            question="Will the step be taken?",
            sources=[
                PoolSourceInput(
                    stance=0.95, certainty=0.95, credibility_weight=1.0,
                    relevance_score=1.0, evidence_weight=1.0, published_date=_FRESH,
                    settled=True, settlement_event_date=_FRESH_EVENT,
                ),
                PoolSourceInput(
                    stance=0.9, certainty=0.95, credibility_weight=1.0,
                    relevance_score=1.0, evidence_weight=1.0, published_date=_FRESH,
                    settled=True, settlement_event_date=_FRESH_EVENT,
                ),
            ],
        ))
        assert resp.settled is True
        assert called == []


# Deliberately dissimilar wording per row: the recompute path collapses
# syndicated near-duplicates on claims_detail-derived text BEFORE pooling
# (retro#458 Phase 3, syndication_title_similarity=0.8), and two rows that
# differ only by an index read as one wire story re-hosted — one vote, no pin.
_POOL_CLAIMS = [
    ("The harbour accord was ratified by the assembly yesterday",
     "Delegates confirmed the harbour accord passed its final reading"),
    ("A cobalt export statute took effect across the federation at noon",
     "Customs officials began enforcing the new cobalt statute at midday"),
]


def _pool_request(question: str, *, variant: str = "a") -> PoolAggregateRequest:
    """A recompute-path request whose rows carry the per-claim layer the gate
    needs. `variant` changes the claim text — i.e. the vote-set — without
    changing the question."""
    return PoolAggregateRequest(
        question=question,
        sources=[
            PoolSourceInput(
                url=f"https://source-{i}.example.test/{variant}",
                stance=0.95, certainty=0.95, credibility_weight=1.0,
                relevance_score=1.0, evidence_weight=1.0, published_date=_FRESH,
                settled=True, settlement_event_date=_FRESH_EVENT,
                claims_detail=[ClaimDetail(
                    claim=f"{claim}, variant {variant}.",
                    quote=f"{quote}, variant {variant}.",
                    stance=1.0, certainty=0.95, settled=True, event_date=_FRESH_EVENT,
                )],
            )
            for i, (claim, quote) in enumerate(_POOL_CLAIMS)
        ],
    )


class TestVerdictStore:
    """retro#532: decide once, remember, never re-roll an unchanged input.

    Exercised through `/pool/aggregate` — the recompute path daatan replays —
    because that is exactly where the re-roll ratchet lived. The store is
    off suite-wide (conftest) and pointed at a tmp_path here, so nothing
    leaks between tests or runs.
    """

    @pytest.fixture(autouse=True)
    def _store_on(self, monkeypatch, tmp_path):
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_verifier_enforce", True)
        monkeypatch.setattr(api_settings, "settlement_verdict_cache_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_verdict_cache_path", tmp_path / "verdicts")
        # Same rationale as _patch: the fixture rows' near-identical claim text
        # would cluster as syndication (one vote, retro#372) and the pin this
        # suite needs would never fire.
        monkeypatch.setattr(api_settings, "cluster_jaccard_threshold", 1.1)

    def _stub_verify(self, monkeypatch, verdicts: list[Verdict]) -> list:
        """Each call consumes the next scripted verdict; the last one repeats."""
        calls: list = []

        async def fake_verify(question, votes, **kwargs):
            v = verdicts[min(len(calls), len(verdicts) - 1)]
            calls.append(v)
            return v

        monkeypatch.setattr(forecaster, "verify_settlement", fake_verify)
        return calls

    async def test_an_unchanged_vote_set_is_decided_once(self, monkeypatch):
        calls = self._stub_verify(monkeypatch, [Verdict(settles=True, reason="reported as done")])
        first = await forecaster.run_pool_aggregate(_pool_request("[store-once] Will the step be taken?"))
        second = await forecaster.run_pool_aggregate(_pool_request("[store-once] Will the step be taken?"))
        assert (first.settled, second.settled) == (True, True)
        assert len(calls) == 1, "the second recompute must reuse the decision, not re-roll it"

    async def test_a_veto_is_sticky(self, monkeypatch):
        """The ratchet, killed: a NO cannot be out-rolled by recomputing until
        it flips — the exact mechanism behind the 1-True/31-False latched pin."""
        calls = self._stub_verify(monkeypatch, [
            Verdict(settles=False, reason="announced, not carried out"),
            Verdict(settles=True, reason="the lucky roll that must never be asked for"),
        ])
        first = await forecaster.run_pool_aggregate(_pool_request("[store-veto] Will the step be taken?"))
        second = await forecaster.run_pool_aggregate(_pool_request("[store-veto] Will the step be taken?"))
        assert (first.settled, second.settled) == (False, False)
        assert len(calls) == 1

    async def test_a_changed_vote_set_rolls_fresh(self, monkeypatch):
        calls = self._stub_verify(monkeypatch, [Verdict(settles=False, reason="precursor only")])
        await forecaster.run_pool_aggregate(_pool_request("[store-votes] Will the step be taken?", variant="a"))
        await forecaster.run_pool_aggregate(_pool_request("[store-votes] Will the step be taken?", variant="b"))
        assert len(calls) == 2, "new evidence is a new decision — a stale veto must not outlive its vote-set"

    async def test_a_model_switch_keeps_the_previous_models_verdicts(self, monkeypatch):
        """retro#1225: with the carry-over set, a veto the old verifier model remembered is not
        re-decided by the new model (the flip would pin for good), and it is copied to the new
        model's key so it holds after the setting is removed."""
        calls = self._stub_verify(monkeypatch, [
            Verdict(settles=False, reason="announced, not carried out"),
            Verdict(settles=True, reason="the new model's roll that must never be asked for"),
        ])
        monkeypatch.setattr(api_settings, "settlement_verifier_model", "vertex_ai/old-judge")
        first = await forecaster.run_pool_aggregate(_pool_request("[carry] Will the step be taken?"))
        monkeypatch.setattr(api_settings, "settlement_verifier_model", "vertex_ai/new-judge")
        monkeypatch.setattr(api_settings, "settlement_verdict_carryover_model", "vertex_ai/old-judge")
        second = await forecaster.run_pool_aggregate(_pool_request("[carry] Will the step be taken?"))
        monkeypatch.setattr(api_settings, "settlement_verdict_carryover_model", None)
        third = await forecaster.run_pool_aggregate(_pool_request("[carry] Will the step be taken?"))
        assert (first.settled, second.settled, third.settled) == (False, False, False)
        assert len(calls) == 1

    async def test_a_model_switch_without_carry_over_rolls_fresh(self, monkeypatch):
        calls = self._stub_verify(monkeypatch, [Verdict(settles=False, reason="precursor only")])
        monkeypatch.setattr(api_settings, "settlement_verifier_model", "vertex_ai/old-judge")
        await forecaster.run_pool_aggregate(_pool_request("[no-carry] Will the step be taken?"))
        monkeypatch.setattr(api_settings, "settlement_verifier_model", "vertex_ai/new-judge")
        await forecaster.run_pool_aggregate(_pool_request("[no-carry] Will the step be taken?"))
        assert len(calls) == 2

    async def test_carry_over_does_not_reach_a_changed_vote_set(self, monkeypatch):
        """New evidence is decided by the current model even with the carry-over set."""
        calls = self._stub_verify(monkeypatch, [Verdict(settles=False, reason="precursor only")])
        monkeypatch.setattr(api_settings, "settlement_verifier_model", "vertex_ai/old-judge")
        await forecaster.run_pool_aggregate(_pool_request("[carry-votes] Will the step be taken?", variant="a"))
        monkeypatch.setattr(api_settings, "settlement_verifier_model", "vertex_ai/new-judge")
        monkeypatch.setattr(api_settings, "settlement_verdict_carryover_model", "vertex_ai/old-judge")
        await forecaster.run_pool_aggregate(_pool_request("[carry-votes] Will the step be taken?", variant="b"))
        assert len(calls) == 2

    async def test_the_verifier_call_gets_the_stage_overrides(self, monkeypatch):
        """retro#1225: the cap and thinking level a Gemini verifier needs reach the call."""
        seen: list[dict] = []

        async def fake_verify(question, votes, **kwargs):
            seen.append(kwargs)
            return Verdict(settles=True, reason="reported as done")

        monkeypatch.setattr(forecaster, "verify_settlement", fake_verify)
        await forecaster.run_pool_aggregate(_pool_request("[overrides-off] Will the step be taken?"))
        assert (seen[-1]["max_tokens"], seen[-1]["reasoning_effort"]) == (None, None)
        monkeypatch.setattr(api_settings, "settlement_verifier_max_tokens", 2000)
        monkeypatch.setattr(api_settings, "settlement_verifier_reasoning_effort", "low")
        await forecaster.run_pool_aggregate(_pool_request("[overrides-on] Will the step be taken?"))
        assert (seen[-1]["max_tokens"], seen[-1]["reasoning_effort"]) == (2000, "low")

    @staticmethod
    def _prompt_fps(caplog) -> list[str]:
        import re
        return [
            m.group(1) for r in caplog.records
            if (m := re.search(r"event=settlement_verifier .* prompt=([0-9a-f]{12}) ", r.getMessage()))
        ]

    async def test_log_line_carries_a_prompt_fingerprint(self, monkeypatch, caplog):
        """retro#835: two rolls of the same question can be told apart by their input —
        same vote-set → same fingerprint, a changed vote-set → a different one."""
        self._stub_verify(monkeypatch, [Verdict(settles=True, reason="reported as done")])
        with caplog.at_level("WARNING", logger="forecast_api.forecaster"):
            await forecaster.run_pool_aggregate(_pool_request("[fp] Will the step be taken?", variant="a"))
            await forecaster.run_pool_aggregate(_pool_request("[fp] Will the step be taken?", variant="a"))
            await forecaster.run_pool_aggregate(_pool_request("[fp] Will the step be taken?", variant="b"))
        fps = self._prompt_fps(caplog)
        assert len(fps) == 3
        assert fps[0] == fps[1], "an unchanged vote-set must log the same fingerprint (cached or not)"
        assert fps[0] != fps[2], "a changed vote-set must log a different fingerprint"

    async def test_prompt_fingerprint_is_logged_without_the_store(self, monkeypatch, caplog):
        """The fingerprint must not depend on the verdict cache being enabled."""
        monkeypatch.setattr(api_settings, "settlement_verdict_cache_enabled", False)
        self._stub_verify(monkeypatch, [Verdict(settles=True, reason="reported as done")])
        with caplog.at_level("WARNING", logger="forecast_api.forecaster"):
            await forecaster.run_pool_aggregate(_pool_request("[fp-nostore] Will the step be taken?"))
        assert len(self._prompt_fps(caplog)) == 1

    async def test_a_config_change_rolls_fresh(self, monkeypatch):
        calls = self._stub_verify(monkeypatch, [Verdict(settles=True, reason="reported as done")])
        await forecaster.run_pool_aggregate(_pool_request("[store-config] Will the step be taken?"))
        monkeypatch.setattr(api_settings, "settlement_quality_floor",
                            api_settings.settlement_quality_floor + 0.01)
        await forecaster.run_pool_aggregate(_pool_request("[store-config] Will the step be taken?"))
        assert len(calls) == 2, "a config change must miss the store, never reuse a stale verdict"

    async def test_an_errored_verdict_is_never_remembered(self, monkeypatch):
        """Fail-open must stay transient: caching it would turn one timeout
        into a permanent pin-keeper."""
        calls = self._stub_verify(monkeypatch, [
            Verdict(settles=True, reason="verifier call failed", errored=True),
        ])
        first = await forecaster.run_pool_aggregate(_pool_request("[store-err] Will the step be taken?"))
        second = await forecaster.run_pool_aggregate(_pool_request("[store-err] Will the step be taken?"))
        assert (first.settled, second.settled) == (True, True), "errored verdicts fail open, as before"
        assert len(calls) == 2, "…but nothing was remembered, so the next recompute asks again"

    async def test_majority_of_three_decides_and_is_remembered(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_verifier_votes", 3)
        calls = self._stub_verify(monkeypatch, [
            Verdict(settles=False, reason="announced, not carried out"),
            Verdict(settles=False, reason="announced, not carried out"),
            Verdict(settles=True, reason="the minority sample"),
        ])
        first = await forecaster.run_pool_aggregate(_pool_request("[store-kofn] Will the step be taken?"))
        second = await forecaster.run_pool_aggregate(_pool_request("[store-kofn] Will the step be taken?"))
        assert (first.settled, second.settled) == (False, False), "2-of-3 vetoes win over the outlier"
        assert len(calls) == 3, "three first-roll samples, then a hit — never four"

    async def test_a_roll_degraded_by_errors_is_not_remembered(self, monkeypatch):
        """One timeout inside a 3-sample roll: the surviving majority still
        decides THIS recompute, but a degraded decision procedure must not
        become permanent — the next recompute rolls all three again."""
        monkeypatch.setattr(api_settings, "settlement_verifier_votes", 3)
        calls = self._stub_verify(monkeypatch, [
            Verdict(settles=True, reason="verifier call failed", errored=True),
            Verdict(settles=False, reason="announced, not carried out"),
            Verdict(settles=False, reason="announced, not carried out"),
        ])
        first = await forecaster.run_pool_aggregate(_pool_request("[store-degraded] Will the step be taken?"))
        assert first.settled is False, "the two decided samples still veto this recompute"
        assert len(calls) == 3
        second = await forecaster.run_pool_aggregate(_pool_request("[store-degraded] Will the step be taken?"))
        assert second.settled is False
        assert len(calls) == 6, "nothing was remembered — the decision is re-taken in full"


class TestShippedDefaults:
    """The flag defaults ARE the safety contract — pin them explicitly.

    Read off the model fields rather than the live ``settings`` object: the
    suite's ``conftest.py`` sets ``SETTLEMENT_VERIFIER_ENABLED=false`` so no
    test run depends on Bedrock, so the instantiated value deliberately does
    not reflect what production ships.
    """

    def test_gate_ships_enabled(self):
        from forecast_api.config import ApiSettings
        assert ApiSettings.model_fields["settlement_verifier_enabled"].default is True

    def test_gate_ships_enforcing(self):
        """Flipped 2026-08-03 on the replay over all 33 published pins.

        5/5 on the pins with a known outcome, and all 11 vetoes on active pins
        reviewed by hand (docs/ORACLE_VARIABLES.md §2.1). Turning this back off
        is a rollback to shadow, not a config tidy-up.
        """
        from forecast_api.config import ApiSettings
        assert ApiSettings.model_fields["settlement_verifier_enforce"].default is True

    def test_verdict_store_ships_enabled(self):
        """retro#532: without the store, an unchanged vote-set is re-rolled on
        every recompute against a one-way latch — a ratchet that latches any
        question on its first lucky YES. Off is the legacy behaviour, and a
        deliberate rollback, not a tidy-up."""
        from forecast_api.config import ApiSettings
        assert ApiSettings.model_fields["settlement_verdict_cache_enabled"].default is True

    def test_first_decisions_ship_with_majority_sampling(self):
        from forecast_api.config import ApiSettings
        default = ApiSettings.model_fields["settlement_verifier_votes"].default
        assert default == 3
        assert default % 2 == 1, "an even sample count can tie, and a tie decides nothing"
