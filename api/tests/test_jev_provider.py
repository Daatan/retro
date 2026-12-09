"""Jev provider switch (retro#901): one name picks URL + model + key; SSM-driven, TTL-cached."""

import asyncio
import json
import logging

import httpx
import pytest

from forecast_api import jev_shadow as js
from forecast_api.config import settings


def test_no_provider_keeps_legacy_settings():
    p = js.resolve_provider()
    assert p.name == "custom" and p.url == settings.jev_shadow_api_url and p.model == settings.jev_model
    assert p.calibrated


def test_env_provider_wins(monkeypatch):
    monkeypatch.setattr(settings, "jev_provider", "openrouter")
    p = js.resolve_provider()
    assert p.url == "https://openrouter.ai/api/v1/systemone" and p.model == "typesafe/jev-1.13"
    assert p.key_ssm == "/retro/prod/secrets/OPENROUTER_JEV_API_KEY" and js.current_provider() is p


def test_ssm_provider_is_ttl_cached_and_switchable(monkeypatch, caplog):
    monkeypatch.setattr(settings, "jev_provider_ssm_name", "/retro/prod/secrets/JEV_PROVIDER")
    value = {"v": "openrouter"}
    reads = []
    monkeypatch.setattr(js, "_read_ssm", lambda name: reads.append(name) or value["v"])
    caplog.set_level(logging.INFO, logger="forecast_api.jev_shadow")
    assert js.resolve_provider().name == "openrouter"
    value["v"] = "typesafe"
    assert js.resolve_provider().name == "openrouter"  # inside the TTL: no re-read
    assert reads == ["/retro/prod/secrets/JEV_PROVIDER"]
    monkeypatch.setattr(settings, "jev_provider_ttl_seconds", 0.0)
    assert js.resolve_provider().name == "typesafe"
    assert sum("event=jev_provider name=" in r.message for r in caplog.records) == 2


def test_ssm_blip_keeps_last_choice(monkeypatch):
    monkeypatch.setattr(settings, "jev_provider_ssm_name", "/x")
    monkeypatch.setattr(settings, "jev_provider_ttl_seconds", 0.0)
    value = {"v": "openrouter"}
    monkeypatch.setattr(js, "_read_ssm", lambda name: value["v"])
    assert js.resolve_provider().name == "openrouter"
    value["v"] = None
    assert js.resolve_provider().name == "openrouter"


def test_unknown_provider_falls_back_to_legacy(monkeypatch, caplog):
    monkeypatch.setattr(settings, "jev_provider", "nope")
    assert js.resolve_provider().name == "custom"
    assert any("unknown=nope" in r.message for r in caplog.records)


def test_clef_needs_account_and_is_uncalibrated(monkeypatch):
    monkeypatch.setattr(settings, "jev_provider", "clef-flash")
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.setattr(js, "_read_ssm", lambda name: None)
    assert js.resolve_provider().name == "custom"  # no account id → legacy, never a broken URL
    js._PROVIDER.clear()
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc123")
    p = js.resolve_provider()
    assert p.url == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/run/@cf/cloudflare/clef-flash"
    assert p.model == "clef-flash" and not p.calibrated


def test_key_is_per_provider(monkeypatch):
    import tm.web_search
    asked = []
    monkeypatch.setattr(tm.web_search, "_secret", lambda env, name: asked.append((env, name)) or "k-" + env)
    assert js.resolve_api_key(provider=js.PROVIDERS["openrouter"]) == "k-OPENROUTER_JEV_API_KEY"
    assert js.resolve_api_key(provider=js.PROVIDERS["typesafe"]) == "k-TYPESAFE_API_KEY"
    js.resolve_api_key(provider=js.PROVIDERS["openrouter"])
    assert [n for _, n in asked] == ["/retro/prod/secrets/OPENROUTER_JEV_API_KEY", js.KEY_SSM_NAME]


def test_cloudflare_envelope_chunks_and_noul_schema():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        assert all("criteria" not in q for q in body["questions"].values())
        return httpx.Response(200, json={"success": True, "result": {
            "model": "clef-flash",
            "answers": {k: {"type": "noul", "noul": 0.5} for k in body["questions"]},
            "usage": {"input_tokens": 10}}})

    qs = js._selection_questions(150)
    url = "https://api.cloudflare.com/client/v4/accounts/a/ai/run/@cf/cloudflare/clef-flash"

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await js._ask(c, "k", {"sentences": []}, qs, url, "clef-flash")
    out = asyncio.run(go())
    assert [len(b["questions"]) for b in seen] == [64, 64, 22]
    assert len(out["answers"]) == 150 and out["usage"]["input_tokens"] == 30 and out["model"] == "clef-flash"


