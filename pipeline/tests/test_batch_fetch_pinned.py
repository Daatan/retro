"""Pins the batch article fetch paths on the wire (retro#1119).

``tm.crawler._fetch_article``, ``tm.gnews_ingest.fetch_article_text`` (+ its
``_scrape_html``) and ``tm.web_search._fetch_snippet`` had no tests. These patch
below any name a refactor would move: DNS as ``tm.net_guard`` sees it, and the
client each path builds (an ``httpx.MockTransport`` behind it). Extraction runs the
real trafilatura on fixture HTML. Written against the code before those paths moved
their extraction call onto ``tm.article_fetch``, and passing there.
"""

import socket
from datetime import datetime

import httpx
import pytest
import trafilatura

from tm import crawler, gnews_ingest, web_search
from tm.article_text import BROWSER_HEADERS

_BODY = (
    "Coalition talks resumed on Sunday after the president assigned the mandate to form the "
    "next government. Negotiators from the three largest parties met for six hours and agreed "
    "on a framework covering the budget, the draft law and the rotation of the premiership. "
)
_ARTICLE_HTML = (
    "<html><head><title>Talks resume</title><meta name='author' content='Dana Levi'></head>"
    "<body><article><h1>Talks resume</h1>"
    + "".join(f"<p>{_BODY} Paragraph {i}.</p>" for i in range(6))
    + "<table><tr><td>TABLECELLMARKER seats 61</td></tr></table>"
    "</article><div class='comments' id='comments'><p>COMMENTMARKER first!</p></div></body></html>"
)
# For the BeautifulSoup-fallback tests trafilatura is made to find nothing (see
# ``_no_trafilatura``): trafilatura's own fallbacks extract almost any real page.
_DIV_SOUP_HTML = (
    "<html><head><title>Soup page</title></head><body><nav>Home | World | Sport</nav>"
    "<div class='story-text'>" + "Short line about the talks. " * 30 + "</div></body></html>"
)
_SHORT_HTML = "<html><body><article><p>Short clip.</p></article></body></html>"
_TM_UA = "Mozilla/5.0 (compatible; TruthMachine/1.0)"


def _extract(html: str):
    return trafilatura.extract(html, include_comments=False, include_tables=False)


def _no_trafilatura(monkeypatch):
    """trafilatura.extract finds nothing. Patched on the module object, so it holds
    whichever module calls it."""
    monkeypatch.setattr(trafilatura, "extract", lambda *a, **k: None)


