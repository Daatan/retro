"""Check a stage against stored labels from recorded model answers (retro#1218, retro#1225).

    uv run python scripts/replay_stage.py STAGE                    # free: replays the recording
    uv run python scripts/replay_stage.py STAGE --record           # paid: one call per case
    uv run python scripts/replay_stage.py STAGE --model M --record --recording cand.jsonl \\
        --baseline scripts/stage_recordings/STAGE.jsonl           # paid: a candidate model

Stages: gatekeeper, premise_verifier, subject_card, query_distill, event_decomposition,
anchor_match, precursor_match. Each runs the live function, with the model and settings
production gives it (read from the committed drop-ins, ``infra/``). Prints the agreement with
the labels in ``scripts/stage_cases/``, every case that differs from its label, and every case
whose result moved since it was recorded (or differs from ``--baseline``).

Replaying costs nothing and checks the code after the model. It cannot test a changed prompt
or model: the run then fails and says which moved. ``docs/HARNESSES.md`` has the details.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

_API = Path(__file__).resolve().parents[1]
_ROOT = _API.parent
CASES_DIR = _API / "scripts" / "stage_cases"
RECORDINGS_DIR = _API / "scripts" / "stage_recordings"
DROPINS = _ROOT / "infra" / "oracle-api.service.d"

os.environ.setdefault("ORACLE_API_KEY", "dummy")
sys.path.insert(0, str(_API / "src"))

from forecast_api import (  # noqa: E402
    event_decomposition,
    forecaster,
    premise_verifier,
    subject_card,
    v2_playground,
)
from forecast_api.config import settings  # noqa: E402
from tm import gatekeeper, recorded_calls  # noqa: E402

_ERRORED = "errored"


def dropin(filename: str) -> dict[str, str]:
    """The ``Environment=`` lines of a committed drop-in: what production sets."""
    lines = (DROPINS / filename).read_text(encoding="utf-8").splitlines()
    return dict(
        line.removeprefix("Environment=").split("=", 1)
        for line in lines if line.startswith("Environment=")
    )


class Run(NamedTuple):
    model: str
    max_tokens: Optional[int]
    reasoning_effort: Optional[str]


class Stage(NamedTuple):
    live: Callable[[], Run]
    run: Callable[[dict, Run], Any]
    prompt_version: str
    #: The module whose ``role_params`` gives the call its cap, for a stage with no setting
    #: of its own to override it. None: ``run`` passes the overrides itself.
    params_from: Any = None
    agrees: Callable[[Any, Any, dict], bool] = lambda got, label, _inputs: got == label


def _stage_dropin(prefix: str) -> Run:
    env = dropin("verifiers-gemini.conf")
    return Run(env[f"{prefix}_MODEL"], int(env[f"{prefix}_MAX_TOKENS"]),
               env[f"{prefix}_REASONING_EFFORT"])


def _judge() -> Run:
    return Run(dropin("vertex-claude-judge.conf")["JUDGE_MODEL"], None, None)


async def _gatekeeper(inputs: dict, run: Run) -> Any:
    out, _ = await gatekeeper.check_is_prediction(
        article_text=inputs["article"], source_name="Test", article_date="2026-06-30",
        event_name=inputs["claim"], model=run.model, role="gatekeeper_forecast",
    )
    return out.is_prediction


async def _premise(inputs: dict, run: Run) -> Any:
    verdict = await premise_verifier.verify_premise(
        inputs["question"], inputs["deadline"],
        [premise_verifier.PremiseResult(**r) for r in inputs["results"]],
        model=run.model, timeout_s=settings.premise_verifier_timeout_seconds,
        today=inputs["today"], max_tokens=run.max_tokens,
        reasoning_effort=run.reasoning_effort,
    )
    return _ERRORED if verdict.errored else ("dead" if verdict.dead else "open")


async def _subject_card(inputs: dict, run: Run) -> Any:
    card = await subject_card.derive_subject_card(
        inputs["question"], inputs.get("criteria"), model=run.model,
        languages=settings.subject_gate_languages,
        timeout_s=settings.subject_gate_timeout_seconds,
        max_tokens=run.max_tokens, reasoning_effort=run.reasoning_effort,
    )
    return _ERRORED if card is None else [a.name_en for a in card.actors]


def _same_actors(got: Any, label: list[str], _inputs: dict) -> bool:
    """Every expected actor is in the card and nothing else is, by the gate's own matching."""
    if got == _ERRORED:
        return False
    actors = [subject_card.SubjectActor(name_en=n, type="other", surface_forms=[n]) for n in got]
    hits = [{i for i, a in enumerate(actors) if subject_card._gloss_matches(name, a)}
            for name in label]
    return all(hits) and set().union(*hits) == set(range(len(actors)))


