#!/usr/bin/env python3
"""What moves across real forecasts if a pool setting changes (retro#1218).

    uv run python scripts/pool_whatif.py run --set recency_half_life_days=5
        Replay every pool of the frozen corpus under today's settings and again
        with the overrides; print the forecasts that move, largest first.

    uv run python scripts/pool_whatif.py check
        Compare the corpus with the numbers production stored for the same pools.

    uv run python scripts/pool_whatif.py rebaseline
        After a change that moves pool numbers on purpose: restamp the baselines
        the corpus test compares against, and print what moved. Needs no dump.

    uv run python scripts/pool_whatif.py build dump.jsonl[.gz]
        Rebuild the corpus from a production dump (the query printed by
        `scan_outlier_estimates.py sql`). The dump holds article text and stays
        outside git; the corpus holds numbers, dates, site names and group ids.

Offline: no database, no network, no model call. See `forecast_api/pool_corpus.py`
for what is frozen and what a what-if cannot vary, and `docs/HARNESSES.md`.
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

DEFAULT_CORPUS = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "pool_corpus" / "pools.jsonl.gz"


def _pct(v: float | None) -> str:
    return "     -" if v is None else f"{v:6.1f}"


def _parse_sets(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            raise SystemExit(f"--set wants name=value, got {pair!r}")
        out[name.strip()] = value.strip()
    return out


def cmd_run(args: argparse.Namespace) -> int:
    header, pools = pc.read_corpus(args.corpus)
    overrides = _parse_sets(args.set)
    if not overrides:
        raise SystemExit("nothing to compare: pass at least one --set name=value")
    try:
        with pc.settings_overrides(overrides) as applied:
            changes = dict(applied)
        rows = pc.what_if(pools, overrides)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    for name, (before, after) in changes.items():
        print(f"{name}: {before} -> {after}")
    summary = pc.summarize(rows)
    moved = sorted(
        (r for r in rows if r.changed),
        key=lambda r: -(abs(r.delta) if r.delta is not None else float("inf")),
    )
    print(f"\n{'before':>6} {'after':>6} {'delta':>7} {'rows':>5}  forecast")
    for r in moved[: args.top]:
        delta = "      -" if r.delta is None else f"{r.delta:+7.2f}"
        note = ""
        if r.before.settled != r.after.settled:
            note = "  [pin " + ("gained" if r.after.settled else "lost") + "]"
        elif r.after.settled:
            note = "  [pinned]"
        if (r.before.percent is None) != (r.after.percent is None):
            note += f"  [{r.before.reason or 'pooled'} -> {r.after.reason or 'pooled'}]"
        print(f"{_pct(r.before.percent)} {_pct(r.after.percent)} {delta} {r.rows:>5}  {r.slug}{note}")
    if len(moved) > args.top:
        print(f"... and {len(moved) - args.top} more (--top)")
    print()
    for key, value in summary.items():
        print(f"{key:<20}{value}")
    if not moved:
        print(
            "\nNothing moved. Either the change has no effect on these pools, or the replay "
            "does not read this setting: a weight applied when an article is extracted is "
            "already inside the stored numbers. See docs/HARNESSES.md."
        )
    if args.out:
        args.out.write_text(json.dumps({
            "corpus": {k: header.get(k) for k in ("pools", "rows", "dump_at", "built_from")},
            "overrides": {k: list(v) for k, v in changes.items()},
            "summary": summary,
            "rows": [
                {
                    "slug": r.slug, "rows": r.rows,
                    "before": r.before.percent, "after": r.after.percent, "delta": r.delta,
                    "before_settled": r.before.settled, "after_settled": r.after.settled,
                    "before_reason": r.before.reason, "after_reason": r.after.reason,
                }
                for r in rows
            ],
        }, indent=1), encoding="utf-8")
        print(f"\nwrote {args.out}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    header, pools = pc.read_corpus(args.corpus)
    print(f"{header['pools']} pools, {header['rows']} rows, dumped {header.get('dump_at')}")
    for key, value in pc.fidelity(pools).items():
        print(f"{key:<16}{value}")
    drifted = [p for p in pools if pc.baseline_of(pc.replay_pool(p)) != p.baseline]
    print(f"{'baseline_moved':<16}{len(drifted)}")
    return 1 if drifted else 0


def cmd_rebaseline(args: argparse.Namespace) -> int:
    moved = pc.rebaseline(args.corpus)
    for pool, new in sorted(moved, key=lambda m: m[0].slug):
        print(f"{_pct(pool.baseline)} -> {_pct(new)}  {pool.slug}")
    print(f"{len(moved)} baselines restamped in {args.corpus}")
    return 0


def _load_dump(path: Path) -> list[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.lstrip().startswith("{")]


def cmd_build(args: argparse.Namespace) -> int:
    raws = _load_dump(args.dump)
    if not raws:
        raise SystemExit(f"{args.dump}: no records")
    records, skips = pc.build_corpus(raws)
    if not records:
        raise SystemExit("nothing to freeze: every record was skipped " + json.dumps(skips))
    dump_at = max(str(r.get("snapshot_created_at") or "") for r in raws)[:10]
    source = {"dump_at": dump_at, "dumped_forecasts": len(raws), "skipped": skips}
    source["stored_match_at_build"] = pc.fidelity([pc.pool_from_record(r) for r in records])
    pc.write_corpus(args.out, records, source=source)
    header, pools = pc.read_corpus(args.out)
    print(f"wrote {args.out}: {header['pools']} pools, {header['rows']} rows, {args.out.stat().st_size} bytes")
    print(f"skipped: {skips}")
    print(f"against production's stored numbers: {pc.fidelity(pools)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="replay the corpus under setting overrides")
    run.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="an ApiSettings field; repeatable")
    run.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    run.add_argument("--top", type=int, default=40, help="how many moved forecasts to print")
    run.add_argument("--out", type=Path, help="write every forecast's before and after as JSON")
    run.set_defaults(func=cmd_run)
    check = sub.add_parser("check", help="compare the corpus with production's stored numbers")
    check.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    check.set_defaults(func=cmd_check)
    rebase = sub.add_parser("rebaseline", help="restamp the baselines after an intended change")
    rebase.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    rebase.set_defaults(func=cmd_rebaseline)
    build = sub.add_parser("build", help="rebuild the corpus from a production dump")
    build.add_argument("dump", type=Path)
    build.add_argument("--out", type=Path, default=DEFAULT_CORPUS)
    build.set_defaults(func=cmd_build)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
