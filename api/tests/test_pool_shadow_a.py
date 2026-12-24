"""retro#955 — Jev-weighted pool shadow: pass-1 `max_noul` is persisted per (url, q8) and
`/pool/aggregate` logs what the mean would be with it as relevance. Log-only: the response is
identical with the flag on or off."""
import logging

import pytest

from forecast_api import jev_shadow
from forecast_api import jev_value_store as jvs
from forecast_api.config import settings as api_settings
from forecast_api.forecaster import _log_jev_gate, run_pool_aggregate
from forecast_api.jev_shadow import question_fingerprint
from forecast_api.models import PoolAggregateRequest, PoolSourceInput

Q = "Will the coalition survive until January?"


def _src(url, stance, rel):
    return PoolSourceInput(stance=stance, certainty=0.8, credibility_weight=1.0,
                           relevance_score=rel, published_date="2026-10-01", url=url)


def _req(n=4):
    return PoolAggregateRequest(
        question=Q,
        sources=[_src(f"https://x/{i}", 0.6 if i % 2 else -0.4, 0.8) for i in range(n)],
    )


def _live(monkeypatch, name):
    monkeypatch.setattr(jev_shadow, "_PROVIDER", {"p": jev_shadow.PROVIDERS[name]})


async def _shadow_line(caplog, n=4):
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
        await run_pool_aggregate(_req(n))
    msg = next(r.getMessage() for r in caplog.records if "event=pool_shadow_a " in r.getMessage())
    return dict(f.split("=", 1) for f in msg.split())


@pytest.fixture
def shadow(tmp_path, monkeypatch):
    monkeypatch.setattr(api_settings, "pool_shadow_a_enabled", True)
    monkeypatch.setattr(api_settings, "pool_shadow_a_path", tmp_path / "jev")
    _live(monkeypatch, "openrouter")
    return tmp_path / "jev"


def test_store_roundtrip_and_noops(tmp_path):
    p = tmp_path / "s"
    jvs.put_max_noul(p, "https://x/1", "abcd1234", 0.42, "openrouter")
    assert jvs.get_max_noul(p, "https://x/1", "abcd1234") == (pytest.approx(0.42), "openrouter")
    assert jvs.get_max_noul(p, "https://x/1", "other000") is None
    jvs.put_max_noul(p, None, "abcd1234", 0.5, "openrouter")       # no url: no-op
    jvs.put_max_noul(p, "https://x/2", "", 0.5, "openrouter")      # no q8: no-op
    jvs.put_max_noul(p, "https://x/3", "abcd1234", None, "openrouter")
    assert jvs.get_max_noul(p, "https://x/3", "abcd1234") is None


def test_store_fails_open(monkeypatch, tmp_path):
    monkeypatch.setattr(jvs, "_get_store", lambda p: (_ for _ in ()).throw(OSError("disk")))
    jvs.put_max_noul(tmp_path, "u", "q", 0.1, "openrouter")        # must not raise
    assert jvs.get_max_noul(tmp_path, "u", "q") is None


def test_jev_gate_log_writes_value_only_when_enabled(shadow, monkeypatch):
    kw = dict(would_skip=False, n_preds=1, text="t", language="en", url="https://x/0",
              prediction_id=None, question=Q)
    monkeypatch.setattr(api_settings, "pool_shadow_a_enabled", False)
    _log_jev_gate({"max_noul": 0.3}, **kw)
    assert jvs.get_max_noul(shadow, "https://x/0", question_fingerprint(Q)) is None
    monkeypatch.setattr(api_settings, "pool_shadow_a_enabled", True)
    _log_jev_gate({"max_noul": 0.3}, **kw)
    assert jvs.get_max_noul(shadow, "https://x/0", question_fingerprint(Q)) == (pytest.approx(0.3), "openrouter")


