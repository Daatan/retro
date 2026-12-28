#!/usr/bin/env python3
"""retro#1198: the two pre-registered tests of the estimate mechanism plan, rows 4 and 9.

    uv run python scripts/score_mechanism_rows.py sql > rows.sql            # read-only export, no outcomes
    uv run python scripts/score_mechanism_rows.py count rows.jsonl          # how many cases there are
    uv run python scripts/score_mechanism_rows.py firings rows.jsonl        # row 4, step 1: rows to read by hand
    uv run python scripts/score_mechanism_rows.py outcomes-sql > out.sql    # read-only export of outcomes
    uv run python scripts/score_mechanism_rows.py score rows.jsonl out.jsonl

The design, its constants and its pass marks are in Daatan/docs,
`planning/estimate-mechanism-test-design.md`. The constants are fixed: another value is a
new test on later forecasts. No model is called.

Outcomes come from a second export on purpose: row 4 must be counted, and its rows read by
hand, before any outcome is looked at. `score` is meant to be run once, when the sample is in.

Two limits of the data. A row excluded, failed or re-read after the cut is seen as it is
today (`changed_after`). And the published number is stored since 2026-12-10 only; before
that the pool number stands in for it (`published_known` is false).

The export holds article titles: keep it out of git.
"""
from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOLDOUT_FROM = "2026-12-27"

# Row 9.
SHRINK_DAYS = 30.0
HORIZONS = (30, 7)
R9_MIN_GAIN = 0.02
R9_MAX_LOSS_7D = 0.005

# Row 4.
WINDOW = timedelta(hours=72)
MIN_STANCE = 0.6
MIN_OUTLETS = 3
FLOOR = 0.85
R4_MIN_CASES = 15
R4_BREAK_EVEN = 0.75
R4_ALPHA = 0.05

#: A tag names a story only if at least this many forecasts of the sample carry it.
MIN_STORY = 5
BOOTSTRAPS = 10_000
SEED = 1198

_POPULATION = f"""\
  SELECT p.* FROM predictions p
  WHERE p."outcomeType" = 'BINARY'
    AND (p.status IN ('ACTIVE', 'PENDING') OR p."resolvedAt" >= timestamp '{HOLDOUT_FROM}')
    AND NOT EXISTS (SELECT 1 FROM retro_simulations r WHERE r.prediction_id = p.id)"""

ROWS_SQL = f"""\
SET default_transaction_read_only = on;
SET statement_timeout = '120s';
WITH pop AS (
{_POPULATION}
)
SELECT json_build_object(
  'id', p.id, 'slug', p.slug, 'claim', p."claimText",
  'deadline', coalesce(p.claim_deadline, p."resolveByDatetime"),
  'topics', (SELECT coalesce(json_agg(t.name ORDER BY t.name), '[]'::json)
             FROM "_PredictionToTag" pt JOIN tags t ON t.id = pt."B" WHERE pt."A" = p.id),
  'numbers', (SELECT coalesce(json_agg(json_build_array(
                s."createdAt", coalesce(s.published_probability, s.external_probability),
                s.oracle_settled OR coalesce(s.publish_cause = 'pin', false),
                s.published_probability IS NOT NULL) ORDER BY s."createdAt"), '[]'::json)
              FROM context_snapshots s
              WHERE s."predictionId" = p.id AND NOT s.insufficient_data
                AND s.external_probability IS NOT NULL),
  'rows', (SELECT coalesce(json_agg(json_build_object(
                'added', a.added_at, 'superseded', a.superseded_at, 'updated', a.updated_at,
                'published', a.published_date, 'stance', a.stance, 'title', a.title, 'url', a.url,
                'claims', a.claims,
                'outlet', coalesce(nullif(trim(a.outlet_name), ''), a.source)) ORDER BY a.added_at), '[]'::json)
           FROM evidence_pool_articles a
           WHERE a."predictionId" = p.id AND a.evidence_class = 'reported_fact'
             AND abs(a.stance) >= {MIN_STANCE} AND NOT a.excluded AND a.status = 'COMPLETE')
)::text
FROM pop p;
"""

