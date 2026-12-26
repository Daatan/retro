#!/usr/bin/env python3
"""Could the first pass be the relevance judge? (retro#849, funnel simplification)

    python3 scripts/measure_first_pass_relevance.py export.jsonl[.gz]

Read-only: it reads one file and prints counts. No network, no database, no model call,
standard library only.

THE EXPORT MARK'S SIDE HAS TO MAKE
----------------------------------
One JSON line per (claim, article) pair **that the relevance judge (/relevance) judged,
rejected pairs included**:

    {"q8": "1a2b3c4d",          # sha256(claim text)[:8], as in event=jev_gate
     "url": "https://…",        # no article text
     "judge_relevant": true,    # /relevance is_prediction
     "judge_score": 0.7,        # /relevance relevance_score
     "max_noul": 0.42,          # first-pass score, null if pass 1 never ran or failed
     "provider": "gemini-decision",   # which provider scored max_noul
     "negated": false,          # does the claim say something will NOT happen
     "n_claims": 3}             # claims the extractor found; null if it never ran

Where each part comes from:

* ``max_noul``, ``n_claims``: ``event=jev_gate`` lines of ``oracle_log.txt``
  (``max_noul``, ``n_preds``, ``q8``, ``url``). The line has no provider name: take it from
  ``JEV_PROVIDER`` for that date range.
* ``judge_*``: the caller's stored /relevance verdicts (news-indexer). The Oracul does not
  log them. Where the caller keeps them was not checked from this repo.
* **Rejected pairs have no first-pass score today**, because pass 1 runs only on articles
  that reached the extractor. Scoring a sample of them (``jev_shadow.jev_pass1`` on the
  archived text) is a paid run and needs Mark's go. Without it this script can say what
  the first pass would lose, and nothing about what it would let in.

One provider per run: the two score on different scales (retro#1214).
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

#: The skip thresholds in use for each provider's scale, plus looser ones to compare.
THRESHOLDS: dict[str, tuple[float, ...]] = {
    "gemini-decision": (0.15, 0.3, 0.5),
    "openrouter": (0.07, 0.15, 0.3),
}
DEFAULT_THRESHOLDS = (0.07, 0.15, 0.3, 0.5)


def read_export(path: Path) -> list[dict[str, Any]]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def auc(scores: Sequence[float], positive: Sequence[bool]) -> Optional[float]:
    """Share of (positive, negative) pairs ranked the right way round; ties count half."""
    pos = [s for s, p in zip(scores, positive) if p]
    neg = [s for s, p in zip(scores, positive) if not p]
    if not pos or not neg:
        return None
    wins = sum(1.0 if a > b else 0.5 if a == b else 0.0 for a in pos for b in neg)
    return wins / (len(pos) * len(neg))


def measure(rows: Sequence[dict[str, Any]], threshold: float) -> dict[str, Any]:
    """Judge verdict against "first pass >= threshold", over scored pairs."""
    cells = {"both_pass": 0, "both_reject": 0, "first_pass_drops": 0, "first_pass_admits": 0}
    lost: list[dict[str, Any]] = []
    for row in rows:
        admits = row["max_noul"] >= threshold
        if row["judge_relevant"]:
            cells["both_pass" if admits else "first_pass_drops"] += 1
            if not admits and (row.get("n_claims") or 0) > 0:
                lost.append(row)
        else:
            cells["first_pass_admits" if admits else "both_reject"] += 1
    return {**cells, "lost_with_claims": lost}


def _auc_line(rows: Sequence[dict[str, Any]], key: str) -> str:
    value = auc([r[key] for r in rows], [r["n_claims"] > 0 for r in rows])
    return "cannot be computed (one class only)" if value is None else f"{value:.3f}"


def report(rows: Sequence[dict[str, Any]], provider: Optional[str] = None) -> str:
    providers = sorted({r.get("provider") or "unknown" for r in rows if r.get("max_noul") is not None})
    if provider is None:
        if len(providers) > 1:
            raise SystemExit(f"scores from several providers ({', '.join(providers)}): pass --provider")
        provider = providers[0] if providers else "unknown"
    scored = [
        r for r in rows
        if r.get("max_noul") is not None and (r.get("provider") or "unknown") == provider
    ]
    rejected = sum(1 for r in rows if not r["judge_relevant"])
    scored_rejected = sum(1 for r in scored if not r["judge_relevant"])
    out = [
        f"pairs: {len(rows)} (judge rejected {rejected})",
        f"with a first-pass score from {provider}: {len(scored)} (judge rejected {scored_rejected})",
    ]
    if not scored_rejected:
        out.append(
            "NOT ANSWERABLE: no rejected pair has a score, so what the first pass would let "
            "in is unknown."
        )

    for label, subset in (
        ("all scored pairs", scored),
        ("negated claims only", [r for r in scored if r.get("negated")]),
    ):
        if not subset:
            continue
        out.append(f"\n{label} ({len(subset)})")
        out.append("threshold  both pass  both reject  first pass drops  first pass admits  dropped with claims")
        for threshold in THRESHOLDS.get(provider, DEFAULT_THRESHOLDS):
            m = measure(subset, threshold)
            out.append(
                f"{threshold:9.2f}  {m['both_pass']:9d}  {m['both_reject']:11d}  "
                f"{m['first_pass_drops']:16d}  {m['first_pass_admits']:17d}  "
                f"{len(m['lost_with_claims']):19d}"
            )

    extracted = [r for r in scored if r.get("n_claims") is not None]
    out.append(f"\nranking 'the extractor found a claim', {len(extracted)} pairs where it ran")
    out.append(f"  first pass  AUC {_auc_line(extracted, 'max_noul')}")
    judged = [r for r in extracted if r.get("judge_score") is not None]
    out.append(f"  judge score AUC {_auc_line(judged, 'judge_score')}")
    out.append(
        "  The extractor mostly runs on pairs the judge passed, so this flatters neither "
        "side fairly."
    )

    thresholds = THRESHOLDS.get(provider, DEFAULT_THRESHOLDS)
    lost = measure(scored, thresholds[0])["lost_with_claims"]
    if lost:
        out.append(f"\nclaim-bearing pairs dropped at {thresholds[0]:.2f} (read these by hand):")
        out.extend(
            f"  q8={r['q8']} max_noul={r['max_noul']:.3f} claims={r['n_claims']} {r['url']}"
            for r in sorted(lost, key=lambda r: r["max_noul"])
        )
    return "\n".join(out)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("export", type=Path)
    parser.add_argument("--provider")
    args = parser.parse_args(argv)
    print(report(read_export(args.export), args.provider))
    return 0


if __name__ == "__main__":
    sys.exit(main())