async def _query_distill(inputs: dict, run: Run) -> Any:
    before = settings.query_distill_model
    settings.query_distill_model = run.model
    try:
        keywords, _ = await forecaster._distill_query(inputs["question"])
    finally:
        settings.query_distill_model = before
    return keywords


def _has_keywords(got: str, label: dict, inputs: dict) -> bool:
    # The question itself coming back is the stage's fail-open, not a distilled query.
    return got != inputs["question"] and all(
        word.casefold() in got.casefold() for word in label["must_include"])


async def _decompose(inputs: dict, run: Run) -> Any:
    line = await event_decomposition.decompose_event(
        inputs["question"], inputs.get("criteria"), model=run.model,
        timeout_s=settings.event_decomposition_timeout_seconds,
    )
    return line or _ERRORED


def _has_slots(got: str, label: dict, _inputs: dict) -> bool:
    if "WHAT:" not in got or "SCOPE:" not in got:
        return False
    who, scope = got.split("WHAT:", 1)[0], got.rsplit("SCOPE:", 1)[1]
    return (label["who"].casefold() in who.casefold()
            and label["scope"].casefold() in scope.casefold())


async def _v2_call(fn, inputs: dict, run: Run, setting: str, other: str) -> Any:
    """One of the playground's two judge calls, without its job file."""
    before, save = getattr(settings, setting), v2_playground._save
    setattr(settings, setting, run.model)
    v2_playground._save = lambda job: None
    try:
        job = {"prompts": [], "calls": {"llm": 0}}
        return await fn(job, {"id": "n1", "text": inputs["question"]}, inputs[other])
    finally:
        setattr(settings, setting, before)
        v2_playground._save = save


async def _anchor(inputs: dict, run: Run) -> Any:
    _, parsed = await _v2_call(
        v2_playground._same_question, inputs, run, "anchor_match_model", "market")
    return _ERRORED if not parsed else bool(parsed.get("same"))


async def _precursor(inputs: dict, run: Run) -> Any:
    parsed = await _v2_call(
        v2_playground._classify_relation, inputs, run, "precursor_match_model", "candidate")
    return _ERRORED if parsed is None else parsed["relation_type"]


STAGES: dict[str, Stage] = {
    "gatekeeper": Stage(
        lambda: Run(dropin("gatekeeper-vertex-forecast.conf")["GATEKEEPER_MODEL"], None, None),
        _gatekeeper, forecaster.GATEKEEPER_PROMPT_VERSION, params_from=gatekeeper),
    "premise_verifier": Stage(
        lambda: _stage_dropin("PREMISE_VERIFIER"), _premise,
        premise_verifier.PREMISE_VERIFIER_PROMPT_VERSION),
    "subject_card": Stage(
        lambda: _stage_dropin("SUBJECT_GATE"), _subject_card,
        subject_card.SUBJECT_CARD_PROMPT_VERSION, agrees=_same_actors),
    "query_distill": Stage(
        lambda: Run(dropin("query-distill-vertex.conf")["QUERY_DISTILL_MODEL"], None, None),
        _query_distill, forecaster.QUERY_DISTILL_PROMPT_VERSION, params_from=forecaster,
        agrees=_has_keywords),
    "event_decomposition": Stage(
        _judge, _decompose, "unversioned", params_from=event_decomposition, agrees=_has_slots),
    "anchor_match": Stage(_judge, _anchor, "unversioned", params_from=v2_playground),
    "precursor_match": Stage(_judge, _precursor, "unversioned", params_from=v2_playground),
}


def load_cases(stage: str, path: Optional[Path] = None) -> list[dict]:
    if path is None and stage == "gatekeeper":
        return _gatekeeper_cases()
    path = path or CASES_DIR / f"{stage}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _gatekeeper_cases() -> list[dict]:
    """The cases of ``pipeline/eval_gatekeeper.py``, so there is one set of labels."""
    spec = importlib.util.spec_from_file_location(
        "eval_gatekeeper", _ROOT / "pipeline" / "eval_gatekeeper.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [
        {"id": "gk-" + hashlib.sha256((claim + article).encode()).hexdigest()[:8],
         "input": {"claim": claim, "article": article}, "label": expected}
        for claim, article, expected in module.CASES
    ]