OUTCOMES_SQL = f"""\
SET default_transaction_read_only = on;
SELECT json_build_object(
  'id', p.id, 'yes', p."resolutionOutcome" = 'correct', 'resolved_at', p."resolvedAt",
  'cutoff_at', (SELECT c.cutoff_at FROM prediction_outcome_cutoffs c
                WHERE c.prediction_id = p.id ORDER BY c.created_at DESC LIMIT 1))::text
FROM (
{_POPULATION}
) p
WHERE p."resolutionOutcome" IN ('correct', 'wrong');
"""


def parse_time(raw: str | None) -> datetime | None:
    """A timestamp as UTC, or None. A bare date is its 00:00 UTC."""
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)


@dataclass(frozen=True)
class Number:
    """What a forecast showed at a moment."""

    p: float
    pinned: bool
    published_known: bool


def number_at(forecast: dict, at: datetime) -> Number | None:
    """The last number at or before `at`."""
    last = None
    for raw_at, percent, pinned, known in forecast["numbers"]:
        when = parse_time(raw_at)
        if when is None or when > at:
            break
        last = Number(percent / 100, bool(pinned) and percent in (3, 97), bool(known))
    return last


def shrink(p: float, days_left: float) -> float:
    """Row 9's change."""
    return 0.5 + (p - 0.5) / (1 + max(days_left, 0.0) / SHRINK_DAYS)


def floored(p: float, yes: bool) -> float:
    """Row 4's change."""
    return max(p, FLOOR) if yes else min(p, 1 - FLOOR)


@dataclass(frozen=True)
class Firing:
    at: datetime
    yes: bool
    rows: tuple[dict, ...]
    changed_after: int


def first_firing(rows: Sequence[dict]) -> Firing | None:
    """The first moment row 4's rule holds. It can only start when a row is added, or when
    a row of the other sign is superseded or leaves the window, so those are the moments tried."""
    timed = []
    for row in rows:
        added, published = parse_time(row["added"]), parse_time(row["published"])
        if added is not None and published is not None:
            timed.append((row, added, published, parse_time(row["superseded"])))
    moments = {added for _, added, _, _ in timed}
    moments |= {superseded for _, _, _, superseded in timed if superseded}
    moments |= {published + WINDOW + timedelta(seconds=1) for _, _, published, _ in timed}
    for at in sorted(moments):
        live = [
            row for row, added, published, superseded in timed
            if added <= at and (superseded is None or superseded > at) and at - WINDOW <= published <= at
        ]
        if len({row["stance"] > 0 for row in live}) != 1:
            continue
        if len({(row["outlet"] or "").strip().lower() for row in live} - {""}) < MIN_OUTLETS:
            continue
        changed = sum(1 for row in live if (parse_time(row["updated"]) or at) > at)
        return Firing(at, live[0]["stance"] > 0, tuple(live), changed)
    return None


def main_topics(forecasts: Iterable[dict]) -> dict[str, str]:
    """One topic per forecast: its most specific tag that `MIN_STORY` forecasts share. The most
    common tag would put half the sample under "Geopolitics"; the rarest would split one story
    into several. With no shared tag a forecast is its own topic."""
    forecasts = list(forecasts)
    counts = Counter(t for f in forecasts for t in set(f["topics"]))
    shared = {f["id"]: [t for t in f["topics"] if counts[t] >= MIN_STORY] for f in forecasts}
    return {i: min(tags, key=lambda t: (counts[t], t)) if tags else i for i, tags in shared.items()}


@dataclass(frozen=True)
class Point:
    id: str
    topic: str
    yes: bool
    before: float
    after: float


def brier(p: float, yes: bool) -> float:
    return (p - yes) ** 2


def balanced_diff(points: Sequence[Point]) -> float | None:
    """Mean of the YES Brier and the NO Brier, after minus before. None without both outcomes."""
    means = []
    for side in (True, False):
        diffs = [brier(x.after, x.yes) - brier(x.before, x.yes) for x in points if x.yes is side]
        if not diffs:
            return None
        means.append(sum(diffs) / len(diffs))
    return sum(means) / 2


def plain_diff(points: Sequence[Point]) -> float | None:
    if not points:
        return None
    return sum(brier(x.after, x.yes) - brier(x.before, x.yes) for x in points) / len(points)


