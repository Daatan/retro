"""Endpoint tests for /fetch-url — proves it fetches through the SSRF-guarded
``safe_get`` (not trafilatura.fetch_url, which re-resolves the host and reopened
a TOCTOU/DNS-rebinding window) and rejects non-public targets."""

import logging
import socket
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from forecast_api import article_fetch
from forecast_api.main import app
from tm.net_guard import UnsafeURLError

client = TestClient(app)


def _resp(status: int = 200, text: str = "<html>body</html>") -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.text = text
    return r


def test_fetch_url_extracts_via_safe_get():
    md = MagicMock()
    md.title, md.date, md.sitename = "Title", "2026-01-02", "Src"
    with (
        patch("tm.article_fetch.safe_get", return_value=_resp()) as sg,
        patch("trafilatura.extract", return_value="extracted text"),
        patch("trafilatura.extract_metadata", return_value=md),
    ):
        r = client.post("/fetch-url", json={"url": "http://93.184.216.34/a"})
    assert r.status_code == 200
    body = r.json()
    assert body["text"] == "extracted text"
    assert body["title"] == "Title"
    assert body["date"] == "2026-01-02"
    sg.assert_called_once()


def test_fetch_url_rejects_internal_before_fetch():
    # is_safe_url rejects loopback up front — safe_get is never reached.
    with patch("tm.article_fetch.safe_get") as sg:
        r = client.post("/fetch-url", json={"url": "http://127.0.0.1/x"})
    assert r.status_code == 422
    sg.assert_not_called()


def test_fetch_url_blocks_when_safe_get_raises():
    # Public initial host passes is_safe_url, but safe_get blocks a redirect to
    # an internal address (or a rebind) -> 422, no leaked response.
    with patch("tm.article_fetch.safe_get", side_effect=UnsafeURLError("blocked")):
        r = client.post("/fetch-url", json={"url": "http://93.184.216.34/a"})
    assert r.status_code == 422


# ── On the wire (retro#1119) ───────────────────────────────────────────────────
# Patched below safe_get (DNS + GuardedClient), so these hold whichever module does
# the GET. Written against the code before /fetch-url moved onto tm.article_fetch.

_PAGE = (
    "<html><head><title>Talks resume</title><meta property='og:site_name' content='Example News'>"
    "</head><body><article><h1>Talks resume</h1>"
    + "<p>Coalition talks resumed on Sunday after the president assigned the mandate.</p>" * 8
    + "</article></body></html>"
)


@pytest.fixture
def origin(monkeypatch):
    import tm.net_guard as net_guard

    def _getaddrinfo(host, port, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(net_guard.socket, "getaddrinfo", _getaddrinfo)
    seen: list[httpx.Request] = []

    def install(status: int, body: str):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(status, text=body, headers={"content-type": "text/html"})

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(net_guard, "GuardedClient", lambda **kw: httpx.Client(transport=transport, **kw))
        return seen

    return install


def test_fetch_url_wire_request_and_body(origin):
    seen = origin(200, _PAGE)
    r = client.post("/fetch-url", json={"url": "https://news.example.com/a"})
    assert r.status_code == 200
    body = r.json()
    assert "Coalition talks resumed" in body["text"]
    assert body["title"] == "Talks resume"
    assert body["source"] == "Example News"
    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == "https://news.example.com/a"
    assert req.headers["user-agent"] == "Mozilla/5.0 (compatible; TruthMachine/1.0)"
    assert set(req.headers.keys()) == {"host", "accept", "accept-encoding", "connection", "user-agent"}
    assert req.extensions["timeout"] == {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}


@pytest.mark.parametrize("status", [203, 403, 404, 500])
def test_fetch_url_wire_only_200_counts(origin, status):
    # /forecast accepts any 2xx; /fetch-url has always required exactly 200.
    origin(status, _PAGE)
    r = client.post("/fetch-url", json={"url": "https://news.example.com/a"})
    assert r.status_code == 422
    assert r.json()["detail"] == "Could not fetch URL"


def test_fetch_url_wire_empty_body_is_422(origin):
    origin(200, "")
    r = client.post("/fetch-url", json={"url": "https://news.example.com/a"})
    assert r.status_code == 422


def test_fetch_url_wire_paywall_stub_is_returned_as_is(origin):
    # No paywall rejection here, on purpose: the title/date/source of a walled page
    # are still right, and the IBI tool uses them.
    stub = "<html><head><title>Walled</title></head><body><article><p>Subscribe to read the full article.</p></article></body></html>"
    origin(200, stub)
    r = client.post("/fetch-url", json={"url": "https://news.example.com/a"})
    assert r.status_code == 200
    assert r.json()["title"] == "Walled"


# ── Page date bound — news-indexer#533 ported (retro#1119) ─────────────────────

# news-indexer#533's fixture: JSON-LD in Israel local time, posted 2026-11-06 00:07 local.
_UTC_PLUS_PAGE = """<html><head>
<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-11-06T00:07:16",
"dateModified":"2026-11-06T00:07:16","headline":"67 MKs back Eisenkot"}</script></head>
<body><article><h1>67 MKs back Eisenkot</h1><p>President Herzog will assign the mandate to form
the next government on Sunday, after parties representing 67 lawmakers recommended Gadi Eisenkot
and 46 recommended Benjamin Netanyahu. Published November 2026.</p></article></body></html>"""
_INN = "https://www.israelnationalnews.com/flashes/696877"


async def _fetch_at(monkeypatch, now: datetime, html: str = _UTC_PLUS_PAGE):
    monkeypatch.setattr(article_fetch, "_utcnow", lambda: now)
    monkeypatch.setattr(article_fetch, "is_safe_url", lambda url: True)
    with patch("tm.article_fetch.safe_get", return_value=_resp(text=html)):
        return await article_fetch.fetch_and_extract(_INN)


async def test_utc_plus_evening_date_is_kept(monkeypatch):
    # Crawled 2026-11-05 22:50 UTC: the page's local date is "tomorrow" in UTC. Before the
    # bound, htmldate's host-local ceiling (2026-11-05) threw it out for another date.
    out = await _fetch_at(monkeypatch, datetime(2026, 11, 5, 22, 50, tzinfo=timezone.utc))
    assert out.date == "2026-11-06"


async def test_date_too_far_ahead_is_dropped(monkeypatch):
    # The same page read at 10:00 UTC: 2026-11-06 is 14 h ahead, past the 6 h skew.
    out = await _fetch_at(monkeypatch, datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc))
    assert out.date is None
    assert out.title == "67 MKs back Eisenkot"  # the rest of the response is unaffected


