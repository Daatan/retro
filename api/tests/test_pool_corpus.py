"""retro#1218: the frozen corpus of real pools and the offline what-if over it.

Three things are pinned here:

1. **The corpus replays to its own baselines.** Every record carries the number its pool
   gave when it was last stamped. A change to pool arithmetic or to a pool setting's
   default moves some of them, and this suite then names the real forecasts that moved.
   An intended move is restamped with ``scripts/pool_whatif.py rebaseline``, and the
   list it prints belongs in the PR.
2. **The replay is the production path, not a copy of it.** A pool with text, pushed
   through ``run_pool_aggregate``, and the same pool frozen and replayed, give one number.
3. **The file holds no article text.**
"""
from __future__ import annotations

import gzip
import json
from datetime import datetime
from pathlib import Path

import pytest

from forecast_api import pool_corpus as pc
from forecast_api.config import settings
from forecast_api.forecaster import run_pool_aggregate
from forecast_api.models import PoolAggregateRequest
from forecast_api.outlier_scan import build_pool_sources, frozen_clock, parse_record

CORPUS = Path(__file__).parent / "fixtures" / "pool_corpus" / "pools.jsonl.gz"


@pytest.fixture(scope="module")
def corpus() -> tuple[dict, list[pc.FrozenPool]]:
    return pc.read_corpus(CORPUS)


# ── 1. the committed corpus ─────────────────────────────────────────────────


def test_every_pool_replays_to_its_baseline(corpus):
    _header, pools = corpus
    moved = [
        (p.slug, p.baseline, now)
        for p in pools
        if (now := pc.baseline_of(pc.replay_pool(p))) != pytest.approx(p.baseline, abs=1e-6)
    ]
    if moved:
        lines = "\n".join(f"  {b} -> {n}  {name}" for name, b, n in moved[:30])
        pytest.fail(
            f"{len(moved)} of {len(pools)} real pools no longer give their stamped number:\n"
            f"{lines}\nIf the move is intended: `uv run python scripts/pool_whatif.py "
            "rebaseline`, and put its output in the PR.",
            pytrace=False,
        )


def test_corpus_is_a_real_sample(corpus):
    header, pools = corpus
    assert len(pools) >= 100
    assert header["rows"] == sum(len(p.rows) for p in pools)
    assert header["text_settings"] == pc.text_settings(), (
        "a dedup or cluster threshold changed: the frozen group ids no longer describe "
        "what production computes; rebuild the corpus from a fresh dump"
    )
    assert sum(1 for p in pools if p.baseline is not None) >= 0.9 * len(pools)
    assert any(p.cluster_ids and len(set(p.cluster_ids)) < len(p.cluster_ids) for p in pools)
    assert any(pc.replay_pool(p).settled for p in pools)


def test_corpus_still_matches_what_production_stored(corpus):
    """The baselines above compare this code with itself. This one ties the replay to the
    whole percents production stored for the same rosters, as counted when the corpus was
    built: a refactor that moves a real pool away from its published number fails here even
    if someone restamps the baselines."""
    header, pools = corpus
    assert pc.fidelity(pools) == header["stored_match_at_build"]
    assert header["stored_match_at_build"]["same"] >= 0.9 * len(pools)


def test_corpus_holds_no_article_text():
    with gzip.open(CORPUS, "rt", encoding="utf-8") as fh:
        header, *records = [json.loads(line) for line in fh]
    allowed = {
        "slug", "status", "at", "claim_direction", "claim_deadline", "claim_created_at",
        "claim_archetype", "stored_percent", "stored_settled", "rows_in", "cluster_ids",
        "event_key_ids", "rows", "baseline",
    }
    for rec in records:
        assert set(rec) == allowed
        for row in rec["rows"]:
            assert len(row) == len(pc.COLUMNS)
            assert all(not isinstance(v, str) or len(v) <= 80 for v in row)
            assert "/" not in (row[8] or "")


# ── 2. the replay is the production path ────────────────────────────────────

AT = "2026-08-10T12:00:00"


_TEXTS = [
    ("Parliament postponed the budget vote until autumn", "lawmakers agreed to delay the final reading"),
    ("Central bank kept interest rates unchanged", "the committee voted to hold the benchmark at four percent"),
    ("Coalition partner threatens to leave government", "party leader warned he would quit within weeks"),
    ("Opinion polls show opposition gaining ground", "a survey published Friday gave the bloc sixty one seats"),
    ("Court rejects petition against appointment", "judges ruled unanimously that the nomination stands"),
    ("Union calls nationwide strike over pensions", "workers will walk out Monday across every port"),
    ("Regulator fines airline for cancelled flights", "the watchdog imposed a penalty of nine million"),
    ("Mediators report progress in ceasefire talks", "negotiators exchanged drafts in Doha overnight"),
    ("Mayor resigns after audit findings", "the report described unexplained transfers from city funds"),
    ("Wheat harvest falls short of forecast", "farmers blamed drought across the southern plains"),
]


