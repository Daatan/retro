#!/usr/bin/env python3
"""retro#1198: the plan's reference cases as real pools, each frozen at the moment of
the complaint.

    uv run python scripts/reference_cases.py sql > asof.sql      # the read-only export
    uv run python scripts/reference_cases.py build asof.jsonl    # rewrite the fixture
    uv run python scripts/pool_whatif.py run --corpus tests/fixtures/pool_corpus/reference_cases.jsonl.gz --set NAME=VALUE

The file has the pool corpus's format (`forecast_api/pool_corpus.py`), so `pool_whatif.py`
reads it with `--corpus`. Each record also names its case, the issue it comes from, and
which way the number was wanted to move. `baseline` is what today's code gives on those
rows and moves with `rebaseline`. `stored_percent` is the pool number production stored
at that moment, before daatan's time step: the number shown on the site could differ.
`rebuilt_percent` is what the rebuilt pool gave when the file was built; it never moves.

How a past pool is rebuilt. Production keeps the article roster only on a forecast's
newest snapshot, so a past pool is rebuilt from the article table: every row added by
the moment and not yet superseded at it, less the rows excluded or failed today. A row
whose record changed after the moment may carry a later reading than the one it had, or
may not have counted then (`changed_since`; the table does not say what changed). Of the
two candidates, every such row or only the unchanged ones, the build takes the one whose
row count equals the count production used then (`rows_used_then`), and every row when
neither does. A case is kept only if the rebuilt pool gives the stored number within
`MAX_GAP` points; a case a pool replay cannot hold is listed in the header under `not_held`.

The export holds article text: keep it out of git.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sys
from pathlib import Path

# Settings are read at import time: the API key is required, and nothing here calls a model.
os.environ.setdefault("ORACLE_API_KEY", "dummy")
logging.disable(logging.CRITICAL)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forecast_api import pool_corpus as pc  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "pool_corpus"
OUT = FIXTURES / "reference_cases.jsonl.gz"

#: Points between the rebuilt pool and the number production stored at that moment.
MAX_GAP = 1.5

#: name, public slug, moment (UTC), issue, wanted move, what happened.
#: `wanted` is a direction, not a target: no target number has been agreed (retro#1198, row 4).
CASES: tuple[dict, ...] = (
    {
        "case": "speaker-majority-filed",
        "slug": "the-knesset-speaker-will-be-changed-by-december-9-2026",
        "moment": "2026-11-11 10:41",
        "issue": "retro#1063",
        "wanted": "higher",
        "note": "67 of 120 members had filed the request and the vote was scheduled inside the "
                "deadline; the pool stayed near 66. The Speaker was replaced a week later.",
    },
    {
        "case": "unity-offer-stuck",
        "slug": "eisenkot-will-offer-netanyahu-a-unity-government-with-a-state-commission-of-inquiry-and-an-agreed-fr",
        "moment": "2026-12-06 08:37",
        "issue": "retro#1177",
        "wanted": "higher",
        "note": "Between 42 and 51 for 37 days: the same events were read both as a step toward "
                "the offer and as its failure. Resolved YES the next day.",
    },
    {
        "case": "rotation-offer",
        "slug": "benjamin-netanyahu-will-not-serve-in-the-next-government-formed-in-israel-by-february-7-2027",
        "moment": "2026-11-29 09:30",
        "issue": "retro#1114",
        "wanted": "lower",
        "note": "30 articles on the rotation offer, mean stance -0.21, entered a two-week pool "
                "of 256 near zero within 18 hours; the number went 50 to 48. The forecast later "
                "resolved YES: `wanted` is the complaint's direction, not the outcome's.",
    },
    {
        "case": "government-change-eve",
        "slug": "benjamin-netanyahu-will-form-the-next-government-in-israel-by-december-31-2026",
        "moment": "2026-12-09 01:51",
        "issue": "retro#1198",
        "wanted": "lower",
        "note": "The pool stood at 35 the day before a rival government was sworn in: weak NO "
                "readings averaged over some 2,400 rows.",
    },
)

#: Cases of the plan that this file does not hold, and where to look instead.
NOT_HELD: tuple[dict, ...] = (
    {
        "case": "july-false-pin",
        "issue": "retro#1198",
        "why": "The 97 pin of 2026-07-14 stood on 7 articles. Their rows have changed since, and "
               "the rows that survive give 48 unpinned on 21 articles, not the stored number. Pins "
               "cast by copied or sign-flipped rows are held as written cases in "
               "aggregation_matrix/group_b (B7, B19, B21).",
    },
    {
        "case": "government-change-night",
        "issue": "retro#1198",
        "why": "The same pool at 2026-12-10 23:00, the end of the day the rival government was "
               "sworn in, stored 28. Rebuilt, it gives a NO pin (3): rows carry today's settled "
               "flags, set after that moment. So the week is held at one moment only, its eve.",
    },
    {
        "case": "quiet-forecast",
        "issue": "Daatan/daatan#2525",
        "why": "A forecast with no new articles moves only by the time step, which daatan applies "
               "after the pool. It is covered there by scripts/replay-glide.ts, not by a pool replay.",
    },
    {
        "case": "five-article-pool",
        "issue": "retro#1198",
        "why": "Row 7 of the plan is about showing a small pool's wide interval, and the replay "
               "pins only the percent. Small real pools are already in pools.jsonl.gz (30 with at "
               "most 6 rows on 2026-12-13); a copy here would add nothing.",
    },
)

_SQL = """\
SET default_transaction_read_only = on;
WITH cases(name, slug, t) AS (VALUES
{values}
), snap AS (
  SELECT c.name, p.id pid, s.id sid, s."createdAt" sat, s.kind, s.origin, s.oracle_snapshot osnap
  FROM cases c JOIN predictions p ON p.slug = c.slug
  CROSS JOIN LATERAL (
    SELECT * FROM context_snapshots cs
    WHERE cs."predictionId" = p.id AND cs.kind <> 'clock' AND cs.oracle_snapshot IS NOT NULL
      AND cs."createdAt" <= c.t
    ORDER BY cs."createdAt" DESC LIMIT 1) s
)
SELECT json_build_object(
  'case', s.name, 'pid', p.id, 'slug', p.slug, 'is_public', p."isPublic", 'claim', p."claimText",
  'status', p.status, 'outcome_type', p."outcomeType", 'resolved_at', p."resolvedAt",
  'claim_created_at', p."createdAt", 'claim_direction', p.claim_direction,
  'claim_deadline', p.claim_deadline, 'claim_archetype', p.claim_archetype,
  'confidence', p.confidence, 'snapshot_id', s.sid, 'snapshot_created_at', s.sat,
  'kind', s.kind, 'origin', s.origin,
  'oracle_snapshot', (s.osnap - 'sources') || jsonb_build_object('sources', (
     SELECT coalesce(jsonb_agg(jsonb_build_object(
       'url', a.url, 'title', a.title, 'claims', a.claims, 'stance', a.stance, 'settled', a.settled,
       'certainty', a.certainty, 'publishedAt', a.published_date, 'claimsDetail', a.claims_detail,
       'evidenceWeight', a.evidence_weight, 'relevanceScore', a.relevance_score,
       'credibilityWeight', a.credibility_weight, 'settlementEventDate', a.settlement_event_date,
       'outletName', a.outlet_name, 'evidenceClass', a.evidence_class,
       '_excluded', a.excluded, '_status', a.status, '_updated', a.updated_at) ORDER BY a.added_at), '[]'::jsonb)
     FROM evidence_pool_articles a
     WHERE a."predictionId" = s.pid AND a.added_at <= s.sat
       AND (a.superseded_at IS NULL OR a.superseded_at > s.sat)))
)::text
FROM snap s JOIN predictions p ON p.id = s.pid;
"""


def cmd_sql(_args: argparse.Namespace) -> int:
    values = ",\n".join(f"  ('{c['case']}', '{c['slug']}', timestamp '{c['moment']}')" for c in CASES)
    print(_SQL.format(values=values), end="")
    return 0


def _freeze(raw: dict) -> dict:
    """One exported case → a corpus record with the rebuild's own fields."""
    at = str(raw["snapshot_created_at"])
    snap = raw["oracle_snapshot"]
    used_then = snap.get("articlesUsed")
    usable = [s for s in snap["sources"] if not s["_excluded"] and s["_status"] == "COMPLETE"]
    unchanged = [s for s in usable if not (s.get("_updated") and str(s["_updated"]) > at)]
    best: dict | None = None
    for sources in (usable, unchanged):
        rec, skip = pc.freeze_record({**raw, "oracle_snapshot": {**snap, "sources": sources}})
        if rec is None:
            continue
        rec["changed_since"] = len(usable) - len(unchanged)
        rec["changed_rows_kept"] = sources is usable
        rec["rows_used_then"] = used_then
        if best is None or len(rec["rows"]) == used_then:
            best = rec
        if len(best["rows"]) == used_then:
            break
    if best is None:
        raise SystemExit(f"{raw['case']}: cannot freeze")
    best["baseline"] = pc.baseline_of(pc.replay_pool(pc.pool_from_record(best)))
    best["rebuilt_percent"] = best["baseline"]
    return best


