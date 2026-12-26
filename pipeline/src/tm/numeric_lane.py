"""Offline prototype of the numeric-threshold lane (retro#849).

For a question of the kind "will X be above N by date D", this reads the dated figures the
extractor already stored (``claims_detail[].quantity``) and computes a probability from
three things: the current value, the usual size of its moves, and the time left.

**Nothing on the live path imports this module, and no setting turns it on.**
``tests/test_numeric_lane.py`` fails if another module imports it. It calls no model, reads
no database and no network. See ``docs/NUMERIC_LANE.md`` for what the stored rows lack.

The model is a random walk with no drift. With the current value ``x``, the bar ``N``, the
standard deviation of one day's move ``s`` and ``h`` days from the newest figure to ``D``:

* ``at_deadline`` ("is above N on D"): ``P = Φ((x − N) / (s·√h))``;
* ``ever`` ("reaches N at any time before D"): ``P = 2·Φ((x − N) / (s·√h))`` while ``x`` is
  short of the bar, by the reflection principle.

``h`` counts from the newest figure, not from the day of the reading, so an old last figure
widens the result by itself.

It abstains (``probability is None``, with the reason in ``status``) rather than guess.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from statistics import NormalDist, median
from typing import Any, Iterable, Literal, Mapping, Optional

from .threshold_compare import QuestionThreshold, compare, normalise_unit

Window = Literal["at_deadline", "ever"]

#: Fewer distinct days than this gives fewer than three moves to size the walk from.
MIN_DAYS = 4
#: A newest figure older than this (at the day of the reading) is no longer "current".
MAX_STALE_DAYS = 30
#: A newest move this many standard deviations wide, reported by one article, is held back.
JUMP_SIGMAS = 4.0
#: Distinct articles needed before a crossed bar counts: one misread figure must not settle.
CONFIRMING_ARTICLES = 2
#: Output range. A prototype choice, not fitted to anything.
MIN_PROBABILITY = 0.02
MAX_PROBABILITY = 0.98
#: The answer for a bar confirmed as crossed. Same figure as the settlement pin.
CROSSED_PROBABILITY = 0.97


@dataclass(frozen=True)
class Observation:
    """One figure about the measured quantity, on one day, from one article."""

    day: date
    value: float
    unit: str
    source: str


@dataclass(frozen=True)
class LaneResult:
    status: str
    probability: Optional[float] = None
    current: Optional[float] = None
    daily_move: Optional[float] = None
    days_left: Optional[int] = None
    newest_day: Optional[date] = None
    n_days: int = 0
    n_observations: int = 0
    unit_mismatches: int = 0


@dataclass
class Extracted:
    """Observations read from stored rows, and why the other figures were left out."""

    observations: list[Observation] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)


def _day(raw: Any) -> Optional[date]:
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def observations_from_rows(rows: Iterable[Mapping[str, Any]]) -> Extracted:
    """Read observations from exported evidence-pool rows.

    Each row is ``{"url", "published_date", "claims_detail": [...]}``. Only a stated level
    counts: ``comparator == "="`` and ``report_kind == "level"``. A bound ("below 3%") is
    not a value, and a movement ("fell by 3%") is not a level. A claim with no
    ``report_kind`` is skipped, because it could be either.

    The day is ``quantity.as_of``, or the article's date when the claim gives none.
    """
    out = Extracted()
    for row in rows:
        for claim in row.get("claims_detail") or []:
            quantity = claim.get("quantity")
            if not quantity:
                continue
            kind = claim.get("report_kind")
            if kind != "level":
                out.skipped["change" if kind == "change" else "kind_unknown"] += 1
                continue
            if quantity.get("comparator") != "=":
                out.skipped["bound"] += 1
                continue
            day = _day(quantity.get("as_of")) or _day(row.get("published_date"))
            if day is None:
                out.skipped["undated"] += 1
                continue
            value = quantity.get("value")
            unit = quantity.get("unit")
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not unit
            ):
                out.skipped["malformed"] += 1
                continue
            out.observations.append(Observation(day, float(value), str(unit), str(row.get("url"))))
    return out


@dataclass
class _Stated:
    value: float
    unit: str
    comparator: str = "="
    value_hi: Optional[float] = None


def _daily_move(series: list[tuple[date, float]]) -> float:
    """Standard deviation of one day's move, taking the drift as zero."""
    steps = [(v1 - v0) ** 2 / (d1 - d0).days for (d0, v0), (d1, v1) in zip(series, series[1:])]
    return math.sqrt(sum(steps) / len(steps))


