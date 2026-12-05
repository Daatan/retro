"""retro#1099: the explicit Vertex context cache, the cached structured call, and /relevance's
short_form orchestration around them. No network: httpx.MockTransport and fake litellm calls.

The error texts in TestCacheRejection are the ones Vertex really returned through litellm 1.110.2
on 2026-12-04 for a deleted cache (400) and for a handle that never existed (404)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tm import gatekeeper, llm
from tm.models import GatekeeperOutput
from tm.vertex_cache import VertexContextCache

VERTEX = "vertex_ai/gemini-3.5-flash-lite"


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _cache(handler, clock=None, **kw) -> VertexContextCache:
    async def token() -> str:
        return "tok"

    kw.setdefault("project", "proj")
    kw.setdefault("location", "global")
    return VertexContextCache(
        model=VERTEX, system_text="SYS", user_text="FIXED", display_name="relevance-sf-test",
        token_provider=token, transport=httpx.MockTransport(handler), clock=clock or _Clock(), **kw,
    )


def _creator(log: list):
    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"name": f"projects/1/locations/global/cachedContents/{len(log)}",
                                         "usageMetadata": {"totalTokenCount": 4277}})
    return handler


class TestVertexContextCache:
    async def test_creates_once_and_reuses_the_handle(self):
        log: list = []
        cache = _cache(_creator(log))
        first = await cache.handle()
        assert first == "projects/1/locations/global/cachedContents/1"
        assert await cache.handle() == first
        assert len(log) == 1

    async def test_the_create_request_carries_the_fixed_text_where_vertex_needs_it(self):
        log: list = []
        await _cache(_creator(log), ttl_seconds=1800).handle()
        req = log[0]
        assert str(req.url) == "https://aiplatform.googleapis.com/v1/projects/proj/locations/global/cachedContents"
        assert req.headers["Authorization"] == "Bearer tok"
        body = json.loads(req.content)
        assert body == {
            "model": "projects/proj/locations/global/publishers/google/models/gemini-3.5-flash-lite",
            "displayName": "relevance-sf-test",
            "ttl": "1800s",
            "systemInstruction": {"parts": [{"text": "SYS"}]},
            "contents": [{"role": "user", "parts": [{"text": "FIXED"}]}],
        }

    async def test_a_regional_location_uses_the_regional_host(self):
        log: list = []
        await _cache(_creator(log), location="europe-west4").handle()
        assert log[0].url.host == "europe-west4-aiplatform.googleapis.com"

    async def test_recreated_before_the_ttl_runs_out(self):
        log: list = []
        clock = _Clock()
        cache = _cache(_creator(log), clock, ttl_seconds=3600, refresh_margin_seconds=300)
        first = await cache.handle()
        clock.t += 3600 - 301
        assert await cache.handle() == first
        clock.t += 2
        assert await cache.handle() != first
        assert len(log) == 2

    async def test_a_failed_create_pauses_the_cache_then_retries(self, caplog):
        calls: list = []

        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(403, json={"error": {"message": "permission denied"}})
            return httpx.Response(200, json={"name": "projects/1/locations/global/cachedContents/9"})

        clock = _Clock()
        cache = _cache(handler, clock, retry_after_seconds=600)
        with caplog.at_level("WARNING", logger="tm.vertex_cache"):
            assert await cache.handle() is None
        assert "event=relevance_cache_create_failed" in caplog.text
        assert "HTTP 403" in caplog.text
        clock.t += 599
        assert await cache.handle() is None
        assert len(calls) == 1          # paused: no create attempt per request
        clock.t += 2
        assert await cache.handle() == "projects/1/locations/global/cachedContents/9"

    async def test_no_project_is_a_failed_create_not_a_crash(self, monkeypatch):
        monkeypatch.delenv("VERTEXAI_PROJECT", raising=False)
        log: list = []
        cache = _cache(_creator(log), project=None)
        cache.project = None
        assert await cache.handle() is None
        assert log == []
        assert cache.stats["create_failed"] == 1

    async def test_a_rejected_handle_is_dropped_at_once(self):
        log: list = []
        cache = _cache(_creator(log))
        first = await cache.handle()
        cache.record_failure(rejected=True)
        second = await cache.handle()
        assert second is not None and second != first
        assert cache.stats["rejected"] == 1

    async def test_consecutive_failures_open_the_breaker(self, caplog):
        log: list = []
        clock = _Clock()
        cache = _cache(_creator(log), clock, breaker_threshold=3, retry_after_seconds=600)
        await cache.handle()
        cache.record_failure(rejected=False)
        cache.record_failure(rejected=False)
        assert await cache.handle() is not None
        with caplog.at_level("WARNING", logger="tm.vertex_cache"):
            cache.record_failure(rejected=False)
        assert "event=relevance_cache_breaker_open" in caplog.text
        assert await cache.handle() is None
        clock.t += 601
        assert await cache.handle() is not None

    async def test_a_success_resets_the_failure_count(self):
        log: list = []
        cache = _cache(_creator(log), breaker_threshold=2)
        await cache.handle()
        cache.record_failure(rejected=False)
        cache.record_success()
        cache.record_failure(rejected=False)
        assert await cache.handle() is not None
        assert cache.stats["breaker"] == 0

    async def test_aclose_deletes_the_live_resource(self):
        log: list = []
        cache = _cache(_creator(log))
        name = await cache.handle()
        await cache.aclose()
        assert log[-1].method == "DELETE"
        assert str(log[-1].url) == f"https://aiplatform.googleapis.com/v1/{name}"

    def test_the_relevance_cache_holds_the_md_json_system_message_and_the_fixed_text(self):
        cache = gatekeeper.relevance_short_form_cache(VERTEX, project="p")
        assert cache._system_text == llm.md_json_system_message(GatekeeperOutput)
        assert cache._user_text == gatekeeper.RELEVANCE_SHORT_FORM_CACHED_TEXT
        assert cache.display_name.startswith("relevance-sf-")


class TestCacheStatsLine:
    """retro#1098: gunicorn recycles each worker after ~500 requests, so the stats line closes on
    time as well as on count, reports per-window counts, and is flushed by aclose()."""

    def _lines(self, caplog) -> list[str]:
        return [r.getMessage() for r in caplog.records if "event=relevance_cache_stats" in r.getMessage()]

    async def test_window_closes_on_time_with_per_window_counts(self, caplog):
        from tm import vertex_cache
        clock = _Clock()
        cache = _cache(_creator([]), clock=clock)
        with caplog.at_level("INFO", logger="tm.vertex_cache"):
            await cache.handle()
            cache.record_success()
            assert self._lines(caplog) == []
            clock.t += vertex_cache._STATS_INTERVAL_S
            cache.record_success()
            cache.record_success()
        lines = self._lines(caplog)
        assert len(lines) == 1
        assert "created=1 create_failed=0 hit=2 failed=0" in lines[0]
        assert f"window_s={vertex_cache._STATS_INTERVAL_S}" in lines[0]
        assert cache.stats["hit"] == 3                 # the cumulative counters keep counting

    async def test_window_closes_on_count(self, caplog, monkeypatch):
        from tm import vertex_cache
        monkeypatch.setattr(vertex_cache, "_STATS_EVERY", 3)
        cache = _cache(_creator([]))
        with caplog.at_level("INFO", logger="tm.vertex_cache"):
            for _ in range(6):
                cache.record_success()
        lines = self._lines(caplog)
        assert len(lines) == 2 and all("hit=3" in line for line in lines)

    async def test_aclose_flushes_the_last_window(self, caplog):
        cache = _cache(_creator([]))
        with caplog.at_level("INFO", logger="tm.vertex_cache"):
            await cache.handle()
            cache.record_success()
            await cache.aclose()
            await cache.aclose()                       # nothing new: no second line
        lines = self._lines(caplog)
        assert len(lines) == 1 and "created=1 create_failed=0 hit=1" in lines[0]


class TestCacheRejection:
    DELETED = ('litellm.BadRequestError: Vertex_aiException BadRequestError - {"error": {"code": 400, '
               '"message": "Invalid resource state for cache content 165172188662464512.", '
               '"status": "INVALID_ARGUMENT"}}')
    UNKNOWN = ('litellm.NotFoundError: Vertex_aiException - {"error": {"code": 404, '
               '"message": "Not found: cached content metadata for 123.", "status": "NOT_FOUND"}}')

    @staticmethod
    def _exc(status, text):
        e = RuntimeError(text)
        e.status_code = status
        return e

    def test_a_deleted_or_unknown_cache_is_a_rejection(self):
        assert llm._is_cache_rejection(self._exc(400, self.DELETED))
        assert llm._is_cache_rejection(self._exc(404, self.UNKNOWN))

    def test_a_request_we_built_wrong_is_not(self):
        wrong = self._exc(400, "CachedContent can not be used with GenerateContent request setting "
                               "system_instruction, tools or tool_config.")
        assert not llm._is_cache_rejection(wrong)

    def test_capacity_and_unrelated_errors_are_not(self):
        assert not llm._is_cache_rejection(self._exc(429, "RESOURCE_EXHAUSTED cached content"))
        assert not llm._is_cache_rejection(self._exc(400, "max_tokens is too large"))
        assert not llm._is_cache_rejection(RuntimeError("Invalid resource state for cache content 1"))


class TestParseMdJson:
    def test_a_fenced_block(self):
        out = llm.parse_md_json('```json\n{"reason": "r", "is_prediction": true, "relevance_score": 0.8, '
                                '"prediction_count_estimate": 1}\n```', GatekeeperOutput)
        assert out.relevance_score == 0.8 and out.is_prediction is True

    def test_a_bare_object_with_chatter(self):
        out = llm.parse_md_json('Here: {"reason": "r", "is_prediction": false, "relevance_score": 0.0, '
                                '"prediction_count_estimate": 0} done', GatekeeperOutput)
        assert out.is_prediction is False

    def test_no_json_raises(self):
        with pytest.raises(Exception):  # noqa: B017 - any validation error is a fallback trigger
            llm.parse_md_json("I cannot judge this.", GatekeeperOutput)


_REPLY = ('```json\n{"reason": "r", "is_prediction": true, "relevance_score": 0.9, '
          '"prediction_count_estimate": 1}\n```')


class TestCompleteStructuredCached:
    def _patch(self, monkeypatch, *outcomes):
        calls = []
        queue = list(outcomes)

        async def fake(**kwargs):
            calls.append(dict(kwargs))
            nxt = queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=_REPLY))],
                usage=SimpleNamespace(prompt_tokens=4400, completion_tokens=80, total_tokens=4480,
                                      cache_read_input_tokens=4277),
                _hidden_params={"provider_specific_fields": {"traffic_type": nxt}},
            )

        monkeypatch.setattr(llm.litellm, "acompletion", fake)
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())
        return calls

    async def test_the_request_cites_the_cache_and_carries_no_system_message(self, monkeypatch):
        calls = self._patch(monkeypatch, "ON_DEMAND")
        out, usage = await llm.complete_structured_cached(
            VERTEX, GatekeeperOutput, "POST", cached_content="projects/1/cachedContents/7",
            max_tokens=200, timeout=90)
        assert out.relevance_score == 0.9
        assert len(calls) == 1
        req = calls[0]
        assert req["cached_content"] == "projects/1/cachedContents/7"
        assert req["messages"] == [{"role": "user", "content": "POST\n\n" + llm.MD_JSON_USER_REMINDER}]
        assert req["temperature"] == 0 and req["max_tokens"] == 200 and req["timeout"] == 90
        assert "extra_headers" not in req

    async def test_flex_sends_the_headers_then_falls_back_to_one_standard_call(self, monkeypatch):
        calls = self._patch(monkeypatch, RuntimeError("503 UNAVAILABLE"), "ON_DEMAND")
        await llm.complete_structured_cached(VERTEX, GatekeeperOutput, "POST", cached_content="c",
                                             max_tokens=200, timeout=90, flex=True, flex_timeout=25)
        assert len(calls) == 2
        assert calls[0]["extra_headers"] == llm.VERTEX_FLEX_HEADERS and calls[0]["timeout"] == 25
        assert "extra_headers" not in calls[1] and calls[1]["timeout"] == 90
        assert all(c["cached_content"] == "c" for c in calls)

    async def test_a_rejected_handle_is_not_retried_on_the_standard_tier(self, monkeypatch):
        dead = RuntimeError(TestCacheRejection.DELETED)
        dead.status_code = 400
        calls = self._patch(monkeypatch, dead)
        with pytest.raises(llm.CachedContentRejected):
            await llm.complete_structured_cached(VERTEX, GatekeeperOutput, "POST", cached_content="c",
                                                 max_tokens=200, timeout=90, flex=True, flex_timeout=25)
        assert len(calls) == 1

    async def test_cached_tokens_are_reported(self, monkeypatch):
        self._patch(monkeypatch, "ON_DEMAND")
        _, usage = await llm.complete_structured_cached(VERTEX, GatekeeperOutput, "POST", cached_content="c",
                                                        max_tokens=200, timeout=90)
        assert usage.get("cache_read_input_tokens") == 4277


class _FakeCache:
    def __init__(self, name="projects/1/locations/global/cachedContents/5"):
        self.model = VERTEX
        self.name = name
        self.successes = 0
        self.failures: list[bool] = []

    async def handle(self):
        return self.name

    def record_success(self):
        self.successes += 1

    def record_failure(self, *, rejected):
        self.failures.append(rejected)


_V = GatekeeperOutput(is_prediction=True, reason="v", relevance_score=0.8, prediction_count_estimate=1)
_ARGS = ("Ben Gvir: we will not sit in a government that releases terrorists.", "Fixture", "2026-12-01",
         "Ben Gvir's party will join the next coalition.")


class TestCheckRelevanceShortForm:
    def _patch(self, monkeypatch, cached_outcome):
        cached = AsyncMock(side_effect=cached_outcome) if isinstance(cached_outcome, Exception) \
            else AsyncMock(return_value=(cached_outcome, {"cache_read_input_tokens": 4277}))
        plain = AsyncMock(return_value=(_V, {"prompt_tokens": 2100}))
        monkeypatch.setattr(gatekeeper, "complete_structured_cached", cached)
        monkeypatch.setattr(gatekeeper, "complete_structured", plain)
        return cached, plain

    async def test_the_cached_prompt_answers_when_the_handle_is_live(self, monkeypatch):
        cached, plain = self._patch(monkeypatch, _V)
        cache = _FakeCache()
        out, usage, was_cached = await gatekeeper.check_relevance_short_form(
            *_ARGS, cache=cache, language="he", flex=True, flex_timeout=25)
        assert was_cached is True and out is _V
        plain.assert_not_awaited()
        kw = cached.await_args.kwargs
        assert kw["cached_content"] == cache.name and kw["flex"] is True and kw["flex_timeout"] == 25
        prompt = cached.await_args.args[2]
        assert prompt.startswith("Article:\n<article>\nBen Gvir")
        assert prompt.endswith(gatekeeper._LANGUAGE_HINT.format(language="he"))
        assert cache.successes == 1

    async def test_no_handle_sends_the_flag_off_request_unchanged(self, monkeypatch):
        cached, plain = self._patch(monkeypatch, _V)
        cache = _FakeCache(name=None)
        _, _, was_cached = await gatekeeper.check_relevance_short_form(
            *_ARGS, cache=cache, flex=True, flex_timeout=25)
        assert was_cached is False
        cached.assert_not_awaited()
        kw = plain.await_args.kwargs
        assert kw["cached_prefix"] == gatekeeper.RELEVANCE_PROMPT_PREFIX
        assert kw["flex"] is True
        assert gatekeeper._SHORT_FORM_OVERRIDE in plain.await_args.args[2]

    @pytest.mark.parametrize("exc,rejected", [
        (llm.CachedContentRejected("gone"), True),
        (ValueError("reply did not validate"), False),
        (RuntimeError("503"), False),
    ])
    async def test_any_cached_failure_falls_back_on_the_standard_tier(self, monkeypatch, exc, rejected):
        _, plain = self._patch(monkeypatch, exc)
        cache = _FakeCache()
        out, _, was_cached = await gatekeeper.check_relevance_short_form(
            *_ARGS, cache=cache, flex=True, flex_timeout=25)
        assert was_cached is False and out is _V
        assert cache.failures == [rejected]
        assert plain.await_args.kwargs["flex"] is False

    async def test_content_free_input_reaches_no_model(self, monkeypatch):
        cached, plain = self._patch(monkeypatch, _V)
        out, _, was_cached = await gatekeeper.check_relevance_short_form(
            "https://t.me/somechannel/123", "Fixture", "2026-12-01", "claim", cache=_FakeCache())
        assert was_cached is False and out.is_prediction is False
        cached.assert_not_awaited()
        plain.assert_not_awaited()


def test_the_cached_part_clears_the_vertex_minimum_with_margin():
    """Vertex refuses an explicit cache under 4,096 tokens. The cached part (system message + fixed
    text) measured 4,277 tokens with countTokens on 2026-12-05 (v4-sf2), at 15,907 characters: a cut
    of more than ~4% puts it under, and then every call silently takes the uncached path. Characters
    stand in for tokens here (no network in CI); after a cut, re-measure with countTokens."""
    chars = len(llm.md_json_system_message(GatekeeperOutput)) + len(gatekeeper.RELEVANCE_SHORT_FORM_CACHED_TEXT)
    assert chars >= 15_800, f"cached part shrank to {chars} chars: re-measure it against 4,096 tokens"