def cmd_build(args: argparse.Namespace) -> int:
    opener = gzip.open if args.dump.suffix == ".gz" else open
    with opener(args.dump, "rt", encoding="utf-8") as fh:
        raws = {r["case"]: r for r in (json.loads(line) for line in fh if line.lstrip().startswith("{"))}
    records: list[dict] = []
    for case in CASES:
        raw = raws.get(case["case"])
        if raw is None:
            raise SystemExit(f"{case['case']}: not in {args.dump}")
        rec = _freeze(raw)
        gap = None if rec["baseline"] is None else abs(rec["baseline"] - float(rec["stored_percent"]))
        if gap is None or gap > MAX_GAP:
            raise SystemExit(
                f"{case['case']}: the rebuilt pool gives {rec['baseline']}, production stored "
                f"{rec['stored_percent']}: not the pool of that moment. Move it to NOT_HELD."
            )
        meta = {k: case[k] for k in ("case", "issue", "wanted", "note")}
        records.append({**meta, **rec})
        print(f"{case['case']:24} {rec['at'][:16]} stored {rec['stored_percent']} rebuilt {rec['baseline']:.1f} "
              f"rows {len(rec['rows'])} (used then {rec['rows_used_then']}) changed since {rec['changed_since']} "
              f"kept {rec['changed_rows_kept']}")
    pc.write_corpus(args.out, records, source={"reference_cases": 1, "not_held": list(NOT_HELD)})
    print(f"wrote {args.out}: {len(records)} cases, {args.out.stat().st_size} bytes")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sql", help="print the read-only export query").set_defaults(func=cmd_sql)
    build = sub.add_parser("build", help="rewrite the fixture from an export")
    build.add_argument("dump", type=Path)
    build.add_argument("--out", type=Path, default=OUT)
    build.set_defaults(func=cmd_build)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
