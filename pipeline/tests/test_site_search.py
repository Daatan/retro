"""`tm.site_search`: URL selection per site, date parsing, and what one cell saves (retro#1220)."""

import json
from datetime import datetime

import pytest
from bs4 import BeautifulSoup

from tm import site_search

START, END = datetime(2025, 5, 18), datetime(2025, 6, 1)
EVENT = {"id": "E1", "outcome_date": "2025-06-01", "search_keywords": ["ceasefire"]}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(site_search.asyncio, "sleep", no_sleep)


def _serve(monkeypatch, html):
    """Answer every fetch with `html`; returns the requested urls."""
    seen = []

    async def fake_get(url, timeout=20):
        seen.append(url)
        return BeautifulSoup(html, "html.parser") if html is not None else None

    monkeypatch.setattr(site_search, "_get", fake_get)
    return seen


class TestSearchFunctions:
    @pytest.mark.parametrize(
        ("source", "html", "expected"),
        [
            (
                "toi",
                '<h2 class="post-title"><a href="https://www.timesofisrael.com/2025/05/20/a/">a</a>'
                '<a href="https://www.timesofisrael.com/topic/x">x</a>'
                '<a href="https://other.test/2025/05/20/b">b</a></h2>',
                ["https://www.timesofisrael.com/2025/05/20/a/"],
            ),
            (
                "jpost",
                '<h2><a href="https://www.jpost.com/israel-news/article-1">1</a>'
                '<a href="/relative/article-2">2</a><a href="https://other.test/x">x</a></h2>',
                ["https://www.jpost.com/israel-news/article-1"],
            ),
            (
                "haaretz",
                '<a href="https://www.haaretz.com/israel-news/2025-05-20/ty-article/a">a</a>'
                '<a href="https://www.haaretz.com/news/">section</a>'
                '<a href="https://www.haaretz.com/life/2025-05-20/a-long-enough-slug">life</a>',
                ["https://www.haaretz.com/israel-news/2025-05-20/ty-article/a"],
            ),
            (
                "reuters",
                '<a href="/world/middle-east/talks-resume-2025-05-20/">a</a>'
                '<a href="/world/middle-east/section-page/">section</a>',
                ["https://www.reuters.com/world/middle-east/talks-resume-2025-05-20/"],
            ),
            (
                "globes",
                '<a href="https://en.globes.co.il/en/article-talks-1001">a</a>'
                '<a href="https://other.test/article-1">x</a>',
                ["https://en.globes.co.il/en/article-talks-1001"],
            ),
        ],
    )
    async def test_keeps_only_that_sites_articles(self, monkeypatch, source, html, expected):
        _serve(monkeypatch, html)
        search, _domain = site_search.SEARCH_FNS[source]
        assert await search(["talks"], START, END) == expected

    @pytest.mark.parametrize("source", list(site_search.SEARCH_FNS))
    async def test_a_failed_fetch_is_no_results(self, monkeypatch, source):
        _serve(monkeypatch, None)
        search, _domain = site_search.SEARCH_FNS[source]
        assert await search(["talks"], START, END) == []

    async def test_duplicates_are_dropped_and_the_list_stops_at_eight(self, monkeypatch):
        links = "".join(
            f'<h2><a href="https://www.jpost.com/a/article-{i}">x</a></h2>' * 2 for i in range(12)
        )
        _serve(monkeypatch, links)
        urls = await site_search.search_jpost(["talks"], START, END)
        assert urls == [f"https://www.jpost.com/a/article-{i}" for i in range(8)]

    async def test_the_query_is_the_ascii_keywords_unquoted(self, monkeypatch):
        seen = _serve(monkeypatch, "")
        await site_search.search_jpost(['"hostage deal"', "עסקה", "Gaza"], START, END)
        assert seen == ["https://www.jpost.com/?s=hostage+deal+Gaza"]


class TestDates:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://x.test/2025/05/20/slug", "2025-05-20"),
            ("https://x.test/israel-news/2025-05-20/slug", "2025-05-20"),
            ("https://x.test/article-855123", "fallback"),
        ],
    )
    def test_date_from_url(self, url, expected):
        assert site_search._parse_date_from_url(url, "fallback") == expected


def _cell(monkeypatch, urls, text="t" * 300):
    """`toi` finds `urls`; every article body is `text` (a dict sets it per url)."""
    windows = []

    async def fake_search(_keywords, start, end):
        windows.append((start, end))
        return urls

    async def fake_text(url):
        return text[url] if isinstance(text, dict) else text

    monkeypatch.setitem(site_search.SEARCH_FNS, "toi", (fake_search, "timesofisrael.com"))
    monkeypatch.setattr(site_search, "fetch_article_text", fake_text)
    return windows


def _saved(tmp_path):
    return [json.loads(p.read_text()) for p in sorted((tmp_path / "toi" / "E1").glob("*.json"))]


class TestIngestCell:
    async def test_saves_the_article_with_its_date_and_headline(self, monkeypatch, tmp_path):
        url = "https://www.timesofisrael.com/2025/05/20/talks-resume-in-doha/"
        windows = _cell(monkeypatch, [url])
        assert await site_search.ingest_cell(EVENT, "toi", tmp_path) == 1
        assert windows == [(START, END)]  # 14 days is this module's default window
        (art,) = _saved(tmp_path)
        assert art["headline"] == "talks resume in doha"  # the trailing slash used to empty it
        assert (art["published_at"], art["estimated_date"]) == ("2025-05-20", False)

    async def test_an_undated_url_is_marked_as_a_guess(self, monkeypatch, tmp_path):
        """The guess is the window start; `estimated_date` is the only sign that it is one."""
        _cell(monkeypatch, ["https://www.timesofisrael.com/talks-resume"])
        await site_search.ingest_cell(EVENT, "toi", tmp_path)
        (art,) = _saved(tmp_path)
        assert (art["published_at"], art["estimated_date"]) == ("2025-05-18", True)

    async def test_short_bodies_are_skipped_and_five_urls_is_the_limit(self, monkeypatch, tmp_path):
        urls = [f"https://www.timesofisrael.com/2025/05/20/a{i}" for i in range(7)]
        _cell(monkeypatch, urls, {u: "t" * (249 if i == 1 else 250) for i, u in enumerate(urls)})
        assert await site_search.ingest_cell(EVENT, "toi", tmp_path) == 4
        assert [a["url"] for a in _saved(tmp_path)] == [urls[i] for i in (0, 2, 3, 4)]

    async def test_a_filled_cell_is_not_searched_again_unless_forced(self, monkeypatch, tmp_path):
        windows = _cell(monkeypatch, ["https://www.timesofisrael.com/2025/05/20/a"])
        await site_search.ingest_cell(EVENT, "toi", tmp_path)
        assert await site_search.ingest_cell(EVENT, "toi", tmp_path) == 1
        assert len(windows) == 1
        await site_search.ingest_cell(EVENT, "toi", tmp_path, force=True)
        assert len(windows) == 2

    async def test_nothing_found_or_an_unknown_source_saves_nothing(self, monkeypatch, tmp_path):
        _cell(monkeypatch, [])
        assert await site_search.ingest_cell(EVENT, "toi", tmp_path) == 0
        assert await site_search.ingest_cell(EVENT, "nope", tmp_path) == 0
        assert not list(tmp_path.rglob("*.json"))