def _source(i: int, **over) -> dict:
    base = {
        "url": f"https://www.site{i}.example/story-{i}",
        "stance": 0.3,
        "certainty": 0.7,
        "credibilityWeight": 1.0,
        "relevanceScore": 0.8,
        "evidenceWeight": 0.6,
        "publishedAt": "2026-08-05",
        "settled": False,
        "settlementEventDate": None,
        "outletName": None,
        "claimsDetail": [{"claim": _TEXTS[i][0], "quote": _TEXTS[i][1], "stance": 0.3, "certainty": 0.7}],
    }
    base.update(over)
    return base


def _raw(sources: list[dict], **over) -> dict:
    base = {
        "pid": "cmtestinternalid0001", "slug": "a-test-forecast", "is_public": True,
        "claim": "Something testable happens before the deadline", "status": "ACTIVE",
        "claim_created_at": "2026-08-01T00:00:00", "claim_direction": "ARRIVAL",
        "claim_deadline": "2026-12-31", "claim_archetype": "DIFFUSE",
        "snapshot_id": "snap-1", "snapshot_created_at": AT, "kind": "evidence",
        "oracle_snapshot": {"mean": 60, "settled": False, "articlesUsed": len(sources), "sources": sources},
    }
    base.update(over)
    return base


_ECHO = [{
    "claim": "The minister announced the agreement was signed on Tuesday in Cairo",
    "quote": "the agreement was signed on Tuesday in Cairo, the minister announced to reporters",
    "stance": 0.8, "certainty": 0.8,
}]

POOLS = {
    "ordinary": [_source(i, stance=s, publishedAt=d) for i, (s, d) in enumerate(
        [(0.6, "2026-08-09"), (-0.4, "2026-07-01"), (0.2, "2026-08-01"), (0.5, None)])],
    "syndicated_and_echoed": [
        _source(1, stance=0.8, claimsDetail=_ECHO),
        _source(2, stance=0.8, claimsDetail=_ECHO, credibilityWeight=1.2),
        _source(3, stance=0.8, url="https://www.site1.example/story-1"),
        _source(4, stance=-0.5),
        _source(5, stance=-0.2, evidenceWeight=None),
    ],
    "settled": [
        _source(i, stance=0.97, certainty=0.95, settled=True, settlementEventDate="2026-08-06",
                publishedAt="2026-08-07")
        for i in range(4)
    ] + [_source(9, stance=-0.3)],
    # An undated "it did not happen" vote counts only once the deadline has passed: these
    # are demoted on the snapshot's date and would pin on a later one, so this case pins
    # the `today` the replay passes.
    "foreclosure_before_deadline": [
        _source(i, stance=-0.97, certainty=0.95, settled=True, settlementEventDate=None,
                publishedAt="2026-08-07")
        for i in range(4)
    ] + [_source(9, stance=0.3)],
    "off_topic": [_source(i, relevanceScore=0.05) for i in range(3)],
}


@pytest.mark.parametrize("name", sorted(POOLS))
async def test_replay_equals_the_recompute_path(name):
    raw = _raw(POOLS[name])
    rec, _ = parse_record(raw)
    sources, _, _ = build_pool_sources(rec.sources)
    with frozen_clock(datetime.fromisoformat(AT)):
        live = await run_pool_aggregate(PoolAggregateRequest(
            sources=sources, question=rec.claim, claim_direction=rec.claim_direction,
            claim_deadline=rec.claim_deadline, claim_created_at=rec.claim_created_at,
            claim_archetype=rec.claim_archetype,
        ))
    frozen, skip = pc.freeze_record(raw)
    assert skip is None
    replay = pc.replay_pool(pc.pool_from_record(frozen))
    if live.insufficient_data:
        assert (replay.percent, replay.reason) == (None, live.reason)
    else:
        assert replay.percent == pytest.approx((live.mean + 1) * 50, abs=0.006)
        assert replay.settled == live.settled
        assert replay.n == live.articles_used


def test_the_cases_above_cover_dedup_pin_and_abstention():
    by_name = {n: pc.freeze_record(_raw(rows))[0] for n, rows in POOLS.items()}
    echoed = by_name["syndicated_and_echoed"]
    assert len(echoed["rows"]) < echoed["rows_in"]
    assert pc.replay_pool(pc.pool_from_record(by_name["settled"])).settled
    assert pc.replay_pool(pc.pool_from_record(by_name["off_topic"])).percent is None


