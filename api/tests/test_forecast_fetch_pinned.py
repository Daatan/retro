"""Pins the `/forecast` article fetch end to end (retro#1119).

The other fetch tests stub ``safe_get`` / ``trafilatura.extract`` by the name the
forecaster imports them under, so they cannot tell whether a refactor kept the
request itself the same. These tests patch below those names instead:

- DNS: ``socket.getaddrinfo`` as ``tm.net_guard`` sees it (a fixed public address for
  any hostname; IP literals resolve to themselves, so the real SSRF check still runs).
- The origin: ``tm.net_guard.GuardedClient`` builds a client on an ``httpx.MockTransport``.
- news-indexer's archive: ``httpx.get``.

Extraction runs the real trafilatura on fixture HTML. What is pinned: the text handed
back per outcome, the outgoing request (URL, User-Agent, header set, the 6 s timeout),
the archive lookup (URL, params, key header, timeouts) and the exact
``event=article_fetch`` log lines the prod log sweeps read. Written against the code
before the article_fetch refactor and passing there; the refactor must not change it.
"""

import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import trafilatura

from forecast_api import forecaster
import tm.extractor as tm_extractor
from tm.models import GatekeeperOutput, PredictionExtraction
from tm.web_search import SearchResult

_UA = "Mozilla/5.0 (compatible; TruthMachine/1.0)"
_FALLBACK = "short title — short snippet"
_NI_URL = "http://ni.test"
_NI_KEY = "test-ni-key"
_LOGGER = "forecast_api.forecaster"

_BODY = (
    "Coalition talks resumed on Sunday after the president assigned the mandate to form the "
    "next government. Negotiators from the three largest parties met for six hours and agreed "
    "on a framework covering the budget, the draft law and the rotation of the premiership. "
)
# A table and a comment section: include_tables=False / include_comments=False must drop both.
_ARTICLE_HTML = (
    "<html><head><title>Talks resume</title></head><body><article><h1>Talks resume</h1>"
    + "".join(f"<p>{_BODY} Paragraph {i}.</p>" for i in range(6))
    + "<table><tr><td>TABLECELLMARKER seats 61</td></tr></table>"
    "</article><div class='comments' id='comments'><p>COMMENTMARKER first!</p></div></body></html>"
)
_PAYWALL_HTML = (
    "<html><body><article><p>Subscribe to read the full article for $4.99/month. "
    "Already a member? Log in to continue.</p></article></body></html>"
)
_SHORT_HTML = "<html><body><article><p>Short clip.</p></article></body></html>"
_EMPTY_HTML = "<html><body></body></html>"


def _expected_extract(html: str) -> str:
    return trafilatura.extract(html, include_comments=False, include_tables=False)


class _Origin:
    """MockTransport origin: maps URL -> response factory, records every request."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes[str(request.url)]
        if isinstance(route, Exception):
            raise route
        status, body, headers = route
        return httpx.Response(status, text=body, headers=headers or {"content-type": "text/html"})


class _Archive:
    """Stands in for news-indexer's GET /articles/text."""

    def __init__(self, text: str | None, status: int = 200):
        self.text, self.status = text, status
        self.calls: list[dict] = []

    def get(self, url, *, params=None, headers=None, timeout=None, **kw):
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout, **kw})
        req = httpx.Request("GET", url, params=params)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "not archived"}, request=req)
        return httpx.Response(200, json={"text": self.text}, request=req)


def _fake_getaddrinfo(host, port, *args, **kwargs):
    try:
        socket.inet_aton(host)
        addr = host
    except OSError:
        addr = "93.184.216.34"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 0))]