def estimate(
    observations: Iterable[Observation],
    threshold: QuestionThreshold,
    *,
    deadline: date,
    today: date,
    window: Window,
    window_start: Optional[date] = None,
) -> LaneResult:
    """The probability that the question resolves YES, as of ``today``.

    ``window`` is the question's own wording and must be given: stored data does not say
    whether "by D" means "at any time before D" or "on D". ``window_start`` is the first
    day on which a crossing counts (``ever`` only); without it no past figure settles.
    Observations dated after ``today`` are ignored, so a past date replays cleanly.
    """
    if window not in ("at_deadline", "ever"):
        raise ValueError(f"unknown window {window!r}")
    if threshold.comparator == "=" or (threshold.comparator == "between" and window == "ever"):
        return LaneResult("unsupported_bar")

    unit = normalise_unit(threshold.unit)
    usable: list[Observation] = []
    mismatches = 0
    for obs in observations:
        if obs.day > today:
            continue
        if normalise_unit(obs.unit) != unit:
            mismatches += 1
            continue
        usable.append(obs)

    by_day: dict[date, dict[str, list[float]]] = {}
    for obs in usable:
        by_day.setdefault(obs.day, {}).setdefault(obs.source, []).append(obs.value)
    # One vote per article per day, then the median article.
    series = [
        (day, float(median(median(values) for values in by_day[day].values())))
        for day in sorted(by_day)
    ]

    def result(status: str, probability: Optional[float] = None, **extra: Any) -> LaneResult:
        return LaneResult(
            status,
            probability,
            current=series[-1][1] if series else None,
            newest_day=series[-1][0] if series else None,
            n_days=len(series),
            n_observations=len(usable),
            unit_mismatches=mismatches,
            **extra,
        )

    if not series:
        return result("no_observations")

    if window == "ever" and window_start is not None:
        crossing = {
            obs.source
            for obs in usable
            if window_start <= obs.day <= deadline
            and compare(_Stated(obs.value, obs.unit), threshold).sign == 1
        }
        if len(crossing) >= CONFIRMING_ARTICLES:
            return result("crossed", CROSSED_PROBABILITY)
        if crossing:
            return result("crossed_unconfirmed")

    newest_day, current = series[-1]
    if today > deadline or newest_day >= deadline:
        return result("deadline_passed")
    if len(series) < MIN_DAYS:
        return result("too_few_points")
    if (today - newest_day).days > MAX_STALE_DAYS:
        return result("stale")

    previous_day, previous = series[-2]
    earlier_move = _daily_move(series[:-1])
    jump_limit = JUMP_SIGMAS * earlier_move * math.sqrt((newest_day - previous_day).days)
    if earlier_move > 0 and len(by_day[newest_day]) == 1 and abs(current - previous) > jump_limit:
        return result("latest_jump_unconfirmed")

    move = _daily_move(series)
    days_left = (deadline - newest_day).days
    if move == 0:
        return result("no_movement", days_left=days_left)

    spread = move * math.sqrt(days_left)
    cdf = NormalDist().cdf
    if threshold.comparator == "between":
        assert threshold.value_hi is not None  # QuestionThreshold validates this
        raw = cdf((threshold.value_hi - current) / spread) - cdf((threshold.value - current) / spread)
    else:
        sign = 1.0 if threshold.comparator in (">", ">=") else -1.0
        margin = sign * (current - threshold.value) / spread
        raw = min(1.0, 2.0 * cdf(margin)) if window == "ever" else cdf(margin)

    probability = min(MAX_PROBABILITY, max(MIN_PROBABILITY, raw))
    return result("ok", probability, daily_move=move, days_left=days_left)