async def test_shadow_logs_and_leaves_response_unchanged(shadow, caplog, monkeypatch):
    q8 = question_fingerprint(Q)
    for i, v in enumerate((0.05, 0.9)):
        jvs.put_max_noul(shadow, f"https://x/{i}", q8, v, "openrouter")
    with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
        on = await run_pool_aggregate(_req())
    line = next(r.getMessage() for r in caplog.records if "event=pool_shadow_a " in r.getMessage())
    assert f"q8={q8}" in line and "n_cov=2" in line and "n=4" in line
    assert "a=none" not in line and "a_x=none" not in line
    live = float(line.split("live=")[1].split()[0])
    a = float(line.split(" a=")[1].split()[0])
    assert a != pytest.approx(live, abs=1e-4)   # Jev changed the weights, so the mean moved
    monkeypatch.setattr(api_settings, "pool_shadow_a_enabled", False)
    off = await run_pool_aggregate(_req())
    assert on.model_dump() == off.model_dump()


async def test_shadow_with_no_coverage_logs_zero(shadow, caplog):
    with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
        await run_pool_aggregate(_req())
    assert any("event=pool_shadow_a " in r.getMessage() and "n_cov=0" in r.getMessage()
               for r in caplog.records)


async def test_shadow_off_logs_nothing_and_needs_a_question(shadow, caplog, monkeypatch):
    monkeypatch.setattr(api_settings, "pool_shadow_a_enabled", False)
    with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
        await run_pool_aggregate(_req())
    assert not any("pool_shadow_a" in r.getMessage() for r in caplog.records)
    monkeypatch.setattr(api_settings, "pool_shadow_a_enabled", True)
    caplog.clear()
    req = _req(); req.question = None
    with caplog.at_level(logging.INFO, logger="forecast_api.forecaster"):
        await run_pool_aggregate(req)
    assert not any("pool_shadow_a" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("stored_at, provider", [
    (jvs._UNTAGGED_SWITCH_TS - 1, "openrouter"),
    (jvs._UNTAGGED_SWITCH_TS + 1, "gemini-decision"),
])
def test_entry_from_before_the_tag_is_attributed_by_its_date(tmp_path, stored_at, provider):
    store = jvs._get_store(tmp_path / "s")
    store.set(jvs._key("https://x/1", "abcd1234"), 0.42)
    store._sql("UPDATE Cache SET store_time = ?", (stored_at,))
    assert jvs.get_max_noul(tmp_path / "s", "https://x/1", "abcd1234") == (0.42, provider)


async def test_only_the_live_scale_weights_the_pool(shadow, caplog, monkeypatch):
    """retro#1214: a value on the other provider's scale must not move the shadow mean."""
    q8 = question_fingerprint(Q)
    jvs.put_max_noul(shadow, "https://x/1", q8, 0.9, "gemini-decision")
    _live(monkeypatch, "gemini-decision")
    alone = await _shadow_line(caplog)
    assert (alone["n_cov"], alone["n_other"], alone["scale"]) == ("1", "0", "gemini-decision")

    jvs.put_max_noul(shadow, "https://x/0", q8, 0.05, "openrouter")
    mixed = await _shadow_line(caplog)
    assert (mixed["n_cov"], mixed["n_other"]) == ("1", "1")
    assert (mixed["a"], mixed["a_x"]) == (alone["a"], alone["a_x"])

    # The same Jev model behind another host is the same scale.
    _live(monkeypatch, "typesafe")
    jev = await _shadow_line(caplog)
    assert (jev["n_cov"], jev["n_other"], jev["scale"]) == ("1", "1", "jev")
    assert jev["a"] != alone["a"]


async def test_a_rescored_row_moves_to_the_new_scale(shadow, caplog, monkeypatch):
    q8 = question_fingerprint(Q)
    jvs.put_max_noul(shadow, "https://x/0", q8, 0.05, "openrouter")
    _live(monkeypatch, "gemini-decision")
    line = await _shadow_line(caplog)
    assert (line["n_cov"], line["n_other"]) == ("0", "1")
    jvs.put_max_noul(shadow, "https://x/0", q8, 0.2, "gemini-decision")
    line = await _shadow_line(caplog)
    assert (line["n_cov"], line["n_other"]) == ("1", "0")