def test_freezing_keeps_the_site_and_drops_the_text():
    frozen, _ = pc.freeze_record(_raw(POOLS["ordinary"]))
    assert [row[8] for row in frozen["rows"]] == [f"site{i}.example" for i in range(4)]
    assert "Parliament" not in json.dumps(frozen)
    assert "story-" not in json.dumps(frozen)
    assert "cmtestinternalid0001" not in json.dumps(frozen)


@pytest.mark.parametrize("over,reason", [
    ({"is_public": False}, "not_public"),
    ({"status": "DRAFT"}, "unpublished"),
    ({"status": "VOID"}, "unpublished"),
    ({"slug": None}, "no_slug"),
])
def test_unpublished_forecasts_are_not_frozen(over, reason):
    assert pc.freeze_record(_raw(POOLS["ordinary"], **over)) == (None, reason)


# ── 3. overrides and the what-if ────────────────────────────────────────────


def test_overrides_apply_coerce_and_restore():
    before = (settings.recency_half_life_days, settings.settlement_revalidate)
    flipped = "false" if settings.settlement_revalidate else "true"
    with pc.settings_overrides({"recency_half_life_days": "5", "settlement_revalidate": flipped}) as applied:
        assert settings.recency_half_life_days == 5.0
        assert settings.settlement_revalidate is (not before[1])
        assert applied["recency_half_life_days"] == (before[0], 5.0)
    assert (settings.recency_half_life_days, settings.settlement_revalidate) == before


def test_overrides_restore_when_the_body_raises():
    before = settings.logit_clamp
    with pytest.raises(RuntimeError):
        with pc.settings_overrides({"logit_clamp": 0.2}):
            raise RuntimeError
    assert settings.logit_clamp == before


@pytest.mark.parametrize("overrides,message", [
    ({"no_such_setting": 1}, "unknown setting"),
    ({"cluster_jaccard_threshold": 0.5}, "cannot be varied offline"),
    ({"syndication_title_similarity": 0.5}, "cannot be varied offline"),
    ({"settlement_revalidate": "maybe"}, "expected true or false"),
])
def test_overrides_refuse_what_they_cannot_honour(overrides, message):
    before = settings.recency_half_life_days
    with pytest.raises(ValueError, match=message):
        with pc.settings_overrides({"recency_half_life_days": 3, **overrides}):
            pass
    assert settings.recency_half_life_days == before


def test_what_if_moves_real_pools_and_leaves_the_settings_alone(corpus):
    _header, pools = corpus
    before = settings.recency_half_life_days
    rows = pc.what_if(pools, {"recency_half_life_days": before / 2})
    assert settings.recency_half_life_days == before
    summary = pc.summarize(rows)
    assert summary["pools"] == len(pools)
    assert summary["moved"] > 0
    assert summary["lower"] + summary["higher"] == summary["moved"]
    for row, pool in zip(rows, pools):
        assert pc.baseline_of(row.before) == pytest.approx(pool.baseline, abs=1e-6)


def test_what_if_with_no_change_moves_nothing(corpus):
    _header, pools = corpus
    rows = pc.what_if(pools[:40], {"recency_half_life_days": settings.recency_half_life_days})
    assert not any(r.changed for r in rows)


# ── file format ─────────────────────────────────────────────────────────────


def test_write_is_byte_stable_and_round_trips(tmp_path):
    records, skips = pc.build_corpus([_raw(POOLS[n], slug=n) for n in sorted(POOLS)])
    assert skips == {}
    a, b = tmp_path / "a.gz", tmp_path / "b.gz"
    pc.write_corpus(a, records, source={"dump_at": "2026-08-10"})
    pc.write_corpus(b, records, source={"dump_at": "2026-08-10"})
    assert a.read_bytes() == b.read_bytes()
    header, pools = pc.read_corpus(a)
    assert [p.slug for p in pools] == sorted(POOLS)
    assert header["pools"] == len(POOLS)


def test_rebaseline_restamps_only_what_moved(tmp_path):
    records, _ = pc.build_corpus([_raw(POOLS[n], slug=n) for n in sorted(POOLS)])
    path = tmp_path / "c.gz"
    pc.write_corpus(path, records, source={})
    assert pc.rebaseline(path) == []
    with pc.settings_overrides({"recency_half_life_days": 2.0}):
        moved = pc.rebaseline(path)
        assert {p.slug for p, _ in moved} >= {"ordinary"}
        _header, pools = pc.read_corpus(path)
        assert all(pc.baseline_of(pc.replay_pool(p)) == p.baseline for p in pools)
    assert pc.rebaseline(path) != []


def test_read_refuses_a_file_with_other_columns(tmp_path):
    path = tmp_path / "bad.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps({"corpus": pc.CORPUS_VERSION, "columns": ["stance"], "pools": 0}) + "\n")
    with pytest.raises(ValueError, match="columns"):
        pc.read_corpus(path)
