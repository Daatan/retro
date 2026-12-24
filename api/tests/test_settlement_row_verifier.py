"""The second reading of settlement-voting rows (retro#1197; retro#1223 fixes B and D).

Mark's decision, 2026-12-14: every row that casts a settlement vote is read a second time
before the pool is aggregated. A row that does not decide the question is "disputed": its vote is
not counted, both readings are kept, and the caller is told by URL so it can show the row as
neutral and leave it out of scoring. A row that is right but too early is "early": it loses its
vote and nothing else.

What this suite pins:

- **Off means off, shadow means shadow.** Both flags ship off. With the row verifier enabled
  but not enforcing, verdicts are asked and remembered and nothing a caller sees changes.
- **The two cases that motivated it.** A stray vote that blocked a correct pin as a conflict
  (maariv 1397510 / meduza, retro#1223 cases 1 and 2) is disputed and the pin goes through; a
  meaningless vote that one convincing vote carried past ``settlement_min_sources`` (the Brent
  pin, case 4) is disputed and the pin does not fire.
- **Only a complete decision acts.** An errored, split or timeout-degraded roll, a row with no
  claim detail and a row past this request's budget are all "unchecked": the vote stands and a
  pin resting on it still goes through the set-level gate, as it does today.
- **Both paths.** ``/pool/aggregate`` (what daatan publishes from) and live ``/forecast``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Optional

import pytest

from forecast_api import forecaster
from forecast_api.config import ApiSettings
from forecast_api.config import settings as api_settings
from forecast_api.models import (
    ArticleInput,
    ClaimDetail,
    ForecastRequest,
    PoolAggregateRequest,
    PoolSourceInput,
)
from forecast_api.settlement_row_reader import (
    RowAnswer,
    RowArticle,
    build_row_prompt,
    parse_row_answers,
)
from forecast_api.settlement_verifier import SettlementVote, Verdict

from .test_settlement_verifier import _BODY, _FRESH, _TITLES, _patch, _settling_claim


def _days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


_EVENT = _days_ago(10)

# Deliberately dissimilar wording per row: the recompute path collapses syndicated
# near-duplicates on claims_detail-derived text before pooling, and two rows that read as one
# wire story are one vote.
_NO_ROWS = [
    ("The assembly rejected the harbour accord in its final vote",
     "Delegates voted the harbour accord down at the final reading"),
    ("Regulators formally withdrew the cobalt statute before it took effect",
     "The ministry announced that the cobalt statute was scrapped outright"),
]
_YES_ROWS = [
    ("The harbour accord was ratified by the assembly yesterday",
     "Delegates confirmed the harbour accord passed its final reading"),
    ("A cobalt export statute took effect across the federation at noon",
     "Customs officials began enforcing the new cobalt statute at midday"),
    ("The lantern bridge toll was abolished by decree this morning",
     "Drivers crossed the lantern bridge free of charge after the decree"),
]
# The row the second reader does not accept: it points one way at full confidence and says
# nothing that settles the question (a festival, not a ratification).
_STRAY = ("Crowds gathered for a street festival near the harbour",
          "Musicians played late into the night at the harbour festival")
_STRAY_MARK = "festival"


def _row(
    i: int, claim: str, quote: str, *, stance: float, published: str = _FRESH,
    detail: bool = True, event: Optional[str] = _EVENT, settled: bool = True,
) -> PoolSourceInput:
    return PoolSourceInput(
        url=f"https://row-{i}.example.test/story",
        stance=stance, certainty=0.95, credibility_weight=1.0,
        relevance_score=1.0, evidence_weight=1.0, published_date=published,
        settled=settled, settlement_event_date=event if settled else None,
        claims_detail=[ClaimDetail(
            claim=f"{claim}.", quote=f"{quote}.",
            stance=1.0 if stance >= 0 else -1.0, certainty=0.95, settled=settled,
            event_date=event if settled else None,
        )] if detail else None,
    )


def _request(question: str, rows: list[PoolSourceInput]) -> PoolAggregateRequest:
    return PoolAggregateRequest(question=question, sources=rows)


def _conflict_pool(question: str) -> PoolAggregateRequest:
    """Two NO votes and one stray YES vote: the maariv/meduza shape."""
    rows = [_row(i, c, q, stance=-0.95) for i, (c, q) in enumerate(_NO_ROWS)]
    rows.append(_row(9, *_STRAY, stance=0.95))
    return _request(question, rows)


def _brent_pool(question: str) -> PoolAggregateRequest:
    """One convincing YES vote and one meaningless YES vote: the Brent shape."""
    return _request(question, [
        _row(0, *_YES_ROWS[0], stance=0.95),
        _row(9, *_STRAY, stance=0.95),
    ])


@dataclass
class _Call:
    votes: list[SettlementVote]
    answer: Optional[str]
    row: bool = False


@dataclass
class _Reader:
    """Stands in for both model calls: `verify_settlement` (the set-level gate) and
    `read_settled_rows`, where each article of a batch is recorded as its own call. A "yes" or
    "no" from the row reader is written as the Verdict the set-level gate would give; `early`
    is a RowAnswer, and an errored Verdict leaves the article unread."""
    decide: Callable[[list[SettlementVote], int], Verdict | RowAnswer]
    calls: list[_Call] = field(default_factory=list)
    batches: list[list[RowArticle]] = field(default_factory=list)
    ended: list[bool] = field(default_factory=list)

    async def read_rows(self, question, articles, *, answer, deadline, ended, **kwargs):
        self.batches.append(list(articles))
        self.ended.append(ended)
        out = {}
        for i, article in enumerate(articles):
            self.calls.append(_Call(list(article.votes), answer, row=True))
            got = self.decide(list(article.votes), len(self.calls))
            if isinstance(got, Verdict):
                if got.errored:
                    continue
                got = RowAnswer("yes" if got.settles else "no", got.reason)
            out[i] = got
        return out

    async def __call__(self, question, votes, **kwargs):
        self.calls.append(_Call(list(votes), kwargs.get("answer")))
        return self.decide(list(votes), len(self.calls))

    @property
    def row_calls(self) -> list[_Call]:
        return [c for c in self.calls if c.row]

    @property
    def set_calls(self) -> list[_Call]:
        return [c for c in self.calls if not c.row]


def _stray_disputed(votes: list[SettlementVote], _n: int) -> Verdict:
    if len(votes) == 1 and _STRAY_MARK in votes[0].claim:
        return Verdict(settles=False, reason="a festival does not settle a ratification")
    return Verdict(settles=True, reason="reported as done")


def _reader(monkeypatch, decide=_stray_disputed) -> _Reader:
    reader = _Reader(decide)
    monkeypatch.setattr(forecaster, "verify_settlement", reader)
    monkeypatch.setattr(forecaster, "read_settled_rows", reader.read_rows)
    return reader


def _readings(resp) -> dict[str, tuple[str, str]]:
    return {r.url: (r.state, r.reason) for r in resp.settlement_readings}


@pytest.fixture(autouse=True)
def _prod_like(monkeypatch, tmp_path):
    """The set-level gate as prod runs it (enabled, enforcing), the verdict store on a fresh
    tmp_path, and the row verifier enforcing unless a test says otherwise."""
    monkeypatch.setattr(api_settings, "settlement_verifier_enabled", True)
    monkeypatch.setattr(api_settings, "settlement_verifier_enforce", True)
    monkeypatch.setattr(api_settings, "settlement_verdict_cache_enabled", True)
    monkeypatch.setattr(api_settings, "settlement_verdict_cache_path", tmp_path / "verdicts")
    monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", True)
    monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", True)
    # Same rationale as test_settlement_verifier: fixture claims are short and would otherwise
    # cluster as one story (one vote, retro#372), and no pin this suite needs would fire.
    monkeypatch.setattr(api_settings, "cluster_jaccard_threshold", 1.1)


def _off(monkeypatch) -> None:
    monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", False)
    monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", False)


class TestShippedDefaults:
    def test_both_flags_ship_off(self):
        fields = ApiSettings.model_fields
        assert fields["settlement_row_verifier_enabled"].default is False
        assert fields["settlement_row_verifier_enforce"].default is False
        assert fields["settlement_row_verifier_max_new"].default == 10
        assert fields["settlement_row_verifier_cap_disputed"].default is False
        assert fields["settlement_row_verifier_disputed_cap"].default == 0.3
        assert fields["settlement_row_verifier_max_tokens"].default == 4000


class TestOffAndShadow:
    async def test_off_asks_nothing_and_lists_nothing(self, monkeypatch):
        _off(monkeypatch)
        reader = _reader(monkeypatch)
        resp = await forecaster.run_pool_aggregate(_conflict_pool("[row-off] Will the accord pass?"))
        assert reader.row_calls == []
        assert resp.settlement_readings == []
        assert resp.settled is False, "the stray vote still blocks the pin as a conflict"

    async def test_shadow_reads_and_remembers_but_changes_nothing(self, monkeypatch, caplog):
        question = "[row-shadow] Will the accord pass?"
        _off(monkeypatch)
        _reader(monkeypatch)
        baseline = await forecaster.run_pool_aggregate(_conflict_pool(question))

        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", True)
        reader = _reader(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=forecaster.logger.name):
            shadow = await forecaster.run_pool_aggregate(_conflict_pool(question))
        assert len(reader.row_calls) == 3
        assert shadow.model_dump() == baseline.model_dump()
        disputed = [r for r in caplog.records if "event=settlement_row_reading state=disputed" in r.getMessage()]
        assert len(disputed) == 1 and "enforced=False" in disputed[0].getMessage()
        assert any("event=settlement_row_readings" in r.getMessage() for r in caplog.records)

        again = await forecaster.run_pool_aggregate(_conflict_pool(question))
        assert len(reader.row_calls) == 3, "remembered verdicts are reused, so enforce starts warm"
        assert again.model_dump() == baseline.model_dump()


class TestEnforce:
    async def test_a_stray_vote_is_disputed_and_the_conflict_clears(self, monkeypatch, caplog):
        """retro#1223 cases 1 and 2: one stray YES vote among NO votes suppressed a correct NO pin
        as a conflict. Read on its own it is disputed, and the NO pin goes through."""
        reader = _reader(monkeypatch)
        with caplog.at_level(logging.INFO, logger=forecaster.logger.name):
            resp = await forecaster.run_pool_aggregate(_conflict_pool("[row-conflict] Will the accord pass?"))
        assert resp.settled is True and resp.mean < 0
        readings = _readings(resp)
        assert readings["https://row-9.example.test/story"][0] == "disputed"
        assert readings["https://row-0.example.test/story"][0] == "accepted"
        assert readings["https://row-1.example.test/story"][0] == "accepted"
        assert reader.set_calls == [], "every pin vote was accepted: the set is not asked again"
        assert any("reason=rows_verified" in r.getMessage() for r in caplog.records)

    async def test_one_convincing_vote_no_longer_carries_a_meaningless_one(self, monkeypatch):
        """retro#1223 case 4 (Brent): asked about as a set, one real ratification carried a
        festival past settlement_min_sources. Asked about one by one, the festival is disputed,
        one vote is left, and nothing pins."""
        question = "[row-brent] Will the accord be ratified?"
        _off(monkeypatch)
        reader = _reader(monkeypatch)
        before = await forecaster.run_pool_aggregate(_brent_pool(question))
        assert before.settled is True and len(reader.set_calls) == 1

        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", True)
        after = await forecaster.run_pool_aggregate(_brent_pool(question))
        assert after.settled is False
        assert _readings(after)["https://row-9.example.test/story"] == (
            "disputed", "a festival does not settle a ratification",
        )

    async def test_each_row_is_asked_in_its_own_direction(self, monkeypatch):
        """Same sign is not enough: the reader is asked whether the row's facts settle the
        question THE ROW'S way, so a NO row is asked about NO even inside a YES-leaning pool."""
        reader = _reader(monkeypatch)
        await forecaster.run_pool_aggregate(_conflict_pool("[row-direction] Will the accord pass?"))
        by_claim = {c.votes[0].claim: c.answer for c in reader.row_calls}
        assert by_claim[f"{_STRAY[0]}."] == "YES"
        assert {by_claim[f"{c}."] for c, _ in _NO_ROWS} == {"NO"}

    async def test_a_disputed_verdict_is_sticky(self, monkeypatch):
        reader = _reader(monkeypatch)
        question = "[row-sticky] Will the accord pass?"
        await forecaster.run_pool_aggregate(_conflict_pool(question))
        reader.decide = lambda votes, n: Verdict(settles=True, reason="the lucky re-roll")
        again = await forecaster.run_pool_aggregate(_conflict_pool(question))
        assert len(reader.row_calls) == 3, "a remembered dispute is never re-rolled"
        assert _readings(again)["https://row-9.example.test/story"][0] == "disputed"

    async def test_a_settled_bit_the_reader_rejects_is_disputed_whatever_the_stance(self, monkeypatch):
        """The maariv 1397510 addendum: a row whose stance nobody disputes but whose facts do
        not settle the question is disputed. Here every row agrees in sign; the reader rejects
        one as not settling, and the pin no longer rests on it."""
        stray = _row(9, *_STRAY, stance=0.95)
        rows = [_row(0, *_YES_ROWS[0], stance=0.95), _row(1, *_YES_ROWS[1], stance=0.95), stray]
        _reader(monkeypatch)
        resp = await forecaster.run_pool_aggregate(_request("[row-same-sign] Will the accord pass?", rows))
        assert resp.settled is True
        assert _readings(resp)[stray.url][0] == "disputed"


