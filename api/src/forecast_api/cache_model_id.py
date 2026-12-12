"""The model id as the judge-keyed stores see it (Daatan/platform#69).

Three stores hash the model string into their keys so that a model change re-decides:
- the settlement verdict store (``settlement_verdict_store.verdict_key``, retro#532);
- the subject card store (``subject_card_store.subject_card_key``, retro#805);
- the event decomposition store (``event_decomposition_store.decomposition_key``, retro#758).

Moving the SAME model to another cloud is not a model change: the weights, the prompt and
temperature 0 are the same. Without an alias, the judge's move from Bedrock to Vertex AI would
miss every cached settlement verdict and re-decide it on the next recompute. daatan's
``settled`` latch is one-way, so a veto that flips on the re-roll pins for good, which is the
ratchet retro#532 built the store to stop.

``CACHE_MODEL_ALIASES`` maps such an id to the id its entries are already stored under. Only the
key uses it. The call, the log lines and the stored entry's ``model`` field keep the real id, so
the store still records which cloud decided a verdict.

Add an entry only for the same model under another provider's id, never for a different model:
a new model must re-decide.
"""
from __future__ import annotations

CACHE_MODEL_ALIASES: dict[str, str] = {
    # Claude Haiku 4.5: the judge role's id (pipeline/models.yaml, and
    # infra/oracle-api.service.d/vertex-claude-judge.conf) -> the Bedrock id that was the
    # judge_model default until retro#1102 step 5, under which the entries are stored.
    "vertex_ai/claude-haiku-4-5@20251001": "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
}


def cache_model_id(model: str) -> str:
    """The id a judge-keyed store hashes for ``model``: its alias target, else ``model`` itself."""
    return CACHE_MODEL_ALIASES.get(model, model)