@contextmanager
def _capped(module: Any, run: Run):
    """Give a stage with no override setting the cap and thinking level asked for."""
    extra = {k: v for k, v in (("max_tokens", run.max_tokens),
                               ("reasoning_effort", run.reasoning_effort)) if v}
    if module is None or not extra:
        yield
        return
    real = module.role_params
    module.role_params = lambda role: {**real(role), **extra}
    try:
        yield
    finally:
        module.role_params = real


async def replay(stage_name: str, cases: list[dict], run: Run, recording: Path, *,
                 record: bool, baseline: Optional[Path] = None) -> dict:
    """``{"results": [...], "failed": [...]}``; ``was`` is the result to compare against."""
    stage = STAGES[stage_name]
    before = recorded_calls.load(baseline) if baseline else None
    results, failed = [], []
    with recorded_calls.session(recording, record=record,
                                prompt_version=stage.prompt_version) as calls:
        for case in cases:
            recorded = calls.outcome(case["id"])
            try:
                with _capped(stage.params_from, run), calls.case(case["id"]):
                    got = await stage.run(case["input"], run)
            except recorded_calls.ReplayError as exc:
                failed.append(str(exc))
                continue
            calls.set_outcome(case["id"], got)
            was = before.get(case["id"], {}).get("outcome") if before is not None else recorded
            results.append({
                "id": case["id"], "got": got, "label": case["label"], "was": was,
                "agrees": stage.agrees(got, case["label"], case["input"]),
            })
        unsaved = calls.unsaved
    return {"results": results, "failed": failed, "unsaved": unsaved}


def report(out: dict, total: int, against: str) -> str:
    results = out["results"]
    lines = [f"agrees with the labels: {sum(r['agrees'] for r in results)} of {len(results)}"]
    wrong = [r for r in results if not r["agrees"]]
    if wrong:
        lines.append("differs from the label:")
        lines += [f"  {r['id']}: label {r['label']!r}, got {r['got']!r}" for r in wrong]
    moved = [r for r in results if r["was"] is not None and r["was"] != r["got"]]
    lines.append(f"changed {against}: {len(moved)}")
    lines += [f"  {r['id']}: was {r['was']!r}, now {r['got']!r}" for r in moved]
    if out["failed"]:
        lines.append(f"NOT RUN: {len(out['failed'])} of {total} cases")
        lines += [f"  {why}" for why in out["failed"]]
    if out["unsaved"]:
        lines.append(f"not saved to the recording: {len(out['unsaved'])}")
        lines += [f"  {why}" for why in out["unsaved"]]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("stage", choices=sorted(STAGES))
    ap.add_argument("--record", action="store_true", help="make real, paid model calls")
    ap.add_argument("--recording", type=Path, help="default: scripts/stage_recordings/STAGE.jsonl")
    ap.add_argument("--baseline", type=Path, help="another recording to compare the results with")
    ap.add_argument("--cases", type=Path, help="default: scripts/stage_cases/STAGE.json")
    ap.add_argument("--model", help="a candidate model; default: the one production runs")
    ap.add_argument("--max-tokens", type=int)
    ap.add_argument("--reasoning-effort", help="Gemini's thinking level")
    args = ap.parse_args(argv)

    live = STAGES[args.stage].live()
    run = Run(args.model or live.model,
              args.max_tokens or live.max_tokens,
              args.reasoning_effort or live.reasoning_effort)
    if args.record and run != live and args.recording is None:
        ap.error("a candidate needs its own --recording, so it does not overwrite production's")
    recording = args.recording or RECORDINGS_DIR / f"{args.stage}.jsonl"
    cases = load_cases(args.stage, args.cases)

    print(f"{args.stage} · {run.model} · {len(cases)} cases · "
          f"{'RECORDING (paid)' if args.record else 'replay of ' + recording.name}")
    out = asyncio.run(replay(args.stage, cases, run, recording,
                             record=args.record, baseline=args.baseline))
    print(report(out, len(cases),
                 f"against {args.baseline.name}" if args.baseline else "since recorded"))
    return 2 if out["failed"] or out["unsaved"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
