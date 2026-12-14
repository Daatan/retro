"""Tests for the shared LLM dispatch helpers (tm.llm).

These pin the behaviour that gatekeeper / extractor / aggregator used to each
implement inline and now delegate to:
  * the rate-limit retry contract (backoff schedule, what retries vs. propagates),
  * apply_routing's settings-driven kwargs,
  * extract_usage's token parsing,
and that each caller delegates to complete_structured with its exact params
(the thing most likely to break when inlined kwargs became function args).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest

from tm import llm


def _stalled_timeout(time_taken="0.001"):
    return litellm.Timeout(
        message=f"Connection timed out. Timeout passed=Timeout(timeout=90.0), "
                f"time taken={time_taken} seconds",
        model="bedrock/x", llm_provider="bedrock",
    )


# ── retry_on_rate_limit ──────────────────────────────────────────────────────

class TestRetryOnRateLimit:
    async def test_succeeds_after_transient_rate_limits(self, monkeypatch):
        sleeps: list = []
        async def fake_sleep(s):
            sleeps.append(s)
        monkeypatch.setattr(llm.asyncio, "sleep", fake_sleep)

        calls = {"n": 0}

        @llm.retry_on_rate_limit
        async def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("Error: 429 rate limit exceeded")
            return "ok"

        assert await flaky() == "ok"
        assert calls["n"] == 3
        # First attempt has no wait; the two retries wait the first two backoffs.
        assert sleeps == llm.RATE_LIMIT_BACKOFF[:2]

    async def test_exhaustion_raises_last_rate_limit_error(self, monkeypatch):
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())

        @llm.retry_on_rate_limit
        async def always():
            raise RuntimeError("429 rate limited")

        with pytest.raises(RuntimeError, match="429"):
            await always()
        # One sleep per backoff entry (every attempt after the first).
        waited = [c.args[0] for c in llm.asyncio.sleep.await_args_list]
        assert waited == llm.RATE_LIMIT_BACKOFF

    async def test_non_rate_limit_error_propagates_immediately(self, monkeypatch):
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())
        calls = {"n": 0}

        @llm.retry_on_rate_limit
        async def boom():
            calls["n"] += 1
            raise ValueError("schema validation failed")

        with pytest.raises(ValueError):
            await boom()
        assert calls["n"] == 1
        llm.asyncio.sleep.assert_not_awaited()

    async def test_first_call_succeeds_no_sleep(self, monkeypatch):
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())

        @llm.retry_on_rate_limit
        async def fine():
            return 42

        assert await fine() == 42
        llm.asyncio.sleep.assert_not_awaited()

    async def test_retries_stalled_event_loop_timeout(self, monkeypatch):
        """retro#600: the same shared retry gets structured-output callers
        (gatekeeper/extractor/aggregator) through this false-positive too."""
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())
        calls = {"n": 0}

        @llm.retry_on_rate_limit
        async def flaky():
            calls["n"] += 1
            if calls["n"] < 2:
                raise _stalled_timeout()
            return "ok"

        assert await flaky() == "ok"
        assert calls["n"] == 2


# ── is_stalled_event_loop_timeout / retry_once_on_stalled_timeout (retro#600) ─

class TestIsStalledEventLoopTimeout:
    def test_near_zero_litellm_timeout_is_stalled(self):
        assert llm.is_stalled_event_loop_timeout(_stalled_timeout("0.001")) is True

    def test_slow_litellm_timeout_is_a_real_timeout(self):
        # A genuine timeout takes close to the full configured duration.
        assert llm.is_stalled_event_loop_timeout(_stalled_timeout("89.9")) is False

    def test_other_exception_types_are_not_stalled_timeouts(self):
        assert llm.is_stalled_event_loop_timeout(RuntimeError("time taken=0.001 seconds")) is False

    def test_litellm_timeout_without_parseable_elapsed_is_not_stalled(self):
        exc = litellm.Timeout(message="boom", model="bedrock/x", llm_provider="bedrock")
        assert llm.is_stalled_event_loop_timeout(exc) is False


class TestRetryOnceOnStalledTimeout:
    async def test_retries_exactly_once_and_succeeds(self):
        calls = {"n": 0}

        @llm.retry_once_on_stalled_timeout
        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _stalled_timeout()
            return "ok"

        assert await flaky() == "ok"
        assert calls["n"] == 2

    async def test_second_stalled_timeout_in_a_row_propagates(self):
        calls = {"n": 0}

        @llm.retry_once_on_stalled_timeout
        async def always_stalled():
            calls["n"] += 1
            raise _stalled_timeout()

        with pytest.raises(litellm.Timeout):
            await always_stalled()
        assert calls["n"] == 2  # one retry, then give up

    async def test_other_exceptions_propagate_immediately(self):
        calls = {"n": 0}

        @llm.retry_once_on_stalled_timeout
        async def boom():
            calls["n"] += 1
            raise ValueError("schema validation failed")

        with pytest.raises(ValueError):
            await boom()
        assert calls["n"] == 1


# ── is_rate_limit_error ──────────────────────────────────────────────────────

class TestIsRateLimitError:
    @pytest.mark.parametrize("msg", [
        "429 Too Many Requests",
        "Rate limit exceeded",
        "Bedrock is temporarily unavailable",
        "request limit reached",
    ])
    def test_transient_messages_are_retryable(self, msg):
        assert llm.is_rate_limit_error(Exception(msg)) is True

    @pytest.mark.parametrize("msg", [
        "schema validation error",
        "connection refused",
        "invalid model id",
        # retro#803/#805: a truncation is deterministic, not transient — "limit" in the
        # instructor message must not buy it four attempts and 210 s of backoff.
        "The output is incomplete due to a max_tokens length limit.",
        "InstructorRetryException: <failed_attempts> ... max_tokens length limit ...",
    ])
    def test_other_messages_are_not_retryable(self, msg):
        assert llm.is_rate_limit_error(Exception(msg)) is False


# ── apply_routing ────────────────────────────────────────────────────────────

class TestApplyRouting:
    def test_bedrock_default_adds_only_region(self, monkeypatch):
        monkeypatch.setattr(llm.settings, "model_api_base", "")
        monkeypatch.setattr(llm.settings, "aws_region", "us-east-1")
        out = llm.apply_routing({"model": "bedrock/x"})
        assert out["aws_region_name"] == "us-east-1"
        assert "api_base" not in out

    def test_api_base_override_adds_base_and_key(self, monkeypatch):
        monkeypatch.setattr(llm.settings, "model_api_base", "http://localhost:11434")
        monkeypatch.setattr(llm.settings, "model_api_key", "secret")
        monkeypatch.setattr(llm.settings, "aws_region", "")
        out = llm.apply_routing({"model": "ollama/x"})
        assert out["api_base"] == "http://localhost:11434"
        assert out["api_key"] == "secret"
        assert "aws_region_name" not in out


class TestClaudeVertexLocation:
    """Daatan/platform#69: `claude_vertex_location` puts `vertex_location` on Claude-on-Vertex
    calls only. Empty by default, so no request changes until a vertex-claude-*.conf drop-in
    sets it; Gemini keeps the process-wide VERTEXAI_LOCATION (`global` for 3.5 Flash-Lite)."""

    def test_default_adds_nothing(self, monkeypatch):
        monkeypatch.setattr(llm.settings, "claude_vertex_location", "")
        out = llm.apply_routing({"model": "vertex_ai/claude-haiku-5-5@default"})
        assert "vertex_location" not in out

    def test_set_location_reaches_vertex_claude(self, monkeypatch):
        monkeypatch.setattr(llm.settings, "claude_vertex_location", "us-east5")
        out = llm.apply_routing({"model": "vertex_ai/claude-sonnet-5-5@default"})
        assert out["vertex_location"] == "us-east5"

    @pytest.mark.parametrize("model", [
        "vertex_ai/gemini-3.5-flash-lite",          # /relevance: must stay on VERTEXAI_LOCATION
        "bedrock/us.anthropic.claude-haiku-5-5",    # Bedrock Claude: region is aws_region_name
        "openrouter/anthropic/claude-haiku-5-5",
    ])
    def test_other_models_never_get_it(self, monkeypatch, model):
        monkeypatch.setattr(llm.settings, "claude_vertex_location", "us-east5")
        out = llm.apply_routing({"model": model})
        assert "vertex_location" not in out

    async def test_structured_and_text_paths_both_carry_it(self, monkeypatch):
        monkeypatch.setattr(llm.settings, "claude_vertex_location", "europe-west1")
        captured: dict = {}

        async def fake_create(**kwargs):
            captured["structured"] = kwargs
            return ("OUT", SimpleNamespace(usage=None))

        async def fake_acompletion(**kwargs):
            captured["text"] = kwargs
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="x"))], usage=None)

        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
        model = "vertex_ai/claude-haiku-4-5@20251001"
        await llm.complete_structured(model, dict, "P", max_tokens=10, timeout=5)
        await llm.complete_text_once_with_usage(model, "P", max_tokens=10)
        assert captured["structured"]["vertex_location"] == "europe-west1"
        assert captured["text"]["vertex_location"] == "europe-west1"


# ── extract_usage ────────────────────────────────────────────────────────────

class TestExtractUsage:
    def test_parses_token_counts(self):
        completion = SimpleNamespace(usage=SimpleNamespace(
            prompt_tokens=10, completion_tokens=5, total_tokens=15))
        assert llm.extract_usage(completion) == {
            "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    def test_parses_cache_token_counts_when_present(self):
        completion = SimpleNamespace(usage=SimpleNamespace(
            prompt_tokens=10, completion_tokens=5, total_tokens=15,
            cache_read_input_tokens=7, cache_creation_input_tokens=3))
        assert llm.extract_usage(completion) == {
            "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
            "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3}

    def test_none_completion_returns_empty(self):
        assert llm.extract_usage(None) == {}

    def test_completion_without_usage_returns_empty(self):
        assert llm.extract_usage(SimpleNamespace(usage=None)) == {}


# ── caller delegation (the inline-kwargs → args refactor risk) ───────────────

class TestCompleteText:
    @staticmethod
    def _resp(text):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

    async def test_builds_messages_from_prompt_and_system(self, monkeypatch):
        acompletion = AsyncMock(return_value=self._resp("hello"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)

        out = await llm.complete_text_once("bedrock/x", "the prompt", system="be terse", max_tokens=10)
        assert out == "hello"
        kw = acompletion.await_args.kwargs
        assert kw["model"] == "bedrock/x"
        assert kw["messages"] == [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "the prompt"},
        ]
        assert kw["max_tokens"] == 10
        # Optional params omitted when not supplied.
        assert "temperature" not in kw and "response_format" not in kw

    async def test_passes_through_optional_params_and_messages(self, monkeypatch):
        acompletion = AsyncMock(return_value=self._resp("x"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)

        msgs = [{"role": "user", "content": "hi"}]
        await llm.complete_text_once(
            "bedrock/x", messages=msgs, max_tokens=5,
            temperature=0.15, response_format={"type": "json_object"}, timeout=30,
        )
        kw = acompletion.await_args.kwargs
        assert kw["messages"] == msgs
        assert kw["temperature"] == 0.15
        assert kw["response_format"] == {"type": "json_object"}
        assert kw["timeout"] == 30

    async def test_complete_text_once_does_not_retry(self, monkeypatch):
        acompletion = AsyncMock(side_effect=RuntimeError("429 rate limit"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())

        with pytest.raises(RuntimeError, match="429"):
            await llm.complete_text_once("bedrock/x", "p", max_tokens=5)
        assert acompletion.await_count == 1  # no retry
        llm.asyncio.sleep.assert_not_awaited()

    async def test_with_usage_returns_text_and_usage(self, monkeypatch):
        # The Oracul API's token_usage response field (docs#57 item 3) rides on
        # this sibling: same call, but the usage is returned instead of dropped.
        resp = self._resp("hello")
        resp.usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        monkeypatch.setattr(llm.litellm, "acompletion", AsyncMock(return_value=resp))

        text, usage = await llm.complete_text_once_with_usage("bedrock/x", "p", max_tokens=5)
        assert text == "hello"
        assert usage["prompt_tokens"] == 10
        assert usage["completion_tokens"] == 5
        assert usage["total_tokens"] == 15

    async def test_with_usage_reports_empty_dict_when_backend_has_none(self, monkeypatch):
        monkeypatch.setattr(llm.litellm, "acompletion", AsyncMock(return_value=self._resp("x")))
        _text, usage = await llm.complete_text_once_with_usage("bedrock/x", "p", max_tokens=5)
        assert usage == {}

    async def test_with_usage_retries_once_on_stalled_timeout(self, monkeypatch):
        calls = {"n": 0}
        async def flaky(**_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _stalled_timeout()
            return self._resp("recovered")
        monkeypatch.setattr(llm.litellm, "acompletion", flaky)

        text, _usage = await llm.complete_text_once_with_usage("bedrock/x", "p", max_tokens=5)
        assert text == "recovered"
        assert calls["n"] == 2

    async def test_complete_text_retries_on_rate_limit(self, monkeypatch):
        calls = {"n": 0}
        async def flaky(**_kw):
            calls["n"] += 1
            if calls["n"] < 2:
                raise RuntimeError("429 rate limit")
            return self._resp("recovered")
        monkeypatch.setattr(llm.litellm, "acompletion", flaky)
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())

        out = await llm.complete_text("bedrock/x", "p", max_tokens=5)
        assert out == "recovered"
        assert calls["n"] == 2  # retried once

    async def test_haiku_5_text_call_disables_thinking(self, monkeypatch):
        """retro#1101: the settlement verifier's 200-token text call came back empty on 46 of
        59 replayed cases under Haiku 5.5, because adaptive thinking spent the whole cap."""
        acompletion = AsyncMock(return_value=self._resp("x"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)

        await llm.complete_text_once("bedrock/us.anthropic.claude-haiku-5-5", "p", max_tokens=200)
        kw = acompletion.await_args.kwargs
        assert kw["thinking"] == {"type": "disabled"}
        assert "thinking" in kw["allowed_openai_params"]

        await llm.complete_text_once("bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", "p", max_tokens=200)
        assert "thinking" not in acompletion.await_args.kwargs

    async def test_haiku_5_text_thinking_opt_in_omits_the_disable_flag(self, monkeypatch):
        acompletion = AsyncMock(return_value=self._resp("x"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)

        await llm.complete_text_once_with_usage("bedrock/us.anthropic.claude-haiku-5-5", "p",
                                                max_tokens=1000, thinking=True)
        assert "thinking" not in acompletion.await_args.kwargs

    async def test_text_reasoning_effort_reaches_gemini_only(self, monkeypatch):
        """retro#1225: a text role's thinking level goes to a Gemini id (through both text
        functions), never to Claude, and an empty value sends nothing."""
        acompletion = AsyncMock(return_value=self._resp("x"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)

        for call in (llm.complete_text_once, llm.complete_text_once_with_usage):
            await call("vertex_ai/gemini-3.8-flash", "p", max_tokens=2000, reasoning_effort="low")
            kw = acompletion.await_args.kwargs
            assert kw["reasoning_effort"] == "low"
            assert "reasoning_effort" in kw["allowed_openai_params"]

        for model, effort in (("vertex_ai/claude-haiku-4-5@20251001", "low"),
                              ("vertex_ai/gemini-3.8-flash", None),
                              ("vertex_ai/gemini-3.8-flash", "")):
            await llm.complete_text_once(model, "p", max_tokens=200, reasoning_effort=effort)
            assert "reasoning_effort" not in acompletion.await_args.kwargs, (model, effort)

    async def test_text_role_params_may_carry_a_reasoning_effort(self, monkeypatch):
        """retro#1225: role params go to the call as `**role_params(role)`, so a role that sets
        `reasoning_effort` in models.yaml must be a call the text path accepts."""
        acompletion = AsyncMock(return_value=self._resp("x"))
        monkeypatch.setattr(llm.litellm, "acompletion", acompletion)

        params = {"max_tokens": 2000, "temperature": 0.0, "reasoning_effort": "low"}
        await llm.complete_text_once("vertex_ai/gemini-3.8-flash", "p", timeout=12, **params)
        assert acompletion.await_args.kwargs["reasoning_effort"] == "low"


class TestModelSupportsPromptCache:
    """retro#650 — allowlist, not denylist: an unrecognized model must default to
    unsupported, so a new model family added to the fleet degrades to full-price
    calls rather than to every call failing."""

    @pytest.mark.parametrize("model", [
        "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock/us.amazon.nova-micro-v1:0",
        "bedrock/us.amazon.nova-2-lite-v1:0",
        # Daatan/platform#69: Claude on Vertex AI takes the same Anthropic cache_control block.
        "vertex_ai/claude-haiku-5-5@default",
        "vertex_ai/claude-haiku-4-5@20251001",
        "vertex_ai/claude-sonnet-5-5@default",
    ])
    def test_known_supported_families(self, model):
        assert llm._model_supports_prompt_cache(model) is True

    @pytest.mark.parametrize("model", [
        "bedrock/qwen.qwen3-32b-v1:0",
        "bedrock/zai.glm-4.7-flash",
        "bedrock/us.meta.llama4-scout-17b-instruct-v1:0",
        "bedrock/us.deepseek.r1-v1:0",
        # Vertex is not cache-capable as a whole: only its Claude ids carry the marker.
        "vertex_ai/gemini-3.5-flash-lite",
    ])
    def test_unrecognized_families_default_to_unsupported(self, model):
        assert llm._model_supports_prompt_cache(model) is False


class TestCompleteStructuredTemperature:
    """`temperature` is optional on the wire, not just in the signature.

    Bedrock's newest Anthropic models reject the parameter outright
    ("`temperature` is deprecated for this model"), which fails 100% of calls
    to them — the same shape of breakage retro#650 hit with cache_control.
    Passing None must omit the key entirely; every existing caller passes
    nothing and must keep getting 0."""

    @staticmethod
    def _patch_client(monkeypatch):
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        return captured

    async def test_default_still_sends_zero(self, monkeypatch):
        captured = self._patch_client(monkeypatch)
        await llm.complete_structured("bedrock/x", dict, "P", max_tokens=10, timeout=5)
        assert captured["temperature"] == 0

    async def test_explicit_value_is_forwarded(self, monkeypatch):
        captured = self._patch_client(monkeypatch)
        await llm.complete_structured("bedrock/x", dict, "P", max_tokens=10, timeout=5,
                                      temperature=0.7)
        assert captured["temperature"] == 0.7

    async def test_none_omits_the_parameter_entirely(self, monkeypatch):
        captured = self._patch_client(monkeypatch)
        await llm.complete_structured("bedrock/eu.anthropic.claude-sonnet-5", dict, "P",
                                      max_tokens=10, timeout=5, temperature=None)
        assert "temperature" not in captured


class TestTemperatureRejectingModels:
    """retro#916: Bedrock rejects `temperature` on the newest Anthropic models.

    Every stage sends temperature=0 by default, so a model override onto one of
    them used to fail 100% of calls and surface as a silent abstain. The decision
    now lives in llm.py; the two lists below are the Converse probe of 2026-10-11."""

    REJECTING = [
        "bedrock/us.anthropic.claude-sonnet-5",
        "bedrock/us.anthropic.claude-sonnet-5-5",
        "bedrock/eu.anthropic.claude-sonnet-5-5",
        "bedrock/global.anthropic.claude-sonnet-5-5",
        "bedrock/us.anthropic.claude-opus-4-7",
        "bedrock/us.anthropic.claude-opus-4-8",
        "bedrock/us.anthropic.claude-opus-5",
        "bedrock/us.anthropic.claude-opus-5-5",
        "bedrock/us.anthropic.claude-haiku-5-5",
        "bedrock/global.anthropic.claude-haiku-5-5",
    ]
    ACCEPTING = [
        "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "bedrock/us.anthropic.claude-sonnet-4-6",
        "bedrock/us.anthropic.claude-opus-4-5-20251101-v1:0",
        "bedrock/us.anthropic.claude-opus-4-6-v1",
        "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "bedrock/us.amazon.nova-lite-v1:0",
        "bedrock/us.amazon.nova-2-lite-v1:0",
    ]

    @pytest.mark.parametrize("model", REJECTING)
    def test_rejecting_models_are_recognised(self, model):
        assert llm._model_rejects_temperature(model) is True

    @pytest.mark.parametrize("model", ACCEPTING)
    def test_accepting_models_are_not_touched(self, model):
        assert llm._model_rejects_temperature(model) is False

    @pytest.mark.parametrize("model", REJECTING)
    async def test_structured_call_omits_temperature(self, monkeypatch, model):
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured(model, dict, "P", max_tokens=10, timeout=5)
        assert "temperature" not in captured

    @pytest.mark.parametrize("model", ACCEPTING)
    async def test_structured_call_keeps_temperature(self, monkeypatch, model):
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured(model, dict, "P", max_tokens=10, timeout=5)
        assert captured["temperature"] == 0

    async def test_haiku_5_structured_call_disables_thinking(self, monkeypatch):
        """retro#921: Haiku 5.5 thinks by default; on the long extractor prompt the
        thinking block ate max_tokens and returned an empty body."""
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured("bedrock/us.anthropic.claude-haiku-5-5", dict, "P",
                                      max_tokens=10, timeout=5)
        assert captured["thinking"] == {"type": "disabled"}
        assert captured["allowed_openai_params"] == ["thinking"]
        captured.clear()
        await llm.complete_structured("bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", dict, "P",
                                      max_tokens=10, timeout=5)
        assert "thinking" not in captured

    async def test_haiku_5_thinking_opt_in_omits_the_disable_flag(self, monkeypatch):
        """retro#921: the extractor opts in; the key must be absent (model default = adaptive)."""
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured("bedrock/us.anthropic.claude-haiku-5-5", dict, "P",
                                      max_tokens=10, timeout=5, thinking=True)
        assert "thinking" not in captured
        assert "temperature" not in captured

    async def test_reasoning_effort_reaches_gemini_only(self, monkeypatch):
        """retro#1180: the extractor's thinking level goes to a Gemini id, never to Claude, and
        an empty value sends nothing (the model default)."""
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured("vertex_ai/gemini-3.8-flash", dict, "P",
                                      max_tokens=10, timeout=5, reasoning_effort="low")
        assert captured["reasoning_effort"] == "low"
        assert "reasoning_effort" in captured["allowed_openai_params"]
        for model, effort in (("vertex_ai/claude-haiku-5-5@default", "low"),
                              ("vertex_ai/gemini-3.8-flash", None),
                              ("vertex_ai/gemini-3.8-flash", "")):
            captured.clear()
            await llm.complete_structured(model, dict, "P", max_tokens=10, timeout=5,
                                          thinking=True, reasoning_effort=effort)
            assert "reasoning_effort" not in captured, (model, effort)

    async def test_text_call_omits_temperature_for_rejecting_model(self, monkeypatch):
        captured = {}
        async def fake_acompletion(**kwargs):
            captured.update(kwargs)
            msg = SimpleNamespace(content="ok")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
        out = await llm.complete_text_once("bedrock/us.anthropic.claude-sonnet-5-5", "p",
                                           max_tokens=5, temperature=0)
        assert out == "ok"
        assert "temperature" not in captured

    async def test_text_call_keeps_temperature_for_accepting_model(self, monkeypatch):
        captured = {}
        async def fake_acompletion(**kwargs):
            captured.update(kwargs)
            msg = SimpleNamespace(content="ok")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
        await llm.complete_text_once("bedrock/us.anthropic.claude-sonnet-4-6", "p",
                                     max_tokens=5, temperature=0)
        assert captured["temperature"] == 0
        assert "allowed_openai_params" not in captured


