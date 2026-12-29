"""Shadow lane: a model states the probability from a digest of the pool's claims (retro#1201).

The pooled estimate is a weighted average of per-article stances, so one decisive fact among
hundreds of older reports barely moves it. An offline backtest on 2026-12-10 (retro#1198) gave
a model the claim TEXTS of the newest pool rows, with no stance numbers, and asked for a
probability; on resolved forecasts that beat the published number at 7 and at 30 days. This
module logs the same reading beside the live estimate so the result can be checked on
forecasts that resolve after the value was written.

Measurement only. It runs after `/pool/aggregate` has its answer, as a background task; it
never raises, never changes the response, and nothing reads its output but the readout.

- At most one reading per question per UTC day (the slot is claimed atomically across
  gunicorn workers) and at most `pool_digest_shadow_daily_cap` model calls a day in total, so a
  republish sweep over every open forecast cannot turn into a burst. One reading runs at a time.
- Coverage: only forecasts whose pool was recomputed that day. A quiet forecast gets no row.
- Every reading is one JSON line in the ledger, written whether or not the model gave a number.

The prompt and the digest are the backtest's (`PROMPT_VERSION`); change either and bump it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

import diskcache

from tm.llm import complete_text_once_with_usage

from .jev_shadow import question_fingerprint
from .ledger_files import append_line

logger = logging.getLogger(__name__)

PROMPT_VERSION = "digest-v1"
#: Newest rows shown to the model; the backtest's value.
MAX_ROWS = 110
#: Claims quoted per article; the backtest's value.
MAX_CLAIMS_PER_ROW = 2
#: A pool thinner than this is not read; the backtest's floor.
MIN_ROWS = 3
#: The answer is one short JSON object, but models that think spend it out of this budget: a
#: 400-token budget cut 45 of 141 Opus answers before the number. 4000 is what the Gemini
#: backtest ran with (retro#1198), at the models' default thinking level.
MAX_TOKENS = 4000
_SLOT_TTL_SECONDS = 3 * 24 * 3600

_PROBABILITY_RE = re.compile(r'"probability"\s*:\s*(\d+)')
_tasks: set[asyncio.Task] = set()
_caches: dict[str, diskcache.Cache] = {}
_one_at_a_time = asyncio.Semaphore(1)


def build_digest(sources: Sequence[Any]) -> tuple[int, list[str]]:
    """``(rows with claim text, digest lines)`` — newest first, at most ``MAX_ROWS`` lines.

    One line per article: ``date | outlet | claim ; claim``. No stance, certainty or weight:
    the point of the lane is a reading that does not start from the extractor's numbers.
    """
    rows = []
    for s in sources:
        claims = [c.claim.replace("\n", " ").strip() for c in (s.claims_detail or []) if c.claim and c.claim.strip()]
        if claims:
            rows.append((s.published_date or "", s.outlet or "?", claims[:MAX_CLAIMS_PER_ROW]))
    rows.sort(key=lambda r: r[0], reverse=True)
    lines = [f"{(date or '?')[:10]} | {outlet} | {' ; '.join(claims)}" for date, outlet, claims in rows[:MAX_ROWS]]
    return len(rows), lines


def build_prompt(*, question: str, rules: Optional[str], created: Optional[str], deadline: Optional[str],
                 today: str, n_rows: int, lines: Sequence[str]) -> str:
    digest = "\n".join(lines)
    return f"""You are an expert forecaster. Today is {today}. Estimate the probability that the statement below resolves YES.

Statement: {question}
Resolution rules: {rules or '(none given)'}
Asked on: {(created or '?')[:10]}. Deadline: {(deadline or '?')[:10]}.

Below are claims extracted from {n_rows} news articles collected for this question (newest first; {len(lines)} shown). They can repeat one another, and a few may be misread or off-topic. Weigh what has actually happened, what is formally scheduled, who decides, how much time is left, and how often such things happen. A recent decisive fact outweighs many older moderate reports.

Use only what was knowable on {today}. Do not use knowledge of later events.

{digest}

