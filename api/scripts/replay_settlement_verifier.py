"""Replay the settlement match gate over pins production has already published.

This is the measurement that justifies letting the gate act (retro#388/#360).
The gate ships enabled-but-shadow; before ``settlement_verifier_enforce`` is
turned on, someone has to be able to say what it would have done to the pins we
already have — including the three that resolved WRONG.

Input: a JSON array, one object per pin::

    [{"q": "<the claim, verbatim>",
      "status": "ACTIVE | RESOLVED_CORRECT | RESOLVED_WRONG",
      "m": <published mean, 0-100>,
      "votes": [{"o": "<outlet>", "d": "<settlement event date>",
                 "c": [{"claim": "...", "quote": "..."}]}]}]

Produce it from the daatan snapshot store — the settling rows of the latest
pinning snapshot per prediction. ``quote`` is only present on rows extracted
after claims_detail shipped (F1/retro#364), and the gate is measurably weaker
without it, so the script reports quote coverage alongside the verdicts: a
replay over summary-only rows is a LOWER BOUND on live behaviour.

A pin may also carry ``"stored": true`` (kept) or ``false`` (refused), the verdict another
verifier model gave it — the Claude verdicts that ``SETTLEMENT_VERDICT_CARRYOVER_MODEL``
keeps alive, say. The run then prints the agreement with them and every pin that changed.

Each pin is decided by the live code: the model, token cap and thinking level of the
drop-in that runs in production, ``settlement_verifier_votes`` samples, their majority
(``forecaster._roll_verdict``). Nothing is read from or written to the verdict store.
Where the outcome is known, the script also counts how many right pins were kept and how
many wrong ones refused.

    uv run python scripts/replay_settlement_verifier.py pins.json                 # free replay
    uv run python scripts/replay_settlement_verifier.py pins.json --record [--model M]

``--record`` is paid: three calls per pin. It keeps the answers beside the input
(``pins.<model>.recorded.jsonl``, or ``--recording``), and a run without it replays them
(retro#1218). Keep both files outside git: a verdict's reason quotes the article.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parents[2]
DROPIN = _ROOT / "infra" / "oracle-api.service.d" / "verifiers-gemini.conf"


def live_settings(path: Path = DROPIN) -> dict[str, str]:
    """The verifier's settings in production. They live in a drop-in, not in the code's
    defaults, so without this a replay measures a model nobody runs (retro#1218)."""
    pairs = (
        line.removeprefix("Environment=").split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("Environment=SETTLEMENT_VERIFIER_")
    )
    return {name: value for name, value in pairs}


# Before the import below: settings are read once, at import time.
for _name, _value in live_settings().items():
    os.environ.setdefault(_name, _value)
os.environ.setdefault("ORACLE_API_KEY", "dummy")

sys.path.insert(0, str(_ROOT / "api" / "src"))

from forecast_api import forecaster  # noqa: E402
from forecast_api.config import settings  # noqa: E402
from forecast_api.settlement_verifier import (  # noqa: E402
    SETTLEMENT_VERIFIER_PROMPT_VERSION,
    SettlementVote,
    build_prompt,
)
from tm import recorded_calls  # noqa: E402


def pin_was_right(status: Optional[str], answer: str) -> Optional[bool]:
    """Whether the published answer matched the outcome; None while the outcome is open."""
    outcome = {"RESOLVED_CORRECT": "YES", "RESOLVED_WRONG": "NO"}.get(status or "")
    return None if outcome is None else outcome == answer


def default_recording(cases: Path, model: str) -> Path:
    """One file per input and model, so a candidate never overwrites another's answers."""
    slug = re.sub(r"[^A-Za-z0-9.-]+", "-", model)
    return cases.with_name(f"{cases.stem}.{slug}.recorded.jsonl")


def case_id(case: dict) -> str:
    return hashlib.sha256(
        json.dumps([case["q"], case.get("votes")], sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]


async def _one(case: dict, model: str, sem: asyncio.Semaphore,
               calls: recorded_calls.Session) -> dict:
    votes = [
        SettlementVote(outlet=v.get("o"), claim=c.get("claim") or "",
                       quote=c.get("quote"), event_date=v.get("d"))
        for v in case.get("votes") or []
        for c in v.get("c") or []
    ]
    # `m` is the published mean on the daatan 0-100 scale; >= 50 is a YES pin.
    answer = "YES" if float(case.get("m") or 0) >= 50 else "NO"
    async with sem:
        try:
            with calls.case(case_id(case)):
                roll = await forecaster._roll_verdict(
                    case["q"], votes, prompt_text=build_prompt(case["q"], votes, answer=answer),
                    answer=answer, model=model,
                    samples=max(1, settings.settlement_verifier_votes),
                )
        except recorded_calls.ReplayError as exc:
            return {"q": case["q"], "not_run": str(exc)}
    return {
        "q": case["q"],
        "status": case.get("status"),
        "answer": answer,
        "right": pin_was_right(case.get("status"), answer),
        "n_votes": len(votes),
        "has_quotes": any(v.quote for v in votes),
        "settles": roll.verdict.settles,
        "stored": case.get("stored"),
        "errored": roll.verdict.errored,
        "agree": roll.agree,
        "samples": roll.rolled,
        "reason": roll.verdict.reason,
    }


async def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cases", type=Path)
    ap.add_argument("--model", default=settings.settlement_verifier_model,
                    help="default: the live verifier (%(default)s)")
    ap.add_argument("--concurrency", type=int, default=4, help="pins at a time")
    ap.add_argument("--json-out", type=Path)
    ap.add_argument("--record", action="store_true", help="make real, paid model calls")
    ap.add_argument("--recording", type=Path, help="default: beside the input, one per model")
    args = ap.parse_args(argv)

    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    # A replay must neither reuse nor plant a remembered verdict.
    settings.settlement_verdict_cache_enabled = False
    sem = asyncio.Semaphore(args.concurrency)
    recording = args.recording or default_recording(args.cases, args.model)
    with recorded_calls.session(
        recording, record=args.record, prompt_version=SETTLEMENT_VERIFIER_PROMPT_VERSION,
    ) as calls:
        outcomes = await asyncio.gather(*[_one(c, args.model, sem, calls) for c in cases])
    results = [r for r in outcomes if "not_run" not in r]
    not_run = [r for r in outcomes if "not_run" in r]
    if not_run:
        print(f"\nNOT RUN: {len(not_run)} of {len(cases)} pins")
        for r in not_run:
            print(f"  {r['q'][:70]}\n      → {r['not_run']}")
        if not results:
            return 2
    for why in calls.unsaved:
        print(f"not saved to the recording: {why}")

    by_status: dict[str, Counter] = {}
    for r in results:
        key = "ERRORED" if r["errored"] else ("KEEP" if r["settles"] else "VETO")
        by_status.setdefault(r["status"] or "UNKNOWN", Counter())[key] += 1

    print(f"\n{len(results)} pins replayed · model {args.model}")
    print(f"quote coverage: {sum(1 for r in results if r['has_quotes'])}/{len(results)} "
          f"(summary-only pins understate the gate — see module docstring)\n")
    print(f"{'status':<18}{'keep':>6}{'veto':>6}{'error':>7}")
    for status, counts in sorted(by_status.items()):
        print(f"{status:<18}{counts['KEEP']:>6}{counts['VETO']:>6}{counts['ERRORED']:>7}")

    known = [r for r in results if r["right"] is not None and not r["errored"]]
    if known:
        good = [r for r in known if r["right"]]
        bad = [r for r in known if not r["right"]]
        print(f"\nknown outcome: kept {sum(r['settles'] for r in good)} of {len(good)} right pins, "
              f"refused {sum(not r['settles'] for r in bad)} of {len(bad)} wrong ones")

    stored = [r for r in results if r["stored"] is not None and not r["errored"]]
    if stored:
        changed = [r for r in stored if r["settles"] != r["stored"]]
        print(f"\nagrees with the stored verdicts: {len(stored) - len(changed)} of {len(stored)}")
        for r in changed:
            was, now = ("keep" if v else "veto" for v in (r["stored"], r["settles"]))
            print(f"  {was} → {now} [{r['status']}/{r['answer']}] {r['q'][:70]}\n"
                  f"      {r['reason'][:150]}")

    print("\nvetoed:")
    for r in results:
        if not r["settles"] and not r["errored"]:
            print(f"  [{r['status']}/{r['answer']}] {r['q'][:70]}\n      → {r['reason'][:150]}")

    if args.json_out:
        args.json_out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    # The gate fails open by design, so a totally broken run — bad model id, no
    # credentials, no network — prints a well-formed table of zeros that reads
    # like "the gate vetoes nothing". It is not a replay result; it is the
    # absence of one, and it must not be quotable as evidence.
    errored = sum(1 for r in results if r["errored"])
    if results and errored == len(results):
        print(f"\nEVERY call errored ({errored}/{len(results)}) — this is NOT a replay result. "
              f"Check the model id and the Vertex credentials; the gate fails open, so the "
              f"table above shows no vetoes for the same reason it shows no keeps.",
              file=sys.stderr)
        return 1
    if errored:
        print(f"\nwarning: {errored}/{len(results)} calls errored and fell open.", file=sys.stderr)
    return 2 if not_run else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