class TestTemperatureFromTheRegistry:
    """retro#1102 step 4b: pipeline/models.yaml's `temperature` rule decides for an id it lists
    (normalised: route and profile prefix removed); the name lists decide only for an id it does
    not list. The real entries agree with the name lists (api/tests/test_model_request_goldens.py),
    so these tests flip an entry to tell the two apart."""

    VERTEX_HAIKU_5_5 = "vertex_ai/claude-haiku-5-5@default"
    VERTEX_HAIKU_4_5 = "vertex_ai/claude-haiku-4-5@20251001"

    @staticmethod
    def _with_rule(monkeypatch, key: str, rule: str) -> None:
        import dataclasses
        reg = llm.registry()
        assert key in reg.models, f"{key} is no longer listed: pick another entry"
        models = {**reg.models, key: {**reg.models[key],
                                      "temperature": {"rule": rule, "note": "test"}}}
        monkeypatch.setattr(llm, "registry", lambda: dataclasses.replace(reg, models=models))

    @staticmethod
    async def _text_kwargs(monkeypatch, model: str) -> dict:
        captured: dict = {}
        async def fake_acompletion(**kwargs):
            captured.update(kwargs)
            msg = SimpleNamespace(content="ok")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
        await llm.complete_text_once(model, "p", max_tokens=5, temperature=0)
        return captured

    @staticmethod
    async def _structured_kwargs(monkeypatch, model: str) -> dict:
        captured: dict = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured(model, dict, "P", max_tokens=10, timeout=5)
        return captured

    async def test_the_real_entries_decide_the_live_models(self, monkeypatch):
        assert "temperature" not in await self._text_kwargs(monkeypatch, self.VERTEX_HAIKU_5_5)
        assert (await self._text_kwargs(monkeypatch, self.VERTEX_HAIKU_4_5))["temperature"] == 0
        assert "temperature" not in await self._structured_kwargs(monkeypatch, self.VERTEX_HAIKU_5_5)

    async def test_an_ok_entry_sends_it_where_the_name_lists_would_not(self, monkeypatch):
        assert llm._model_rejects_temperature(self.VERTEX_HAIKU_5_5)
        self._with_rule(monkeypatch, "claude-haiku-5-5@default", "ok")
        assert (await self._text_kwargs(monkeypatch, self.VERTEX_HAIKU_5_5))["temperature"] == 0
        assert (await self._structured_kwargs(monkeypatch, self.VERTEX_HAIKU_5_5))["temperature"] == 0

    async def test_an_ignore_entry_omits_it_where_the_name_lists_would_send_it(self, monkeypatch):
        assert not llm._model_rejects_temperature(self.VERTEX_HAIKU_4_5)
        self._with_rule(monkeypatch, "claude-haiku-4-5@20251001", "ignore")
        assert "temperature" not in await self._text_kwargs(monkeypatch, self.VERTEX_HAIKU_4_5)
        assert "temperature" not in await self._structured_kwargs(monkeypatch, self.VERTEX_HAIKU_4_5)

    @pytest.mark.parametrize("model", ["bedrock/us.anthropic.claude-haiku-5-5",
                                       "bedrock/eu.anthropic.claude-haiku-5-5",
                                       "bedrock/global.anthropic.claude-haiku-5-5"])
    async def test_one_entry_covers_every_route_and_profile(self, monkeypatch, model):
        self._with_rule(monkeypatch, "anthropic.claude-haiku-5-5", "ok")
        assert (await self._text_kwargs(monkeypatch, model))["temperature"] == 0

    @pytest.mark.parametrize("model, omitted", [
        ("openrouter/anthropic/claude-haiku-5-5", True),
        ("openrouter/anthropic/claude-haiku-4-5", False),
        ("bedrock/us.anthropic.claude-opus-4-8", True),
        ("bedrock/us.anthropic.claude-sonnet-4-6", False),
    ])
    async def test_an_unlisted_id_goes_by_the_name_lists(self, monkeypatch, model, omitted):
        from tm.model_registry import normalize_model_id
        assert normalize_model_id(model) not in llm.registry().models
        # Flipping every listed entry must not move an unlisted id.
        for key in llm.registry().models:
            self._with_rule(monkeypatch, key, "ok" if omitted else "ignore")
        assert ("temperature" not in await self._text_kwargs(monkeypatch, model)) is omitted


