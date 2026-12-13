"""A frozen corpus of real pools, and an offline what-if over it (retro#1218).

The question this answers: *which published numbers move, and by how much, if a pool
setting changes?* No database, no Oracul box, no model call.

**What is frozen.** One record per forecast: the roster its newest evidence snapshot was
pooled from, reduced to what the pool arithmetic reads. Per row that is the eight scalars
of `pool_row_arrays` plus the article's site (the host of its URL). The two inputs that are derived from article
text, the syndication dedup and the cluster and event-key ids, are computed once at build
time by the estimator's own functions and stored as their result (the surviving rows, and
integer ids). No claim text and no URL is stored.

**What a what-if can vary.** Any setting read by `pool_row_arrays`, `pool_kwargs_for_ids`
or `aggregate_pool`: the recency half-life and floor, the relevance floor, the logit clamp,
the settlement rules, the cluster and event-key discounts. It cannot vary the three text
thresholds the ids were frozen under (`TEXT_SETTINGS`); `settings_overrides` refuses them.
A setting applied when an article is extracted (the evidence-class weights, credibility)
is already inside the stored numbers, so overriding it moves nothing.

**Nothing here copies pool arithmetic.** `replay_pool` calls the functions
`run_pool_aggregate` calls, with the clock passed in (`ref_date` and `today` are the
snapshot's own date). It stops before the settlement match gate, which is the one step of
`/pool/aggregate` that can call a model, so a pool that reaches a pin is replayed as pinned
even where production's gate vetoed the pin. `PoolReplay.settled` says when that applies.

`source_ids` are replayed as `None`, as in production: daatan does not send `source_id`,
so the per-source cap, the harmonic discount and the strata balance treat every row as a
source of its own. A what-if on those settings shows what production would do with today's
payload, which is a per-row rule, not a per-outlet one. The stored site is there to read a
result by. A forecast is named by its public slug; daatan's internal id is not stored.
"""
from __future__ import annotations

import gzip
import io
import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Iterator, Mapping, Optional, Sequence

from .aggregation import aggregate_pool
from .config import settings
from .forecaster import (
    _question_hash,
    dedupe_pool_sources,
    pool_group_ids,
    pool_kwargs_for_ids,
    pool_row_arrays,
)
from .outlier_scan import build_pool_sources, parse_record, stance_to_percent

CORPUS_VERSION = 1

#: Column order of one stored row.
COLUMNS = (
    "stance", "certainty", "credibility_weight", "relevance_score", "evidence_weight",
    "published_date", "settled", "settlement_event_date", "site",
)

#: Settings that shaped the frozen dedup and group ids. A what-if cannot vary them.
TEXT_SETTINGS = ("syndication_title_similarity", "cluster_jaccard_threshold", "cluster_shingle_size")

#: Forecast statuses that were never published, or were withdrawn.
UNPUBLISHED_STATUSES = frozenset({"DRAFT", "PENDING_APPROVAL", "VOID"})


@dataclass(frozen=True)
class FrozenRow:
    """One pool row as `pool_row_arrays` reads it."""

    stance: float
    certainty: float
    credibility_weight: float
    relevance_score: float
    evidence_weight: Optional[float]
    published_date: Optional[str]
    settled: bool
    settlement_event_date: Optional[str]
    site: Optional[str]
    source_id: None = None


@dataclass(frozen=True)
class FrozenPool:
    slug: str
    status: Optional[str]
    at: str
    claim_direction: Optional[str]
    claim_deadline: Optional[str]
    claim_created_at: Optional[str]
    claim_archetype: Optional[str]
    stored_percent: Optional[float]
    stored_settled: Optional[bool]
    rows_in: int
    rows: tuple[FrozenRow, ...]
    cluster_ids: Optional[tuple[int, ...]]
    event_key_ids: Optional[tuple[int, ...]]
    baseline: Optional[float]

    @property
    def ref_date(self) -> str:
        return self.at[:10]


