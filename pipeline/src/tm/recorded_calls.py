"""Record and replay model calls, for the offline harnesses (retro#1218). Never the live path.

A harness runs a stage inside ``session(...)`` and each of its cases inside ``case(id)``:

    with session(path, record=args.record, prompt_version="v1") as calls:
        with calls.case("case-1"):
            answer = await stage(...)

**Replay is the default**: nothing leaves the machine, and each call is answered from the
recording. ``record=True`` (a harness's ``--record``) makes the real call and keeps the answer.

The two seams are the last step before the provider, so the recorded parameters are the ones
that would be sent: ``litellm.acompletion`` (text calls) and ``tm.llm.client`` (structured
calls). The context-cache path of ``/relevance`` is not covered.

A call is matched on the prompt text (for a structured call, with the response schema), the
model and the parameters. A replayed call that matches nothing raises ``ReplayError`` when the
case ends, and says which of the three moved. The stages fail open and would swallow an exception raised at the
call itself, which is why the error waits for the end of the case.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

from . import llm

#: How a call travels, not what it asks: left out of the recorded parameters.
_TRANSPORT_KWARGS = frozenset({
    "messages", "model", "response_model", "api_base", "api_key", "aws_region_name",
    "vertex_location", "vertex_project", "timeout", "max_retries", "extra_headers",
})


class ReplayError(Exception):
    """A recorded answer is missing or no longer fits, or a recording call failed."""


class _Refused(Exception):
    # What a stage sees. Its text must not look like a throttle (`llm.is_rate_limit_error`),
    # or the stage's retry would back off for minutes.
    def __init__(self) -> None:
        super().__init__("replay refused this call")


@dataclass
class _Case:
    case_id: str
    calls: list[dict] = field(default_factory=list)
    unused: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    #: Recording failures the caller retries, by prompt: a later answer clears them.
    retried: dict[str, str] = field(default_factory=dict)


def _text_of(content: Any) -> str:
    """A message's text. Prompt caching splits one prompt into blocks; join them, so turning
    it on or off does not read as a changed prompt."""
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content)


def fingerprint(messages: list[dict], response_model: Any = None) -> str:
    """Identity of what the model reads."""
    seen = {
        "messages": [[m.get("role"), _text_of(m.get("content"))] for m in messages],
        "schema": llm.rendered_response_schema(response_model) if response_model else None,
    }
    return hashlib.sha256(json.dumps(seen, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _params(kwargs: dict) -> dict:
    return {k: v for k, v in sorted(kwargs.items()) if k not in _TRANSPORT_KWARGS}


class Session:
    def __init__(self, path: Path, *, record: bool, prompt_version: str) -> None:
        self.path = path
        self.record = record
        self.prompt_version = prompt_version
        self.entries: dict[str, dict] = load(path)
        #: On a recording run: why a case's answers were not kept (the earlier ones stay).
        self.unsaved: list[str] = []
        self._case: contextvars.ContextVar[_Case | None] = contextvars.ContextVar(
            "recorded_case", default=None,
        )

    def outcome(self, case_id: str) -> Any:
        """What the harness made of the case when it was recorded."""
        return self.entries.get(case_id, {}).get("outcome")

    def set_outcome(self, case_id: str, outcome: Any) -> None:
        if self.record and case_id in self.entries:
            self.entries[case_id]["outcome"] = outcome

    @contextlib.contextmanager
    def case(self, case_id: str) -> Iterator[None]:
        state = _Case(case_id, unused=list(self.entries.get(case_id, {}).get("calls", [])))
        token = self._case.set(state)
        try:
            yield
        except Exception as exc:
            # A stage that does not fail open lets the refusal through.
            if problems := [*state.problems, *state.retried.values()]:
                raise ReplayError(f"case {case_id!r}: {problems[0]}") from exc
            raise
        finally:
            self._case.reset(token)
        if problems := [*state.problems, *state.retried.values()]:
            # A recording run keeps the stage's own fail-open result, and nothing on disk.
            why = f"case {case_id!r}: {problems[0]}"
            if not self.record:
                raise ReplayError(why)
            self.unsaved.append(why)
            return
        # A case that now makes no call (a guard in front of the model) keeps nothing.
        if self.record:
            self.entries.pop(case_id, None)
            if state.calls:
                self.entries[case_id] = {"case": case_id, "calls": state.calls}

    def _current(self) -> _Case:
        state = self._case.get()
        if state is None:
            raise ReplayError("a model call was made outside a case")
        return state

    def _take(self, state: _Case, sha: str, model: str, params: dict) -> Any:
        for i, call in enumerate(state.unused):
            if (call["prompt_sha"], call["model"], call["params"]) == (sha, model, params):
                return state.unused.pop(i)["answer"]
        state.problems.append(self._why_not(state, sha, model, params))
        raise _Refused

    def _why_not(self, state: _Case, sha: str, model: str, params: dict) -> str:
        recorded = self.entries.get(state.case_id, {}).get("calls", [])
        if not recorded:
            return f"no recorded answer in {self.path.name}; a paid --record run makes one"
        same_prompt = [c for c in recorded if c["prompt_sha"] == sha]
        if not same_prompt:
            return (f"the prompt changed since the recording (recorded with prompt version "
                    f"{recorded[0]['prompt_version']}, now {self.prompt_version})")
        same_model = [c for c in same_prompt if c["model"] == model]
        if not same_model:
            return f"recorded for model {same_prompt[0]['model']}, this run asks {model}"
        if not any(c["params"] == params for c in same_model):
            return (f"the call parameters changed: recorded {same_model[0]['params']}, "
                    f"now {params}")
        return "more calls than were recorded"

    async def _answer(self, kwargs: dict, real, dump) -> tuple[Any, Any]:
        """``(recorded answer, None)`` on replay; ``(answer, the real result)`` on record."""
        state = self._current()
        model, params = kwargs["model"], _params(kwargs)
        sha = fingerprint(kwargs["messages"], kwargs.get("response_model"))
        if not self.record:
            return self._take(state, sha, model, params), None
        try:
            result = await real(**kwargs)
        except Exception as exc:
            why = f"the recording call failed: {type(exc).__name__}: {exc}"
            if llm.is_rate_limit_error(exc) or llm.is_stalled_event_loop_timeout(exc):
                state.retried[sha] = why
            else:
                state.problems.append(why)
            raise
        state.retried.pop(sha, None)
        answer = dump(result)
        state.calls.append({
            "model": model, "prompt_version": self.prompt_version, "prompt_sha": sha,
            "params": params, "answer": answer,
        })
        return answer, result

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n"
                    for _, e in sorted(self.entries.items())),
            encoding="utf-8",
        )
        tmp.replace(self.path)


def load(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    lines = path.read_text(encoding="utf-8").splitlines()
    return {e["case"]: e for e in (json.loads(line) for line in lines if line.strip())}


@contextlib.contextmanager
def session(path: Path | str, *, record: bool = False, prompt_version: str = "unversioned"):
    """Route this process's model calls through the recording at ``path`` while open."""
    calls = Session(Path(path), record=record, prompt_version=prompt_version)
    real_text = llm.litellm.acompletion
    real_client = llm.client

    async def text_call(**kwargs):
        answer, result = await calls._answer(
            kwargs, real_text, lambda r: r.choices[0].message.content,
        )
        if result is not None:
            return result
        message = SimpleNamespace(content=answer)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    async def structured_call(**kwargs):
        answer, result = await calls._answer(
            kwargs, real_client.chat.completions.create_with_completion,
            lambda r: r[0].model_dump(mode="json"),
        )
        if result is not None:
            return result
        return kwargs["response_model"].model_validate(answer), None

    llm.litellm.acompletion = text_call
    llm.client = SimpleNamespace(chat=SimpleNamespace(  # type: ignore[assignment]
        completions=SimpleNamespace(create_with_completion=structured_call)))
    try:
        yield calls
    finally:
        llm.litellm.acompletion = real_text
        llm.client = real_client
        if calls.record:
            calls.save()