def interval(
    points: Sequence[Point], measure: Callable[[Sequence[Point]], float | None], n: int = BOOTSTRAPS
) -> tuple[float, float] | None:
    """95% interval, resampling whole topics. Resamples with one outcome only are skipped."""
    groups: dict[str, list[Point]] = {}
    for x in points:
        groups.setdefault(x.topic, []).append(x)
    topics = sorted(groups)
    if len(topics) < 2:
        return None
    rng = random.Random(SEED)
    values = []
    for _ in range(n):
        value = measure([x for t in rng.choices(topics, k=len(topics)) for x in groups[t]])
        if value is not None:
            values.append(value)
    if not values:
        return None
    values.sort()
    return values[int(0.025 * len(values))], values[min(int(0.975 * len(values)), len(values) - 1)]


def right_needed(n: int) -> int | None:
    """Fewest right of `n` that shows the direction is right more often than break-even."""
    tail, needed = 0.0, None
    for k in range(n, -1, -1):
        tail += math.comb(n, k) * R4_BREAK_EVEN**k * (1 - R4_BREAK_EVEN) ** (n - k)
        if tail >= R4_ALPHA:
            break
        needed = k
    return needed


def horizon_point(
    forecast: dict, topic: str, outcome: dict, horizon: int
) -> tuple[Point, Number] | None:
    """Row 9's point: the number `horizon` days before the event, resolution or deadline."""
    deadline = parse_time(forecast["deadline"])
    ends = [t for t in (parse_time(outcome["cutoff_at"]), parse_time(outcome["resolved_at"]), deadline) if t]
    if deadline is None or not ends:
        return None
    cut = min(ends) - timedelta(days=horizon)
    number = number_at(forecast, cut)
    if number is None:
        return None
    days_left = (deadline - cut).total_seconds() / 86_400
    after = number.p if number.pinned else shrink(number.p, days_left)
    return Point(forecast["id"], topic, outcome["yes"], number.p, after), number


def row9_verdict(at30: Sequence[Point], at7: Sequence[Point]) -> str:
    d30, d7, ci = balanced_diff(at30), balanced_diff(at7), interval(at30, balanced_diff)
    if d30 is None or d7 is None or ci is None:
        return "not scorable yet: needs both outcomes at 30 and at 7 days, and two topics"
    if d30 <= -R9_MIN_GAIN and ci[1] < 0 and d7 <= R9_MAX_LOSS_7D:
        return "PASS"
    return "FAIL, too few cases: run once more on 2027-04-01" if ci[0] <= -R9_MIN_GAIN <= ci[1] else "FAIL: drop it"


def row4_verdict(points: Sequence[Point], right: int) -> str:
    needed = right_needed(len(points))
    if len(points) < R4_MIN_CASES or needed is None:
        return f"inconclusive: {len(points)} firings, {R4_MIN_CASES} needed"
    diff = plain_diff(points)
    return "PASS" if right >= needed and diff is not None and diff < 0 else "FAIL: drop it"


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.lstrip().startswith("{")]


def live_firings(forecasts: Sequence[dict]) -> list[tuple[dict, Firing, Number | None]]:
    """Every first firing with the number shown then."""
    fired = ((f, first_firing(f["rows"])) for f in forecasts)
    return [(f, firing, number_at(f, firing.at)) for f, firing in fired if firing]


def cmd_count(args: argparse.Namespace) -> int:
    forecasts = read_jsonl(args.rows)
    topics = main_topics(forecasts)
    fired = live_firings(forecasts)
    pinned = [x for x in fired if x[2] and x[2].pinned]
    unnumbered = [x for x in fired if x[2] is None]
    usable = [x for x in fired if x[2] and not x[2].pinned]
    moved = [x for x in usable if floored(x[2].p, x[1].yes) != x[2].p]
    undated = sum(1 for f in forecasts for r in f["rows"] if parse_time(r["published"]) is None)
    print(f"forecasts {len(forecasts)}, topics {len(set(topics.values()))}, "
          f"strong rows {sum(len(f['rows']) for f in forecasts)} ({undated} with no readable date, not used)")
    print(f"row 4: fires on {len(fired)}; under a pin {len(pinned)}; before the first number {len(unnumbered)}; "
          f"usable {len(usable)} in {len({topics[x[0]['id']] for x in usable})} topics; "
          f"moves the number on {len(moved)} in {len({topics[x[0]['id']] for x in moved})} topics")
    print(f"row 4: usable firings YES {sum(x[1].yes for x in usable)}, NO {sum(not x[1].yes for x in usable)}; "
          f"with a row changed after the cut {sum(x[1].changed_after > 0 for x in usable)}; "
          f"published number not stored then {sum(not x[2].published_known for x in usable)}")
    return 0