class TestStoreAcrossFlags:
    def test_the_row_flags_are_not_in_the_verdict_key(self, monkeypatch):
        """Merging this (flags off) and later flipping them must not orphan a single remembered
        verdict: the set-level vetoes daatan's one-way latch depends on, or the store the shadow
        day warmed."""
        before = forecaster._settlement_config_fingerprint()
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", False)
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", False)
        monkeypatch.setattr(api_settings, "settlement_row_verifier_max_new", 3)
        assert forecaster._settlement_config_fingerprint() == before

    async def test_enforce_after_a_shadow_day_asks_nothing_new(self, monkeypatch):
        """The rollout as the runbook describes it: shadow fills the store, enforce acts on it."""
        question = "[row-warm] Will the accord pass?"
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", False)
        reader = _reader(monkeypatch)
        shadow = await forecaster.run_pool_aggregate(_conflict_pool(question))
        assert shadow.settled is False and len(reader.row_calls) == 3

        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", True)
        enforced = await forecaster.run_pool_aggregate(_conflict_pool(question))
        assert len(reader.row_calls) == 3, "every row verdict came from the store"
        assert enforced.settled is True and enforced.mean < 0
        assert _readings(enforced)["https://row-9.example.test/story"][0] == "disputed"

    async def test_a_remembered_set_veto_still_stands_when_every_row_is_accepted(self, monkeypatch):
        """Accepting each row skips a NEW roll about the set, never a remembered one: a veto the
        set-level gate already stored for this exact vote-set (retro#532, and the retro#1225
        carry-over) keeps the pin off."""
        question = "[row-set-veto] Will the accord be ratified?"
        rows = [_row(i, c, q, stance=0.95) for i, (c, q) in enumerate(_YES_ROWS[:2])]

        def set_says_no(votes, n):
            if len(votes) > 1:
                return Verdict(settles=False, reason="announced, not carried out")
            return Verdict(settles=True, reason="reported as done")

        _off(monkeypatch)
        reader = _reader(monkeypatch, set_says_no)
        before = await forecaster.run_pool_aggregate(_request(question, rows))
        assert before.settled is False and len(reader.set_calls) == 1

        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", True)
        after = await forecaster.run_pool_aggregate(_request(question, rows))
        assert {s for s, _ in _readings(after).values()} == {"accepted"}
        assert after.settled is False
        assert len(reader.set_calls) == 1, "the stored veto is read, not re-rolled"


