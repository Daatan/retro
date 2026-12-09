"""Jev shadow extraction (retro#840) — SHADOW ONLY, read by nothing.

TypeSafe's Jev (System One API) returns typed judgments instead of generated text, and the
extractor's `quote` field is selection ("Exact sentence(s) from the article"), not
generation. So a Jev extractor is: code segments the article into sentences, pass 1 asks one
`noul` per sentence ("does this sentence bear on the question?"), pass 2 scores stance /
settled / claim_strength on each candidate sentence. Offline on 150 real pairs against Haiku
v15 (2026-09-22): pass-1 top sentence matched a Haiku-quoted sentence 63% of the time
(keyword baseline 39%), stance sign agreed on 84% of Haiku's 422 quotes, at ~1/7 the cost.

This module runs that design next to the live Haiku extraction and logs one
`event=jev_shadow` line per article with both sides, so the cutover decision is made on live
traffic rather than a 150-article sample. It never touches the response: it is fired as a
background task after the extractor returns, every error is swallowed and logged, and it is
off unless JEV_SHADOW_ENABLED is set. URL, model and key come from the provider
`resolve_provider()` picks (retro#901): JEV_PROVIDER (env), else SSM
`/retro/prod/secrets/JEV_PROVIDER`, else the legacy JEV_SHADOW_API_URL / JEV_MODEL /
JEV_API_KEY_SSM_NAME settings. Each provider reads its own key from its env var, else its SSM
SecureString (same store and fallback as the search providers' keys). Prod runs the
`openrouter` preset, key `OPENROUTER_JEV_API_KEY`; `TYPESAFE_API_KEY` is the direct-TypeSafe
key. Hazard: a non-empty TYPESAFE_API_KEY env var outranks the active provider's key and is
sent to whichever provider is active (prod leaves it unset). A missing key logs
`skip=no_key` on every article rather than going quiet.

Two known gaps the log is built to measure, not to paper over:
- Jev ignores negation INSIDE a score ("X will NOT happen" is scored as X), but detects a
  negated question reliably (43/44 offline). The line carries `neg` so analysis can flip, or
  count how many live questions are negated at all.
- The probability-weighted stance never reaches ±1 while the argmax level over-saturates;
  each `cand` row carries both, so the mapping is chosen on live data.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Optional, Sequence

import httpx

from .jev_dates import intervals as date_intervals

logger = logging.getLogger(__name__)

API_URL = "https://api.typesafe.ai/v1/systemone"
# retro#863: pinned, not `jev-latest`. The gate threshold, the stance mapping and the class
# results were all measured on one served version; a floating alias would move under them with
# nothing in the logs to show it. The live value is `settings.jev_model` (JEV_MODEL), passed
# by every caller; this is only the default for direct callers and tests. Moving the pin means
# re-running the offline bench on the new version first (docs/ORACLE_VARIABLES.md, retro#863).
MODEL = "jev-1.13.0"

# Same segmentation as the offline evaluation: Latin/Hebrew/Arabic sentence ends, newlines.
_SPLIT = re.compile(r'(?<=[.!?׃۔؟])\s+|\n+')
_WS = re.compile(r"\s+")
_HEB_GERSHAYIM = re.compile(r'(?<=[א-ת])"(?=[א-ת])')
_QUOTES = dict.fromkeys(map(ord, '"“”„«»״″'), '"')
_QUOTES.update(dict.fromkeys(map(ord, "'‘’׳′"), "'"))
_TRIM = ' ….,;:"\'–—-'
_MIN_SENTENCE_CHARS = 16

STANCE_VALUES = (-1.0, -0.7, -0.3, 0.0, 0.3, 0.7, 1.0)
STANCE_LEVELS = [
    "The sentence reports the related event, exactly as written, as definitively NOT happening or now impossible (a rival already won, the subject was eliminated, the deadline passed, the opposite occurred)",
    "Strong direct evidence AGAINST the related event as written: a result or figure that contradicts it, the decisive actor blocking it, a clear reversal",
    "Weak evidence AGAINST: a setback, an obstacle, a non-terminal loss, a sign it is receding",
    "No directional signal about THIS event: background, process or scheduling, a different actor or target, or unrelated content",
    "Weak evidence FOR: a capability, stated intent, threat, expectation, a 'favourite' label, one early stage cleared, a precondition — not the event itself",
    "Strong direct evidence FOR: the event itself is imminent or nearly all stages are cleared, a figure that meets the threshold, corroborated movement toward exactly this outcome",
    "The sentence reports the related event, exactly as written, as having HAPPENED, to this exact actor and target",
]
STANCE_RULES = [
    "Score the related event exactly as written. If it is negated ('X will NOT happen'), evidence that X is approaching or happened counts AGAINST it.",
    "Capability, intent, threats, expectations, preparations, and success against a DIFFERENT target are preconditions: at most weak evidence, never the event.",
    "An office title used only to name someone says nothing about their tenure.",
    "Compare numbers against the event's threshold. Tone is not direction: alarming wording that affirms the event is evidence FOR it.",
    "In multi-stage contests a 'favourite' label or one cleared stage is weak evidence; elimination is definitive.",
    "A cited probability from a named model, market or poll: a low percentage is evidence against, a high one for.",
]
STRENGTH_VALUES = (0.1, 0.3, 0.5, 0.7, 0.95)
STRENGTH_LEVELS = [
    "Speculative: casual personal opinion, rumour, or an interested party's own unverified claim",
    "Hedged: an expectation, a 'favourite' framing, a stated intent or threat, a trend without a level",
    "Moderate: a concrete development whose bearing on the event is partial",
    "Firm: a specific attributed figure, result or cleared stage, or a named model's estimate",
    "Absolute: reported as an accomplished, unhedged fact",
]

# retro#851: evidence_class as a Jev `choice`, shadow only. Wording is verbatim from the
# offline blind-gold run (Jev 30/40 vs Haiku 26/40, sentence-only state) — rewording was 0 for 4
# on the stance side, so these words are the measured artefact and must not be tuned in place.
EVIDENCE_CLASSES = {
    "reported_fact": "reports a concrete event, action, decision or result as having happened",
    "cited_probability": "cites an explicit probability of the event from a model, market or poll",
    "cited_share": "cites a vote share, seat count, price or other measured figure",
    "reporting": "sourced reporting about intentions, plans, talks or expectations (not yet a fact)",
    "opinion": "someone's opinion, prediction or assessment with no privileged access",
}

# Strong refs to in-flight tasks: asyncio keeps only weak references, so an unreferenced
# fire-and-forget task can be garbage-collected mid-flight.
_TASKS: set[asyncio.Task] = set()
# Negation verdict per question — one small request per distinct question, not per article.
_NEG_CACHE: dict[str, float] = {}
_NEG_CACHE_MAX = 1024
KEY_SSM_NAME = "/retro/prod/secrets/TYPESAFE_API_KEY"
# Resolved key per SSM parameter, per process: SSM is asked once, not per article.
_KEY: dict[str, Optional[str]] = {}


@dataclass(frozen=True)
class JevProvider:
    """Where Jev-API calls go (retro#901). `calibrated` = the gate threshold and the class
    corrector were measured on this model; an uncalibrated provider runs log-only (gate and
    class enforce are ignored) until it is measured. `{account_id}` in `url` is filled from
    SSM `CF_ACCOUNT_SSM_NAME`."""
    name: str
    url: str
    model: str
    key_ssm: str
    key_env: str
    calibrated: bool


CF_ACCOUNT_SSM_NAME = "/retro/prod/secrets/CLOUDFLARE_ACCOUNT_ID"
_CF_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/@cf/cloudflare/"
# Cloudflare's REST API wraps the body in {"success", "result"} and caps a request at 64 questions.
_CF_MAX_QUESTIONS = 64
# retro#1188: Google's Gemini Decisions API (Gemini API v1beta; not on Vertex AI yet).
GEMINI_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"


class JevBlocked(Exception):
    """The provider refused the input itself (Gemini's `prohibited_content` filter): no answer
    exists for this article, which is not the same as the provider being down. Gemini Decision
    1 refuses ~15% of Hebrew political articles on Jev's gate bench, and 0 English (retro#1188)."""
PROVIDERS: dict[str, JevProvider] = {
    "typesafe": JevProvider("typesafe", API_URL, MODEL, KEY_SSM_NAME, "TYPESAFE_API_KEY", True),
    # Same Jev 1.13 (served as typesafe/jev-1.13-20260917), billed through OpenRouter.
    "openrouter": JevProvider("openrouter", "https://openrouter.ai/api/v1/systemone", "typesafe/jev-1.13",
                              "/retro/prod/secrets/OPENROUTER_JEV_API_KEY", "OPENROUTER_JEV_API_KEY", True),
    # Cloudflare Clef (Jev-API compatible, open weights) — not measured on our data yet.
    "clef-flash": JevProvider("clef-flash", _CF_URL + "clef-flash", "clef-flash",
                              "/retro/prod/secrets/CLOUDFLARE_AI_API_TOKEN", "CLOUDFLARE_AI_API_TOKEN", False),
    "clef": JevProvider("clef", _CF_URL + "clef", "clef",
                        "/retro/prod/secrets/CLOUDFLARE_AI_API_TOKEN", "CLOUDFLARE_AI_API_TOKEN", False),
    # Gemini Decision 1 (retro#1188): the same noul/choice/score judgments, Google's wire format
    # (`_post` adapts it). Calibrated 2026-12-09 on Jev's offline benches: gate AUC 0.884 vs
    # Jev's 0.891, and the same 10% skip with 0 claims lost at a threshold of 0.146 (Jev: 0.07),
    # so it runs with JEV_GATE_THRESHOLD=0.15, not 0.07; class corrector 33/40 gold, as Jev.
    # It scores higher than Jev on the same article. Its content filter refuses ~15% of Hebrew
    # political articles (JevBlocked): those fail open and log `status=blocked`.
    "gemini-decision": JevProvider("gemini-decision", GEMINI_DECISIONS_URL, "gemini-decision-1",
                                   "/retro/prod/secrets/GEMINI_DECISION_API_KEY", "GEMINI_DECISION_API_KEY",
                                   True),
}
_PROVIDER: dict = {}  # {"at": monotonic, "p": JevProvider} — the current choice, TTL-cached


def _legacy_provider() -> JevProvider:
    """No JEV_PROVIDER anywhere: the explicit settings (JEV_SHADOW_API_URL / JEV_MODEL /
    JEV_API_KEY_SSM_NAME), exactly as before retro#901."""
    from forecast_api.config import settings
    return JevProvider("custom", settings.jev_shadow_api_url, settings.jev_model,
                       settings.jev_api_key_ssm_name or KEY_SSM_NAME, "TYPESAFE_API_KEY", True)


def _read_ssm(name: str) -> Optional[str]:
    """One SSM read with short timeouts (it runs on a request path); None on any failure."""
    try:
        import boto3
        from botocore.config import Config
        client = boto3.client("ssm", region_name="eu-central-1",
                              config=Config(connect_timeout=2, read_timeout=2, retries={"max_attempts": 1}))
        return client.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"].strip()
    except Exception as exc:  # noqa: BLE001 - a missing parameter just means "not set"
        logger.debug("jev provider: SSM %s unreadable: %r", name, exc)
        return None


def resolve_provider() -> JevProvider:
    """The provider every Jev call uses now. JEV_PROVIDER (env) wins; else the SSM parameter
    JEV_PROVIDER_SSM_NAME, re-read every `jev_provider_ttl_seconds` — so switching is one
    `aws ssm put-parameter`, no restart; else the legacy explicit settings. Blocking (boto3):
    call it off the event loop. Logs `event=jev_provider` whenever the choice changes."""
    from forecast_api.config import settings
    now = time.monotonic()
    cached = _PROVIDER.get("p")
    if cached is not None and now - _PROVIDER["at"] < settings.jev_provider_ttl_seconds:
        return cached
    name = (settings.jev_provider or "").strip()
    source = "env"
    if not name and settings.jev_provider_ssm_name:
        name = (_read_ssm(settings.jev_provider_ssm_name) or "").strip()
        source = "ssm"
        if not name and cached is not None and cached.name != "custom":
            # SSM blip: keep the last known choice rather than flapping to legacy.
            _PROVIDER["at"] = now
            return cached
    if name and name not in PROVIDERS:
        logger.warning("event=jev_provider unknown=%s known=%s — using the legacy settings",
                       name, ",".join(PROVIDERS))
        name = ""
    p = PROVIDERS[name] if name else _legacy_provider()
    if "{account_id}" in p.url:
        acct = os.environ.get("CLOUDFLARE_ACCOUNT_ID") or _read_ssm(CF_ACCOUNT_SSM_NAME)
        if not acct:
            logger.warning("event=jev_provider name=%s missing=CLOUDFLARE_ACCOUNT_ID — using the legacy settings", name)
            p = _legacy_provider()
        else:
            p = JevProvider(p.name, p.url.format(account_id=acct), p.model, p.key_ssm, p.key_env, p.calibrated)
    if cached is None or cached != p:
        logger.info("event=jev_provider name=%s source=%s model=%s host=%s calibrated=%s previous=%s",
                    p.name, source if name else "settings", p.model, httpx.URL(p.url).host, p.calibrated,
                    cached.name if cached else "none")
    _PROVIDER.update(at=now, p=p)
    return p


def current_provider() -> JevProvider:
    """Last resolved provider, no I/O — for sync decisions (enforce or not) right after a call."""
    return _PROVIDER.get("p") or _legacy_provider()


def resolve_api_key(configured: str = "", provider: Optional[JevProvider] = None) -> Optional[str]:
    """Configured key, else the provider's env var, else its SSM parameter (blocking boto3
    call — run it off the event loop)."""
    if configured:
        return configured
    p = provider or current_provider()
    if p.key_ssm not in _KEY:
        from tm.web_search import _secret
        _KEY[p.key_ssm] = _secret(p.key_env, p.key_ssm)
    return _KEY[p.key_ssm]


async def resolve_target(api_key: str = "", api_url: Optional[str] = None,
                         model: Optional[str] = None) -> tuple[Optional[str], str, str]:
    """(key, url, model) for one Jev call: explicit arguments win (tests, direct callers),
    the current provider fills the rest."""
    p = await asyncio.to_thread(resolve_provider)
    key = api_key or await asyncio.to_thread(resolve_api_key, "", p)
    return key, api_url or p.url, model or p.model


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFC", s or "")
    s = _HEB_GERSHAYIM.sub('"', s).translate(_QUOTES)
    return _WS.sub(" ", s).strip()


# retro#943: `_SPLIT` also cuts at "Sept. 23", "Sen. Tom Leek", "Daniel D. Domenico". The short
# head ("Sept.") is then dropped by `_MIN_SENTENCE_CHARS` and the claim sentence starts at "23,
# 2026, …" with no month. v2 re-joins a piece to the next one only on these narrow cases; it is
# off by default because the gate thresholds and the offline evaluation use the plain split.
_ABBR_MONTH = re.compile(r"(?:^|[\s(\"'])(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.$")
_ABBR_TITLE = re.compile(
    r"(?:^|[\s(\"'])(?:Mr|Mrs|Ms|Dr|Prof|Sen|Rep|Gov|Gen|Lt|Col|Sgt|Capt|Maj|Adm|Rev|St|Mt|Hon|Pres|Sec)\.$")
_ABBR_INITIAL = re.compile(r"(?:^|\s)[A-Z]\.$")
_ABBR_INLINE = re.compile(r"(?:^|[\s(\"'])(?:vs|No|Nos|Inc|Ltd|Co|Corp|Jr|Sr|approx|est)\.$", re.I)


def _joins_next(prev: str, nxt: str) -> bool:
    c = nxt.lstrip()[:1]
    if _ABBR_MONTH.search(prev):
        return c.isdigit()
    if _ABBR_TITLE.search(prev) or _ABBR_INITIAL.search(prev):
        return c.isupper()
    if _ABBR_INLINE.search(prev):
        return c.islower() or c.isdigit()      # "No. 5", "vs. the" — not "… Inc. The board"
    return False


def segment(text: str, v2: Optional[bool] = None) -> tuple[str, list[tuple[int, int]]]:
    """Normalised text + [(start, end)] of each sentence long enough to carry a claim.
    `v2` (default: `settings.jev_segment_v2`) re-joins splits at abbreviations (retro#943)."""
    if v2 is None:
        from forecast_api.config import settings
        v2 = settings.jev_segment_v2
    t = _norm(text)
    raw: list[tuple[int, int]] = []
    pos = 0
    for piece in _SPLIT.split(t):
        if not piece:
            continue
        i = t.find(piece, pos)
        if i < 0:
            continue
        pos = i + len(piece)
        raw.append((i, pos))
    if v2:
        joined: list[tuple[int, int]] = []
        for a, b in raw:
            if joined and "\n" not in t[joined[-1][1]:a] and _joins_next(t[joined[-1][0]:joined[-1][1]], t[a:b]):
                joined[-1] = (joined[-1][0], b)
            else:
                joined.append((a, b))
        raw = joined
    spans = [(a, b) for a, b in raw if len(t[a:b].strip()) >= _MIN_SENTENCE_CHARS]
    return t, spans


def locate_quote(text: str, spans: Sequence[tuple[int, int]], quote: str) -> list[int]:
    """Indices of the sentences a quote overlaps — how a Haiku quote is compared to Jev's
    per-sentence selection. Tolerates an elided middle (both 40-char ends real). [] when the
    quote is not in the text (Haiku paraphrases ~5% of quotes)."""
    q = _norm(quote).strip(_TRIM)
    if not q:
        return []
    a = text.find(q)
    b = a + len(q)
    if a < 0 and len(q) > 80:
        h = text.find(q[:40])
        t = text.find(q[-40:], h + 40) if h >= 0 else -1
        if h >= 0 and t > h:
            a, b = h, t + 40
    if a < 0:
        return []
    return [k for k, (s, e) in enumerate(spans) if s < b and e > a]


def _expected(ans: dict, values: Sequence[float]) -> float:
    return sum(p * values[int(k)] for k, p in ans["probabilities"].items())


def _nonzero(ans: dict, values: Sequence[float]) -> tuple[float, float]:
    """(expectation over the directional levels only, p(no-signal level)). The plain
    expectation lets the no-signal mass drag every stance toward 0 (Jev |stance| 0.16 vs
    Haiku 0.42 on live pairs); split, p0 says WHETHER there is a signal and the rest says
    which way and how hard — same-sign MAE to Haiku 0.27 -> 0.19 (retro#845)."""
    zero = values.index(0.0)
    probs = {int(k): p for k, p in ans["probabilities"].items()}
    p0 = probs.get(zero, 0.0)
    rest = 1.0 - p0
    ex = sum(p * values[k] for k, p in probs.items() if k != zero) / rest if rest > 1e-9 else 0.0
    return ex, p0


_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _fmt_interval(a, b) -> str:
    return f"{a.isoformat()} ({_WD[a.weekday()]})" if a == b else f"{a.isoformat()} to {b.isoformat()}"


def _parse_day(value) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def date_questions(cands: Sequence[tuple], pub: date) -> dict:
    """retro#873: `dated` noul + a `when` choice over code-found candidates, the publication
    date and `none`. Wording as measured offline (settled claims: Jev = Haiku 35/37, both
    disagreements Haiku's pub-date substitution)."""
    crit = {f"c{k}": f'"{e}" in the text = {_fmt_interval(a, b)}' for k, (a, b, e) in enumerate(cands)}
    crit["pub"] = (f"the publication date {_fmt_interval(pub, pub)}: the text reports the event as "
                   "today's news without naming another date")
    crit["none"] = "the text gives no date or time for this event"
    return {
        "dated": {"type": "noul", "instructions": "Does `context` say WHEN the event reported in `sentence` happened or is scheduled to happen — a date, a weekday, a month, or a relative time such as 'yesterday' or 'last week'?"},
        "when": {"type": "choice", "instructions": "When did (or will) the event reported in `sentence` happen? `publication_date` is when the article was published. Pick the option that dates THIS event, not another event mentioned nearby.",
                 "criteria": crit},
    }


def _top_choice(ans: dict) -> tuple[Optional[str], float]:
    """(label, probability) of a `choice` answer's most likely option; (None, 0.0) if absent."""
    probs = (ans or {}).get("probabilities") or {}
    if not probs:
        return None, 0.0
    label = max(probs, key=probs.get)
    return label, float(probs[label])


def _argmax(ans: dict, values: Sequence[float]) -> float:
    probs = ans["probabilities"]
    return values[int(max(probs, key=lambda k: probs[k]))]


# Last served version seen per requested model, so a change is logged once, not per call.
_SERVED: dict[str, str] = {}


def _note_served(requested: str, served: Optional[str]) -> None:
    """Log `event=jev_model` the first time a served version is seen for a requested model and
    whenever it changes — WARNING when it is not the version asked for (a pin the vendor
    resolved to something else, or an alias that moved). The per-line `jev_model` field on
    every jev_* log line is the record analysis uses; this line is the alert."""
    if not served or _SERVED.get(requested) == served:
        return
    prev = _SERVED.get(requested)
    _SERVED[requested] = served
    log = logger.info if served == requested else logger.warning
    log("event=jev_model requested=%s served=%s previous=%s", requested, served, prev or "none")


def served_model(responses: Sequence) -> Optional[str]:
    """The `model` the API reported across a set of responses (exceptions skipped): the one
    string in the normal case, several comma-joined if they differed mid-article, None if no
    response carried one."""
    seen = sorted({r.get("model") for r in responses
                   if isinstance(r, dict) and r.get("model")})
    return ",".join(seen) if seen else None


def _gemini_questions(questions: dict) -> dict:
    """Jev's noul criteria are `{true, false}`; Gemini's are `{true_description, false_description}`.
    Choice criteria (a label -> description dict) and criteria-less nouls are the same on both."""
    out = {}
    for k, q in questions.items():
        crit = q.get("criteria")
        if q.get("type") == "noul" and isinstance(crit, dict) and ("true" in crit or "false" in crit):
            q = dict(q, criteria={"true_description": crit.get("true", ""),
                                  "false_description": crit.get("false", "")})
        out[k] = q
    return out


async def _post_gemini(client: httpx.AsyncClient, api_key: str, state, questions: dict,
                       api_url: str, model: str) -> dict:
    """One Gemini Decisions call, answered in Jev's shape. The state goes in as a JSON string
    (Gemini's shared field is `input`, text), so instructions that name `sentences[i]` or
    `related_event` read exactly as they do on Jev; that is how the offline bench ran. Gemini
    reports no served version, so `model` echoes the request. Score questions whose
    instructions are a `{question, rules}` dict (pass-2 stance) are not adapted: only the gate
    and the class corrector are measured on this provider."""
    r = await client.post(
        api_url,
        headers={"x-goog-api-key": api_key},
        json={"model": model, "input": json.dumps(state, ensure_ascii=False),
              "questions": _gemini_questions(questions)},
    )
    if r.status_code == 400 and "prohibited_content" in r.text:
        raise JevBlocked("prohibited_content")
    r.raise_for_status()
    data = r.json()
    usage = data.get("usage") or {}
    return {"model": model, "answers": data.get("answers") or {},
            "usage": {"input_tokens": usage.get("total_input_tokens", 0)}}


async def _post(client: httpx.AsyncClient, api_key: str, state, questions: dict,
                api_url: str, model: str) -> dict:
    if httpx.URL(api_url).host == "generativelanguage.googleapis.com":
        return await _post_gemini(client, api_key, state, questions, api_url, model)
    r = await client.post(
        api_url,
        headers={"Authorization": f"Bearer {api_key}"},
        json={"state": state, "model": model, "questions": questions},
    )
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict) and "result" in data and "answers" not in data:
        data = data["result"]  # Cloudflare REST envelope
    return data


async def _ask(client: httpx.AsyncClient, api_key: str, state, questions: dict,
               api_url: str = API_URL, model: str = MODEL) -> dict:
    if "api.cloudflare.com" in api_url:
        # Clef's documented noul takes `instructions` only; it caps a request at 64 questions.
        qs = {k: ({kk: vv for kk, vv in q.items() if kk != "criteria"} if q.get("type") == "noul" else q)
              for k, q in questions.items()}
        keys = list(qs)
        chunks = [keys[i:i + _CF_MAX_QUESTIONS] for i in range(0, len(keys), _CF_MAX_QUESTIONS)]
        parts = await asyncio.gather(*[
            _post(client, api_key, state, {k: qs[k] for k in c}, api_url, model) for c in chunks])
        data = {"model": parts[0].get("model"), "answers": {},
                "usage": {"input_tokens": sum((x.get("usage") or {}).get("input_tokens", 0) for x in parts)}}
        for x in parts:
            data["answers"].update(x.get("answers") or {})
    else:
        data = await _post(client, api_key, state, questions, api_url, model)
    _note_served(model, data.get("model") if isinstance(data, dict) else None)
    return data


def _selection_questions(n: int) -> dict:
    return {
        f"s{i}": {
            "type": "noul",
            "instructions": f"Does `sentences[{i}]` make a claim bearing on `question`?",
            "criteria": {"true": "It asserts or reports something that moves the question",
                         "false": "It does not"},
        }
        for i in range(n)
    }


def _scoring_questions() -> dict:
    return {
        "stance": {"type": "score",
                   "instructions": {"question": "How does `sentence` bear on whether `related_event` happens?",
                                    "rules": STANCE_RULES},
                   "criteria": STANCE_LEVELS},
        "strength": {"type": "score",
                     "instructions": "How strongly and unhedgedly does `sentence` assert what it asserts?",
                     "criteria": STRENGTH_LEVELS},
        "settled": {"type": "noul",
                    "instructions": "Does `sentence` report the outcome of `related_event` as an accomplished fact — it already happened, or became permanently impossible — rather than a prediction or progress toward it?"},
        # retro#847: Jev's "no signal" conflates "none" with "needed context it cannot see".
        # These two separated the cases 0.85 / 0.81 AUC offline (15 labelled cases).
        "topic": {"type": "noul",
                  "instructions": "Is `sentence` about the same subject as `related_event` — the same actors, institution, place or quantity?"},
        "refs": {"type": "noul",
                 "instructions": "Does `sentence` depend on text outside it to be understood — unresolved 'it/this/that', an unnamed speaker, or a condition/plan introduced elsewhere?"},
        "evidence_class": {"type": "choice",
                           "instructions": "Which evidence class is the claim in `sentence`?",
                           "criteria": EVIDENCE_CLASSES},
    }


_NEG_QUESTION = {"neg": {
    "type": "noul",
    "instructions": "Is `related_event` phrased as something NOT happening (a negated outcome), so that the event it names happening would make it false?",
}}


_SCRIPT_RANGES = (("he", "֐", "׿"), ("ar", "؀", "ۿ"), ("cyr", "Ѐ", "ӿ"))


def script_of(text: str) -> str:
    """Dominant script of the letters in `text` — `he`/`ar`/`cyr`/`latin`/`other`. The gate
    log carries it so the skip threshold can be read per language (retro#850): Hebrew
    selection quality is the open question, and the caller's language hint is often absent."""
    counts = {k: 0 for k, *_ in _SCRIPT_RANGES}
    latin = total = 0
    for ch in text:
        if not ch.isalpha():
            continue
        total += 1
        if ch.isascii():
            latin += 1
            continue
        for k, lo, hi in _SCRIPT_RANGES:
            if lo <= ch <= hi:
                counts[k] += 1
                break
    if not total:
        return "other"
    best = max(counts, key=counts.get)
    if counts[best] > latin and counts[best] / total >= 0.2:
        return best
    return "latin" if latin / total >= 0.5 else "other"


async def jev_pass1(
    *,
    text: str,
    question: str,
    api_key: str = "",
    api_url: Optional[str] = None,
    max_sentences: int = 400,
    timeout_s: float = 30.0,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    model: Optional[str] = None,
    with_neg: bool = True,
) -> dict:
    """Pass 1 alone: segment the article and ask one `noul` per sentence (plus the cached
    per-question negation verdict). Returns a dict with `sentences`, `spans`, `norm_text`,
    `nouls`, `neg`, `max_noul`, `tok_in`, `ms`, `jev_model` (the served version, retro#863)
    — or `skip`/`err` instead of `nouls`. Never raises. `run_jev_shadow` accepts it as `pass1` so the skip-gate (retro#850) and the
    shadow share one selection call per article. `with_neg=False` skips the negation question
    (`neg` is None): the second-provider shadow (retro#1188) must neither pay for it nor write
    its own verdict into the per-question cache the live provider reads."""
    t0 = time.perf_counter()
    out: dict = {}
    try:
        norm_text, spans = segment(text)
        sentences = [norm_text[s:e] for s, e in spans]
        out.update(norm_text=norm_text, spans=spans, sentences=sentences)
        if not sentences or len(sentences) > max_sentences:
            out["skip"] = "no_sentences" if not sentences else "too_long"
            return out
        api_key, api_url, model = await resolve_target(api_key, api_url, model)
        if not api_key:
            out["skip"] = "no_key"
            return out
        tok_in = 0
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            neg = _NEG_CACHE.get(question) if with_neg else None
            sel_coro = _ask(client, api_key, {"sentences": sentences, "question": question},
                            _selection_questions(len(sentences)), api_url, model)
            if with_neg and neg is None:
                sel, neg_resp = await asyncio.gather(
                    sel_coro, _ask(client, api_key, {"related_event": question}, _NEG_QUESTION, api_url, model))
                tok_in += neg_resp.get("usage", {}).get("input_tokens", 0)
                neg = neg_resp["answers"]["neg"]["noul"]
                if len(_NEG_CACHE) >= _NEG_CACHE_MAX:
                    _NEG_CACHE.pop(next(iter(_NEG_CACHE)))
                _NEG_CACHE[question] = neg
            else:
                sel = await sel_coro
        tok_in += sel.get("usage", {}).get("input_tokens", 0)
        nouls = [sel["answers"][f"s{i}"]["noul"] for i in range(len(sentences))]
        out.update(nouls=nouls, neg=neg, max_noul=max(nouls), tok_in=tok_in, jev_model=served_model([sel]))
    except Exception as exc:  # noqa: BLE001 - never let Jev affect /forecast
        out["err"] = repr(exc)[:200]
    finally:
        out["ms"] = round((time.perf_counter() - t0) * 1000)
    return out


def pass1_status(res: dict) -> str:
    """The `status=` of a pass-1 log line: `ok`, `blocked` (the provider refused the input,
    JevBlocked: no answer exists, which is not an outage) or the skip/err reason, cut to 80
    characters."""
    err = res.get("err") or ""
    if err.startswith("JevBlocked"):
        return "blocked"
    return (res.get("skip") or err or "ok")[:80]


def evaluate_jev_gate(pass1: Optional[dict], threshold: float) -> tuple[bool, Optional[float]]:
    """(would_skip, max_noul). Fails open: no pass-1 result, a skip or an error → (False, None),
    so an unreachable Jev never costs an article its Haiku extraction."""
    if not pass1 or "nouls" not in pass1:
        return False, None
    max_noul = float(pass1["max_noul"])
    return max_noul < threshold, max_noul


_SIMPLIFY_SYSTEM = (
    "Rewrite the forecasting question into its CORE EVENT form, for use as the target of a "
    "sentence-relevance filter. Keep the subject (actors, place, quantity) and the event. Drop "
    "deadlines and dates, hedges, parenthetical qualifications and subordinate conditions. "
    "Remove negation: 'X will not pass the threshold' becomes 'X passes the threshold', because "
    "polarity is irrelevant to a relevance filter. Answer with the rewrite alone, 4 to 10 words, "
    "no quotes, no preamble, no explanation."
)
_SIMPLIFIED: dict[str, str] = {}


def question_fingerprint(question: str) -> str:
    """Stable 8-hex id for a question, the `q8` field of `event=jev_gate` (retro#849)."""
    return hashlib.sha256(question.encode("utf-8")).hexdigest()[:8] if question else ""


async def simplify_question(question: str, *, model: str, timeout_s: float = 15.0,
                            completer=None) -> str:
    """Question rewritten to its core event, cached per question. `""` on any failure.

    Never raises: the A/B it feeds is measurement, so a rewrite that errors, times out or
    comes back empty simply means no comparison is logged for that article. Questions are
    few and long-lived, so in practice this is one cheap call per question, ever.
    """
    q = (question or "").strip()
    if not q:
        return ""
    key = question_fingerprint(q)
    if key in _SIMPLIFIED:
        return _SIMPLIFIED[key]
    try:
        if completer is None:                       # imported lazily: keeps this module importable alone
            from tm.llm import complete_text_once_with_usage as completer  # type: ignore
        text, _usage = await asyncio.wait_for(
            completer(model, q, system=_SIMPLIFY_SYSTEM, max_tokens=60, temperature=0.0),
            timeout=timeout_s,
        )
    except Exception:                               # noqa: BLE001 - measurement only, fail quiet
        return ""
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    out = first.strip().strip('"').strip()      # first line, then quotes: a quote can sit mid-text
    out = out.strip("'").strip()
    if not out or len(out) > 300:
        return ""
    _SIMPLIFIED[key] = out
    return out


def fire_jev_pass1(**kwargs) -> Optional[asyncio.Task]:
    """Schedule jev_pass1 in the background (strong ref held); None outside an event loop."""
    try:
        task = asyncio.get_running_loop().create_task(jev_pass1(**kwargs))
    except RuntimeError:
        return None
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def run_jev_shadow(
    *,
    text: str,
    question: str,
    url: str,
    haiku_predictions: Sequence[dict],
    api_key: str = "",
    api_url: Optional[str] = None,
    select_bar: float = 0.3,
    min_top: int = 3,
    max_candidates: int = 25,
    max_sentences: int = 400,
    timeout_s: float = 30.0,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    pass1: Optional[dict] = None,
    article_date: Optional[str] = None,
    model: Optional[str] = None,
) -> Optional[dict]:
    """Run both Jev passes on one article and log `event=jev_shadow`. Returns the payload
    (for tests); never raises. A `pass1` result from `jev_pass1` (same text and question) is
    reused instead of re-asking the selection questions."""
    t0 = time.perf_counter()
    payload: dict = {"url": url}
    try:
        if pass1 is None or pass1.get("norm_text") is None:
            pass1 = await jev_pass1(text=text, question=question, api_key=api_key, api_url=api_url,
                                    max_sentences=max_sentences, timeout_s=timeout_s, transport=transport,
                                    model=model)
        norm_text, spans, sentences = pass1["norm_text"], pass1["spans"], pass1["sentences"]
        payload["n"] = len(sentences)
        payload["haiku"] = [
            [locate_quote(norm_text, spans, p.get("quote") or ""),
             p.get("stance"), p.get("settled"), p.get("claim_strength"), p.get("evidence_class"),
             p.get("event_date")]
            for p in haiku_predictions
        ]
        if "skip" in pass1:
            payload["skip"] = pass1["skip"]
            return payload
        if "err" in pass1:
            payload["err"] = pass1["err"]
            return payload
        api_key, api_url, model = await resolve_target(api_key, api_url, model)
        if not api_key:
            payload["skip"] = "no_key"
            return payload
        tok_in = pass1["tok_in"]
        neg, nouls = pass1["neg"], pass1["nouls"]
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            order = sorted(range(len(nouls)), key=lambda i: (-nouls[i], i))
            cand = [i for k, i in enumerate(order) if k < min_top or nouls[i] >= select_bar][:max_candidates]
            # Every Haiku-quoted sentence gets a Jev verdict too (outside the cap), so a veto on
            # Haiku's claims can be measured claim by claim (retro#847).
            cand += sorted({q[0] for q, *_ in payload["haiku"] if q} - set(cand))
            # retro#873: date shadow on Haiku-SETTLED claims only — on unsettled claims Jev
            # dates the utterance ("X said on Thursday"), not the event. Context = quote ±2
            # sentences (the whole article added nothing offline); candidates are found and
            # resolved in code against the publication date, Jev only picks.
            pub = _parse_day(article_date)
            date_jobs = []
            for h, row in enumerate(payload["haiku"]):
                idx = row[0]
                if pub is None or not idx or row[2] is not True:
                    continue
                lo, hi = max(0, min(idx) - 2), min(len(sentences), max(idx) + 3)
                window = " ".join(sentences[lo:hi])
                dcands = date_intervals(window, pub)
                date_jobs.append((h, dcands, _ask(
                    client, api_key,
                    {"sentence": " ".join(sentences[i] for i in idx), "context": window,
                     "publication_date": pub.isoformat()},
                    date_questions(dcands, pub), api_url, model)))
            scored, dated = await asyncio.gather(
                asyncio.gather(*[
                    _ask(client, api_key, {"sentence": sentences[i], "related_event": question}, _scoring_questions(), api_url, model)
                    for i in cand
                ], return_exceptions=True),
                asyncio.gather(*[job for _, _, job in date_jobs], return_exceptions=True),
            )
        # retro#863: the version that actually answered (pass 1 and pass 2), so a threshold or a
        # mapping read off this log is tied to the version it was measured on.
        payload["jev_model"] = served_model(
            [{"model": m} for m in (pass1.get("jev_model") or "").split(",") if m] + list(scored) + list(dated))
        payload["neg"] = round(neg, 3)
        payload["max_noul"] = round(max(nouls), 3)
        payload["top"] = [[i, round(nouls[i], 3)] for i in order[:8]]
        cands = []
        # One failed scoring call (e.g. a 429 among ~30 concurrent) drops that row only, not
        # the article: counted in `score_err`, the rest of the payload is still logged.
        score_err = sum(isinstance(r, BaseException) for r in scored)
        if score_err == len(scored) and scored:
            raise next(r for r in scored if isinstance(r, BaseException))
        if score_err:
            payload["score_err"] = score_err
        for i, resp in zip(cand, scored):
            if isinstance(resp, BaseException):
                continue
            tok_in += resp.get("usage", {}).get("input_tokens", 0)
            a = resp["answers"]
            nz, p0 = _nonzero(a["stance"], STANCE_VALUES)
            ec, ec_p = _top_choice(a.get("evidence_class"))
            cands.append([
                i, round(nouls[i], 3),
                round(_expected(a["stance"], STANCE_VALUES), 3), _argmax(a["stance"], STANCE_VALUES),
                round(a["settled"]["noul"], 3),
                round(_expected(a["strength"], STRENGTH_VALUES), 3),
                round(nz, 3), round(p0, 3),
                round(a["topic"]["noul"], 3), round(a["refs"]["noul"], 3),
                ec, round(ec_p, 3),
            ])
        # cand rows: [sentence_idx, noul, stance_expected, stance_argmax, settled, claim_strength,
        #             stance_nonzero, p_no_signal, topic, refs, evidence_class, evidence_class_p]
        # haiku rows: [sentence_idxs, stance, settled, claim_strength, evidence_class, event_date]
        # (event_date raw, before enforce_relative_date_resolution) — evidence_class is Haiku's
        # RAW class, snapshotted before enforce_anchor_provenance can demote cited_probability;
        # the shipped class is recoverable offline with tm.extractor._names_allowlisted_source.
        payload["cand"] = cands
        # dates rows: [haiku_row, haiku_event_date, jev_start, jev_end, jev_pick, jev_pick_p,
        #              dated_noul, n_candidates] — jev_start/end null for pick "none"; a failed
        #              date call logs its error string in place of jev_pick.
        date_rows = []
        for (h, cands_h, _), resp in zip(date_jobs, dated):
            if isinstance(resp, BaseException):
                date_rows.append([h, payload["haiku"][h][5], None, None, "err:" + type(resp).__name__, 0.0, None, len(cands_h)])
                continue
            tok_in += resp.get("usage", {}).get("input_tokens", 0)
            a = resp["answers"]
            pick, pick_p = _top_choice(a.get("when"))
            if pick == "pub":
                iv = (pub, pub)
            elif pick and pick.startswith("c") and pick[1:].isdigit() and int(pick[1:]) < len(cands_h):
                iv = cands_h[int(pick[1:])][:2]
            else:
                iv = (None, None)
            date_rows.append([h, payload["haiku"][h][5],
                              iv[0].isoformat() if iv[0] else None, iv[1].isoformat() if iv[1] else None,
                              pick, round(pick_p, 3), round(a["dated"]["noul"], 3), len(cands_h)])
        if date_rows:
            payload["dates"] = date_rows
        payload["tok_in"] = tok_in
    except Exception as exc:  # noqa: BLE001 - shadow: never let Jev affect /forecast
        payload["err"] = repr(exc)[:200]
    finally:
        payload["ms"] = round((time.perf_counter() - t0) * 1000)
        logger.info("event=jev_shadow payload=%s", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return payload


def fire_jev_shadow(**kwargs) -> Optional[asyncio.Task]:
    """Schedule run_jev_shadow in the background, holding a strong reference to the task."""
    try:
        task = asyncio.get_running_loop().create_task(run_jev_shadow(**kwargs))
    except RuntimeError:
        return None
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task