def cmd_firings(args: argparse.Namespace) -> int:
    for f, firing, number in live_firings(read_jsonl(args.rows)):
        shown = "none" if number is None else f"{number.p:.0%}{' pinned' if number.pinned else ''}"
        print(f"\n## {f['claim']}\n{f['slug']} | {firing.at:%Y-%m-%d %H:%M} | says {'YES' if firing.yes else 'NO'} "
              f"| shown {shown} | changed after {firing.changed_after}")
        for row in firing.rows:
            print(f"  {row['stance']:+.2f} {row['outlet']} | {row['published'][:16]} | {row['title']}")
            for claim in row.get("claims") or []:
                print(f"        - {claim if isinstance(claim, str) else json.dumps(claim, ensure_ascii=False)}")
    return 0


def _line(name: str, points: Sequence[Point], measure: Callable[[Sequence[Point]], float | None]) -> str:
    value, ci = measure(points), interval(points, measure)
    shown = "n/a" if value is None else f"{value:+.4f}"
    return f"  {name}: {shown}" + (f" [{ci[0]:+.4f}, {ci[1]:+.4f}]" if ci else "")


def cmd_score(args: argparse.Namespace) -> int:
    forecasts = read_jsonl(args.rows)
    outcomes = {o["id"]: o for o in read_jsonl(args.outcomes)}
    topics = main_topics(forecasts)
    resolved = [f for f in forecasts if f["id"] in outcomes]
    print(f"resolved forecasts {len(resolved)}")

    by_horizon: dict[int, list[Point]] = {}
    for horizon in HORIZONS:
        found = [p for f in resolved if (p := horizon_point(f, topics[f["id"]], outcomes[f["id"]], horizon))]
        points = by_horizon[horizon] = [point for point, _ in found]
        print(f"row 9, {horizon} days: n {len(points)}, YES {sum(x.yes for x in points)}, "
              f"topics {len({x.topic for x in points})}, pinned {sum(n.pinned for _, n in found)}, "
              f"published number not stored {sum(not n.published_known for _, n in found)}")
        print(_line("balanced Brier, after minus before", points, balanced_diff))
        print(_line("plain Brier, after minus before", points, plain_diff))
    print(f"row 9: {row9_verdict(by_horizon[30], by_horizon[7])}")

    points, right, late = [], 0, 0
    for f, firing, number in live_firings(resolved):
        out = outcomes[f["id"]]
        known = min(t for t in (parse_time(out["cutoff_at"]), parse_time(out["resolved_at"])) if t)
        if firing.at >= known:
            late += 1
            continue
        if number is None or number.pinned:
            continue
        points.append(Point(f["id"], topics[f["id"]], out["yes"], number.p, floored(number.p, firing.yes)))
        right += firing.yes == out["yes"]
        if firing.yes != out["yes"]:
            print(f"  wrong firing, read its rows: {f['slug']}")
    print(f"row 4: firings {len(points)} in {len({x.topic for x in points})} topics, right {right}, "
          f"needed {right_needed(len(points))}; after the outcome was known, not used: {late}")
    print(_line("plain Brier, after minus before", points, plain_diff))
    print(f"row 4: {row4_verdict(points, right)}")
    return 0


def _print_sql(sql: str) -> int:
    print(sql, end="")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sql", help="print the read-only export query").set_defaults(func=lambda _: _print_sql(ROWS_SQL))
    sub.add_parser("outcomes-sql", help="print the read-only outcomes query").set_defaults(
        func=lambda _: _print_sql(OUTCOMES_SQL))
    for name, func, text in (("count", cmd_count, "how many cases there are"),
                             ("firings", cmd_firings, "the rows behind every row 4 firing")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("rows", type=Path)
        cmd.set_defaults(func=func)
    score = sub.add_parser("score", help="score both rows; run once, when the sample is in")
    score.add_argument("rows", type=Path)
    score.add_argument("outcomes", type=Path)
    score.set_defaults(func=cmd_score)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
