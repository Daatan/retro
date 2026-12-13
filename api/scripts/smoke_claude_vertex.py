"""Daatan/platform#69: one real Vertex AI call per role, through the production code path.

The roles are the four Claude roles that moved off Bedrock, plus the two Nova Micro stages that move
to Gemini 3.5 Flash-Lite (`gatekeeper`, `distill`).

NOT a CI test. It calls Vertex AI and costs real money, a few cents at list price for all three
roles (the Sonnet role's two extractor calls are most of it). Run it on the Oracul box, as ubuntu,
BEFORE installing a vertex-claude-*.conf drop-in, with that drop-in's variables:

    cd /home/ubuntu/oracle-api/api && sudo -u ubuntu HOME=/home/ubuntu .venv/bin/python \\
      scripts/smoke_claude_vertex.py --dropin ../infra/oracle-api.service.d/vertex-claude-extractor.conf --roles extractor

`--dropin` (repeatable) reads a drop-in's [Service] `Environment=` lines the way systemd does and
sets them in this process before any settings load, so the script sees what oracle-api would see
with that file installed. `--location` overrides CLAUDE_VERTEX_LOCATION, to try another Vertex
location without editing the file. The shared EnvironmentFile is NOT read: run the drop-in
header's grep step to check that it sets none of these variables.

Roles (each refuses to run unless its model resolves to a `vertex_ai/claude-*` id, or a
`vertex_ai/gemini-*` id for `gatekeeper` and `distill`, so a pass here is never a Bedrock call):

  extractor  `extract_predictions` twice, back to back, on a fixed article with the full cached
             PROMPT_PREFIX and the configured `extractor_thinking`. PASS when both calls parse
             and call 2 reads the prompt cache. Thinking is reported, not required: the model
             decides whether to think. A `vertex_ai/gemini-*` extractor (retro#1180) is accepted
             too: it needs VERTEXAI_LOCATION, so load the drop-in that sets it as well
             (relevance-model-vertex.conf for oracle-api, gatekeeper-vertex-batch.conf for the
             batch lane), and it PASSES when both calls parse. Vertex caches Gemini implicitly, so
             its cache read is reported, not required.
  judge      `verify_settlement` (the settlement gate's model) and `derive_subject_card` (the
             subject gate's), once each, with the production timeouts. Both fail open in
             production, so a failure (a timeout included) shows up as `errored` / `None`, not an
             exception; either is a FAIL here, with the error printed.
  aggregator `aggregate_article_predictions` once on two disagreeing claims: the batch lane's
             only other Claude stage. Its model is AGGREGATOR_MODEL, which only the batch lane's
             drop-in sets (infra/truthmachine.service.d/vertex-claude-batch.conf). Run it with
             the batch lane's own interpreter, which also checks the batch environment:
               cd /home/ubuntu/truthmachine && sudo -u ubuntu HOME=/home/ubuntu pipeline/.venv/bin/python \
                 api/scripts/smoke_claude_vertex.py \
                 --dropin infra/truthmachine.service.d/vertex-claude-batch.conf --roles extractor,aggregator
             That interpreter has no fastapi, so the `judge` and `sonnet` roles run only under
             api/.venv.
  sonnet     `resolve_request_model` on daatan's Bedrock Sonnet id (REQUEST_MODEL_MAP), then the
             extractor twice with the mapped model, as /forecast would run it. Same PASS rule as
             `extractor`.
  gatekeeper `check_is_prediction` once on the fixed article with GATEKEEPER_MODEL, the batch lane's
             gate (infra/truthmachine.service.d/gatekeeper-vertex-batch.conf). PASS when the call
             returns a parsed verdict; the verdict itself is printed, not judged (the fixed article
             is short enough that the prompt's ~200-word rule may reject it). Runs under either
             interpreter; for the batch, use pipeline/.venv as for `aggregator`.
  distill    `_distill_query` once on the fixed question with QUERY_DISTILL_MODEL
             (infra/oracle-api.service.d/query-distill-vertex.conf, loaded after
             relevance-model-vertex.conf, which carries the Vertex variables). PASS when it returns
             keywords and not the question itself: production fails open to the question on any
             error, so an unchanged question means the call failed. api/.venv only.

Each call prints its latency and usage: prompt/completion tokens, cache read/write tokens and,
where the model thought, litellm's reasoning-token count (an estimate litellm makes from the
thinking text) and the number of thinking blocks. Nothing is written: no extraction memo, no
verdict / subject-card / decomposition store, no forecast cache, no database. Rate-limit retries
are cut to one short wait so a quota problem fails fast. litellm may print a "Provider List: ..."
line per Vertex Claude call; it is cosmetic. Exit status 0 only if every requested role passed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

VERTEX_CLAUDE_PREFIX = "vertex_ai/claude-"
VERTEX_GEMINI_PREFIX = "vertex_ai/gemini-"
# daatan's evidence second-opinion model id (its registry), the key vertex-claude-sonnet.conf maps.
DAATAN_SONNET_ID = "bedrock/us.anthropic.claude-sonnet-5-5"
ROLES = ("extractor", "judge", "sonnet", "aggregator", "gatekeeper", "gatekeeper_shadow", "distill")

QUESTION = "Will the Riverton city council approve the 2027 transit budget before 31 December 2026?"
ARTICLE_DATE = "2026-11-20"
ARTICLE = (
    "Riverton's council is expected to pass the 2027 transit budget at its 15 December session, "
    "council chair Dana Weiss told reporters on Thursday. 'We have the votes, and I expect the "
    "budget to clear comfortably,' Weiss said, adding that two members who opposed last year's "
    "fare increase had agreed to support this year's plan after the bus-lane funding was cut. "
    "Opposition member Tomas Lind disagreed: he predicted the vote would slip into January "
    "because the state has not yet confirmed its matching grant, and said he would move to "
    "postpone. Analysts at the Riverton Policy Institute put the chance of a December vote at "
    "about two in three, citing the chair's record of scheduling votes only once she has a "
    "majority. The council has passed the transit budget before the year's end in each of the "
    "last five years, though in 2024 it did so with one day to spare."
)


def load_dropin(path: Path) -> dict[str, Optional[str]]:
    """`Environment=` assignments of one drop-in, as systemd applies them.

    Same rules as `forecast_api.effective_config.parse_dropins`, for one file: only the
    [Service] section, shlex quoting, later assignments win, an empty `Environment=` clears.
    `UnsetEnvironment=NAME` maps NAME to None, applied after every assignment as systemd does:
    the GCE VM's zz-gce-adc.conf unsets the WIF credential path the Vertex drop-ins set
    (retro#1180), and passing that file too makes this process see what the service sees.
    """
    env: dict[str, Optional[str]] = {}
    unset: list[str] = []
    section = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            section = line
            continue
        key, sep, rhs = line.partition("=")
        if section == "[Service]" and sep and key.strip() == "UnsetEnvironment":
            unset += [name.upper() for name in shlex.split(rhs)]
            continue
        if section != "[Service]" or not sep or key.strip() != "Environment":
            continue
        rhs = rhs.strip()
        if not rhs:
            env.clear()
            continue
        for item in shlex.split(rhs):
            name, eq, value = item.partition("=")
            if eq and name:
                env[name.upper()] = value
    for name in unset:
        env[name] = None
    return env


class CallLog:
    """Wraps the two LLM entry points `tm.llm` uses and records each raw litellm response."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def wrap(self, fn: Callable[..., Any], *, structured: bool) -> Callable[..., Any]:
        async def spy(*args: Any, **kwargs: Any) -> Any:
            entry: dict[str, Any] = {
                "model": kwargs.get("model"),
                "vertex_location": kwargs.get("vertex_location"),
                "thinking_kwarg": kwargs.get("thinking", "(omitted)"),
                "reasoning_effort": kwargs.get("reasoning_effort"),
            }
            self.calls.append(entry)
            t0 = time.monotonic()
            try:
                result = await fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - recorded, then re-raised unchanged
                entry["error"] = repr(exc)[:400]
                entry["latency_s"] = time.monotonic() - t0
                raise
            entry["latency_s"] = time.monotonic() - t0
            entry["response"] = result[1] if structured else result
            return result

        return spy

    def take(self) -> list[dict[str, Any]]:
        out, self.calls = self.calls, []
        return out


def describe(entry: dict[str, Any]) -> dict[str, Any]:
    resp = entry.get("response")
    usage = getattr(resp, "usage", None)
    details = getattr(usage, "completion_tokens_details", None)
    message = resp.choices[0].message if resp is not None and getattr(resp, "choices", None) else None
    blocks = getattr(message, "thinking_blocks", None) or []
    return {
        "model": entry.get("model"),
        "location": entry.get("vertex_location") or "(VERTEXAI_LOCATION)",
        "latency_s": round(entry.get("latency_s", 0.0), 2),
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "cache_read": getattr(usage, "cache_read_input_tokens", 0) or 0,
        "cache_write": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        "reasoning_tokens_est": getattr(details, "reasoning_tokens", None),
        "thinking_blocks": len(blocks),
        "reasoning_effort": entry.get("reasoning_effort"),
        "thinking_kwarg": entry.get("thinking_kwarg"),
        "error": entry.get("error"),
    }


def show(role: str, label: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = [describe(e) for e in entries]
    for i, row in enumerate(rows, 1):
        fields = " ".join(f"{k}={v}" for k, v in row.items() if v is not None)
        print(f"  [{role}] {label} llm_call={i} {fields}")
    return rows


async def run_extractor(role: str, model: str, log: CallLog) -> tuple[bool, str]:
    from tm.extractor import extract_predictions

    rows: list[dict[str, Any]] = []
    for n in (1, 2):
        try:
            out, _usage = await extract_predictions(
                ARTICLE, "Riverton Ledger", ARTICLE_DATE, QUESTION, QUESTION,
                claim_deadline="2026-12-31", model=model, memo=None,
            )
        except Exception as exc:  # noqa: BLE001 - reported as the role's failure
            show(role, f"extract#{n}", log.take())
            return False, f"extract call {n} raised {exc!r}"[:400]
        rows += show(role, f"extract#{n} predictions={len(out.predictions)}", log.take())
    if model.startswith(VERTEX_GEMINI_PREFIX):
        cached = rows[-1]["cache_read"] if rows else 0
        return True, f"both calls parsed (Gemini: implicit cache, call 2 cache_read={cached}, not required)"
    if not rows or rows[-1]["cache_read"] <= 0:
        return False, "call 2 did not read the prompt cache (cache_read=0): caching is not working"
    note = "" if any(r["thinking_blocks"] for r in rows) else " (no thinking block came back: adaptive, not a failure)"
    return True, "both calls parsed; call 2 read the prompt cache" + note


async def run_judge(log: CallLog) -> tuple[bool, str]:
    from forecast_api.config import settings
    from forecast_api.settings_groups import grouped
    from forecast_api.settlement_verifier import SettlementVote, verify_settlement
    from forecast_api.subject_card import derive_subject_card

    g = grouped(settings)
    verifier_model = g.settlement.settlement_verifier_model or g.extraction.judge_model
    subject_model = g.subject.subject_gate_model or g.settlement.settlement_verifier_model or g.extraction.judge_model
    bad = [m for m in (verifier_model, subject_model) if not m.startswith(VERTEX_CLAUDE_PREFIX)]
    if bad:
        return False, f"not a Vertex Claude model: {bad} (load vertex-claude-judge.conf with --dropin)"

    vote = SettlementVote(
        outlet="Riverton Ledger",
        claim="The Riverton council approved the 2027 transit budget on 15 December 2026.",
        quote="The council voted 7-2 on Monday to approve the 2027 transit budget.",
        event_date="2026-12-15",
    )
    verdict = await verify_settlement(
        QUESTION, [vote], model=verifier_model, timeout_s=g.settlement.settlement_verifier_timeout_seconds,
    )
    show("judge", f"settlement_verifier settles={verdict.settles} errored={verdict.errored}", log.take())
    card = await derive_subject_card(
        QUESTION, None, model=subject_model, languages=g.subject.subject_gate_languages,
        timeout_s=g.subject.subject_gate_timeout_seconds,
    )
    show("judge", f"subject_card ok={card is not None}", log.take())
    if verdict.errored:
        return False, f"settlement verifier errored (production would fail OPEN): {verdict.reason}"
    if card is None:
        return False, "subject card returned None (production would skip the subject gate); see the log above"
    return True, f"settlement verdict settles={verdict.settles}; subject card derived"


async def run_aggregator(log: CallLog) -> tuple[bool, str]:
    """`aggregate_article_predictions` reads `settings.aggregator_model` itself."""
    from tm import aggregator
    from tm.models import PredictionExtraction

    claims = [
        PredictionExtraction(quote="We have the votes", claim="The budget passes in December.",
                             stance=0.8, certainty=0.8),
        PredictionExtraction(quote="the vote would slip into January", claim="The vote slips to January.",
                             stance=-0.6, certainty=0.6),
    ]
    try:
        out = await aggregator.aggregate_article_predictions(claims, QUESTION, "Riverton Ledger", ARTICLE_DATE)
    except Exception as exc:  # noqa: BLE001 - reported as the role's failure
        show("aggregator", "aggregate", log.take())
        return False, f"aggregate call raised {exc!r}"[:400]
    show("aggregator", f"aggregate stance={out.stance}", log.take())
    return True, "the two claims collapsed into one"


async def run_gatekeeper(log: CallLog, role: str = "gatekeeper") -> tuple[bool, str]:
    """One gatekeeper call. ``gatekeeper``: the configured GATEKEEPER_MODEL (the batch lane's gate).
    ``gatekeeper_shadow``: /forecast's GATEKEEPER_SHADOW_MODEL, passed as ``model=`` the way the
    shadow passes it (Daatan/platform#69)."""
    from tm.config import settings as tm_settings
    from tm.gatekeeper import check_is_prediction

    if role == "gatekeeper_shadow":
        # Imported here, not above: the `gatekeeper` role runs under the batch lane's
        # pipeline/.venv, which has no forecast_api (apply_nova_gemini.sh batch).
        from forecast_api.config import settings

        model, how = settings.gatekeeper_shadow_model, "GATEKEEPER_SHADOW_MODEL"
        hint = "load gatekeeper-shadow-vertex.conf with --dropin"
    else:
        model, how = tm_settings.gatekeeper_model, "GATEKEEPER_MODEL"
        hint = "load gatekeeper-vertex-batch.conf with --dropin"
    if not model.startswith(VERTEX_GEMINI_PREFIX):
        return False, f"{how} {model!r} is not a Vertex Gemini id ({hint})"
    try:
        gate, _usage = await check_is_prediction(
            ARTICLE, "Riverton Ledger", ARTICLE_DATE, QUESTION, model=model,
            # The stage role whose params the lane sends (pipeline/models.yaml, retro#1102).
            role="gatekeeper_forecast" if role == "gatekeeper_shadow" else "gatekeeper_batch",
        )
    except Exception as exc:  # noqa: BLE001 - reported as the role's failure
        show(role, "gate", log.take())
        return False, f"gatekeeper call raised {exc!r}"[:400]
    rows = show(role, f"gate is_prediction={gate.is_prediction} relevance={gate.relevance_score}", log.take())
    if len(rows) != 1:
        return False, f"expected one LLM call, saw {len(rows)} (the content guard answered without the model?)"
    return True, f"parsed verdict is_prediction={gate.is_prediction} relevance={gate.relevance_score}"


async def run_distill(log: CallLog) -> tuple[bool, str]:
    """`_distill_query` with QUERY_DISTILL_MODEL. It fails open to the question, so that is a FAIL here."""
    from forecast_api.config import settings
    from forecast_api.forecaster import _distill_query
    from tm.config import settings as tm_settings

    model = settings.query_distill_model or tm_settings.gatekeeper_model
    if not model.startswith(VERTEX_GEMINI_PREFIX):
        return False, f"query distill model {model!r} is not a Vertex Gemini id (load query-distill-vertex.conf with --dropin)"
    keywords, _usage = await _distill_query(QUESTION)
    show("distill", f"keywords={keywords!r}", log.take())
    if not keywords.strip() or keywords == QUESTION:
        return False, "returned the question unchanged: the call failed (production fails open), see the log above"
    return True, f"{len(keywords.split())} keywords"


async def main_async(roles: list[str]) -> int:
    import litellm

    from tm import llm
    from tm.config import settings as tm_settings

    llm.RATE_LIMIT_BACKOFF = [5]
    log = CallLog()
    llm.client.chat.completions.create_with_completion = log.wrap(  # type: ignore[method-assign]
        llm.client.chat.completions.create_with_completion, structured=True,
    )
    llm.litellm.acompletion = log.wrap(litellm.acompletion, structured=False)  # type: ignore[assignment]

    print(f"project={os.environ.get('VERTEXAI_PROJECT')} claude_vertex_location={tm_settings.claude_vertex_location!r} "
          f"VERTEXAI_LOCATION={os.environ.get('VERTEXAI_LOCATION')!r} extractor_thinking={tm_settings.extractor_thinking} "
          f"extractor_reasoning_effort={tm_settings.extractor_reasoning_effort!r}")
    results: dict[str, tuple[bool, str]] = {}
    for role in roles:
        print(f"-- {role}")
        if role in ("gatekeeper", "gatekeeper_shadow"):
            results[role] = await run_gatekeeper(log, role)
            continue
        if role == "distill":
            results[role] = await run_distill(log)
            continue
        if role == "extractor":
            model = tm_settings.extractor_model
        elif role == "sonnet":
            # Imported here, not at the top: forecast_api needs fastapi, which the batch lane's
            # interpreter (pipeline/.venv) does not have, and the extractor/aggregator roles run
            # there too.
            from forecast_api.forecaster import resolve_request_model

            model = resolve_request_model(DAATAN_SONNET_ID, route="smoke") or DAATAN_SONNET_ID
        elif role == "aggregator":
            model = tm_settings.aggregator_model
        else:
            results[role] = await run_judge(log)
            continue
        if role == "extractor" and model.startswith(VERTEX_GEMINI_PREFIX):
            # retro#1180: Gemini reads VERTEXAI_LOCATION, not CLAUDE_VERTEX_LOCATION. Unset, litellm
            # picks its own default region, where the model may not be served.
            if not os.environ.get("VERTEXAI_LOCATION"):
                results[role] = (False, "Gemini extractor without VERTEXAI_LOCATION (also load "
                                 "relevance-model-vertex.conf or gatekeeper-vertex-batch.conf with --dropin)")
                continue
        elif not model.startswith(VERTEX_CLAUDE_PREFIX):
            how = "set AGGREGATOR_MODEL" if role == "aggregator" else f"load vertex-claude-{role}.conf with --dropin"
            results[role] = (False, f"model {model!r} is not a Vertex Claude id ({how})")
            continue
        if role == "aggregator":
            results[role] = await run_aggregator(log)
        else:
            results[role] = await run_extractor(role, model, log)

    print()
    for role, (ok, why) in results.items():
        print(f"{'PASS' if ok else 'FAIL'} {role}: {why}")
    return 0 if results and all(ok for ok, _ in results.values()) else 1


def preflight_auth() -> Optional[str]:
    """Mint one access token from the configured credential (nothing is printed but its type)."""
    try:
        import google.auth
        import google.auth.transport.requests

        creds, _project = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(google.auth.transport.requests.Request())
    except Exception as exc:  # noqa: BLE001 - reported, then the script stops
        return f"Google credential check failed: {exc!r}"[:400]
    print(f"google credential ok: {type(creds).__name__}")
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dropin", action="append", default=[], type=Path,
                    help="a vertex-claude-*.conf to load into the environment first (repeatable)")
    ap.add_argument("--location", help="override CLAUDE_VERTEX_LOCATION (e.g. global, us-east5)")
    ap.add_argument("--roles", default="extractor,judge,sonnet", help=f"comma list of {ROLES}")
    args = ap.parse_args()

    roles = [r.strip() for r in args.roles.split(",") if r.strip()]
    unknown = [r for r in roles if r not in ROLES]
    if unknown or not roles:
        ap.error(f"unknown role(s) {unknown}; choose from {ROLES}")
    for path in args.dropin:
        for name, value in load_dropin(path).items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        print(f"loaded {path.name}")
    if args.location:
        os.environ["CLAUDE_VERTEX_LOCATION"] = args.location
    # ApiSettings requires the service key, which only the shared EnvironmentFile holds. This
    # script serves no requests, so a placeholder is enough and the secrets file stays unread.
    os.environ.setdefault("ORACLE_API_KEY", "smoke-claude-vertex-unused")

    err = preflight_auth()
    if err:
        print(f"FAIL preflight: {err}")
        return 2
    return asyncio.run(main_async(roles))


if __name__ == "__main__":
    sys.exit(main())