@dataclass(frozen=True)
class PoolReplay:
    """`percent` is the pooled mean on the 0–100 scale, unrounded and unclamped; `None`
    when the pool abstains (`reason` says why)."""

    percent: Optional[float]
    settled: bool
    reason: Optional[str]
    n: int


def replay_pool(pool: FrozenPool) -> PoolReplay:
    """Pool one frozen record under the current settings, at the record's own date."""
    arrays = pool_row_arrays(pool.rows, pool.ref_date)
    kwargs = pool_kwargs_for_ids(
        cluster_ids=pool.cluster_ids,
        event_key_ids=pool.event_key_ids,
        claim_direction=pool.claim_direction,
        claim_deadline=pool.claim_deadline,
        claim_created_at=pool.claim_created_at,
        claim_archetype=pool.claim_archetype,
        today=pool.ref_date,
        settlement_event_dates=arrays.settlement_dates,
        published_dates=arrays.published_dates,
        valve_weights=arrays.valve_weights,
        age_adjusted_weights=arrays.age_adjusted_weights,
        source_ids=arrays.source_ids,
    )
    agg = aggregate_pool(
        arrays.stances, arrays.weights, arrays.relevances, arrays.settled_flags, **kwargs,
    )
    if agg is None:
        return PoolReplay(None, False, "no_sources", 0)
    if agg.insufficient_reason is not None:
        return PoolReplay(None, False, agg.insufficient_reason, agg.n)
    return PoolReplay((agg.mean + 1.0) * 50.0, agg.settled, None, agg.n)


# ── Settings overrides ──────────────────────────────────────────────────────