def _fake_getaddrinfo(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


class _Origin:
    def __init__(self, routes: dict):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get(str(request.url), (404, "", None))
        if isinstance(route, Exception):
            raise route
        status, body, headers = route
        return httpx.Response(status, text=body, headers=headers or {"content-type": "text/html; charset=utf-8"})


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    import tm.net_guard as net_guard

    monkeypatch.setattr(net_guard.socket, "getaddrinfo", _fake_getaddrinfo)


# ── tm.crawler._fetch_article ─────────────────────────────────────────────────

class TestCrawlerFetchArticlePinned:
    URL = "https://www.jpost.com/israel-news/article-1"
    PUB = datetime(2024, 3, 15)

    def _run(self, routes):
        origin = _Origin(routes)
        with httpx.Client(transport=httpx.MockTransport(origin.handler), headers=BROWSER_HEADERS) as client:
            out = crawler._fetch_article(self.URL, self.PUB, client)
        return out, origin

    def test_article(self):
        out, origin = self._run({self.URL: (200, _ARTICLE_HTML, None)})
        meta = trafilatura.extract_metadata(_ARTICLE_HTML)
        assert out == {
            "headline": meta.title,
            "text": _extract(_ARTICLE_HTML),
            "published_at": "2024-03-15",
            "author": meta.author or "Unknown",
            "url": self.URL,
        }
        assert "TABLECELLMARKER" not in out["text"]
        req = origin.requests[0]
        assert req.headers["user-agent"] == BROWSER_HEADERS["User-Agent"]
        assert req.headers["accept-language"] == BROWSER_HEADERS["Accept-Language"]
        assert req.extensions["timeout"] == {"connect": 20, "read": 20, "write": 20, "pool": 20}

    def test_soup_fallback_when_trafilatura_finds_nothing(self, monkeypatch):
        _no_trafilatura(monkeypatch)
        out, _ = self._run({self.URL: (200, _DIV_SOUP_HTML, None)})
        assert out == {
            "headline": "Soup page",
            "text": ("Short line about the talks. " * 30).strip(),
            "published_at": "2024-03-15",
            "author": "Unknown",
            "url": self.URL,
        }

    def test_too_short_is_none(self):
        out, _ = self._run({self.URL: (200, _SHORT_HTML, None)})
        assert out is None

    @pytest.mark.parametrize("status", [301, 403, 404, 500])
    def test_non_200_is_none(self, status):
        headers = {"location": "http://127.0.0.1/x"} if status == 301 else None
        out, _ = self._run({self.URL: (status, _ARTICLE_HTML, headers)})
        assert out is None


# ── tm.gnews_ingest.fetch_article_text / _scrape_html ─────────────────────────

class TestGnewsFetchArticleTextPinned:
    URL = "https://www.timesofisrael.com/talks-resume/"
    WB = f"https://web.archive.org/web/{URL}"

    def _install(self, monkeypatch, routes):
        origin = _Origin(routes)
        transport = httpx.MockTransport(origin.handler)
        monkeypatch.setattr(
            gnews_ingest, "GuardedAsyncClient", lambda **kw: httpx.AsyncClient(transport=transport, **kw)
        )
        return origin

    async def test_scrape_html_is_trafilatura(self):
        assert await gnews_ingest._scrape_html(_ARTICLE_HTML) == _extract(_ARTICLE_HTML)

    async def test_scrape_html_soup_fallback(self, monkeypatch):
        _no_trafilatura(monkeypatch)
        assert await gnews_ingest._scrape_html(_DIV_SOUP_HTML) == ("Short line about the talks. " * 30).strip()

    async def test_scrape_html_keeps_soup_when_trafilatura_is_300_or_less(self, monkeypatch):
        monkeypatch.setattr(trafilatura, "extract", lambda *a, **k: "t" * 300)
        assert await gnews_ingest._scrape_html(_DIV_SOUP_HTML) == ("Short line about the talks. " * 30).strip()
        monkeypatch.setattr(trafilatura, "extract", lambda *a, **k: "t" * 301)
        assert await gnews_ingest._scrape_html(_DIV_SOUP_HTML) == "t" * 301

    async def test_long_article_no_wayback(self, monkeypatch):
        origin = self._install(monkeypatch, {self.URL: (200, _ARTICLE_HTML, None)})
        out = await gnews_ingest.fetch_article_text(self.URL)
        assert out == _extract(_ARTICLE_HTML)
        assert [str(r.url) for r in origin.requests] == [self.URL]
        req = origin.requests[0]
        assert req.headers["user-agent"] == BROWSER_HEADERS["User-Agent"]
        assert req.extensions["timeout"] == {"connect": 25, "read": 25, "write": 25, "pool": 25}

    async def test_short_article_tries_wayback_and_keeps_the_longer(self, monkeypatch):
        origin = self._install(monkeypatch, {
            self.URL: (200, _SHORT_HTML, None),
            self.WB: (200, _ARTICLE_HTML, None),
        })
        out = await gnews_ingest.fetch_article_text(self.URL)
        assert out == _extract(_ARTICLE_HTML)
        assert [str(r.url) for r in origin.requests] == [self.URL, self.WB]
        assert origin.requests[1].extensions["timeout"] == {"connect": 20, "read": 20, "write": 20, "pool": 20}

    async def test_short_article_wayback_miss_keeps_the_short_text(self, monkeypatch):
        self._install(monkeypatch, {self.URL: (200, _SHORT_HTML, None), self.WB: (404, "", None)})
        out = await gnews_ingest.fetch_article_text(self.URL)
        assert out == await gnews_ingest._scrape_html(_SHORT_HTML)

    @pytest.mark.parametrize("status", [401, 403, 429])
    async def test_blocked_status_goes_to_wayback(self, monkeypatch, status):
        self._install(monkeypatch, {self.URL: (status, "", None), self.WB: (200, _ARTICLE_HTML, None)})
        assert await gnews_ingest.fetch_article_text(self.URL) == _extract(_ARTICLE_HTML)

    async def test_wayback_stub_page_is_empty(self, monkeypatch):
        stub = (
            "<html><body><article><p>Bloomberg Mercury — " + "the latest audio from our newsroom. " * 20
            + "</p></article></body></html>"
        )
        self._install(monkeypatch, {self.URL: (403, "", None), self.WB: (200, stub, None)})
        assert await gnews_ingest.fetch_article_text(self.URL) == ""

    @pytest.mark.parametrize("status", [404, 500])
    async def test_other_status_is_empty(self, monkeypatch, status):
        origin = self._install(monkeypatch, {self.URL: (status, _ARTICLE_HTML, None)})
        assert await gnews_ingest.fetch_article_text(self.URL) == ""
        assert len(origin.requests) == 1

    async def test_transport_error_is_empty(self, monkeypatch):
        self._install(monkeypatch, {self.URL: httpx.ConnectError("refused")})
        assert await gnews_ingest.fetch_article_text(self.URL) == ""


# ── tm.web_search._fetch_snippet ──────────────────────────────────────────────

class TestFetchSnippetPinned:
    URL = "https://www.gdelt-source.example/2026/11/talks"

    def _install(self, monkeypatch, routes):
        import tm.net_guard as net_guard

        origin = _Origin(routes)
        transport = httpx.MockTransport(origin.handler)
        monkeypatch.setattr(net_guard, "GuardedClient", lambda **kw: httpx.Client(transport=transport, **kw))
        return origin

    def test_first_600_chars_of_the_extract(self, monkeypatch):
        origin = self._install(monkeypatch, {self.URL: (200, _ARTICLE_HTML, None)})
        out = web_search._fetch_snippet(self.URL)
        assert out == _extract(_ARTICLE_HTML)[:600].strip()
        req = origin.requests[0]
        assert req.headers["user-agent"] == _TM_UA
        assert set(req.headers.keys()) == {"host", "accept", "accept-encoding", "connection", "user-agent"}
        assert req.extensions["timeout"] == {"connect": 3.0, "read": 7.0, "write": 3.0, "pool": 3.0}

    def test_non_html_content_type_is_empty(self, monkeypatch):
        self._install(monkeypatch, {self.URL: (200, _ARTICLE_HTML, {"content-type": "application/pdf"})})
        assert web_search._fetch_snippet(self.URL) == ""

    @pytest.mark.parametrize("status", [203, 403, 500])
    def test_non_200_is_empty(self, monkeypatch, status):
        self._install(monkeypatch, {self.URL: (status, _ARTICLE_HTML, None)})
        assert web_search._fetch_snippet(self.URL) == ""

    def test_soup_fallback_when_trafilatura_finds_nothing(self, monkeypatch):
        _no_trafilatura(monkeypatch)
        self._install(monkeypatch, {self.URL: (200, _DIV_SOUP_HTML, None)})
        out = web_search._fetch_snippet(self.URL)
        assert out == ("Short line about the talks. " * 30)[:600].strip()

    def test_transport_error_is_empty(self, monkeypatch):
        self._install(monkeypatch, {self.URL: httpx.ConnectError("refused")})
        assert web_search._fetch_snippet(self.URL) == ""