class TestGeminiTemperatureAllowed:
    """retro#1090: litellm >= 1.108 rejects `temperature` for Gemini 3.5+ client-side
    (UnsupportedParamsError), which made every /relevance call 502. Vertex accepts it, so
    the parameter is allowed explicitly and temperature=0 still reaches the provider."""

    GEMINI = "vertex_ai/gemini-3.5-flash-lite"

    async def test_structured_call_sends_and_allows_temperature(self, monkeypatch):
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        await llm.complete_structured(self.GEMINI, dict, "P", max_tokens=10, timeout=5)
        assert captured["temperature"] == 0
        assert captured["allowed_openai_params"] == ["temperature"]

    async def test_text_call_sends_and_allows_temperature(self, monkeypatch):
        captured = {}
        async def fake_acompletion(**kwargs):
            captured.update(kwargs)
            msg = SimpleNamespace(content="ok")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
        await llm.complete_text_once(self.GEMINI, "p", max_tokens=5, temperature=0)
        assert captured["temperature"] == 0
        assert captured["allowed_openai_params"] == ["temperature"]

    async def test_no_temperature_means_nothing_allowed(self, monkeypatch):
        captured = {}
        async def fake_acompletion(**kwargs):
            captured.update(kwargs)
            msg = SimpleNamespace(content="ok")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)
        monkeypatch.setattr(llm.litellm, "acompletion", fake_acompletion)
        await llm.complete_text_once(self.GEMINI, "p", max_tokens=5)
        assert "temperature" not in captured
        assert "allowed_openai_params" not in captured

    def test_gemini_is_not_a_rejecting_model(self):
        assert llm._model_rejects_temperature(self.GEMINI) is False

    def test_allow_param_keeps_existing_entries(self):
        kwargs = {"allowed_openai_params": ["thinking"]}
        llm._allow_param(kwargs, "temperature")
        llm._allow_param(kwargs, "temperature")
        assert kwargs["allowed_openai_params"] == ["thinking", "temperature"]

    def test_real_litellm_accepts_the_kwargs_for_gemini(self):
        """The guard the mocks above can't give: litellm's own param check must pass on the
        kwargs we build. Before the fix this raised UnsupportedParamsError on 1.109.1."""
        kwargs = {"model": self.GEMINI}
        llm._set_temperature(kwargs, self.GEMINI, 0)
        from litellm.utils import get_optional_params
        params = get_optional_params(
            model="gemini-3.5-flash-lite", custom_llm_provider="vertex_ai",
            temperature=kwargs["temperature"], allowed_openai_params=kwargs["allowed_openai_params"],
        )
        assert params.get("temperature") == 0


