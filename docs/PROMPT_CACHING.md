# Bedrock prompt caching — gatekeeper/extractor cost reduction

> **Provider note (updated 2026-12-15):** written for AWS Bedrock. Since 2026-12-03 every Claude
> role runs on Vertex AI (the `vertex-claude-*.conf` drop-ins, Daatan/platform#69), which takes
> the same `cache_control` block (below); the extractor did too, on both lanes, until it left
> Claude. **Since
> 2026-12-13 the extractor is Gemini 3.8 Flash (retro#1180), and this mechanism no longer applies
> to it:** `tm/llm.py` adds `cache_control` only for ids matching `_PROMPT_CACHE_MODEL_MARKERS`
> (`.anthropic.`, `.amazon.nova`, `vertex_ai/claude-`), so a Gemini call carries no cache block.
> Every gatekeeper runs Gemini 3.5 Flash-Lite too (batch since 2026-12-04, `/forecast`'s live
> gate since 2026-12-13); `/relevance`'s Vertex context cache is a different mechanism
> (`relevance-cache.conf`, retro#1099). The Bedrock measurements below are kept as the record.

## Why

July 2026 cost analysis found the article extractor (`pipeline/src/tm/extractor.py`)
responsible for the majority of the account's AWS bill, driven by Claude Haiku 4.5
running on the live `oracle-api` service. Roughly 87% of the extractor's per-call
input tokens are its fixed instructional/few-shot block (`PROMPT_PREFIX`, ~6,700
tokens) — identical text on every single call, system-wide, regardless of article or
prediction. That's exactly what Bedrock/Anthropic prompt caching exists for: mark a
repeated prefix once, and every subsequent call within the cache TTL bills a
cache-read rate (roughly 10% of normal input price) instead of full price for that
portion.

This is a pure cost lever — same model, same prompt content, same output. It does
NOT change what gets asked or answered.

## What changed

- `pipeline/src/tm/gatekeeper.py` and `pipeline/src/tm/extractor.py`: each module's
  single `PROMPT` constant was split into `PROMPT_PREFIX` (fixed instructions, no
  `.format()` placeholders, unchanged text) and `PROMPT_SUFFIX` (article + per-call
  variable fields + output-format spec, still `.format()`-ed exactly as before).
  `PROMPT_PREFIX + PROMPT_SUFFIX` is byte-identical to the old single `PROMPT` string
  — nothing was reworded or reordered.
- `pipeline/src/tm/llm.py::complete_structured` gained an optional `cached_prefix`
  param. When given AND `settings.enable_prompt_cache` is on, the message content
  becomes two blocks — the prefix marked `cache_control: {"type": "ephemeral"}`, then
  the per-call prompt. When the flag is off (its original default; `True` since the rollout
  below) or no prefix is given,
  content is the same flat concatenated string as before caching existed at all —
  this fallback matters: it's what keeps every call correct even with the flag off.
- `pipeline/src/tm/config.py`: new `enable_prompt_cache` kill-switch, shipped `False`
  then flipped to `True` once the smoke test (below) confirmed it live.

Later additions to the same path:

- **Model allowlist (retro#650).** `llm.py` sends cache blocks only to model IDs containing
  `.anthropic.` or `.amazon.nova`; any other model gets the flat string (prefix still
  included) and logs `event=prompt_cache_skipped_unsupported_model`.
- **Claude on Vertex AI (Daatan/platform#69).** The allowlist also matches `vertex_ai/claude-`:
  Vertex takes the same Anthropic `cache_control` block, and litellm 1.110 passes it through
  unchanged. Without it a switch to a `vertex_ai/claude-*` extractor would send the ~22.8k-token
  prefix at full price on every call. Other `vertex_ai/` models (Gemini) still get the flat
  string. The drop-ins are installed (the live extractor's since 2026-12-03 14:39 UTC,
  `docs/ORACLE_DEPLOY.md`). Their apply steps require `api/scripts/smoke_claude_vertex.py`'s
  write-then-read to pass on the box first. No measurement on live Vertex traffic is recorded
  here yet.
- **Single-article requests (retro#564, retro#876).** A lone article has no second call
  inside the cache TTL to read the write, so the extractor prepends `PROMPT_PREFIX` to the
  prompt uncached (`cached_prefix=None`). The prefix is still sent — from 2026-08-21 to
  09-26 it was dropped entirely on these calls, which retro#876 fixed. **Don't use live
  extraction figures from that window as a baseline:** about two thirds of live requests had one
  article, so their claims were produced without the rules. Batch and offline runs were not
  affected. Multi-article
  `/forecast` requests shared a `CacheWriteCoordinator`: the first call wrote the cache,
  the rest waited for it and then read it. **Off since retro#1178** (see below).
- **Single-article requests cache again (retro#894, 2026-10-03).** The "nobody reads the
  write" premise above is about one request; the prefix (~22.8k tokens: instructor's schema
  system message + `PROMPT_PREFIX`) is identical across *every* extractor call system-wide,
  and news-indexer pushes arrive back-to-back (median gap 66 s), so a push can read what the
  previous push or batch call wrote. Measured 09-26→10-02 (retro#849 comment): simulated push
  hit rate ~58% vs a 21.7% break-even → ~$1.2/day; worst case (no reads) −$0.73/day.
  `extractor_cache_single_article` (`EXTRACTOR_CACHE_SINGLE_ARTICLE`, default `true`) sends
  the cache block on 1-article calls; `false` restores the uncached-prefix behaviour above.
- **No cache-write coordinator (retro#1178, 2026-12-07).** The coordinator's wait counted
  against each article's 35 s `per_article_timeout_seconds`, so a waiting article paid two
  Haiku 5.5 extractions (~13 s each) inside one budget. On 12-05..12-07, 8.5% of articles in
  multi-article requests timed out, against none in single-article ones, and daatan records
  those as terminal `oracle_omitted`. The write it saved is rarely needed: 92.9% of
  single-article calls, which never coordinate, already read the cache left by the previous
  call, and only ~6% of multi-article requests start more than 5 min after one. On those, each
  of the N−1 later calls writes the prefix instead of reading it: cents a day.
  `extractor_cache_coordinator` (`EXTRACTOR_CACHE_COORDINATOR`, `api/`, default `false`) puts
  the retro#564 wait back.
  The instructions are sent either way. Check: daatan `oracle_call_logs.cacheReadTokens` for
  `source='news-indexer'` 48 h after deploy — revert if fewer than ~20% of pushes show a read.
- **Extraction memo (retro#895).** A separate, coarser lever: an extractor call whose whole
  input (prompt, article, question, schema, model) repeats within `extraction_memo_ttl_hours`
  skips Bedrock entirely and reuses the stored raw output. See `docs/ORACLE_VARIABLES.md`
  (2026-10-03, retro#895).
- **Opt-in 1-hour TTL (retro#906).** `prompt_cache_ttl` (`PROMPT_CACHE_TTL`, default `""`)
  adds `"ttl": "1h"` to the cache block; litellm forwards it to Bedrock's `cachePoint` for
  Claude 4.5+ only and drops it for Nova. A 1h write costs 2× base input (5 min: 1.25×).
  Measured 2026-10-05: after retro#894 Haiku wrote ~1.23M cache tokens/day (~54 prefix
  writes), matching the ~54 extractor-call gaps/day that fall between 5 min and 1 h — each
  of those becomes a read with the 1h TTL, about −$1.2/day. Check: CloudWatch
  `AWS/Bedrock` `CacheWriteInputTokenCount` / `CacheReadInputTokenCount` for the Haiku model
  ID, day before vs day after. (Bedrock only: the extractor's calls left Bedrock on 2026-12-03.)
  **Tried and rolled back:** enabled 2026-10-06 07:17 via the oracle-api drop-in; Haiku prefix writes did not fall (≈1.48M tokens/day before, 1.4–1.66M/day after) while each write cost 2×. Removed 2026-10-09; the default `""` (5-minute cache) is live. Cause unresolved (retro#906): log cache creation/read on every extractor call and confirm `ttl` is actually sent before trying again.

## What did NOT change

- `extractor.py`'s output-format spec + trailing few-shot examples (`extractor.py`'s
  former tail, ~500-600 tokens) still sit AFTER the per-call variable fields, so they
  aren't part of the cached prefix in this first pass. Moving them earlier would
  capture a bit more, but `pipeline/tests/test_extractor_prompt.py` and prior incident notes
  document that Nova Lite is measurably sensitive to whitespace/ordering changes in
  this exact prompt — reordering needs its own regression pass (widen
  `eval_gatekeeper.py`'s pattern to the extractor) before it's worth the small extra
  win. Not done here.
- `aggregator.py`'s prompt is short with no large shared fixed block — left uncached.
- The batch pipeline (`orchestrator.py`/`runner.py`) uses the same `complete_structured`
  call path, so it gets caching for free once the flag is on — no separate change
  needed there.

## Rollout — DONE, verified against live Bedrock

`enable_prompt_cache` shipped `False`, then was flipped to `True` after
`pipeline/smoke_test_prompt_cache.py` and additional targeted runs against live
Bedrock (not mocked) confirmed real cache accounting using each caller's ACTUAL
production prompt/schema, not a synthetic stand-in:

| Model | Role | Result |
|---|---|---|
| `bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0` | live `oracle-api` extractor until retro#921 (now Haiku 5.5 + thinking; caching on 5.5 not re-measured) | 4/4 clean runs. Call 1: `cache_creation_input_tokens=9394`. Calls 2-4: `cache_read_input_tokens=9394`, `write=0`. **9,394 of 10,135 total input tokens (~93%) landed in the cached prefix.** |
| `bedrock/amazon.nova-micro-v1:0` | gatekeeper: `oracle-api`'s live gate. It was also the batch `truthmachine.service` gatekeeper until that moved to Gemini 3.5 Flash-Lite on 2026-12-04; `/relevance` runs on Gemini via a drop-in | 4/4 clean runs with the real gatekeeper prompt. Call 1 write=1182, calls 2-4 read=1182 (~90% of that call's tokens). |
| `bedrock/amazon.nova-lite-v1:0` | batch `truthmachine.service` extractor default until retro#778 (2026-09-08) — batch now defaults to Haiku like live | Caching itself works when a call succeeds (`cache_read_input_tokens` populated correctly) — but see the finding below, which is unrelated to caching. |

**A real, pre-existing bug surfaced while verifying this, filed separately —
[retro#306](https://github.com/Daatan/retro/issues/306):** Nova Lite, under
`instructor.Mode.MD_JSON`, intermittently (~60% of attempts in a 5-run local sample)
wraps its JSON response in a spurious `{"properties": {...}}` envelope instead of the
flat schema shape, failing pydantic validation. **Confirmed this reproduces with
`enable_prompt_cache=False` too** — it is not caused by, or related to, this change.
Left out of scope here; filed for separate investigation since it's a real
production-reliability question for the batch pipeline's extractor calls.

litellm's own pricing table (`model_prices_and_context_window_backup.json`) has empty
`cache_read_input_tokens`/`cache_creation_input_tokens` cost entries for the Nova
models but populated ones for Haiku — this turned out to just mean litellm can't
*price* Nova's cache tokens, not that Nova doesn't support caching mechanically; the
raw usage accounting works fine for it regardless.

**Debugging note for future smoke-test runs:** an early version of
`smoke_test_prompt_cache.py` used `max_tokens=50`, which is too small for
`GatekeeperOutput`'s schema in MD_JSON mode (reasoning text + JSON needs more room) —
the resulting truncated generation surfaced as an `instructor.InstructorRetryException`
wrapping a `litellm.Timeout` with an implausible `time taken=0.001 seconds`, which
looks exactly like "this model/region doesn't support the cache breakpoint" but isn't.
Fixed to `max_tokens=200` in the committed script. If a future run of this script
shows that same instant-timeout shape, suspect `max_tokens` before suspecting caching
support.

## Measuring ongoing savings

Via the now-logged `cache_read_input_tokens`/`cache_creation_input_tokens` fields on
every call (immediate, unambiguous — don't wait on AWS billing lag), plus a controlled
multi-day before/after Cost Explorer comparison on the
`Claude Haiku 4.5 (Amazon Bedrock Edition)` service line, holding `Invocations` volume
roughly constant.

Expected impact (directional estimate ahead of a real multi-day comparison): with
~93% of the extractor's input tokens now cached at a read price roughly 10% of normal
input price, this should land close to a 60%+ reduction in extractor cost per call.
