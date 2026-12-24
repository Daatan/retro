"""`tm.gdelt_ingest`: the GDELT query with its retries, and what one event saves (retro#1220)."""

import json
from datetime import datetime

import httpx
import pytest

from tm import gdelt_ingest

START, END = datetime(2025, 5, 2), datetime(2025, 6, 1)
EVENT = {"id": "E1", "outcome_date": "2025-06-01", "search_keywords": ["ceasefire", "Gaza"]}
ROW = {"title": "Talks resume", "url": "https://a.test/1", "seendate": "20250520T101500Z", "domain": "a.test"}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    waits = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(gdelt_ingest.asyncio, "sleep", record)
    monkeypatch.setattr(gdelt_ingest, "_last_call", 0.0)
    return waits


def _gdelt(monkeypatch, *answers):
    """Serve `answers` in order (the last one repeats); returns the request params."""
    seen = []
    real_client = httpx.AsyncClient

    def handler(request):
        answer = answers[min(len(seen), len(answers) - 1)]
        seen.append(dict(request.url.params))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(
        gdelt_ingest.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return seen


def _rows(*rows):
    return httpx.Response(200, json={"articles": list(rows)})


class TestQuery:
    async def test_the_request_and_the_parsed_row(self, monkeypatch):
        seen = _gdelt(monkeypatch, _rows(ROW, {**ROW, "seendate": "?"}))
        found = await gdelt_ingest._gdelt_query(['"a"', "עסקה", "b", "c", "d"], START, END, max_records=7)
        assert [a["date"] for a in found] == ["2025-05-20", ""]
        assert (found[0]["title"], found[0]["url"], found[0]["domain"]) == ("Talks resume", "https://a.test/1", "a.test")
        assert seen[0]["query"] == '"a" OR "b" OR "c"'
        assert (seen[0]["startdatetime"], seen[0]["enddatetime"]) == ("20250502000000", "20250601235959")
        assert seen[0]["maxrecords"] == "7"

    async def test_no_ascii_keyword_makes_no_request(self, monkeypatch):
        seen = _gdelt(monkeypatch, _rows(ROW))
        assert await gdelt_ingest._gdelt_query(["עסקה"], START, END) == []
        assert seen == []

    @pytest.mark.parametrize(
        "failure",
        [httpx.Response(429), httpx.Response(503), httpx.Response(200, text=" "), httpx.ConnectError("down")],
        ids=["429", "503", "200-empty-body", "network"],
    )
    async def test_a_temporary_failure_is_retried_with_a_longer_wait(self, monkeypatch, _no_waiting, failure):
        seen = _gdelt(monkeypatch, failure, failure, _rows(ROW))
        assert len(await gdelt_ingest._gdelt_query(["a"], START, END)) == 1
        assert len(seen) == 3
        assert [w for w in _no_waiting if w > gdelt_ingest.GDELT_MIN_INTERVAL] == [24.0, 48.0]

    async def test_it_gives_up_after_the_last_retry(self, monkeypatch):
        seen = _gdelt(monkeypatch, httpx.Response(429))
        assert await gdelt_ingest._gdelt_query(["a"], START, END, retries=3) == []
        assert len(seen) == 3

    async def test_a_client_error_is_not_retried(self, monkeypatch):
        seen = _gdelt(monkeypatch, httpx.Response(404))
        assert await gdelt_ingest._gdelt_query(["a"], START, END) == []
        assert len(seen) == 1


def _event(monkeypatch, *results, text="t" * 300):
    """`_gdelt_query` returns `results` in order; every article body is `text`."""
    queries = []

    async def fake_query(keywords, start, end, max_records):
        queries.append((list(keywords), start, end))
        return results[len(queries) - 1]

    async def fake_text(_url):
        return text

    monkeypatch.setattr(gdelt_ingest, "_gdelt_query", fake_query)
    monkeypatch.setattr(gdelt_ingest, "_fetch_text", fake_text)
    return queries


def _art(n, date="2025-05-20"):
    return {"title": f"T{n}", "url": f"https://a.test/{n}", "date": date, "domain": "a.test"}


def _saved(tmp_path):
    return [json.loads(p.read_text()) for p in sorted((tmp_path / "gdelt" / "E1").glob("*.json"))]


class TestIngestEvent:
    async def test_two_keyword_sets_are_merged_without_repeats(self, monkeypatch, tmp_path):
        queries = _event(monkeypatch, [_art(1), _art(2)], [_art(2), _art(3)])
        assert await gdelt_ingest.ingest_event(EVENT, tmp_path) == 3
        assert queries == [(["ceasefire", "Gaza"], START, END), (["Gaza"], START, END)]
        assert [a["headline"] for a in _saved(tmp_path)] == ["T1", "T2", "T3"]

    async def test_an_empty_first_answer_skips_the_second_query(self, monkeypatch, tmp_path):
        queries = _event(monkeypatch, [])
        assert await gdelt_ingest.ingest_event(EVENT, tmp_path) == 0
        assert len(queries) == 1

    async def test_an_undated_article_is_marked_as_a_guess(self, monkeypatch, tmp_path):
        _event(monkeypatch, [_art(1), _art(2, date="")], [])
        await gdelt_ingest.ingest_event(EVENT, tmp_path)
        assert [(a["published_at"], a["estimated_date"]) for a in _saved(tmp_path)] == [
            ("2025-05-20", False), ("2025-05-02", True),
        ]

    async def test_short_bodies_are_skipped(self, monkeypatch, tmp_path):
        _event(monkeypatch, [_art(1)], [], text="t" * 199)
        assert await gdelt_ingest.ingest_event(EVENT, tmp_path) == 0
        assert _saved(tmp_path) == []

    async def test_a_filled_event_is_kept_and_force_adds_after_it(self, monkeypatch, tmp_path):
        queries = _event(monkeypatch, [_art(1)], [], [_art(2)], [])
        await gdelt_ingest.ingest_event(EVENT, tmp_path)
        assert await gdelt_ingest.ingest_event(EVENT, tmp_path) == 1
        assert len(queries) == 2
        await gdelt_ingest.ingest_event(EVENT, tmp_path, force=True)
        assert [a["headline"] for a in _saved(tmp_path)] == ["T1", "T2"]
