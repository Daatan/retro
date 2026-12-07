"""retro#1178: the retro#564 cache-write coordinator is off by default.

With it on, every extractor call in a multi-article /forecast waited for the first one to
finish, inside its own 35 s per-article timeout, and 8.5% of those articles timed out.
"""
import asyncio

from forecast_api import forecaster
from tm.extractor import CacheWriteCoordinator


def test_off_by_default_for_every_request_size():
    assert forecaster.settings.extractor_cache_coordinator is False
    for n in (0, 1, 2, 5, 15):
        assert forecaster._cache_coordinator_for(n) is None


def test_on_restores_one_coordinator_per_multi_article_request(monkeypatch):
    monkeypatch.setattr(forecaster.settings, "extractor_cache_coordinator", True)
    assert forecaster._cache_coordinator_for(1) is None  # nothing to coordinate
    a = forecaster._cache_coordinator_for(2)
    b = forecaster._cache_coordinator_for(15)
    assert isinstance(a, CacheWriteCoordinator) and isinstance(b, CacheWriteCoordinator)
    assert a is not b  # per-request state, never shared


def test_without_a_coordinator_every_extraction_starts_at_once():
    """The point of the change: no call waits on another before its own work starts."""

    async def run(coordinator):
        started: list[float] = []
        loop = asyncio.get_running_loop()

        async def call():
            started.append(loop.time())
            await asyncio.sleep(0.05)
            return None, {}

        async def one():
            if coordinator is None:
                return await call()
            return await coordinator.run(call)

        t0 = loop.time()
        await asyncio.gather(*(one() for _ in range(4)))
        return [s - t0 for s in started]

    off = asyncio.run(run(forecaster._cache_coordinator_for(4)))
    assert max(off) < 0.04

    on = asyncio.run(run(CacheWriteCoordinator()))
    assert sorted(on)[1] >= 0.05  # the rest wait for the first call to finish