class TestUnchecked:
    async def test_an_errored_reader_leaves_the_vote_and_the_set_gate_decides(self, monkeypatch):
        def decide(votes, n):
            if len(votes) == 1:
                return Verdict(settles=True, reason="timeout", errored=True)
            return Verdict(settles=True, reason="reported as done")
        reader = _reader(monkeypatch, decide)
        question = "[row-errored] Will the accord pass?"
        rows = [_row(i, c, q, stance=0.95) for i, (c, q) in enumerate(_YES_ROWS[:2])]
        resp = await forecaster.run_pool_aggregate(_request(question, rows))
        assert resp.settled is True
        assert {s for s, _ in _readings(resp).values()} == {"unchecked"}
        assert len(reader.set_calls) == 1, "a pin on unchecked votes still goes through the set gate"
        await forecaster.run_pool_aggregate(_request(question, rows))
        assert len(reader.row_calls) == 4, "an errored reading is not remembered"

    async def test_a_split_or_degraded_roll_does_not_act(self, monkeypatch):
        """Three samples, NO / NO / error: a majority, but not the decision procedure that was
        configured. Not acted on and not remembered. Then two samples split one each: a tie."""
        monkeypatch.setattr(api_settings, "settlement_verifier_votes", 3)
        script = {
            1: Verdict(settles=False, reason="not settling"),
            2: Verdict(settles=False, reason="not settling"),
            3: Verdict(settles=True, reason="timeout", errored=True),
        }
        reader = _reader(monkeypatch, lambda votes, n: script.get(n, Verdict(settles=False, reason="later")))
        row = _row(9, *_STRAY, stance=0.95)
        # The legacy row has nothing to read, so the stray row draws samples 1-3.
        pool = _request("[row-degraded] Will the accord pass?", [
            row, _row(0, *_YES_ROWS[0], stance=0.95, detail=False),
        ])
        resp = await forecaster.run_pool_aggregate(pool)
        assert _readings(resp)[row.url][0] == "unchecked"
        await forecaster.run_pool_aggregate(pool)
        assert len(reader.row_calls) == 6, "a degraded roll is not remembered"

        monkeypatch.setattr(api_settings, "settlement_verifier_votes", 2)
        reader.calls.clear()
        reader.decide = lambda votes, n: Verdict(settles=n % 2 == 0, reason="split")
        tie = await forecaster.run_pool_aggregate(_request(
            "[row-tie] Will the accord pass?", [_row(9, *_STRAY, stance=0.95)],
        ))
        assert _readings(tie)[row.url][0] == "unchecked"

    async def test_a_row_without_claim_detail_is_unchecked(self, monkeypatch):
        reader = _reader(monkeypatch)
        legacy = _row(7, *_YES_ROWS[2], stance=0.95, detail=False)
        resp = await forecaster.run_pool_aggregate(_request(
            "[row-legacy] Will the accord pass?", [_row(0, *_YES_ROWS[0], stance=0.95), legacy],
        ))
        assert _readings(resp)[legacy.url] == ("unchecked", "no_claim_detail")
        assert resp.settled is True, "a legacy vote stands, as it did before"
        assert len(reader.row_calls) == 1

    async def test_the_budget_reads_the_newest_rows_first(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_row_verifier_max_new", 1)
        reader = _reader(monkeypatch)
        rows = [
            _row(i, c, q, stance=0.95, published=_days_ago(3 - i))
            for i, (c, q) in enumerate(_YES_ROWS)
        ]
        question = "[row-budget] Will the accord pass?"
        first = await forecaster.run_pool_aggregate(_request(question, rows))
        assert len(reader.row_calls) == 1
        assert _readings(first)[rows[2].url][0] == "accepted", "the newest row is read first"
        assert {_readings(first)[r.url] for r in rows[:2]} == {("unchecked", "budget")}
        assert len(reader.set_calls) == 1, "the pin rests on unchecked votes, so the set gate runs"

        second = await forecaster.run_pool_aggregate(_request(question, rows))
        assert [len(b) for b in reader.batches] == [1, 2], "one new row, beside the one already read"
        assert _readings(second)[rows[1].url][0] == "accepted"
        assert _readings(second)[rows[0].url] == ("unchecked", "budget")

    async def test_a_vote_revalidation_drops_is_not_asked_about(self, monkeypatch):
        reader = _reader(monkeypatch)
        undated = _row(5, *_YES_ROWS[2], stance=0.95, event=None)
        resp = await forecaster.run_pool_aggregate(_request(
            "[row-undated] Will the accord pass?",
            [_row(0, *_YES_ROWS[0], stance=0.95), _row(1, *_YES_ROWS[1], stance=0.95), undated],
        ))
        assert undated.url not in _readings(resp)
        assert len(reader.row_calls) == 2

    async def test_a_failure_leaves_the_flags_alone(self, monkeypatch, caplog):
        question = "[row-failure] Will the accord pass?"
        _off(monkeypatch)
        _reader(monkeypatch)
        baseline = await forecaster.run_pool_aggregate(_conflict_pool(question))

        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", True)
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", True)

        async def broken(*args, **kwargs):
            raise RuntimeError("store unreadable")
        monkeypatch.setattr(forecaster, "_stored_row_answer", broken)
        with caplog.at_level(logging.ERROR, logger=forecaster.logger.name):
            resp = await forecaster.run_pool_aggregate(_conflict_pool(question))
        assert resp.model_dump() == baseline.model_dump()
        assert any("event=settlement_row_readings outcome=error" in r.getMessage() for r in caplog.records)


def _spurs_pool(question: str, *, stray_stance: float = -0.95, stray_settled: bool = True):
    """The Spurs shape (retro#1223 case 3): an unpinned pool leaning YES, and one settled row
    at full NO confidence that reports a different event. One vote cannot pin, so dropping the
    vote alone changes nothing; only the stance decides how far that row drags the pool."""
    rows = [
        _row(i, c, q, stance=0.4, settled=False)
        for i, (c, q) in enumerate(_YES_ROWS)
    ]
    rows.append(_row(9, *_STRAY, stance=stray_stance, settled=stray_settled))
    return _request(question, rows)


class TestDisputedStanceCap:
    """Mark's choice B on retro#1197 (2026-12-15): a disputed row also has its stance clamped
    to ±0.3, a precursor's cap. Off by default, and acts only under enforce."""

    @pytest.fixture(autouse=True)
    def _cap_on(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_row_verifier_cap_disputed", True)

    async def _reference(self, monkeypatch, question: str, stance: float):
        """The same pool with the stray row already at ``stance`` and not settled, read by
        nobody: what the cap is supposed to reproduce."""
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", False)
        resp = await forecaster.run_pool_aggregate(
            _spurs_pool(question, stray_stance=stance, stray_settled=False),
        )
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enabled", True)
        return resp

    async def test_a_disputed_row_pulls_like_a_precursor(self, monkeypatch, caplog):
        question = "[row-cap] Will the accord pass?"
        _reader(monkeypatch)
        uncapped = await self._reference(monkeypatch, question, -0.95)
        capped_ref = await self._reference(monkeypatch, question, -0.3)
        with caplog.at_level(logging.WARNING, logger=forecaster.logger.name):
            resp = await forecaster.run_pool_aggregate(_spurs_pool(question))
        assert _readings(resp)["https://row-9.example.test/story"][0] == "disputed"
        assert resp.mean == pytest.approx(capped_ref.mean)
        assert resp.mean > uncapped.mean, "the disputed NO row drags the pool less"
        assert any("cap=0.3" in r.getMessage() for r in caplog.records
                   if "event=settlement_row_readings" in r.getMessage())

    async def test_without_the_cap_a_disputed_row_keeps_its_full_pull(self, monkeypatch):
        """The decision as first written: the vote goes, the stance stays (Spurs stays at 13)."""
        monkeypatch.setattr(api_settings, "settlement_row_verifier_cap_disputed", False)
        question = "[row-nocap] Will the accord pass?"
        _reader(monkeypatch)
        uncapped = await self._reference(monkeypatch, question, -0.95)
        resp = await forecaster.run_pool_aggregate(_spurs_pool(question))
        assert _readings(resp)["https://row-9.example.test/story"][0] == "disputed"
        assert resp.mean == pytest.approx(uncapped.mean)

    async def test_shadow_does_not_cap(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", False)
        question = "[row-cap-shadow] Will the accord pass?"
        _reader(monkeypatch)
        uncapped = await self._reference(monkeypatch, question, -0.95)
        resp = await forecaster.run_pool_aggregate(_spurs_pool(question))
        assert resp.mean == pytest.approx(uncapped.mean)

    async def test_an_accepted_row_is_not_capped(self, monkeypatch):
        question = "[row-cap-accepted] Will the accord pass?"
        _reader(monkeypatch, lambda votes, n: Verdict(settles=True, reason="reported as done"))
        uncapped = await self._reference(monkeypatch, question, -0.95)
        resp = await forecaster.run_pool_aggregate(_spurs_pool(question))
        assert _readings(resp)["https://row-9.example.test/story"][0] == "accepted"
        assert resp.mean == pytest.approx(uncapped.mean)


def _early(votes, n):
    return RowAnswer("early", "it can still change")


class TestEarly:
    """Right but too early: 116 of the 150 rows the first reader disputed on 2026-12-15."""

    async def test_an_early_row_loses_its_vote_and_nothing_else(self, monkeypatch):
        """The disputed-row cap is on, and an early row keeps its full stance: the pool gives the
        number it gives when the same rows never claimed to settle anything."""
        monkeypatch.setattr(api_settings, "settlement_row_verifier_cap_disputed", True)
        question = "[row-early] Will the accord be in force at the end of the year?"
        _reader(monkeypatch, _early)
        rows = [_row(i, c, q, stance=0.95) for i, (c, q) in enumerate(_YES_ROWS)]
        resp = await forecaster.run_pool_aggregate(_request(question, rows))
        assert resp.settled is False
        assert {s for s, _ in _readings(resp).values()} == {"early"}

        _off(monkeypatch)
        plain = [_row(i, c, q, stance=0.95, settled=False) for i, (c, q) in enumerate(_YES_ROWS)]
        reference = await forecaster.run_pool_aggregate(_request(question, plain))
        assert resp.mean == pytest.approx(reference.mean)

    async def test_early_is_remembered_as_early(self, monkeypatch):
        question = "[row-early-store] Will the accord pass?"
        reader = _reader(monkeypatch, _early)
        pool = _request(question, [_row(0, *_YES_ROWS[0], stance=0.95)])
        await forecaster.run_pool_aggregate(pool)
        reader.decide = lambda votes, n: Verdict(settles=True, reason="a re-roll")
        again = await forecaster.run_pool_aggregate(pool)
        assert len(reader.row_calls) == 1
        assert _readings(again)["https://row-0.example.test/story"] == ("early", "it can still change")

    async def test_an_early_row_is_read_again_once_the_question_has_ended(self, monkeypatch):
        question = "[row-early-ended] Will the accord be in force?"
        reader = _reader(monkeypatch, _early)
        rows = [_row(0, *_YES_ROWS[0], stance=0.95)]

        async def at(day: str):
            return await forecaster.run_pool_aggregate(PoolAggregateRequest(
                question=question, sources=rows, claim_deadline=_days_ago(3), as_of=day,
            ))
        await at(_days_ago(3))
        assert reader.ended == [False], "the deadline day itself is not over"
        reader.decide = lambda votes, n: Verdict(settles=True, reason="final now")
        after = await at(_days_ago(1))
        assert reader.ended == [False, True]
        assert _readings(after)["https://row-0.example.test/story"][0] == "accepted"


class TestReadTogether:
    async def test_rows_about_one_event_share_a_call_and_directions_do_not(self, monkeypatch):
        reader = _reader(monkeypatch)
        rows = [_row(i, c, q, stance=0.95) for i, (c, q) in enumerate(_YES_ROWS)]
        rows.append(_row(5, *_NO_ROWS[0], stance=-0.95))
        rows.append(_row(6, *_NO_ROWS[1], stance=-0.95, event=_days_ago(9)))
        await forecaster.run_pool_aggregate(_request("[row-together] Will the accord pass?", rows))
        assert sorted(len(b) for b in reader.batches) == [1, 1, 3]

    async def test_a_late_row_is_read_with_earlier_ones_and_only_it_is_decided(self, monkeypatch):
        question = "[row-late] Will the accord pass?"
        reader = _reader(monkeypatch)
        rows = [_row(i, c, q, stance=0.95) for i, (c, q) in enumerate(_YES_ROWS)]
        await forecaster.run_pool_aggregate(_request(question, rows[:2]))
        reader.batches.clear()
        reader.decide = lambda votes, n: Verdict(settles=False, reason="second time")
        resp = await forecaster.run_pool_aggregate(_request(question, rows))
        assert [len(b) for b in reader.batches] == [3]
        assert reader.batches[0][0].votes[0].claim == f"{_YES_ROWS[2][0]}."
        assert {u: s for u, (s, _) in _readings(resp).items()} == {
            rows[0].url: "accepted", rows[1].url: "accepted", rows[2].url: "disputed",
        }


class TestPromptAndReply:
    def test_the_prompt_shows_dates_and_the_rows_other_claims(self):
        article = RowArticle(
            "Example Post", "2026-12-10",
            (SettlementVote(None, "The vote passed.", "It passed 58 to 50.", "2026-12-09"),),
            ("The party left the coalition.",),
        )
        text = build_row_prompt(
            "Will it pass?", [article], answer="YES", deadline="2026-12-31T23:59:59Z", ended=False,
        )
        assert text.endswith(
            "QUESTION: Will it pass?\nQUESTION ENDS: 2026-12-31 (not yet)\nANSWER: YES\n\n"
            "ARTICLE 1 (Example Post, published 2026-12-10)\n"
            "- The vote passed. [2026-12-09]\n"
            '  quote: "It passed 58 to 50."\n'
            "- also says: The party left the coalition."
        )
        assert "QUESTION ENDS: no date" in build_row_prompt(
            "Will it pass?", [article], answer="YES", deadline=None, ended=False,
        )

    @pytest.mark.parametrize("text", ["", "no json", "{broken", '{"articles": 3}', '{"other": []}'])
    def test_a_bad_reply_reads_nothing(self, text):
        assert parse_row_answers(text, 2) == {}

    def test_only_clear_answers_count(self):
        got = parse_row_answers(
            'Here: {"articles": [{"n": 1, "answer": "Early", "reason": "r"}, {"n": 2, "answer": "maybe"},'
            ' {"n": 3, "answer": "yes"}, {"n": 3, "answer": "no"}, {"n": 9, "answer": "yes"}, 5]}', 3,
        )
        assert got == {0: RowAnswer("early", "r")}

    async def test_a_failed_call_reads_nothing(self, monkeypatch):
        from forecast_api import settlement_row_reader

        async def down(*args, **kwargs):
            raise TimeoutError("down")
        monkeypatch.setattr(settlement_row_reader, "complete_text_once", down)
        article = RowArticle(None, None, (SettlementVote(None, "c", None, None),))
        assert await settlement_row_reader.read_settled_rows(
            "q", [article], answer="YES", deadline=None, ended=False, model="m", timeout_s=1,
        ) == {}


class TestLivePath:
    async def _forecast(self, monkeypatch, question: str):
        _patch(monkeypatch, [_settling_claim(1)])
        return await forecaster.run_forecast(ForecastRequest(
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

    async def test_forecast_disputes_rows_and_lists_them_by_url(self, monkeypatch):
        reader = _reader(monkeypatch, lambda votes, n: Verdict(settles=False, reason="announced only"))
        resp = await self._forecast(monkeypatch, "[row-live] Will the step be taken?")
        assert resp.settled is False
        assert _readings(resp) == {
            f"https://source-{i}.example.test/story": ("disputed", "announced only") for i in (1, 2)
        }
        assert len(reader.row_calls) == 2 and reader.set_calls == []

    async def test_forecast_caps_disputed_rows(self, monkeypatch):
        disputed = lambda votes, n: Verdict(settles=False, reason="announced only")  # noqa: E731
        _reader(monkeypatch, disputed)
        full = await self._forecast(monkeypatch, "[row-live-nocap] Will the step be taken?")
        monkeypatch.setattr(api_settings, "settlement_row_verifier_cap_disputed", True)
        capped = await self._forecast(monkeypatch, "[row-live-cap] Will the step be taken?")
        assert {s for s, _ in _readings(capped).values()} == {"disputed"}
        assert 0 < capped.mean <= 0.3 + 1e-9 < full.mean

    async def test_forecast_shadow_lists_nothing_and_still_pins(self, monkeypatch):
        monkeypatch.setattr(api_settings, "settlement_row_verifier_enforce", False)
        monkeypatch.setattr(api_settings, "settlement_verifier_enabled", False)
        reader = _reader(monkeypatch, lambda votes, n: Verdict(settles=False, reason="announced only"))
        resp = await self._forecast(monkeypatch, "[row-live-shadow] Will the step be taken?")
        assert resp.settled is True
        assert resp.settlement_readings == []
        assert len(reader.row_calls) == 2
