"""One Vertex AI explicit context cache per process (retro#1099).

/relevance's short_form calls are ~43k a day and ~93% of every request is the same fixed text.
Vertex bills cached input tokens at a tenth of the normal rate, but only through an *explicit*
cache (a ``cachedContents`` resource) of at least 4,096 tokens. Implicit caching never engaged
for this prompt. This module owns that resource: create it, hand out its name, recreate it
before it expires, and stop handing it out when it misbehaves.

Lifecycle, per process (each uvicorn worker has its own):

* ``handle()`` returns the cache's resource name, creating it on first use and again once less
  than ``refresh_margin_seconds`` of its TTL is left. The old resource is not deleted on refresh;
  it expires by itself a few minutes later. The overlap costs storage only.
* ``record_failure()``: a call that used the handle failed. A rejected handle (Vertex says the
  cache is gone) is dropped at once. ``breaker_threshold`` failures in a row of any kind drop it
  too and pause the cache for ``retry_after_seconds``, so a fault this module cannot recognise
  still ends in the uncached path rather than in a failing call per request.
* A failed create also pauses the cache for ``retry_after_seconds``. ``handle()`` returns None
  while paused, and the caller sends its ordinary uncached request: the flag-off behaviour.

Cost of the cache itself: storage is $1 per 1M token-hours, so one 4.2k-token cache is ~$0.10 a
day and the four workers ~$0.41. That sits against ~$9 a day saved on input.

Credentials and project are the ones litellm uses for the same calls. They come from
``GOOGLE_APPLICATION_CREDENTIALS`` (prod: Workload Identity Federation from the EC2 role) and
``VERTEXAI_PROJECT`` / ``VERTEXAI_LOCATION``, so the cache and the requests that cite it always
live in the same project and location, which Vertex requires.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
# One `event=relevance_cache_stats` line per window: this many calls or this many seconds,
# whichever comes first, and once more from `aclose()`. The time bound matters because gunicorn
# recycles each oracle-api worker after ~500 requests (retro#1098).
_STATS_EVERY = 500
_STATS_INTERVAL_S = 600
_WINDOW_KEYS = ("created", "create_failed", "hit", "failed", "rejected", "paused", "breaker")

TokenProvider = Callable[[], Awaitable[str]]


def _default_token_provider() -> TokenProvider:
    """Application Default Credentials, refreshed off the event loop when stale."""
    state: dict[str, Any] = {}

    async def provide() -> str:
        import google.auth
        import google.auth.transport.requests

        creds: Any = state.get("creds")
        if creds is None:
            creds, _ = await asyncio.to_thread(google.auth.default, scopes=_SCOPES)
            state["creds"] = creds
        if not creds.valid:
            await asyncio.to_thread(creds.refresh, google.auth.transport.requests.Request())
        return creds.token

    return provide


def _host(location: str) -> str:
    return "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"


class VertexContextCache:
    """See the module docstring. Safe to share across the coroutines of one event loop."""

    def __init__(
        self,
        *,
        model: str,
        system_text: str,
        user_text: str,
        display_name: str,
        ttl_seconds: int = 3600,
        refresh_margin_seconds: int = 300,
        retry_after_seconds: int = 600,
        breaker_threshold: int = 5,
        project: str | None = None,
        location: str | None = None,
        token_provider: TokenProvider | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.model = model
        self._system_text = system_text
        self._user_text = user_text
        self.display_name = display_name
        self._ttl = ttl_seconds
        self._margin = min(refresh_margin_seconds, ttl_seconds // 2)
        self._retry_after = retry_after_seconds
        self._breaker = breaker_threshold
        self.project = project or os.environ.get("VERTEXAI_PROJECT")
        self.location = location or os.environ.get("VERTEXAI_LOCATION") or "global"
        self._token = token_provider or _default_token_provider()
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._name: str | None = None
        self._expires_at = 0.0
        self._paused_until = 0.0
        self._consecutive_failures = 0
        # Cumulative since the process started; the log line reports `_window` instead.
        self.stats = dict.fromkeys(_WINDOW_KEYS, 0)
        self._window = dict.fromkeys(_WINDOW_KEYS, 0)
        self._window_started = clock()

    def _live(self, now: float) -> bool:
        return self._name is not None and now < self._expires_at - self._margin

    async def handle(self) -> str | None:
        """The cache's resource name, or None when it cannot be used right now."""
        now = self._clock()
        if self._live(now):
            return self._name
        if now < self._paused_until:
            self._count("paused")
            return None
        async with self._lock:
            now = self._clock()
            if self._live(now):
                return self._name
            if now < self._paused_until:
                self._count("paused")
                return None
            return await self._create(now)

    async def _create(self, now: float) -> str | None:
        model_id = self.model.split("/", 1)[1] if self.model.startswith("vertex_ai/") else self.model
        try:
            if not self.project:
                raise RuntimeError("no Vertex project: VERTEXAI_PROJECT is unset")
            parent = f"projects/{self.project}/locations/{self.location}"
            body = {
                "model": f"{parent}/publishers/google/models/{model_id}",
                "displayName": self.display_name,
                "ttl": f"{self._ttl}s",
                "systemInstruction": {"parts": [{"text": self._system_text}]},
                "contents": [{"role": "user", "parts": [{"text": self._user_text}]}],
            }
            token = await self._token()
            async with httpx.AsyncClient(timeout=30, transport=self._transport) as client:
                resp = await client.post(
                    f"https://{_host(self.location)}/v1/{parent}/cachedContents",
                    headers={"Authorization": f"Bearer {token}"}, json=body,
                )
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
        except Exception as exc:  # noqa: BLE001 - logged; the caller falls back to the uncached path
            self._name = None
            self._paused_until = now + self._retry_after
            self._bump("create_failed")
            logger.warning(
                "event=relevance_cache_create_failed model=%s project=%s location=%s "
                "retry_in=%ds err_type=%s err=%.300s",
                self.model, self.project, self.location, self._retry_after, type(exc).__name__, exc,
            )
            return None
        self._name = data["name"]
        self._expires_at = now + self._ttl
        self._consecutive_failures = 0
        self._bump("created")
        logger.info(
            "event=relevance_cache_created name=%s display_name=%s tokens=%s ttl=%ds",
            self._name, self.display_name,
            (data.get("usageMetadata") or {}).get("totalTokenCount"), self._ttl,
        )
        return self._name

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._count("hit")

    def record_failure(self, *, rejected: bool) -> None:
        """A call that cited the handle failed. ``rejected``: Vertex refused the handle itself."""
        self._consecutive_failures += 1
        if rejected:
            self._bump("rejected")
            self._name = None
        if self._consecutive_failures >= self._breaker:
            self._bump("breaker")
            self._name = None
            self._paused_until = self._clock() + self._retry_after
            self._consecutive_failures = 0
            logger.warning(
                "event=relevance_cache_breaker_open failures=%d pause=%ds", self._breaker, self._retry_after,
            )
        self._count("failed")

    def _bump(self, key: str) -> None:
        self.stats[key] += 1
        self._window[key] += 1

    def _count(self, key: str) -> None:
        """Count one call's outcome (hit, failed or paused) and close the window when it is due."""
        self._bump(key)
        calls = self._window["hit"] + self._window["failed"] + self._window["paused"]
        if calls >= _STATS_EVERY or self._clock() - self._window_started >= _STATS_INTERVAL_S:
            self.log_stats()

    def log_stats(self) -> None:
        """Log the current window, if anything happened in it, and start a new one. Every count
        on the line covers that window only, so a day's totals are the sum of its lines."""
        if any(self._window.values()):
            logger.info(
                "event=relevance_cache_stats %s window_s=%d",
                " ".join(f"{k}={v}" for k, v in self._window.items()),
                self._clock() - self._window_started,
            )
        self._window = dict.fromkeys(_WINDOW_KEYS, 0)
        self._window_started = self._clock()

    async def aclose(self) -> None:
        """Log the last stats window, then delete the live cache resource, best effort (it would
        expire within its TTL anyway)."""
        self.log_stats()
        name, self._name = self._name, None
        if not name:
            return
        try:
            token = await self._token()
            async with httpx.AsyncClient(timeout=10, transport=self._transport) as client:
                await client.delete(f"https://{_host(self.location)}/v1/{name}",
                                    headers={"Authorization": f"Bearer {token}"})
        except Exception as exc:  # noqa: BLE001 - shutdown path, nothing to recover
            logger.info("relevance cache delete failed on shutdown name=%s err=%.200s", name, exc)
