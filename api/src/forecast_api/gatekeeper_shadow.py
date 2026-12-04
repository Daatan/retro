"""Gatekeeper model shadow (Daatan/platform#69): run a candidate gatekeeper next to /forecast's live one.

Why: the AWS exit moves the LLM calls off Bedrock. The batch gatekeeper was measured offline
(303 articles, blind Sonnet labels), but /forecast's gate judges different inputs: caller-supplied
text, Telegram posts judged on title + snippet (``short_form``), language hints, and the title +
snippet fallback. Over 4.8 days (2026-11-29..12-04) 55% of its inputs were text no log keeps, so
an offline re-fetch could not reproduce them. This shadow judges every live input a second time,
on the candidate model, and logs the pair.

Contract (same shape as ``extractor_shadow.py``):
  * Log-only. The shadow verdict never reaches the response, the timings, ``usage_events``, the
    pool or any ``enforce_*`` step. The live gate keeps deciding.
  * Fire-and-forget. A background task with its own timeout; the request does not wait for it,
    and every failure is swallowed into ``err=`` on the log line.
  * Off by default: ``gatekeeper_shadow_model`` empty means nothing runs.
  * Same call. The shadow gets the live call's kwargs verbatim plus ``model=``, so the two
    verdicts differ only by model (pinned in ``tests/test_gatekeeper_shadow.py``).

One line per article: ``event=gatekeeper_shadow`` (see ``format_line``). Join it to
``event=article_fetch`` by ``url`` for the fetch mode.

Disagreement store. Where the two verdicts differ, the inputs (article text included) go to a
diskcache directory, so the disagreements can be labelled blind afterwards: the log keeps only
the URL. Shared by every gunicorn worker, LRU-bounded, fails open. It holds third-party text
(caller-supplied articles, Telegram posts): delete the directory once it is labelled.
Dump it with ``python -m forecast_api.gatekeeper_shadow --dump <dir>`` (JSONL on stdout).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import diskcache

logger = logging.getLogger(__name__)

# ~40 disagreements a day at <= 4000 chars each is well under a MB a day; the bound is a backstop.
_SIZE_LIMIT_BYTES = 256 * 1024 * 1024
_stores: dict[str, diskcache.Cache] = {}


def _tok(value: Any) -> str:
    """One log token: no spaces, so the line stays ``key=value`` parseable."""
    return "_".join(str(value).split()) if value is not None else ""


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:10]


def verdict(gate: Any) -> Optional[dict[str, Any]]:
    """The comparable part of one GatekeeperOutput. Pure."""
    if gate is None:
        return None
    rel = getattr(gate, "relevance_score", None)
    return {
        "pass": bool(getattr(gate, "is_prediction", False)),
        "rel": round(float(rel), 3) if rel is not None else None,
        "reason": (getattr(gate, "reason", None) or "")[:300],
    }


def _fmt_pass(v: Optional[dict[str, Any]]) -> str:
    return "none" if v is None else ("1" if v["pass"] else "0")


def _fmt_rel(v: Optional[dict[str, Any]]) -> str:
    return "none" if v is None or v["rel"] is None else f"{v['rel']:.3f}"


def agree(live: Optional[dict[str, Any]], shadow: Optional[dict[str, Any]]) -> Optional[bool]:
    """Do the two OUTCOMES match? A live error drops the article (fail-closed), so it counts as a
    reject. No shadow verdict means nothing to compare."""
    if shadow is None:
        return None
    live_pass = live["pass"] if live is not None else False
    return live_pass == shadow["pass"]


def format_line(*, url: str, prediction_id: Optional[str], live_model: str, shadow_model: str,
                live: Optional[dict[str, Any]], live_err: Optional[str],
                shadow: Optional[dict[str, Any]], usage: Optional[dict], ms: float,
                err: Optional[str], short_form: bool, language: Optional[str], n_chars: int,
                h: str, stored: bool) -> str:
    """The single log line. Fields are ``key=value`` with no spaces in values."""
    a = agree(live, shadow)
    u = usage or {}
    return " ".join([
        "event=gatekeeper_shadow",
        f"url={url}",
        f"prediction_id={prediction_id or ''}",
        f"live_model={_tok(live_model)}",
        f"shadow_model={_tok(shadow_model)}",
        f"live_pass={_fmt_pass(live)}",
        f"live_rel={_fmt_rel(live)}",
        f"live_err={_tok(live_err)}",
        f"shadow_pass={_fmt_pass(shadow)}",
        f"shadow_rel={_fmt_rel(shadow)}",
        f"agree={'none' if a is None else int(a)}",
        f"short_form={int(short_form)}",
        f"lang={_tok(language)}",
        f"n_chars={n_chars}",
        f"h={h}",
        f"stored={int(stored)}",
        f"shadow_prompt_tokens={u.get('prompt_tokens', '')}",
        f"shadow_completion_tokens={u.get('completion_tokens', '')}",
        f"shadow_ms={ms:.0f}",
        f"err={err or ''}",
    ])


def _get_store(path: Path) -> diskcache.Cache:
    key = str(path)
    store = _stores.get(key)
    if store is None:
        store = diskcache.Cache(key, size_limit=_SIZE_LIMIT_BYTES)
        _stores[key] = store
    return store


def store_disagreement(path: Path, row: dict[str, Any]) -> bool:
    """Keep one disagreement's inputs and both verdicts. Fails open; True when written."""
    try:
        key = f"gs1\x1f{row['url']}\x1f{text_hash(row['event_name'])}\x1f{row['h']}"
        _get_store(path).set(key, row)
        return True
    except Exception:  # noqa: BLE001 - fail open, measurement only
        logger.warning("event=gatekeeper_shadow_store_error", exc_info=True)
        return False


