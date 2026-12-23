"""tm.article_fetch — the shared article fetch/extract policy (retro#1119)."""

import unicodedata
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import trafilatura

from tm import article_fetch as af


# ── fetch / extract / paywall ─────────────────────────────────────────────────

def test_fetch_article_page_uses_safe_get_with_the_truthmachine_ua():
    resp = MagicMock()
    with patch("tm.article_fetch.safe_get", return_value=resp) as sg:
        assert af.fetch_article_page("https://news.example.com/a", timeout=6.0) is resp
    sg.assert_called_once_with(
        "https://news.example.com/a",
        client=None,
        timeout=6.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TruthMachine/1.0)"},
    )


def test_extract_article_text_drops_tables_and_comments():
    html = (
        "<html><body><article>"
        + "<p>Coalition talks resumed on Sunday after the mandate was assigned.</p>" * 8
        + "<table><tr><td>TABLECELLMARKER</td></tr></table></article>"
        "<div id='comments' class='comments'><p>COMMENTMARKER first!</p></div></body></html>"
    )
    out = af.extract_article_text(html)
    assert out and "Coalition talks resumed" in out
    assert "TABLECELLMARKER" not in out and "COMMENTMARKER" not in out
    assert out == trafilatura.extract(html, include_comments=False, include_tables=False)


def test_extract_article_text_none_on_empty_page():
    assert af.extract_article_text("<html><body></body></html>") is None


class TestPaywallStub:
    def test_short_cta_is_a_stub(self):
        assert af.is_paywall_stub("Subscribe to read the full article for $4.99/month.")
        assert af.is_paywall_stub("BECOME A SUBSCRIBER to keep reading")

    def test_long_body_quoting_a_marker_is_not(self):
        body = "The paper urged readers to subscribe to read more. " + "Real reporting. " * 40
        assert len(body) >= af.MIN_ARTICLE_CHARS
        assert af.looks_like_paywall(body)
        assert not af.is_paywall_stub(body)

    def test_short_body_without_a_marker_is_not(self):
        assert not af.is_paywall_stub("A short brief about the coalition talks.")

    def test_window_edge(self):
        cta = "Sign in to continue. "
        at_limit = cta + "x" * (af.MIN_ARTICLE_CHARS - len(cta))
        assert len(at_limit) == af.MIN_ARTICLE_CHARS
        assert not af.is_paywall_stub(at_limit)
        assert af.is_paywall_stub(at_limit[:-1])


class TestEndsInPaywallCta:
    LEAD = "Le gouvernement a annoncé jeudi un accord avec les syndicats. "

    def test_a_teaser_of_any_length(self):
        for n in (1, 20, 60):
            assert af.ends_in_paywall_cta(self.LEAD * n + "Il vous reste 70 % de cet article à lire. "
                                          "La suite est réservée aux abonnés.\n")
        assert af.ends_in_paywall_cta("A short post. Subscribe for free to continue reading")

    def test_decomposed_accents_match(self):
        assert af.ends_in_paywall_cta(unicodedata.normalize("NFD", "La suite est réservée aux abonnés."))

    def test_the_notice_far_above_the_end_is_not_a_teaser(self):
        assert not af.ends_in_paywall_cta("La suite est réservée aux abonnés. " + self.LEAD * 10)

    def test_a_subscription_promo_under_a_full_article_is_not(self):
        assert not af.ends_in_paywall_cta(self.LEAD * 20 + "Become a subscriber. Create a free account.")

    def test_empty(self):
        assert not af.ends_in_paywall_cta("")


# ── page date bound — news-indexer#533 ────────────────────────────────────────