@pytest.fixture
def wire(monkeypatch):
    """Install the fake origin + archive; returns a function that configures them."""
    import tm.net_guard as net_guard

    monkeypatch.setattr(net_guard.socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(forecaster, "NEWS_INDEXER_URL", _NI_URL)
    monkeypatch.setattr(forecaster, "NEWS_INDEXER_API_KEY", _NI_KEY)

    def configure(routes: dict, archive: _Archive | None = None):
        origin = _Origin(routes)
        transport = httpx.MockTransport(origin.handler)
        monkeypatch.setattr(
            net_guard, "GuardedClient", lambda **kw: httpx.Client(transport=transport, **kw)
        )
        archive = archive or _Archive(None, status=404)
        monkeypatch.setattr(httpx, "get", archive.get)
        return origin, archive

    return configure


def _fetch_lines(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.name == _LOGGER and r.getMessage().startswith("event=article_fetch")
    ]


def _assert_request(req: httpx.Request, url: str) -> None:
    assert req.method == "GET"
    assert str(req.url) == url
    assert req.headers["user-agent"] == _UA
    # Nothing beyond httpx's own defaults + the UA: no Accept-Language, no browser headers.
    assert set(req.headers.keys()) == {"host", "accept", "accept-encoding", "connection", "user-agent"}
    assert req.extensions["timeout"] == {"connect": 6.0, "read": 6.0, "write": 6.0, "pool": 6.0}


def _assert_archive_call(call: dict, url: str) -> None:
    assert call["url"] == f"{_NI_URL}/articles/text"
    assert call["params"] == {"url": url}
    assert call["headers"] == {"x-api-key": _NI_KEY}
    t = call["timeout"]
    assert (t.connect, t.read, t.write, t.pool) == (2.0, 5.0, 2.0, 2.0)


class TestFetchArticleTextPinned:
    URL = "https://news.example.com/2026/11/talks"

    def test_ok_returns_the_extracted_body(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        origin, archive = wire({self.URL: (200, _ARTICLE_HTML, None)})
        out = forecaster._fetch_article_text(self.URL, _FALLBACK)
        expected = _expected_extract(_ARTICLE_HTML)
        assert out == expected
        assert "TABLECELLMARKER" not in out and "COMMENTMARKER" not in out
        assert len(origin.requests) == 1
        _assert_request(origin.requests[0], self.URL)
        # A short text is compared with the archive (retro#1135); a miss keeps it.
        assert len(archive.calls) == 1
        _assert_archive_call(archive.calls[0], self.URL)
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=ok url={self.URL} status=200 extracted_len={len(expected)}"
        ]

    def test_preview_gives_way_to_the_archived_body(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        live = len(_expected_extract(_ARTICLE_HTML))
        full = "a" * (2 * live)
        wire({self.URL: (200, _ARTICLE_HTML, None)}, _Archive(full))
        assert forecaster._fetch_article_text(self.URL, _FALLBACK) == full
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=preview url={self.URL} status=200 "
            f"extracted_len={live} archived_len={2 * live} using=archived"
        ]

    def test_any_2xx_is_accepted(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        wire({self.URL: (203, _ARTICLE_HTML, None)})
        out = forecaster._fetch_article_text(self.URL, _FALLBACK)
        assert out == _expected_extract(_ARTICLE_HTML)
        assert _fetch_lines(caplog)[0].startswith("event=article_fetch outcome=ok ")

    def test_redirect_is_followed(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        moved = "https://news.example.com/2026/11/talks-moved"
        origin, _ = wire({
            self.URL: (301, "", {"location": moved}),
            moved: (200, _ARTICLE_HTML, None),
        })
        out = forecaster._fetch_article_text(self.URL, _FALLBACK)
        assert out == _expected_extract(_ARTICLE_HTML)
        assert [str(r.url) for r in origin.requests] == [self.URL, moved]
        _assert_request(origin.requests[1], moved)
        assert _fetch_lines(caplog)[0] == (
            f"event=article_fetch outcome=ok url={self.URL} status=200 "
            f"extracted_len={len(_expected_extract(_ARTICLE_HTML))}"
        )

    def test_http_error_uses_a_richer_archive(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        archived = "The archived article body, comfortably richer than the snippet fallback."
        origin, archive = wire({self.URL: (403, "<html>Forbidden</html>", None)}, _Archive(archived))
        out = forecaster._fetch_article_text(self.URL, _FALLBACK)
        assert out == archived
        assert len(archive.calls) == 1
        _assert_archive_call(archive.calls[0], self.URL)
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=http_error url={self.URL} status=403 extracted_len=0 using=archived"
        ]

    def test_http_error_with_archive_miss_returns_fallback(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        _, archive = wire({self.URL: (404, "<html>Not found</html>", None)})
        out = forecaster._fetch_article_text(self.URL, _FALLBACK)
        assert out == _FALLBACK
        assert len(archive.calls) == 1
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=http_error url={self.URL} status=404 extracted_len=0 using=fallback"
        ]

    def test_archive_not_richer_than_fallback_is_ignored(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        wire({self.URL: (500, "", None)}, _Archive("hi"))
        assert forecaster._fetch_article_text(self.URL, _FALLBACK) == _FALLBACK
        assert _fetch_lines(caplog)[0].endswith("status=500 extracted_len=0 using=fallback")

    def test_trafilatura_empty(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        assert _expected_extract(_EMPTY_HTML) is None  # precondition
        _, archive = wire({self.URL: (200, _EMPTY_HTML, None)})
        assert forecaster._fetch_article_text(self.URL, _FALLBACK) == _FALLBACK
        assert len(archive.calls) == 1
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=trafilatura_empty url={self.URL} status=200 extracted_len=0 using=fallback"
        ]

    def test_paywall_stub(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        stub = _expected_extract(_PAYWALL_HTML)
        assert stub and len(stub) > len(_FALLBACK)  # beats the fallback on length alone
        _, archive = wire({self.URL: (200, _PAYWALL_HTML, None)})
        assert forecaster._fetch_article_text(self.URL, _FALLBACK) == _FALLBACK
        assert len(archive.calls) == 1
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=paywall_suspected url={self.URL} status=200 "
            f"extracted_len={len(stub)} using=fallback"
        ]

    def test_extracted_shorter_than_fallback(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        short = _expected_extract(_SHORT_HTML)
        rich_fallback = "A title with real detail — and a snippet that is longer than the body."
        assert short and len(short) <= len(rich_fallback)
        wire({self.URL: (200, _SHORT_HTML, None)})
        assert forecaster._fetch_article_text(self.URL, rich_fallback) == rich_fallback
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=extracted_too_short url={self.URL} status=200 "
            f"extracted_len={len(short)} using=fallback"
        ]

    def test_transport_error(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        _, archive = wire({self.URL: httpx.ConnectError("refused")})
        assert forecaster._fetch_article_text(self.URL, _FALLBACK) == _FALLBACK
        assert len(archive.calls) == 1
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=fetch_error url={self.URL} status=None extracted_len=0 using=fallback"
        ]

    def test_unsafe_url_never_reaches_origin_or_archive(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        url = "http://169.254.169.254/latest/meta-data/"
        origin, archive = wire({})
        assert forecaster._fetch_article_text(url, _FALLBACK) == _FALLBACK
        assert origin.requests == [] and archive.calls == []
        assert _fetch_lines(caplog) == [
            f"event=article_fetch outcome=blocked_unsafe_url url={url} status=None extracted_len=0 using=fallback"
        ]

    def test_redirect_into_private_space_is_blocked(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        origin, archive = wire({self.URL: (302, "", {"location": "http://127.0.0.1/admin"})})
        assert forecaster._fetch_article_text(self.URL, _FALLBACK) == _FALLBACK
        assert len(origin.requests) == 1 and archive.calls == []
        assert _fetch_lines(caplog)[0].startswith("event=article_fetch outcome=blocked_unsafe_url ")

    def test_try_archived_false_skips_the_archive(self, wire, caplog):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        _, archive = wire({self.URL: (403, "", None)}, _Archive("archived text that is long enough"))
        assert forecaster._fetch_article_text(self.URL, _FALLBACK, try_archived=False) == _FALLBACK
        assert archive.calls == []


# ── _process_article's fetch dispatch, through the same wire ──────────────────

_QUESTION = "Will a coalition government be sworn in by 2026-12-31?"
_SNIPPET = "A snippet comfortably over twenty chars."


def _sr(url: str) -> SearchResult:
    return SearchResult(title="Talks resume", url=url, snippet=_SNIPPET, source="", published_date="2026-11-20")


async def _process(monkeypatch, result: SearchResult):
    gk = AsyncMock(return_value=(GatekeeperOutput(is_prediction=True, reason="judged", relevance_score=0.8), {}))
    ex = AsyncMock(return_value=(
        SimpleNamespace(
            predictions=[PredictionExtraction(
                quote="q", claim="c", stance=0.6, certainty=0.8, specificity=1.0, settled=None,
            )],
            author_lean=None, author_lean_certainty=None, consensus_view=None,
            claim_actor=None, claim_predicate=None, claim_scope=None,
        ),
        {},
    ))
    monkeypatch.setattr(forecaster, "check_is_prediction", gk)
    monkeypatch.setattr(forecaster, "extract_predictions", ex)
    monkeypatch.setattr(tm_extractor, "enforce_deadline_arithmetic", lambda preds, dl, direction: preds)
    out = await forecaster._process_article(
        result, _QUESTION, max_article_chars=4000, timings=[], article_debugs=[],
    )
    return out, gk


class TestProcessArticleDispatchPinned:
    async def test_normal_domain_live_fetch(self, wire, monkeypatch):
        url = "https://news.example.com/2026/11/talks"
        origin, archive = wire({url: (200, _ARTICLE_HTML, None)})
        out, gk = await _process(monkeypatch, _sr(url))
        assert out is not None
        assert gk.await_args.kwargs["article_text"] == _expected_extract(_ARTICLE_HTML)
        assert len(origin.requests) == 1 and len(archive.calls) == 1
        _assert_request(origin.requests[0], url)

    async def test_live_failure_then_archive(self, wire, monkeypatch):
        url = "https://news.example.com/2026/11/talks"
        archived = "The archived article body, comfortably richer than the snippet fallback."
        origin, archive = wire({url: (403, "", None)}, _Archive(archived))
        _, gk = await _process(monkeypatch, _sr(url))
        assert gk.await_args.kwargs["article_text"] == archived
        assert len(origin.requests) == 1 and len(archive.calls) == 1

    async def test_degraded_domain_archive_hit_skips_origin(self, wire, monkeypatch):
        url = "https://www.lemonde.fr/international/2026/11/talks"
        archived = "The archived article body, comfortably richer than the snippet fallback."
        origin, archive = wire({}, _Archive(archived))
        _, gk = await _process(monkeypatch, _sr(url))
        assert gk.await_args.kwargs["article_text"] == archived
        assert origin.requests == []
        assert len(archive.calls) == 1
        _assert_archive_call(archive.calls[0], url)

    async def test_degraded_domain_archive_miss_fetches_live_once(self, wire, monkeypatch):
        url = "https://www.lemonde.fr/international/2026/11/talks"
        origin, archive = wire({url: (200, _ARTICLE_HTML, None)})
        _, gk = await _process(monkeypatch, _sr(url))
        assert gk.await_args.kwargs["article_text"] == _expected_extract(_ARTICLE_HTML)
        assert len(origin.requests) == 1
        assert len(archive.calls) == 1  # the pre-check only; the live leg does not look again

    async def test_tme_is_never_fetched(self, wire, monkeypatch):
        url = "https://t.me/somechannel/123"
        origin, archive = wire({})
        _, gk = await _process(monkeypatch, _sr(url))
        assert gk.await_args.kwargs["article_text"] == f"Talks resume — {_SNIPPET}"
        assert origin.requests == [] and archive.calls == []

    async def test_prefetched_text_is_never_fetched(self, wire, monkeypatch):
        url = "https://news.example.com/2026/11/talks"
        sr = _sr(url)
        sr._prefetched_text = "Caller-supplied body text, long enough to stand on its own."
        origin, archive = wire({})
        _, gk = await _process(monkeypatch, sr)
        assert gk.await_args.kwargs["article_text"] == sr._prefetched_text
        assert origin.requests == [] and archive.calls == []
