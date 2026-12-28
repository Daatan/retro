"""SerpAPI date against the page's own date (retro#1310). Invented pages, no network."""

import importlib.util
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

import tm.article_fetch as af
import tm.web_search as ws

_SPEC = importlib.util.spec_from_file_location(
    "measure_page_dates", Path(__file__).parents[1] / "scripts" / "measure_page_dates.py"
)
assert _SPEC and _SPEC.loader
script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(script)

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
BASE = "https://news.example/story/"


def _page(day: str | None) -> str:
    meta = f'<meta property="article:published_time" content="{day}T09:00:00Z"/>' if day else ""
    return f"<html><head>{meta}</head><body><p>An invented story.</p></body></html>"


def _serve(monkeypatch, pages: dict) -> None:
    """``pages``: slug -> HTML, a status code, or an exception."""
    def fake(url, *, timeout, client=None):
        answer = pages[url.removeprefix(BASE)]
        if isinstance(answer, Exception):
            raise answer
        status, body = (answer, "") if isinstance(answer, int) else (200, answer)
        return httpx.Response(status, text=body, headers={"content-type": "text/html"},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(af, "fetch_article_page", fake)


@pytest.mark.parametrize("html, expected", [
    (_page("2026-12-08"), "2026-12-08"),
    ('<html><head><script type="application/ld+json">{"@type":"NewsArticle",'
     '"datePublished":"2026-12-08","dateModified":"2026-12-27"}</script></head><body/></html>',
     "2026-12-08"),
    # Not stated by the markup, so never guessed from the text.
    ("<html><body><p>The vote on December 8, 2026 failed.</p></body></html>", None),
    ("<html><body><p>Hello</p><footer>© 2026 Example</footer></body></html>", None),
    (_page("2027-03-01"), None),  # future
])
def test_extract_page_date(html, expected):
    assert af.extract_page_date(html, BASE + "x", now=NOW) == expected


def test_fetch_page_date_statuses(monkeypatch):
    _serve(monkeypatch, {"ok": _page("2026-12-08"), "none": _page(None), "403": 403,
                         "500": 500, "slow": httpx.ReadTimeout("slow")})
    got = {k: af.fetch_page_date(BASE + k, timeout=1, now=NOW)
           for k in ("ok", "none", "403", "500", "slow")}
    assert got == {
        "ok": af.PageDate("dated", "2026-12-08"), "none": af.PageDate("no_date"),
        "403": af.PageDate("refused"), "500": af.PageDate("failed"),
        "slow": af.PageDate("failed"),
    }


def test_fetch_page_date_ignores_a_redirect_to_the_front_page(monkeypatch):
    monkeypatch.setattr(af, "fetch_article_page", lambda url, **kw: httpx.Response(
        200, text=_page("2026-12-27"), headers={"content-type": "text/html"},
        request=httpx.Request("GET", "https://news.example/")))
    assert af.fetch_page_date(BASE + "gone", timeout=1, now=NOW) == af.PageDate("failed")


# ── the SerpAPI leg ────────────────────────────────────────────────────────────

_ITEMS = [
    {"link": BASE + "old", "title": "old", "date": "Dec 27, 2026"},
    {"link": BASE + "403", "title": "refused", "date": "Dec 27, 2026"},
    {"link": BASE + "none", "title": "undated", "date": "Dec 27, 2026"},
    {"link": BASE + "vague", "title": "vague", "date": "3 mins ago"},
]


def _search(monkeypatch, enabled: bool):
    monkeypatch.setattr(ws, "SERPAPI_API_KEY", "fake")
    monkeypatch.setattr(ws, "_SERPAPI_PAGE_DATE_ENABLED", enabled)
    response = MagicMock(status_code=200)
    response.json.return_value = {"news_results": _ITEMS}
    monkeypatch.setattr(ws.httpx, "get", lambda *a, **kw: response)
    return ws._search_serpapi_news("q", 10, date_from=datetime(2026, 12, 26))


def test_setting_is_off_by_default():
    assert ws._SERPAPI_PAGE_DATE_ENABLED is False


def test_off_fetches_no_page_and_keeps_every_provider_date(monkeypatch):
    fetch = MagicMock(side_effect=AssertionError("page fetched with the setting off"))
    monkeypatch.setattr(ws, "fetch_page_date", fetch)
    monkeypatch.setattr(af, "fetch_article_page", fetch)
    got = _search(monkeypatch, enabled=False)
    assert [(r.title, r.published_date) for r in got] == [
        ("old", "Dec 27, 2026"), ("refused", "Dec 27, 2026"),
        ("undated", "Dec 27, 2026"), ("vague", "3 mins ago"),
    ]
    fetch.assert_not_called()


def test_on_page_date_replaces_provider_date_and_applies_to_the_window(monkeypatch):
    _serve(monkeypatch, {"old": _page("2026-12-08"), "403": 403, "none": _page(None)})
    got = _search(monkeypatch, enabled=True)
    # "old" now falls before date_from; a page that cannot say leaves SerpAPI's date.
    assert [(r.title, r.published_date) for r in got] == [
        ("refused", "Dec 27, 2026"), ("undated", "Dec 27, 2026"), ("vague", "3 mins ago"),
    ]


def test_on_keeps_provider_date_for_a_page_over_budget(monkeypatch):
    release = threading.Event()

    def stuck(url, **kw):
        release.wait(5)
        return af.PageDate("dated", "2026-12-08")

    monkeypatch.setattr(ws, "fetch_page_date", stuck)
    monkeypatch.setattr(ws, "_PAGE_DATE_BUDGET_S", 0.05)
    try:
        got = ws._apply_page_dates([ws.SearchResult("t", BASE + "s", "", published_date="2026-12-27")])
    finally:
        release.set()
    assert got[0].published_date == "2026-12-27"


# ── the measuring script ───────────────────────────────────────────────────────

def test_script_counts_and_report(monkeypatch, tmp_path, capsys):
    _serve(monkeypatch, {"a": _page("2026-12-08"), "b": _page("2026-12-25"),
                         "c": _page("2026-12-27"), "403": 403, "none": _page(None)})
    csv_file = tmp_path / "rows.csv"
    csv_file.write_text(
        "url,published_date,provider\n"
        f"{BASE}a,2026-12-27,serpapi\n"
        f"{BASE}b,2026-12-23T10:00:00Z,serpapi\n"
        f"{BASE}c,2026-12-27,serpapi\n"
        f"{BASE}403,2026-12-27,serpapi\n"
        f"{BASE}none,2026-12-27,serpapi\n"
        f"{BASE}a,yesterday,serpapi\n"
        "not-a-url,2026-12-27,serpapi\n"
        f"{BASE}a,2026-12-27,brave\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    script.main([str(csv_file), "--provider", "serpapi", "--delay", "0"])
    out = capsys.readouterr().out
    for line in ("rows read: 7", "checked (page states a date): 3", "page refused: 1",
                 "page states no date: 1", "unreadable stored date: 1", "bad URL: 1",
                 "more than 1 day(s): 2 (66.7%) = 1 / 1", "more than 3 day(s): 1 (33.3%) = 1 / 0",
                 "more than 7 day(s): 1 (33.3%) = 1 / 0",
                 f"+19  2026-12-27  2026-12-08  serpapi  {BASE}a"):
        assert line in out
    assert [p.name for p in tmp_path.iterdir()] == ["rows.csv"]


def test_script_limit_and_delay(monkeypatch):
    _serve(monkeypatch, {"a": _page("2026-12-08"), "b": _page("2026-12-08")})
    rows = [{"url": BASE + s, "published_date": "2026-12-08", "provider": "serpapi"}
            for s in ("a", "b", "a", "c")]
    pauses: list[float] = []
    result = script.measure(rows, limit=2, timeout=1, delay=3, sleep=pauses.append)
    assert result["counts"] == {"checked": 3, "over_limit": 1}
    assert pauses == [3]
