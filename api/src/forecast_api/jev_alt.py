"""A second Jev-API provider, log-only, beside the live one (retro#1188).

The live provider (`JEV_PROVIDER`, today Jev 1.13 through OpenRouter) keeps deciding the
skip-gate and the `evidence_class` corrector. With `jev_alt_enabled`, the same two requests
also go to `jev_alt_provider` (default `gemini-decision`, Google's Gemini Decision 1) in a
background task, and the answers are logged next to the live ones, so a provider switch is
decided on live traffic rather than on an offline bench:

- `event=jev_gate_alt`: the alternative pass-1 `max_noul` beside the live one and Haiku's
  `n_preds` (`skipped` when the live gate skipped the article), one line per article whose
  live pass 1 ran. Joins `event=jev_gate` on `q8` + `url`.
- `event=jev_class_alt`: the alternative class per claim beside Haiku's raw class, one line
  per article the live corrector ran on. Rows are in claim order, as in `event=jev_class`.

Offline on Jev's own benches (2026-12-08): gate AUC 0.884 vs Jev 0.891 (Hebrew 0.904 vs
0.872), no claim lost at an equal 10% skip share (Decision 1 needs a threshold of ~0.15 for
that, not 0.07), evidence_class 33/40 = Jev's 33/40. Decision 1's content filter refuses
some Hebrew political text outright (8 of 55 Hebrew articles). That is logged as
`status=blocked` / `blocked_n`, never as an error, because the switch has to price it.

Never awaited, never raises, never touches a prediction or an outcome. An unknown provider
name or a missing key logs a `status=` line per article rather than going quiet.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional, Sequence

from forecast_api.jev_class import jev_evidence_classes
from forecast_api.jev_shadow import (
    PROVIDERS, _TASKS, JevProvider, jev_pass1, question_fingerprint, resolve_api_key, script_of,
)

logger = logging.getLogger(__name__)


async def _target(name: str) -> tuple[Optional[JevProvider], Optional[str], str]:
    """(provider, key, status). The key comes from the provider's own env var, else its SSM
    parameter, never from `TYPESAFE_API_KEY` or the live provider's key."""
    p = PROVIDERS.get((name or "").strip())
    if p is None:
        return None, None, "unknown_provider"
    key = await asyncio.to_thread(resolve_api_key, "", p)
    return p, key, "ok" if key else "no_key"


def _schedule(coro) -> Optional[asyncio.Task]:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return None
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


def _status(res: dict) -> str:
    err = res.get("err") or ""
    if err.startswith("JevBlocked"):
        return "blocked"
    return (res.get("skip") or err or "ok")[:80]


def fire_jev_gate_alt(*, text: str, question: str, url: Optional[str], n_preds: Optional[int],
                      live_max_noul: Optional[float], provider: str,
                      timeout_s: float) -> Optional[asyncio.Task]:
    """Pass 1 on the alternative provider; logs one `event=jev_gate_alt` line."""
    async def go() -> None:
        try:
            p, key, status = await _target(provider)
            res: dict = {}
            if p is not None and key:
                res = await jev_pass1(text=text, question=question, api_key=key, api_url=p.url,
                                      model=p.model, timeout_s=timeout_s, with_neg=False)
                status = _status(res)
            max_noul = res.get("max_noul")
            logger.info(
                "event=jev_gate_alt provider=%s max_noul=%s live_max_noul=%s n_preds=%s status=%s "
                "script=%s n_sents=%d alt_ms=%s tok_in=%s q8=%s url=%s",
                provider, f"{max_noul:.3f}" if max_noul is not None else "none",
                f"{live_max_noul:.3f}" if live_max_noul is not None else "none",
                n_preds if n_preds is not None else "skipped", status, script_of(text),
                len(res.get("sentences") or ()), res.get("ms", ""), res.get("tok_in", ""),
                question_fingerprint(question), url,
            )
        except Exception:  # noqa: BLE001 - measurement only
            logger.debug("jev gate alt failed", exc_info=True)
    return _schedule(go())


def fire_jev_class_alt(*, text: str, question: str, quotes: Sequence[Optional[str]],
                       haiku_classes: Sequence[Optional[str]], url: str, provider: str,
                       timeout_s: float) -> Optional[asyncio.Task]:
    """The class corrector's requests on the alternative provider; logs one
    `event=jev_class_alt` line. Rows: [haiku, alt, alt_p] per claim. `haiku_classes` must be
    snapshotted before the live corrector rewrites the predictions."""
    quotes, haiku_classes = list(quotes), list(haiku_classes)

    async def go() -> None:
        try:
            p, key, status = await _target(provider)
            res: dict = {}
            if p is not None and key:
                res = await jev_evidence_classes(text=text, question=question, quotes=quotes,
                                                 api_key=key, api_url=p.url, model=p.model,
                                                 timeout_s=timeout_s)
                status = (res.get("skip") or res.get("err") or "ok")[:80]
            classes = res.get("classes") or [None] * len(quotes)
            probs = res.get("p") or [0.0] * len(quotes)
            payload = {"url": url, "provider": provider, "status": status,
                       "rows": [[h, c, probs[k] if c else 0.0]
                                for k, (h, c) in enumerate(zip(haiku_classes, classes))]}
            for k in ("blocked_n", "err_n", "tok_in", "ms"):
                if k in res:
                    payload[k] = res[k]
            logger.info("event=jev_class_alt payload=%s",
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        except Exception:  # noqa: BLE001 - measurement only
            logger.debug("jev class alt failed", exc_info=True)
    return _schedule(go())