# ---------------------------------------------------------------- Gemini Decision 1 (retro#1188)

def _gemini_transport(seen: list, *, status=200, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, json=body or {})
        req = json.loads(request.content)
        return httpx.Response(200, json=body or {
            "answers": {k: ({"noul": 0.4, "confidence": 0.9} if q["type"] == "noul"
                            else {"choice": "reporting", "confidence": 0.8,
                                  "probabilities": {"reporting": 0.8, "opinion": 0.2}})
                        for k, q in req["questions"].items()},
            "usage": {"total_input_tokens": 77}})
    return httpx.MockTransport(handler)


def test_gemini_preset_is_calibrated_with_its_own_key():
    """Calibrated 2026-12-09 (retro#1188): with it live, the gate and the class corrector enforce."""
    p = js.PROVIDERS["gemini-decision"]
    assert p.url == js.GEMINI_DECISIONS_URL and p.model == "gemini-decision-1" and p.calibrated
    assert p.key_env == "GEMINI_DECISION_API_KEY"
    assert p.key_ssm == "/retro/prod/secrets/GEMINI_DECISION_API_KEY"


def test_gemini_wire_format():
    """The state goes in as a JSON string in `input`, the key in `x-goog-api-key`, noul criteria
    are renamed, choice criteria pass as they are, and usage maps to `input_tokens`."""
    seen: list = []
    qs = {**js._selection_questions(2),
          "evidence_class": {"type": "choice", "instructions": "Which?", "criteria": {"opinion": "o"}}}

    async def go():
        async with httpx.AsyncClient(transport=_gemini_transport(seen)) as c:
            return await js._ask(c, "gk", {"sentences": ["א", "b"], "question": "Q?"}, qs,
                                 js.GEMINI_DECISIONS_URL, "gemini-decision-1")
    out = asyncio.run(go())
    (req,) = seen
    assert req.headers["x-goog-api-key"] == "gk" and "authorization" not in req.headers
    body = json.loads(req.content)
    assert body["model"] == "gemini-decision-1" and "state" not in body
    assert json.loads(body["input"]) == {"sentences": ["א", "b"], "question": "Q?"}
    assert "א" in body["input"]                                  # not \u-escaped
    assert body["questions"]["s0"]["criteria"] == {
        "true_description": "It asserts or reports something that moves the question",
        "false_description": "It does not"}
    assert body["questions"]["evidence_class"]["criteria"] == {"opinion": "o"}
    assert out["answers"]["s1"]["noul"] == 0.4 and out["usage"] == {"input_tokens": 77}
    assert out["model"] == "gemini-decision-1"
    assert js._top_choice(out["answers"]["evidence_class"]) == ("reporting", 0.8)


def test_gemini_content_block_raises_jevblocked_other_400_raises_http_error():
    import pytest

    async def ask(transport):
        async with httpx.AsyncClient(transport=transport) as c:
            return await js._ask(c, "gk", {"sentences": ["x"]}, js._selection_questions(1),
                                 js.GEMINI_DECISIONS_URL, "gemini-decision-1")
    blocked = {"error": {"code": 400, "message": "blocked", "details": [{"code": "prohibited_content"}]}}
    with pytest.raises(js.JevBlocked):
        asyncio.run(ask(_gemini_transport([], status=400, body=blocked)))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(ask(_gemini_transport([], status=400, body={"error": {"message": "bad field"}})))


@pytest.mark.parametrize("res,status", [
    ({"nouls": [0.2], "max_noul": 0.2}, "ok"),
    ({"err": "JevBlocked('prohibited_content')"}, "blocked"),
    ({"err": "HTTPStatusError('402 Payment Required')"}, "HTTPStatusError('402 Payment Required')"),
    ({"skip": "no_sentences"}, "no_sentences"),
    ({"err": "x" * 200}, "x" * 80),
])
def test_pass1_status(res, status):
    """A content-filter refusal logs `status=blocked`, which the watchdog does not count as an
    error; every other failure keeps its reason."""
    assert js.pass1_status(res) == status
