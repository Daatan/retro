"""The two small diskcache stores (retro#1220): what they keep and how they fail."""
from __future__ import annotations

import asyncio

import pytest

from forecast_api import jev_value_store as jev
from forecast_api import settlement_verdict_store as verdicts


class Broken:
    def get(self, *a, **k):
        raise OSError("disk full")

    set = get


def key(prompt="p", model="m", samples=3, config_fingerprint="c"):
    return verdicts.verdict_key(
        prompt, model=model, samples=samples, config_fingerprint=config_fingerprint)


@pytest.mark.parametrize("change", [
    {"prompt": "q"}, {"model": "n"}, {"samples": 1}, {"config_fingerprint": "d"}])
def test_anything_that_changes_the_decision_changes_the_key(change):
    assert key(**change) != key()


def test_a_verdict_comes_back_with_what_decided_it(tmp_path):
    async def go():
        await verdicts.put_verdict(
            tmp_path, "k", settles=False, reason="r", model="m", agree=2, samples=3)
        await verdicts.put_verdict(
            tmp_path, "row", settles=True, reason="r", model="m", agree=3, samples=3,
            answer="early")
        return [await verdicts.get_verdict(tmp_path, k) for k in ("k", "row", "absent")]

    plain, row, absent = asyncio.run(go())
    assert (plain["settles"], plain["model"], plain["agree"], plain["samples"]) == (False, "m", 2, 3)
    assert "answer" not in plain and row["answer"] == "early" and absent is None


def test_a_malformed_verdict_entry_is_a_miss(tmp_path):
    verdicts._get_store(tmp_path).set("k", "not a dict")
    assert asyncio.run(verdicts.get_verdict(tmp_path, "k")) is None


def test_a_broken_verdict_store_is_a_miss_and_a_dropped_write(tmp_path, monkeypatch):
    monkeypatch.setattr(verdicts, "_get_store", lambda path: Broken())

    async def go():
        await verdicts.put_verdict(
            tmp_path, "k", settles=True, reason="r", model="m", agree=1, samples=1)
        return await verdicts.get_verdict(tmp_path, "k")

    assert asyncio.run(go()) is None


def test_a_jev_value_comes_back_with_its_provider(tmp_path):
    jev.put_max_noul(tmp_path, "https://example.com/a", "q8", 0.25, "gemini-decision")
    assert jev.get_max_noul(tmp_path, "https://example.com/a", "q8") == (0.25, "gemini-decision")
    assert jev.get_max_noul(tmp_path, "https://example.com/a", "other") is None


@pytest.mark.parametrize("url,q8,value", [(None, "q", 0.5), ("u", "", 0.5), ("u", "q", None)])
def test_nothing_is_stored_without_a_url_a_question_and_a_value(tmp_path, url, q8, value):
    jev.put_max_noul(tmp_path, url, q8, value, "openrouter")
    assert len(jev._get_store(tmp_path)) == 0


@pytest.mark.parametrize("offset,provider", [(-60, "openrouter"), (60, "gemini-decision")])
def test_an_untagged_value_is_dated_by_when_it_was_stored(tmp_path, monkeypatch, offset, provider):
    store = jev._get_store(tmp_path)
    store.set(jev._key("u", "q"), 0.5)
    stored_at = store._sql("SELECT store_time FROM Cache").fetchone()[0]
    monkeypatch.setattr(jev, "_UNTAGGED_SWITCH_TS", stored_at - offset)
    assert jev.get_max_noul(tmp_path, "u", "q") == (0.5, provider)


def test_a_broken_jev_store_is_a_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(jev, "_get_store", lambda path: Broken())
    jev.put_max_noul(tmp_path, "u", "q", 0.5, "openrouter")
    assert jev.get_max_noul(tmp_path, "u", "q") is None
