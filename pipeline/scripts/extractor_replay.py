#!/usr/bin/env python3
"""What the code after the extractor does to recorded model responses (retro#1218).

    uv run python scripts/extractor_replay.py run
        Replay every recorded response through today's guard chain; print the claims
        whose result differs from the stamped one. Exit code 1 when any does.

    uv run python scripts/extractor_replay.py run --responses arm.json
        The same chain over any results file of `ab_extractor_prompt.py run`: prints what
        the chain changes in the model's own answer. For arms kept outside git.

    uv run python scripts/extractor_replay.py rebaseline
        After a change that moves results on purpose: restamp them, and print what moved.

    uv run python scripts/extractor_replay.py build arm.json [arm2.json ...] --prompt-version vNN --recorded DATE
        Rebuild the committed file from the results files of a paid run.

Offline: no network, no model call. It replays a response, so it cannot say what a changed
PROMPT would answer; that stays a paid run (docs/AB_HARNESS.md). See docs/HARNESSES.md.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from tm.ab_harness import Case, load_cases, unmet_facets
from tm.guards import GUARD_CHAIN, GuardContext, Lane, apply_guard_chain
from tm.models import PredictionExtraction

_ROOT = Path(__file__).resolve().parents[2]
CASE_DIR = _ROOT / "pipeline" / "scripts" / "ab_cases"
LOCK = _ROOT / "docs" / "prompt_versions.lock.json"
DEFAULT_CORPUS = _ROOT / "pipeline" / "tests" / "fixtures" / "extractor_responses" / "responses.jsonl.gz"

# One entry per claim the model returned: the fields the chain changed, with their new
# values ({} = untouched). None = the chain dropped the claim.
Changes = list[Optional[dict[str, Any]]]


@dataclass
class Record:
    case_id: str
    input_hash: str                  # of the text the responses were given for
    runs: list[list[dict[str, Any]]]  # the model's predictions, before the chain
    after: list[Changes]              # what the chain did to them when last stamped


@dataclass(frozen=True)
class Move:
    case_id: str
    run: int
    claim: int
    text: str
    before: Optional[dict[str, Any]]
    now: Optional[dict[str, Any]]


def input_hash(case: Case) -> str:
    """Covers what the model was sent about the case, not its `expect` labels or tags."""
    sent = (case.article_text, case.source_name, case.journalist, case.article_date,
            case.event_name, case.event_description, case.claim_deadline)
    return hashlib.sha256("\x1f".join(sent).encode("utf-8")).hexdigest()[:16]


def context_of(case: Case) -> GuardContext:
    """The live lane's context. A case has no URL, claim direction, archetype or creation date,
    so the steps that need one of them do nothing here."""
    return GuardContext(
        article_date=case.article_date, event_name=case.event_name,
        event_description=case.event_description, url=None, text=case.article_text,
        claim_deadline=case.claim_deadline,
    )


def replay(run: list[dict[str, Any]], case: Case) -> Changes:
    """Run the live guard chain over one recorded response."""
    predictions = [PredictionExtraction(**p) for p in run]
    # Claims are matched by identity: a guard edits the object or drops it from the list.
    originals = list(predictions)
    raw = [p.model_dump(mode="json") for p in originals]
    kept = apply_guard_chain(predictions, context_of(case), lane=Lane.LIVE)
    after = {id(p): p.model_dump(mode="json") for p in kept}
    if not set(after) <= {id(p) for p in originals}:
        raise RuntimeError("a guard returned a new object; match claims another way")
    return [
        None if id(p) not in after
        else {k: v for k, v in after[id(p)].items() if v != before[k]}
        for p, before in zip(originals, raw)
    ]


def all_cases(case_dir: Path = CASE_DIR) -> dict[str, Case]:
    return {c.id: c for f in sorted(case_dir.glob("*.json")) for c in load_cases(f)}


def moves(records: Iterable[Record], cases: dict[str, Case]) -> list[Move]:
    out = []
    for rec in records:
        for i, (run, stamped) in enumerate(zip(rec.runs, rec.after, strict=True)):
            for j, (was, now) in enumerate(zip(stamped, replay(run, cases[rec.case_id]), strict=True)):
                if was != now:
                    out.append(Move(rec.case_id, i, j, run[j].get("claim") or "", was, now))
    return out


def expectations_met(records: Iterable[Record], cases: dict[str, Case]) -> dict[str, tuple[int, int, int]]:
    """Per case: (responses that meet every facet in `expect` as the model gave them, the same
    after the chain, responses). `ab_extractor_prompt.py` scores the first number only."""
    out = {}
    for rec in records:
        case = cases[rec.case_id]
        raw = after = 0
        for run in rec.runs:
            predictions = [PredictionExtraction(**p) for p in run]
            raw += not unmet_facets([predictions], case.expect)
            kept = apply_guard_chain(predictions, context_of(case), lane=Lane.LIVE)
            after += not unmet_facets([kept], case.expect)
        out[rec.case_id] = (raw, after, len(rec.runs))
    return out


def format_moves(found: list[Move], top: int = 30) -> str:
    """One line per distinct move; a case's runs mostly repeat each other."""
    def show(change: Optional[dict[str, Any]]) -> str:
        return "dropped" if change is None else json.dumps(change, ensure_ascii=False) if change else "untouched"

    groups = Counter((m.case_id, show(m.before), show(m.now)) for m in found)
    lines = [f"  {n:>3}x {case_id}: {was} -> {now}" for (case_id, was, now), n in groups.most_common(top)]
    if len(groups) > top:
        lines.append(f"  ... and {len(groups) - top} more kinds")
    return "\n".join(lines)