def dump(path: Path) -> list[dict[str, Any]]:
    """Every stored disagreement, oldest first."""
    store = _get_store(path)
    rows = [store.get(k) for k in store.iterkeys()]
    return sorted((r for r in rows if isinstance(r, dict)), key=lambda r: r.get("ts", ""))


async def run_shadow(
    *,
    check: Callable[..., Any],
    shadow_model: str,
    live_model: str,
    live_gate: Any,
    live_err: Optional[str],
    call_kwargs: dict[str, Any],
    url: str,
    prediction_id: Optional[str],
    timeout_s: float,
    store_path: Optional[Path],
) -> None:
    """Judge the article once more on ``shadow_model`` and log the pair. Never raises."""
    live = verdict(live_gate)
    started = time.perf_counter()
    shadow: Optional[dict[str, Any]] = None
    usage: Optional[dict] = None
    err: Optional[str] = None
    try:
        gate, usage = await asyncio.wait_for(check(**call_kwargs, model=shadow_model), timeout=timeout_s)
        shadow = verdict(gate)
    except asyncio.TimeoutError:
        err = "timeout"
    except Exception as exc:  # noqa: BLE001 - a shadow must never surface an error
        msg = "_".join(str(exc).split())[:160]
        err = f"{type(exc).__name__}:{msg}" if msg else type(exc).__name__
    ms = (time.perf_counter() - started) * 1000
    text = str(call_kwargs.get("article_text") or "")
    h = text_hash(text)
    stored = False
    try:
        if store_path is not None and agree(live, shadow) is False:
            stored = store_disagreement(store_path, {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "url": url, "prediction_id": prediction_id, "h": h,
                "live_model": live_model, "shadow_model": shadow_model,
                "live": live, "live_err": live_err, "shadow": shadow,
                **{k: call_kwargs.get(k) for k in (
                    "event_name", "source_name", "article_date", "short_form", "language",
                    "article_text")},
            })
        logger.info(format_line(
            url=url, prediction_id=prediction_id, live_model=live_model, shadow_model=shadow_model,
            live=live, live_err=live_err, shadow=shadow, usage=usage, ms=ms, err=err,
            short_form=bool(call_kwargs.get("short_form")), language=call_kwargs.get("language"),
            n_chars=len(text), h=h, stored=stored,
        ))
    except Exception:  # noqa: BLE001
        logger.exception("event=gatekeeper_shadow_log_failed")


# Strong references to in-flight shadow tasks: asyncio keeps only weak ones, and a
# garbage-collected task is silently cancelled mid-call.
_INFLIGHT: set[asyncio.Task] = set()


def fire_gatekeeper_shadow(**kwargs: Any) -> None:
    """Schedule ``run_shadow`` without awaiting it. Safe to call from a request path."""
    try:
        task = asyncio.get_running_loop().create_task(run_shadow(**kwargs))
    except RuntimeError:  # no running loop: nothing to do, shadows are optional
        return
    _INFLIGHT.add(task)
    task.add_done_callback(_INFLIGHT.discard)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "--dump":
        print("usage: python -m forecast_api.gatekeeper_shadow --dump <store dir>", file=sys.stderr)
        return 2
    for row in dump(Path(argv[1])):
        print(json.dumps(row, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