# Shape of an Arutz Sheva flash (news-indexer#533's fixture): JSON-LD dated in Israel
# local time, no other date. Posted 2026-11-06 00:07 local, crawled 2026-11-05 22:50 UTC.
_UTC_PLUS_PAGE = """<html><head>
<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-11-06T00:07:16",
"dateModified":"2026-11-06T00:07:16","headline":"67 MKs back Eisenkot"}</script></head>
<body><article><h1>67 MKs back Eisenkot</h1><p>President Herzog will assign the mandate to form
the next government on Sunday, after parties representing 67 lawmakers recommended Gadi Eisenkot
and 46 recommended Benjamin Netanyahu. Published November 2026.</p></article></body></html>"""
_CRAWLED = datetime(2026, 11, 5, 22, 50, tzinfo=timezone.utc)


def test_page_date_params_caps_one_day_past_utc_today():
    params = af.page_date_params(_CRAWLED)
    assert params == {"original_date": True, "extensive_search": True, "max_date": "2026-11-06"}
    # A naive instant is read as UTC; a non-UTC instant is converted, not relabelled.
    assert af.page_date_params(_CRAWLED.replace(tzinfo=None))["max_date"] == "2026-11-06"
    tlv = _CRAWLED.astimezone(timezone(timedelta(hours=2)))
    assert af.page_date_params(tlv)["max_date"] == "2026-11-06"


def test_utc_plus_local_date_survives_extraction_with_the_ceiling():
    """Through the real trafilatura/htmldate: with a UTC-today ceiling (trafilatura's
    default on a UTC host) the page's local date reads as future and is lost."""
    utc_today = {**af.page_date_params(_CRAWLED), "max_date": "2026-11-05"}
    old = trafilatura.extract_metadata(_UTC_PLUS_PAGE, date_config=utc_today)
    new = trafilatura.extract_metadata(_UTC_PLUS_PAGE, date_config=af.page_date_params(_CRAWLED))
    assert new.date == "2026-11-06"
    assert old.date != "2026-11-06"  # the bug: rejected as future


class TestRejectFuturePageDate:
    URL = "https://www.israelnationalnews.com/flashes/696877"

    def test_tomorrow_late_utc_evening_is_kept(self):
        # 2026-11-06T00:00Z is 1 h 10 min after the crawl: inside the 6 h skew.
        assert af.reject_future_page_date("2026-11-06", self.URL, now=_CRAWLED) == "2026-11-06"

    def test_tomorrow_in_the_utc_morning_is_dropped(self, caplog):
        morning = datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc)
        assert af.reject_future_page_date("2026-11-06", self.URL, now=morning) is None
        assert "event=page_date_rejected reason=future date=2026-11-06" in caplog.text

    def test_skew_boundary(self):
        six_before = datetime(2026, 11, 5, 18, 0, tzinfo=timezone.utc)
        just_before = six_before - timedelta(seconds=1)
        assert af.reject_future_page_date("2026-11-06", self.URL, now=six_before) == "2026-11-06"
        assert af.reject_future_page_date("2026-11-06", self.URL, now=just_before) is None

    def test_days_ahead_is_dropped(self):
        assert af.reject_future_page_date("2026-11-09", self.URL, now=_CRAWLED) is None

    def test_past_and_today_are_kept(self):
        assert af.reject_future_page_date("2026-11-05", self.URL, now=_CRAWLED) == "2026-11-05"
        assert af.reject_future_page_date("2019-03-01", self.URL, now=_CRAWLED) == "2019-03-01"

    def test_naive_now_is_utc(self):
        assert af.reject_future_page_date("2026-11-06", self.URL, now=_CRAWLED.replace(tzinfo=None)) == "2026-11-06"

    def test_unknown_stays_unknown(self):
        assert af.reject_future_page_date(None, self.URL, now=_CRAWLED) is None
        assert af.reject_future_page_date("", self.URL, now=_CRAWLED) is None
        assert af.reject_future_page_date("Nov 2026", self.URL, now=_CRAWLED) is None

    def test_trailing_time_is_trimmed(self):
        assert af.reject_future_page_date("2026-11-04T09:00:00", self.URL, now=_CRAWLED) == "2026-11-04"