Answer with JSON only: {{"probability": <integer 1-99>, "reason": "<one sentence>"}}"""


def parse_answer(text: str) -> tuple[Optional[int], str]:
    """``(probability 1-99 or None, reason)``. A number outside 1-99 is no answer."""
    m = _PROBABILITY_RE.search(text or "")
    p = int(m.group(1)) if m else None
    if p is not None and not 1 <= p <= 99:
        p = None
    r = re.search(r'"reason"\s*:\s*"((?:[^"\\]|\\.)*)"', text or "")
    return p, (r.group(1) if r else "")[:300]


def _cache(path: Path) -> diskcache.Cache:
    key = str(path)
    if key not in _caches:
        _caches[key] = diskcache.Cache(key)
    return _caches[key]


def models_of(setting: str) -> list[str]:
    return [m.strip() for m in (setting or "").split(",") if m.strip()]


def _claim_slot(cache: diskcache.Cache, q8: str, day: str, n_calls: int, daily_cap: int) -> bool:
    """Take today's slot for this question and ``n_calls`` out of the daily budget, or neither."""
    if not cache.add(f"slot:{q8}:{day}", 1, expire=_SLOT_TTL_SECONDS):
        return False
    cache.add(f"calls:{day}", 0, expire=_SLOT_TTL_SECONDS)
    if cache.incr(f"calls:{day}", n_calls) > daily_cap:
        cache.decr(f"calls:{day}", n_calls)
        cache.delete(f"slot:{q8}:{day}")
        return False
    return True


async def read_pool(req: Any, *, pool_mean_pct: Optional[float], models: Sequence[str], ledger: Path,
                    timeout_s: int, now: datetime, completer=None) -> int:
    """One reading per model, each appended to the ledger. Returns how many gave a number."""
    n_rows, lines = build_digest(req.sources)
    today = now.date().isoformat()
    prompt = build_prompt(
        question=req.question, rules=req.resolution_rules, created=req.claim_created_at,
        deadline=req.claim_deadline, today=today, n_rows=n_rows, lines=lines,
    )
    q8 = question_fingerprint(req.question)
    completer = completer or complete_text_once_with_usage
    answered = 0
    for model in models:
        row: dict[str, Any] = {
            "ts": now.isoformat(timespec="seconds"), "q8": q8, "prediction_id": req.prediction_id,
            "question": req.question, "model": model, "prompt_version": PROMPT_VERSION,
            "pool_mean_pct": pool_mean_pct, "n_rows": n_rows, "n_shown": len(lines),
            "rules_present": bool(req.resolution_rules),
        }
        try:
            text, usage = await completer(model, prompt, max_tokens=MAX_TOKENS, timeout=timeout_s)
            p, reason = parse_answer(text)
            row.update(probability=p, reason=reason, usage=usage or {})
            if p is None:
                row["error"] = "no_number"
        except Exception as exc:  # noqa: BLE001 - measurement only
            row.update(probability=None, error=repr(exc)[:300])
        answered += row["probability"] is not None
        append_line(ledger, json.dumps(row, ensure_ascii=False))
        logger.info(
            "event=pool_digest_shadow q8=%s model=%s p=%s pool=%s n=%d shown=%d rules=%s err=%s",
            q8, model, row["probability"], pool_mean_pct, n_rows, len(lines),
            row["rules_present"], row.get("error", ""),
        )
    return answered


def maybe_fire(req: Any, *, pool_mean_pct: Optional[float], settings: Any) -> None:
    """Schedule today's reading for this pool if it is due. Returns at once; never raises."""
    try:
        models = models_of(settings.pool_digest_shadow_models)
        if not models or not req.question:
            return
        if build_digest(req.sources)[0] < MIN_ROWS:
            return
        now = datetime.now(timezone.utc)
        cache = _cache(settings.resolved_pool_digest_shadow_path)
        q8 = question_fingerprint(req.question)
        day = now.date().isoformat()
        if not _claim_slot(cache, q8, day, len(models), settings.pool_digest_shadow_daily_cap):
            return

        async def go() -> None:
            try:
                async with _one_at_a_time:
                    answered = await read_pool(
                        req, pool_mean_pct=pool_mean_pct, models=models,
                        ledger=settings.resolved_pool_digest_shadow_ledger, now=now,
                        timeout_s=settings.pool_digest_shadow_timeout_seconds,
                    )
                if answered == 0:
                    # Nothing usable was logged: let a later recompute today try again. The
                    # calls stay counted against the daily cap.
                    cache.delete(f"slot:{q8}:{day}")
            except Exception:  # noqa: BLE001 - measurement only
                logger.warning("event=pool_digest_shadow_error", exc_info=True)

        task = asyncio.get_running_loop().create_task(go())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception:  # noqa: BLE001 - measurement only
        logger.warning("event=pool_digest_shadow_error", exc_info=True)