async def test_date_days_ahead_never_comes_back(monkeypatch):
    page = _UTC_PLUS_PAGE.replace("2026-11-06T00:07:16", "2026-11-09T00:07:16")
    out = await _fetch_at(monkeypatch, datetime(2026, 11, 5, 22, 50, tzinfo=timezone.utc), page)
    assert out.date != "2026-11-09"


def test_extract_metadata_gets_the_utc_plus_one_ceiling(monkeypatch):
    md = MagicMock()
    md.title, md.date, md.sitename = "T", "2026-11-05", "S"
    monkeypatch.setattr(article_fetch, "_utcnow", lambda: datetime(2026, 11, 5, 22, 50, tzinfo=timezone.utc))
    with (
        patch("tm.article_fetch.safe_get", return_value=_resp()),
        patch("trafilatura.extract", return_value="extracted text"),
        patch("trafilatura.extract_metadata", return_value=md) as em,
    ):
        r = client.post("/fetch-url", json={"url": "http://93.184.216.34/a"})
    assert r.status_code == 200
    assert em.call_args.kwargs["date_config"] == {
        "original_date": True, "extensive_search": True, "max_date": "2026-11-06",
    }


# ── Request log (one line per call, rejections included) ──────────────────────

_LOGGER = "forecast_api.article_fetch"


def _fetch_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER]


def test_fetch_url_logs_rejection_with_caller_and_url(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with patch("tm.article_fetch.safe_get") as sg:
        r = client.post("/fetch-url", json={"url": "http://127.0.0.1/x"})
    assert r.status_code == 422
    sg.assert_not_called()
    [line] = _fetch_lines(caplog)
    assert "caller=rest:testclient" in line
    assert "outcome=rejected status=422 reason=unsafe_url" in line
    assert line.endswith("url=http://127.0.0.1/x")


def test_fetch_url_logs_upstream_status(origin, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    origin(403, _PAGE)
    r = client.post("/fetch-url", json={"url": "https://news.example.com/a"})
    assert r.status_code == 422
    assert r.json()["detail"] == "Could not fetch URL"  # the reason stays out of the response
    [line] = _fetch_lines(caplog)
    assert "reason=upstream_status:403" in line


def test_fetch_url_logs_success(origin, caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    origin(200, _PAGE)
    r = client.post("/fetch-url", json={"url": "https://news.example.com/a"})
    assert r.status_code == 200
    [line] = _fetch_lines(caplog)
    assert "caller=rest:testclient outcome=ok" in line
    assert "title=True" in line
    assert line.endswith("url=https://news.example.com/a")


def test_fetch_url_log_line_is_single_line_and_bounded(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    url = "http://127.0.0.1/a\r\nFAKE LOG LINE\x1b[31m" + "x" * 1000
    client.post("/fetch-url", json={"url": url})
    [line] = _fetch_lines(caplog)
    assert "\n" not in line and "\r" not in line and "\x1b" not in line
    assert line.endswith("…")
    assert len(line) < 500
