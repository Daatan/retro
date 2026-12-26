"""The sitemap crawler (retro#1220). No network: ``safe_get`` is replaced."""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from tm import crawler

_SM = "http://www.sitemaps.org/schemas/sitemap/0.9"
_NEWS = "http://www.google.com/schemas/sitemap-news/0.9"
FROM, TO = datetime(2026, 5, 1), datetime(2026, 5, 15)


def urlset(*entries: str) -> str:
    return f'<urlset xmlns="{_SM}" xmlns:news="{_NEWS}">{"".join(entries)}</urlset>'


def entry(loc: str, lastmod: str = "", published: str = "") -> str:
    parts = f"<loc>{loc}</loc>"
    if lastmod:
        parts += f"<lastmod>{lastmod}</lastmod>"
    if published:
        parts += f"<news:news><news:publication_date>{published}</news:publication_date></news:news>"
    return f"<url>{parts}</url>"


@pytest.fixture
def web(monkeypatch):
    """``web[url] = body`` is served with 200; anything else is a 404."""
    pages: dict[str, str] = {}

    def get(url, **kwargs):
        return SimpleNamespace(status_code=200 if url in pages else 404, text=pages.get(url, ""))

    monkeypatch.setattr(crawler, "safe_get", get)
    monkeypatch.setattr(crawler.time, "sleep", lambda s: None)
    return pages


@pytest.mark.parametrize("url", [
    "https://www.example.com/news", "http://example.com", "https://example.com/a/b",
])
def test_the_domain_drops_scheme_www_and_path(url):
    assert crawler._source_domain({"url": url}) == "example.com"


@pytest.mark.parametrize("text,expected", [
    ("2026-05-03", datetime(2026, 5, 3)),
    ("2026-05-03T10:20:30+03:00", datetime(2026, 5, 3, 10, 20, 30)),
    ("yesterday", None), ("", None),
])
def test_sitemap_dates(text, expected):
    assert crawler._parse_date_str(text) == expected


@pytest.mark.xfail(strict=True, raises=TypeError, reason=(
    "a time without seconds keeps its zone, and the window's bounds have none"))
@pytest.mark.parametrize("lastmod", ["2026-05-03T10:20Z", "2026-05-03T10:20+03:00"])
def test_a_time_without_seconds_is_still_in_the_window(web, lastmod):
    web["s"] = urlset(entry("in", lastmod=lastmod))
    assert [u for u, _ in crawler._parse_sitemap("s", FROM, TO, None)] == ["in"]


def test_sitemaps_come_from_robots_txt_or_the_usual_paths(web):
    assert crawler._find_sitemaps("example.com", None)[0] == "https://example.com/sitemap.xml"
    web["https://example.com/robots.txt"] = (
        "User-agent: *\nSitemap: https://example.com/a.xml\nsitemap: https://example.com/a.xml\n")
    assert crawler._find_sitemaps("example.com", None) == ["https://example.com/a.xml"]


def test_only_dated_urls_inside_the_window_are_kept(web):
    web["s"] = urlset(
        entry("in", lastmod="2026-05-03"),
        entry("news-date-wins", lastmod="2026-05-03", published="2026-04-01"),
        entry("before", lastmod="2026-04-30"),
        entry("after", lastmod="2026-05-16"),
        entry("undated"),
    )
    assert [u for u, _ in crawler._parse_sitemap("s", FROM, TO, None)] == ["in"]


def test_an_index_is_followed_once_and_old_sub_sitemaps_are_skipped(web):
    web["index"] = (
        f'<sitemapindex xmlns="{_SM}">'
        "<sitemap><loc>old</loc><lastmod>2026-01-01</lastmod></sitemap>"
        "<sitemap><loc>new</loc><lastmod>2026-05-10</lastmod></sitemap>"
        "<sitemap><loc>nested</loc></sitemap></sitemapindex>")
    web["old"] = urlset(entry("never", lastmod="2026-05-03"))
    web["new"] = urlset(entry("found", lastmod="2026-05-03"))
    web["nested"] = f'<sitemapindex xmlns="{_SM}"><sitemap><loc>new</loc></sitemap></sitemapindex>'
    found = [u for u, _ in crawler._parse_sitemap("index", FROM, TO, None)]
    assert found == ["found"]  # not a second time: an index inside an index is not followed


@pytest.mark.parametrize("body", ["not xml", "<rss/>"])
def test_a_sitemap_that_is_not_one_gives_nothing(web, body):
    web["s"] = body
    assert crawler._parse_sitemap("s", FROM, TO, None) == []
    assert crawler._parse_sitemap("missing", FROM, TO, None) == []


def page(words: str) -> str:
    return (f"<html><head><title>A headline</title></head><body><article><p>{words}</p>"
            "</article></body></html>")


LONG = "The invented council of Sella voted on the invented ferry budget today. " * 20


def test_a_stub_or_a_missing_page_is_not_an_article(web):
    web["stub"] = page("Subscribe to read.")
    assert crawler._fetch_article("stub", FROM, None) is None
    assert crawler._fetch_article("missing", FROM, None) is None


def test_an_article_carries_the_sitemap_date(web):
    web["a"] = page(LONG)
    art = crawler._fetch_article("a", datetime(2026, 5, 3, 9), None)
    assert (art["published_at"], art["url"], art["headline"]) == ("2026-05-03", "a", "A headline")
    assert "ferry budget" in art["text"]


def cell(web, tmp_path, urls):
    web["https://example.com/sitemap.xml"] = urlset(
        *(entry(u, lastmod="2026-05-03") for u in urls))
    spider = crawler.SitemapCrawler(tmp_path, rate_limit_s=0)
    event = {"id": "E1", "outcome_date": "2026-05-15", "predictive_window_days": 14}
    source = {"id": "src", "url": "https://www.example.com"}
    return spider, event, source


def test_a_cell_keeps_one_copy_of_each_text_from_its_own_domain(web, tmp_path):
    urls = ["https://example.com/a", "https://example.com/copy", "https://other.org/x"]
    for url in urls:
        web[url] = page(LONG)
    spider, event, source = cell(web, tmp_path, urls)
    assert spider.crawl_cell(event, source) == 1
    saved = list((tmp_path / "raw_ingest" / "src" / "E1").iterdir())
    assert len(saved) == 1
    # A filled cell is left alone unless forced.
    assert spider.crawl_cell(event, source) == 0


def test_a_cell_stops_at_its_article_limit(web, tmp_path, monkeypatch):
    monkeypatch.setattr(crawler, "_MAX_ARTICLES_PER_CELL", 2)
    urls = [f"https://example.com/{i}" for i in range(4)]
    for i, url in enumerate(urls):
        web[url] = page(f"Story {i}. {LONG}")
    spider, event, source = cell(web, tmp_path, urls)
    assert spider.crawl_cell(event, source) == 2


def test_an_event_is_crawled_for_the_sources_that_exist(tmp_path, monkeypatch):
    (tmp_path / "events").mkdir()
    (tmp_path / "sources").mkdir()
    (tmp_path / "events" / "E1.json").write_text(json.dumps({"id": "E1"}))
    (tmp_path / "sources" / "src.json").write_text(json.dumps({"id": "src"}))
    spider = crawler.SitemapCrawler(tmp_path)
    monkeypatch.setattr(spider, "crawl_cell", lambda event, source, force=False: 3)
    assert spider.crawl_event("E1", source_ids=["src", "absent"]) == {"src": 3}
    assert spider.crawl_event("E2") == {}