class TestCompleteStructuredPromptCaching:
    """cached_prefix wiring in complete_structured itself — the content shape sent
    to the underlying instructor/litellm client, not just that callers pass the
    right args (that's TestCallerDelegation below)."""

    @staticmethod
    def _patch_client(monkeypatch):
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        return captured

    async def test_cache_disabled_sends_one_flat_concatenated_string(self, monkeypatch):
        """With the flag off (verified on by default, but this must still hold for any
        environment/rollback that disables it): must NOT silently drop cached_prefix —
        content has to be the full prefix+prompt text, byte-identical to the single
        PROMPT string this used to be before the split. This is the exact bug caught
        while writing this test: an earlier draft sent `prompt` alone here, which
        would have shipped gatekeeper/extractor calls missing all their instructions."""
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", False)
        captured = self._patch_client(monkeypatch)

        await llm.complete_structured(
            "bedrock/x", dict, "SUFFIX", max_tokens=10, timeout=5, cached_prefix="PREFIX ",
        )
        assert captured["messages"] == [{"role": "user", "content": "PREFIX SUFFIX"}]

    async def test_cache_enabled_splits_into_cache_marked_content_blocks(self, monkeypatch):
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", True)
        captured = self._patch_client(monkeypatch)

        await llm.complete_structured(
            "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", dict, "SUFFIX",
            max_tokens=10, timeout=5, cached_prefix="PREFIX ",
        )
        assert captured["messages"] == [{"role": "user", "content": [
            {"type": "text", "text": "PREFIX ", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "SUFFIX"},
        ]}]

    async def test_vertex_claude_gets_the_cache_marked_blocks(self, monkeypatch):
        """Daatan/platform#69: without the "vertex_ai/claude-" marker the extractor's prefix
        would go out as one flat string on Vertex, at full input price on every call."""
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", True)
        captured = self._patch_client(monkeypatch)

        await llm.complete_structured(
            "vertex_ai/claude-haiku-5-5@default", dict, "SUFFIX",
            max_tokens=10, timeout=5, cached_prefix="PREFIX ",
        )
        assert captured["messages"] == [{"role": "user", "content": [
            {"type": "text", "text": "PREFIX ", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "SUFFIX"},
        ]}]

    async def test_cache_ttl_setting_adds_ttl_to_the_cache_block(self, monkeypatch):
        """retro#906: PROMPT_CACHE_TTL=1h asks Bedrock for the 1-hour cache."""
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", True)
        monkeypatch.setattr(llm.settings, "prompt_cache_ttl", "1h")
        captured = self._patch_client(monkeypatch)

        await llm.complete_structured(
            "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", dict, "SUFFIX",
            max_tokens=10, timeout=5, cached_prefix="PREFIX ",
        )
        assert captured["messages"][0]["content"][0] == {
            "type": "text", "text": "PREFIX ", "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }

    async def test_litellm_forwards_1h_ttl_to_bedrock_for_haiku_only(self):
        """The ttl only matters if litellm puts it in the Converse cachePoint. It does for
        Claude 4.5 and drops it for Nova, which is what keeps the gatekeeper safe."""
        from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig
        block = {"type": "text", "text": "P", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
        cfg = AmazonConverseConfig()
        haiku = cfg.get_cache_point_block(block, "content_block",
                                          model="us.anthropic.claude-haiku-4-5-20251001-v1:0")
        nova = cfg.get_cache_point_block(block, "content_block", model="us.amazon.nova-micro-v1:0")
        assert haiku["cachePoint"] == {"type": "default", "ttl": "1h"}
        assert nova["cachePoint"] == {"type": "default"}

    async def test_cache_enabled_but_unsupported_model_sends_flat_string(self, monkeypatch):
        """retro#650: Bedrock hard-rejects the whole call when cache_control is sent
        to a model family that doesn't support it (found via Qwen3 32B: 0/50 calls
        succeeded until this check existed). Must degrade to the uncached flat
        string -- same as the flag being off -- never send the cache block on
        spec, and never drop cached_prefix's content either."""
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", True)
        captured = self._patch_client(monkeypatch)

        await llm.complete_structured(
            "bedrock/qwen.qwen3-32b-v1:0", dict, "SUFFIX",
            max_tokens=10, timeout=5, cached_prefix="PREFIX ",
        )
        assert captured["messages"] == [{"role": "user", "content": "PREFIX SUFFIX"}]

    async def test_cache_enabled_but_no_prefix_given_sends_flat_string(self, monkeypatch):
        """Callers that never pass cached_prefix (aggregator today) are unaffected by
        the flag either way."""
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", True)
        captured = self._patch_client(monkeypatch)

        await llm.complete_structured("bedrock/x", dict, "SUFFIX", max_tokens=10, timeout=5)
        assert captured["messages"] == [{"role": "user", "content": "SUFFIX"}]


class TestSingleArticleRequestBody:
    """retro#894: the request body actually sent to Bedrock for a single-article extractor
    call — end to end through extract_predictions -> complete_structured -> the client."""

    HAIKU = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"

    @staticmethod
    def _patch_client(monkeypatch):
        captured = {}
        async def fake_create(**kwargs):
            captured.update(kwargs)
            return ("OUT", SimpleNamespace(usage=None))
        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        return captured

    async def _send(self, monkeypatch, *, single_cache: bool):
        from tm import extractor
        monkeypatch.setattr(llm.settings, "enable_prompt_cache", True)
        monkeypatch.setattr(extractor.settings, "extractor_cache_single_article", single_cache)
        captured = self._patch_client(monkeypatch)
        await extractor.extract_predictions(
            "article body", "src", "2024-01-01", "Event", "desc",
            is_single_article=True, model=self.HAIKU,
        )
        return extractor, captured["messages"][0]["content"]

    async def test_cache_point_present_and_instructions_sent_once(self, monkeypatch):
        extractor, content = await self._send(monkeypatch, single_cache=True)
        assert isinstance(content, list) and len(content) == 2
        assert content[0] == {"type": "text", "text": extractor.PROMPT_PREFIX,
                              "cache_control": {"type": "ephemeral"}}
        assert "## SETTLED" in content[0]["text"]          # retro#876: instructions present
        assert extractor.PROMPT_PREFIX not in content[1]["text"]   # ...and not sent twice
        assert "article body" in content[1]["text"]

    async def test_setting_off_sends_flat_string_with_instructions(self, monkeypatch):
        extractor, content = await self._send(monkeypatch, single_cache=False)
        assert isinstance(content, str)
        assert content.startswith(extractor.PROMPT_PREFIX)
        assert content.count(extractor.PROMPT_PREFIX) == 1
        assert "cache_control" not in content


class TestCallerDelegation:
    async def test_gatekeeper_delegates_with_exact_params(self, monkeypatch):
        from tm import gatekeeper
        from tm.models import GatekeeperOutput

        captured = {}
        async def fake(model, response_model, prompt, *, max_tokens, timeout, temperature,
                       cached_prefix=None, flex, flex_timeout):
            captured.update(model=model, response_model=response_model,
                            prompt=prompt, max_tokens=max_tokens, timeout=timeout,
                            temperature=temperature,
                            cached_prefix=cached_prefix, flex=flex, flex_timeout=flex_timeout)
            return ("OUT", {"total_tokens": 1})
        monkeypatch.setattr(gatekeeper, "complete_structured", fake)

        result = await gatekeeper.check_is_prediction("article", "src", "2024-01-01", "Some Event",
                                                    role="gatekeeper_batch")
        assert result == ("OUT", {"total_tokens": 1})
        # retro#1098: Flex is off unless a caller asks for it (only /relevance does).
        assert captured["flex"] is False and captured["flex_timeout"] is None
        assert captured["model"] == gatekeeper.settings.gatekeeper_model
        assert captured["response_model"] is GatekeeperOutput
        assert captured["max_tokens"] == 200
        assert captured["timeout"] == 90
        # The role's params (pipeline/models.yaml, retro#1102 step 3b): temperature is sent
        # explicitly now, at complete_structured's own default.
        assert captured["temperature"] == 0
        assert "Some Event" in captured["prompt"]
        # Full article text reaches the gate (no front-trim): the old
        # article_text[200:2700] slice emptied short inputs like this one.
        assert "article" in captured["prompt"]
        # The fixed instructions go through as their own cacheable prefix, not
        # concatenated into `prompt` — that's the whole point of the split.
        assert captured["cached_prefix"] == gatekeeper.PROMPT_PREFIX

    async def test_extractor_delegates_with_exact_params(self, monkeypatch):
        from tm import extractor
        from tm.models import ExtractionOutput

        captured = {}
        async def fake(model, response_model, prompt, *, max_tokens, timeout, cached_prefix=None, thinking=False,
                       reasoning_effort=None):
            captured.update(model=model, response_model=response_model,
                            max_tokens=max_tokens, timeout=timeout, cached_prefix=cached_prefix,
                            thinking=thinking, reasoning_effort=reasoning_effort)
            return ("OUT", {})
        monkeypatch.setattr(extractor, "complete_structured", fake)

        await extractor.extract_predictions("article", "src", "2024-01-01", "Event", "desc")
        assert captured["model"] == extractor.settings.extractor_model
        assert captured["response_model"] is ExtractionOutput
        # retro#803/#805: 1200/1500 both still truncated at 2200; retro#921 raised it for a thinking model
        assert captured["max_tokens"] == extractor.settings.extractor_max_tokens >= 6000
        assert captured["thinking"] is True
        assert captured["timeout"] == 180
        assert captured["cached_prefix"] == extractor.PROMPT_PREFIX
        # retro#1180: Gemini's thinking level; complete_structured drops it for non-Gemini ids
        assert captured["reasoning_effort"] == extractor.settings.extractor_reasoning_effort == "low"

    async def test_extractor_sends_the_setting_not_the_roles_cap(self, monkeypatch):
        """retro#1102 step 3b: models.yaml only gives extractor_max_tokens its default; a set
        EXTRACTOR_MAX_TOKENS must still be what goes out."""
        from tm import extractor, model_roles

        captured = {}
        async def fake(model, response_model, prompt, *, max_tokens, **kwargs):
            captured["max_tokens"] = max_tokens
            return ("OUT", {})
        monkeypatch.setattr(extractor, "complete_structured", fake)
        monkeypatch.setattr(extractor.settings, "extractor_max_tokens", 1234)
        assert model_roles.role_params("extractor")["max_tokens"] != 1234

        await extractor.extract_predictions("article", "src", "2024-01-01", "Event", "desc")
        assert captured["max_tokens"] == 1234

    async def test_aggregator_delegates_and_returns_output_only(self, monkeypatch):
        from tm import aggregator
        from tm.models import PredictionExtraction

        captured = {}
        # A real model, not a string sentinel: since retro#681 the aggregator
        # carries `reader_confidence` across the collapse, so it reads the
        # object back. A sentinel that isn't a PredictionExtraction would only
        # be testing that this function never touches its own return value.
        sentinel = PredictionExtraction(quote="qA", claim="cA", stance=0.1, certainty=0.5)

        async def fake(model, response_model, prompt, *, max_tokens, timeout, temperature):
            captured.update(model=model, response_model=response_model,
                            max_tokens=max_tokens, timeout=timeout, temperature=temperature)
            return (sentinel, {"total_tokens": 9})
        monkeypatch.setattr(aggregator, "complete_structured", fake)

        preds = [
            PredictionExtraction(quote="q1", claim="c1", stance=0.5, certainty=0.6),
            PredictionExtraction(quote="q2", claim="c2", stance=-0.3, certainty=0.4),
        ]
        out = await aggregator.aggregate_article_predictions(preds, "Event", "src", "2024-01-01")
        assert out is sentinel  # usage is discarded by the aggregator
        # Its own knob since retro#911; it only matched extractor_model while the defaults coincided.
        assert captured["model"] == aggregator.settings.aggregator_model
        assert captured["response_model"] is PredictionExtraction
        assert captured["max_tokens"] == 1000
        assert captured["timeout"] == 120
        assert captured["temperature"] == 0


class TestVertexFlex:
    """retro#1098: Vertex AI Flex PayGo on request, with a standard-tier fallback.

    The Flex attempt must carry the two request headers and its own (short) timeout; any failure
    of it must fall back to exactly one standard call, and must not reach the rate-limit backoff.
    A model without a Flex tier, or the flag off, must send the request it always sent."""

    VERTEX = "vertex_ai/gemini-3.5-flash-lite"

    @staticmethod
    def _completion(traffic):
        hidden = {"provider_specific_fields": {"traffic_type": traffic}} if traffic else {}
        return SimpleNamespace(usage=None, _hidden_params=hidden)

    def _patch(self, monkeypatch, *outcomes):
        """Each call pops the next outcome: an exception to raise, or a trafficType to return."""
        calls = []
        queue = list(outcomes)

        async def fake_create(**kwargs):
            calls.append(dict(kwargs))
            nxt = queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return ("OUT", self._completion(nxt))

        monkeypatch.setattr(llm.client.chat.completions, "create_with_completion", fake_create)
        monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())
        return calls

    async def test_flex_sends_the_headers_and_its_own_timeout(self, monkeypatch):
        calls = self._patch(monkeypatch, "ON_DEMAND_FLEX")
        out, _ = await llm.complete_structured(self.VERTEX, dict, "P", max_tokens=10, timeout=90,
                                               flex=True, flex_timeout=25)
        assert out == "OUT"
        assert len(calls) == 1
        assert calls[0]["extra_headers"] == llm.VERTEX_FLEX_HEADERS
        assert calls[0]["timeout"] == 25

    async def test_flex_off_sends_no_headers(self, monkeypatch):
        calls = self._patch(monkeypatch, "ON_DEMAND")
        await llm.complete_structured(self.VERTEX, dict, "P", max_tokens=10, timeout=90)
        assert len(calls) == 1
        assert "extra_headers" not in calls[0]
        assert calls[0]["timeout"] == 90

    async def test_non_vertex_model_ignores_the_flag(self, monkeypatch):
        calls = self._patch(monkeypatch, None)
        await llm.complete_structured("bedrock/us.amazon.nova-micro-v1:0", dict, "P",
                                      max_tokens=10, timeout=90, flex=True, flex_timeout=25)
        assert len(calls) == 1
        assert "extra_headers" not in calls[0]
        assert calls[0]["timeout"] == 90

    @pytest.mark.parametrize("exc", [
        litellm.RateLimitError("RESOURCE_EXHAUSTED", llm_provider="vertex_ai", model="m"),
        litellm.Timeout("timed out", model="m", llm_provider="vertex_ai"),
        RuntimeError("503 UNAVAILABLE wrapped by instructor"),
    ])
    async def test_any_flex_failure_falls_back_to_one_standard_call(self, monkeypatch, exc):
        calls = self._patch(monkeypatch, exc, "ON_DEMAND")
        out, _ = await llm.complete_structured(self.VERTEX, dict, "P", max_tokens=10, timeout=90,
                                               flex=True, flex_timeout=25)
        assert out == "OUT"
        assert len(calls) == 2
        assert calls[0]["extra_headers"] == llm.VERTEX_FLEX_HEADERS
        assert "extra_headers" not in calls[1]
        assert calls[1]["timeout"] == 90
        # The fallback happened inside the call, not through the 30/60/120 s rate-limit backoff.
        llm.asyncio.sleep.assert_not_awaited()

    async def test_flex_not_honoured_is_logged(self, monkeypatch, caplog):
        self._patch(monkeypatch, "ON_DEMAND")
        with caplog.at_level("WARNING", logger="tm.llm"):
            await llm.complete_structured(self.VERTEX, dict, "P", max_tokens=10, timeout=90,
                                          flex=True, flex_timeout=25)
        assert "event=flex_not_honoured" in caplog.text

    def test_traffic_type_reads_litellms_hidden_params(self):
        assert llm.traffic_type(self._completion("ON_DEMAND_FLEX")) == "ON_DEMAND_FLEX"
        assert llm.traffic_type(self._completion(None)) is None
        assert llm.traffic_type(SimpleNamespace(usage=None)) is None

    def test_flex_stats_line_carries_window_latency(self, monkeypatch, caplog):
        monkeypatch.setattr(llm, "_FLEX_STATS_EVERY", 4)
        stats = llm._FlexStats()
        with caplog.at_level("INFO", logger="tm.llm"):
            stats.record("flex", 6.0)
            stats.record("flex", 10.0)
            stats.record("fallback")
            stats.record("not_flex", 2.0)
        assert "attempts=4 flex=2 not_flex=1 fallback=1" in caplog.text
        assert "window_answered=3 mean_s=6.0 max_s=10.0" in caplog.text
        assert stats.window_ok == 0 and stats.window_max == 0.0   # window reset after the line

    def test_flex_stats_counts_are_per_window(self, monkeypatch, caplog):
        # retro#1098: every count covers its own window, so a day's totals are the sum of lines.
        monkeypatch.setattr(llm, "_FLEX_STATS_EVERY", 2)
        stats = llm._FlexStats()
        with caplog.at_level("INFO", logger="tm.llm"):
            for _ in range(4):
                stats.record("fallback")
        lines = [r.getMessage() for r in caplog.records if "event=flex_stats" in r.getMessage()]
        assert len(lines) == 2
        assert all("attempts=2 flex=0 not_flex=0 fallback=2" in line for line in lines)

    def test_flex_stats_window_also_closes_on_time(self, monkeypatch, caplog):
        # gunicorn recycles an oracle-api worker every ~500 requests, so a count-only window
        # never closed in prod (retro#1098). Time closes it too.
        now = [0.0]
        stats = llm._FlexStats(clock=lambda: now[0])
        with caplog.at_level("INFO", logger="tm.llm"):
            stats.record("flex", 8.0)
            now[0] = llm._FLEX_STATS_INTERVAL_S - 1
            stats.record("flex", 9.0)
            assert "event=flex_stats" not in caplog.text
            now[0] = llm._FLEX_STATS_INTERVAL_S
            stats.record("fallback")
        assert f"attempts=3 flex=2 not_flex=0 fallback=1 window_answered=2 mean_s=8.5 max_s=9.0 window_s={llm._FLEX_STATS_INTERVAL_S}" in caplog.text
        assert stats.attempts == 0 and stats.window_started == llm._FLEX_STATS_INTERVAL_S

    def test_log_flex_stats_flushes_a_partial_window_and_skips_an_empty_one(self, monkeypatch, caplog):
        stats = llm._FlexStats()
        monkeypatch.setattr(llm, "_flex_stats", stats)
        with caplog.at_level("INFO", logger="tm.llm"):
            llm.log_flex_stats()                     # nothing recorded: no line
            assert "event=flex_stats" not in caplog.text
            stats.record("flex", 5.0)
            llm.log_flex_stats()                     # shutdown: the partial window is logged
        assert "attempts=1 flex=1 not_flex=0 fallback=0 window_answered=1 mean_s=5.0" in caplog.text