def step_coverage(records: Iterable[Record], cases: dict[str, Case]) -> dict[str, tuple[int, int]]:
    """Per guard that changes anything here: (responses it changed, cases it changed)."""
    hits: Counter[str] = Counter()
    where: dict[str, set[str]] = {}
    for rec in records:
        ctx = context_of(cases[rec.case_id])
        for run in rec.runs:
            predictions = [PredictionExtraction(**p) for p in run]
            for step in GUARD_CHAIN:
                before = [p.model_dump() for p in predictions]
                predictions = step.run(predictions, ctx)
                if [p.model_dump() for p in predictions] != before:
                    hits[step.name] += 1
                    where.setdefault(step.name, set()).add(rec.case_id)
    return {name: (n, len(where[name])) for name, n in hits.most_common()}


def read_corpus(path: Path) -> tuple[dict[str, Any], list[Record]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        header, *rows = (json.loads(line) for line in fh)
    return header, [Record(**row) for row in rows]


def write_corpus(path: Path, header: dict[str, Any], records: list[Record]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [header, *(vars(r) for r in records)]
    body = "".join(json.dumps(x, ensure_ascii=False, sort_keys=True) + "\n" for x in lines)
    # mtime=0: the same content gives the same bytes, so git shows real changes only.
    path.write_bytes(gzip.compress(body.encode("utf-8"), mtime=0))


def read_arm(path: Path) -> tuple[dict[str, Any], list[Record], dict[str, Case]]:
    """A results file of `ab_extractor_prompt.py run`. It carries its own cases."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = {
        cid: Case(**{**entry["case"], "tags": tuple(entry["case"]["tags"])})
        for cid, entry in payload["cases"].items()
    }
    if payload.get("use_control_description"):
        raise SystemExit(f"{path}: a control arm ran on another description than its cases hold")
    empty = [cid for cid, entry in payload["cases"].items() if not entry["runs"]]
    if empty:
        raise SystemExit(f"{path}: no recorded response for {', '.join(empty)}")
    records = [
        Record(cid, input_hash(cases[cid]), entry["runs"], [[{} for _ in run] for run in entry["runs"]])
        for cid, entry in payload["cases"].items()
    ]
    return payload, records, cases


def locked_prompt() -> dict[str, str]:
    return json.loads(LOCK.read_text(encoding="utf-8"))["extractor"]


def cmd_run(args: argparse.Namespace) -> int:
    if args.responses:
        payload, records, cases = read_arm(args.responses)
        print(f"{payload['model']}, arm {payload['label']!r}: the chain against the model's own answer")
    else:
        header, records = read_corpus(DEFAULT_CORPUS)
        cases = all_cases()
        print(f"{header['model']}, prompt {header['prompt_version']}, recorded {header['recorded']}")
        if header["prompt_hash"] != locked_prompt()["hash"]:
            print(f"note: the live prompt is now {locked_prompt()['version']}; the responses are older")
    found = moves(records, cases)
    claims = sum(len(run) for r in records for run in r.runs)
    print(f"{len(records)} cases, {sum(len(r.runs) for r in records)} responses, {claims} claims; "
          f"{len(found)} claims {'changed by the chain' if args.responses else 'moved'}")
    if found:
        print(format_moves(found, args.top))
    met = expectations_met(records, cases)
    raw, after, total = (sum(col) for col in zip(*met.values()))
    print(f"\nresponses that meet the case's expected answer: {raw} of {total} as the model gave them, "
          f"{after} after the chain")
    silent = sum(
        not run for r in records for run in r.runs if "no_predictions" not in cases[r.case_id].expect
    )
    print(f"  of those that do not, {silent} returned no claim at all: no vote, not a wrong one")
    for case_id, (n_raw, n_after, n) in met.items():
        if n_raw != n_after:
            print(f"  {case_id}: {n_raw} -> {n_after} of {n}")
    if args.steps:
        print("\nresponses  cases  step")
        for name, (n, n_cases) in step_coverage(records, cases).items():
            print(f"{n:>9} {n_cases:>6}  {name}")
    return 1 if found and not args.responses else 0


def cmd_rebaseline(args: argparse.Namespace) -> int:
    header, records = read_corpus(DEFAULT_CORPUS)
    cases = all_cases()
    found = moves(records, cases)
    if not found:
        print("nothing moved; file left as it is")
        return 0
    for rec in records:
        rec.after = [replay(run, cases[rec.case_id]) for run in rec.runs]
    write_corpus(DEFAULT_CORPUS, header, records)
    print(f"{len(found)} claims moved, restamped:\n{format_moves(found, len(found))}")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    lock = locked_prompt()
    if args.prompt_version != lock["version"]:
        raise SystemExit(f"the live prompt is {lock['version']}; record a run of that one")
    cases = all_cases()
    records: dict[str, Record] = {}
    settings = set()
    for path in args.arms:
        payload, arm_records, arm_cases = read_arm(path)
        settings.add((payload["model"], payload["thinking"], payload["reasoning_effort"]))
        for rec in arm_records:
            # The committed cases are public and invented or a few lines long. Anything else
            # would put article text into a public repo.
            if arm_cases[rec.case_id] != cases.get(rec.case_id):
                raise SystemExit(f"{path}: case {rec.case_id} is not the one in {CASE_DIR.name}/")
            rec.after = [replay(run, cases[rec.case_id]) for run in rec.runs]
            records[rec.case_id] = rec
    if len(settings) != 1:
        raise SystemExit(f"the arms were run with different settings: {sorted(settings, key=str)}")
    if missing := sorted(set(cases) - set(records)):
        raise SystemExit(f"no recorded response for {', '.join(missing)}")
    model, thinking, effort = settings.pop()
    header = {
        "model": model, "thinking": thinking, "reasoning_effort": effort,
        "prompt_version": lock["version"], "prompt_hash": lock["hash"],
        "schema_hash": lock["schema_hash"], "recorded": args.recorded,
    }
    write_corpus(DEFAULT_CORPUS, header, [records[cid] for cid in sorted(records)])
    print(f"wrote {DEFAULT_CORPUS} ({DEFAULT_CORPUS.stat().st_size // 1024} KB, {len(records)} cases)")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--responses", type=Path, help="an A/B results file instead of the committed one")
    run.add_argument("--steps", action="store_true", help="also count what each guard changes")
    run.add_argument("--top", type=int, default=30)
    run.set_defaults(fn=cmd_run)
    sub.add_parser("rebaseline").set_defaults(fn=cmd_rebaseline)
    build = sub.add_parser("build")
    build.add_argument("arms", type=Path, nargs="+")
    build.add_argument("--prompt-version", required=True, help="the extractor prompt the arms ran")
    build.add_argument("--recorded", required=True, help="date of the run, YYYY-MM-DD")
    build.set_defaults(fn=cmd_build)
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)  # the guards log every correction
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