def _coerce(name: str, raw: Any, current: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    if isinstance(current, bool):
        if raw.lower() in ("true", "1", "yes", "on"):
            return True
        if raw.lower() in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{name}: expected true or false, got {raw!r}")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, str):
        return raw
    raise ValueError(f"{name}: a {type(current).__name__} setting cannot be set from text")


@contextmanager
def settings_overrides(overrides: Mapping[str, Any]) -> Iterator[dict[str, tuple[Any, Any]]]:
    """Apply `{setting: value}` to the live settings object and restore it on exit. Yields
    `{setting: (before, after)}`. A string value is read as the setting's own type."""
    fields = type(settings).model_fields
    applied: dict[str, tuple[Any, Any]] = {}
    for name, raw in overrides.items():
        if name not in fields:
            raise ValueError(f"unknown setting {name!r}")
        if name in TEXT_SETTINGS:
            raise ValueError(
                f"{name} decides the dedup and group ids, which the corpus stores already "
                "computed; it cannot be varied offline"
            )
        before = getattr(settings, name)
        applied[name] = (before, _coerce(name, raw, before))
    try:
        for name, (_, after) in applied.items():
            setattr(settings, name, after)
        yield applied
    finally:
        for name, (before, _) in applied.items():
            setattr(settings, name, before)


# ── What-if ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WhatIfRow:
    slug: str
    rows: int
    before: PoolReplay
    after: PoolReplay

    @property
    def delta(self) -> Optional[float]:
        if self.before.percent is None or self.after.percent is None:
            return None
        return self.after.percent - self.before.percent

    @property
    def changed(self) -> bool:
        if self.delta is None:
            return self.before != self.after
        return abs(self.delta) > 1e-9 or self.before.settled != self.after.settled


def what_if(pools: Sequence[FrozenPool], overrides: Mapping[str, Any]) -> list[WhatIfRow]:
    """Replay every pool under the current settings and again under `overrides`."""
    before = [replay_pool(p) for p in pools]
    with settings_overrides(overrides):
        after = [replay_pool(p) for p in pools]
    return [WhatIfRow(p.slug, len(p.rows), b, a) for p, b, a in zip(pools, before, after)]


def summarize(rows: Sequence[WhatIfRow]) -> dict[str, Any]:
    deltas = [r.delta for r in rows if r.delta is not None]
    moved = [d for d in deltas if abs(d) > 1e-9]
    return {
        "pools": len(rows),
        "compared": len(deltas),
        "moved": len(moved),
        "moved_1pp": sum(1 for d in moved if abs(d) >= 1.0),
        "moved_5pp": sum(1 for d in moved if abs(d) >= 5.0),
        "lower": sum(1 for d in moved if d < 0),
        "higher": sum(1 for d in moved if d > 0),
        "mean_delta": round(sum(deltas) / len(deltas), 3) if deltas else None,
        "mean_abs_delta": round(sum(abs(d) for d in deltas) / len(deltas), 3) if deltas else None,
        "largest": round(max((abs(d) for d in deltas), default=0.0), 3),
        "pin_changed": sum(1 for r in rows if r.before.settled != r.after.settled),
        "abstention_changed": sum(
            1 for r in rows if (r.before.percent is None) != (r.after.percent is None)
        ),
    }


# ── Building the corpus from a production dump ──────────────────────────────


def _host(url: Optional[str]) -> Optional[str]:
    """The article's site: `https://www.ynet.co.il/a/b` → `ynet.co.il`."""
    host = (urlsplit(url or "").hostname or "").lower()
    return host.removeprefix("www.") or None


def freeze_record(raw: dict) -> tuple[Optional[dict], Optional[str]]:
    """One dumped forecast (`scan_outlier_estimates.py sql`) → one corpus record, or
    `(None, skip_reason)`. Runs the estimator's own dedup and grouping over the text, and
    keeps their result, not the text."""
    if raw.get("is_public") is False:
        return None, "not_public"
    if raw.get("status") in UNPUBLISHED_STATUSES:
        return None, "unpublished"
    if not raw.get("slug"):
        return None, "no_slug"
    rec, skip = parse_record(raw)
    if rec is None:
        return None, skip
    sources, _incomplete, _invalid = build_pool_sources(rec.sources)
    if not sources:
        return None, "no_usable_sources"
    kept = dedupe_pool_sources(sources)
    cluster_ids, event_key_ids = pool_group_ids(kept, _question_hash(rec.claim))
    return {
        "slug": raw["slug"],
        "status": rec.status,
        "at": rec.snapshot_created_at,
        "claim_direction": rec.claim_direction,
        "claim_deadline": rec.claim_deadline,
        "claim_created_at": rec.claim_created_at,
        "claim_archetype": rec.claim_archetype,
        "stored_percent": rec.stored_mean,
        "stored_settled": rec.stored_settled,
        "rows_in": len(sources),
        "cluster_ids": list(cluster_ids) if cluster_ids is not None else None,
        "event_key_ids": list(event_key_ids) if event_key_ids is not None else None,
        "rows": [
            [
                s.stance, s.certainty, s.credibility_weight, s.relevance_score,
                s.evidence_weight, s.published_date, 1 if s.settled else 0,
                s.settlement_event_date, _host(s.url),
            ]
            for s in kept
        ],
    }, None


def pool_from_record(rec: Mapping[str, Any]) -> FrozenPool:
    def ids(key: str) -> Optional[tuple[int, ...]]:
        value = rec.get(key)
        return tuple(value) if value is not None else None

    return FrozenPool(
        slug=rec["slug"],
        status=rec.get("status"),
        at=rec["at"],
        claim_direction=rec.get("claim_direction"),
        claim_deadline=rec.get("claim_deadline"),
        claim_created_at=rec.get("claim_created_at"),
        claim_archetype=rec.get("claim_archetype"),
        stored_percent=rec.get("stored_percent"),
        stored_settled=rec.get("stored_settled"),
        rows_in=rec.get("rows_in", len(rec["rows"])),
        rows=tuple(
            FrozenRow(
                stance=r[0], certainty=r[1], credibility_weight=r[2], relevance_score=r[3],
                evidence_weight=r[4], published_date=r[5], settled=bool(r[6]),
                settlement_event_date=r[7], site=r[8],
            )
            for r in rec["rows"]
        ),
        cluster_ids=ids("cluster_ids"),
        event_key_ids=ids("event_key_ids"),
        baseline=rec.get("baseline"),
    )


def baseline_of(replay: PoolReplay) -> Optional[float]:
    """The number stored beside a record and compared by the corpus test."""
    return None if replay.percent is None else round(replay.percent, 6)


def build_corpus(raws: Sequence[dict]) -> tuple[list[dict], dict[str, int]]:
    """Freeze every dumped forecast and stamp each record with its replay under the
    current settings. Returns `(records sorted by slug, skip counts)`."""
    records: list[dict] = []
    skips: dict[str, int] = {}
    for raw in raws:
        rec, skip = freeze_record(raw)
        if rec is None:
            skips[skip or "unknown"] = skips.get(skip or "unknown", 0) + 1
            continue
        rec["baseline"] = baseline_of(replay_pool(pool_from_record(rec)))
        records.append(rec)
    records.sort(key=lambda r: r["slug"])
    return records, skips


def fidelity(pools: Sequence[FrozenPool]) -> dict[str, int]:
    """How the replay compares with the whole percent production stored for the same
    roster. A pinned pool is counted apart: production's match gate may have vetoed a pin
    the replay keeps."""
    out = {"same": 0, "within_1": 0, "off": 0, "pin_differs": 0, "abstains": 0, "no_stored": 0}
    for p in pools:
        r = replay_pool(p)
        if p.stored_percent is None:
            out["no_stored"] += 1
        elif r.percent is None:
            out["abstains"] += 1
        elif bool(p.stored_settled) != r.settled:
            out["pin_differs"] += 1
        else:
            gap = abs(stance_to_percent(r.percent / 50.0 - 1.0) - p.stored_percent)
            out["same" if gap == 0 else "within_1" if gap <= 1 else "off"] += 1
    return out


def rebaseline(path: Path) -> list[tuple[FrozenPool, Optional[float]]]:
    """Restamp every record's `baseline` with its replay under the current code and
    settings, for a PR that moves pool numbers on purpose. Needs no dump. Returns the
    pools that moved, each with its new baseline."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        header, *records = [json.loads(line) for line in fh if line.strip()]
    moved: list[tuple[FrozenPool, Optional[float]]] = []
    for rec in records:
        pool = pool_from_record(rec)
        new = baseline_of(replay_pool(pool))
        if new != pool.baseline:
            moved.append((pool, new))
            rec["baseline"] = new
    _write_lines(path, [header, *records])
    return moved


def text_settings() -> dict[str, Any]:
    return {name: getattr(settings, name) for name in TEXT_SETTINGS}


# ── File format ─────────────────────────────────────────────────────────────


def write_corpus(path: Path, records: Sequence[dict], *, source: Mapping[str, Any]) -> None:
    """Gzipped JSON lines: one header, then one record per line. Byte-stable for the same
    input (no timestamp in the gzip header)."""
    header = {
        "corpus": CORPUS_VERSION,
        "columns": list(COLUMNS),
        "text_settings": text_settings(),
        "pools": len(records),
        "rows": sum(len(r["rows"]) for r in records),
        **source,
    }
    _write_lines(path, [header, *records])


def _write_lines(path: Path, lines: Sequence[Mapping[str, Any]]) -> None:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="") as gz:
        for obj in lines:
            gz.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            gz.write(b"\n")
    path.write_bytes(buf.getvalue())


def read_corpus(path: Path) -> tuple[dict, list[FrozenPool]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    if not lines or lines[0].get("corpus") != CORPUS_VERSION:
        raise ValueError(f"{path}: not a version {CORPUS_VERSION} pool corpus")
    header = lines[0]
    if header.get("columns") != list(COLUMNS):
        raise ValueError(f"{path}: row columns differ from this code's")
    pools = [pool_from_record(rec) for rec in lines[1:]]
    if len(pools) != header.get("pools"):
        raise ValueError(f"{path}: header says {header.get('pools')} pools, file has {len(pools)}")
    return header, pools

