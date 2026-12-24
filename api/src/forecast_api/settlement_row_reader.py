"""The second reading of settlement-voting rows (retro#1197): the prompt and the model call.

The set-level match gate (``settlement_verifier``) asks one yes/no question about a pin that is
about to be published. Asked about single rows for a day (2026-12-15), that question disputed 150
of 232 rows, and by hand 116 of those were right but early: Netanyahu did lose the premiership,
but "will be prime minister on December 31" was not over. Eleven more were disputed because one
quote cannot show what several articles, or the row's other claims, show together. So the row
reader has its own prompt, with three differences:

- **three answers**: ``early`` is "true and points this way, but the answer can still change".
  Such a row loses its settlement vote and nothing else;
- **more to read**: publication date, the row's other claims, and when the question ends;
- **articles about one event are read together** and get the same answer.

The set-level gate's prompt is not touched: its text is the key of every remembered verdict.

The prompt says whether the question has ended rather than today's date. Today's date would give
every row a new key, and so a new reading, every day.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Literal, Optional, Sequence

from tm.llm import complete_text_once
from tm.model_roles import stage_call_params

from .settlement_verifier import SettlementVote

logger = logging.getLogger(__name__)

RowAnswerKind = Literal["yes", "early", "no"]
_ANSWERS: dict[str, RowAnswerKind] = {"yes": "yes", "early": "early", "no": "no"}

#: Bump with any edit of PROMPT_PREFIX: the text is locked by docs/prompt_versions.lock.json.
SETTLEMENT_ROW_READER_PROMPT_VERSION = "v1"

PROMPT_PREFIX = """You read news articles about one question and one possible answer to it.

For each article, say whether the event it reports decides the question.

- "yes": the event has happened, and it makes ANSWER the final answer to the question.
- "early": the event has happened and points to ANSWER, but the answer can still change before the question ends.
- "no": the article reports a different event, a plan or an opinion, or it points to the other answer.

Every part of the question must be met: who, what, where, how many and why. Use only what the articles say.

The articles are often about the same event. Use all of them to understand what happened, and give articles about the same event the same answer.

Reply with one JSON object and nothing else:
{"articles": [{"n": 1, "answer": "yes" or "early" or "no", "reason": "one short sentence"}]}
"""

#: A row's claims that cast no settlement vote, shown as context.
MAX_OTHER_CLAIMS = 4


@dataclass(frozen=True)
class RowArticle:
    """One pool row as the reader sees it."""
    outlet: Optional[str]
    published: Optional[str]
    votes: tuple[SettlementVote, ...]
    other_claims: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowAnswer:
    answer: RowAnswerKind
    reason: str


def build_row_prompt(
    question: str, articles: Sequence[RowArticle], *, answer: str,
    deadline: Optional[str], ended: bool,
) -> str:
    ends = f"{deadline[:10]} ({'has passed' if ended else 'not yet'})" if deadline else "no date"
    lines = [
        PROMPT_PREFIX, "", f"QUESTION: {question}", f"QUESTION ENDS: {ends}", f"ANSWER: {answer}", "",
    ]
    for n, a in enumerate(articles, 1):
        meta = ", ".join(p for p in (a.outlet, f"published {a.published}" if a.published else None) if p)
        lines.append(f"ARTICLE {n}" + (f" ({meta})" if meta else ""))
        for v in a.votes:
            lines.append(f"- {v.claim}" + (f" [{v.event_date}]" if v.event_date else ""))
            if v.quote:
                lines.append(f'  quote: "{v.quote}"')
        lines.extend(f"- also says: {c}" for c in a.other_claims[:MAX_OTHER_CLAIMS])
    return "\n".join(lines)


def parse_row_answers(text: str, count: int) -> dict[int, RowAnswer]:
    """Answers by 0-based article index. An article that is missing, answered twice differently,
    or answered with anything but the three words is left out: it was not read."""
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return {}
    try:
        items = json.loads(match.group(0)).get("articles")
    except json.JSONDecodeError:
        return {}
    out: dict[int, RowAnswer] = {}
    clash: set[int] = set()
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        n, kind = item.get("n"), _ANSWERS.get(str(item.get("answer")).strip().lower())
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= count or kind is None:
            continue
        if n - 1 in out and out[n - 1].answer != kind:
            clash.add(n - 1)
        out[n - 1] = RowAnswer(kind, str(item.get("reason") or "")[:300])
    return {i: a for i, a in out.items() if i not in clash}


async def read_settled_rows(
    question: str,
    articles: Sequence[RowArticle],
    *,
    answer: str,
    deadline: Optional[str],
    ended: bool,
    model: str,
    timeout_s: int,
    max_tokens: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
) -> dict[int, RowAnswer]:
    """One reading of ``articles``. Never raises: a failed call reads nothing (``{}``), and an
    unread row keeps its vote."""
    try:
        raw = await complete_text_once(
            model,
            build_row_prompt(question, articles, answer=answer, deadline=deadline, ended=ended),
            timeout=timeout_s,
            **stage_call_params(
                "settlement_verifier", max_tokens=max_tokens, reasoning_effort=reasoning_effort,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - an unread row changes nothing
        logger.warning("event=settlement_row_reader_error err=%r", exc)
        return {}
    return parse_row_answers(raw, len(articles))
