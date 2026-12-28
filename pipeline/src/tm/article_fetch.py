"""Article fetch + extraction policy shared by every path that reads an article page.

retro#1119. Before this module the same pieces were copied per path: the
TruthMachine User-Agent, the ``trafilatura.extract`` call and its options, and the
paywall-stub check (which only ``/forecast`` had). They live here once:

- :func:`fetch_article_page` — the guarded GET (``tm.net_guard.safe_get``: public
  addresses only, every redirect hop re-checked, body capped at
  ``net_guard.MAX_BODY_BYTES``) with the TruthMachine User-Agent. The caller picks
  the timeout.
- :func:`extract_article_text` — trafilatura's main-text extraction, without
  comments or tables.
- :func:`is_paywall_stub` — a short body carrying a subscribe/sign-in CTA.
- :func:`ends_in_paywall_cta` — a body of any length cut off by one (retro#1135).
- :func:`page_date_params` / :func:`reject_future_page_date` — the htmldate date
  bound ported from news-indexer#533.
- :func:`fetch_page_date` — the page's own publication date, from its markup only
  (retro#1310), or why there is none.

What each caller does on top stays with the caller, because the contracts differ:
``/forecast`` (``forecast_api.forecaster._fetch_article_text``) falls back to
title+snippet and news-indexer's archived text and never raises; ``/fetch-url`` and
the MCP ``fetch_article`` tool (``forecast_api.article_fetch``) return metadata and
raise on failure; the batch ingesters keep their own clients, headers and archive
fallbacks. It lives in ``tm`` rather than ``forecast_api`` because ``api`` depends
on ``tm`` and never the reverse, so this is the one place both lanes can import.
"""

import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import httpx
import trafilatura

from .net_guard import UnsafeURLError, safe_get

logger = logging.getLogger(__name__)

ARTICLE_USER_AGENT = "Mozilla/5.0 (compatible; TruthMachine/1.0)"

# Below this many extracted characters a body is short enough that a paywall CTA in it
# means the page is the wall, not the article. Real news leads are always >> 400 chars;
# shorter extractions are almost always 404 stubs, paywalls or cookie-wall interstitials.
# The 400 came with the paywall check in forecaster.py (commit d1457ce39,
# 2026-04-17); no measurement of it is recorded. retro#1135 found teaser pages
# above it, and added the separate TEASER_ENDINGS check rather than raising it.
MIN_ARTICLE_CHARS = 400

# Paywall / registration-wall phrases. Case-insensitive substring match, only consulted
# for short bodies — a real article may quote these phrases without being paywalled.
PAYWALL_MARKERS: tuple[str, ...] = (
    "subscribe to continue",
    "subscribe to read",
    "sign in to continue",
    "sign in to read",
    "create a free account",
    "create an account to",
    "register to read",
    "this article is for subscribers",
    "log in to continue",
    "become a subscriber",
)


def fetch_article_page(
    url: str,
    *,
    timeout: float | httpx.Timeout,
    client: httpx.Client | None = None,
) -> httpx.Response:
    """GET ``url`` through :func:`tm.net_guard.safe_get` with the TruthMachine UA.

    Raises what ``safe_get`` raises: :class:`~tm.net_guard.UnsafeURLError` on a
    non-public hop, :class:`~tm.net_guard.ResponseTooLargeError` (an
    ``httpx.HTTPError``) past the body cap, and any transport error. Status codes
    are the caller's to judge.
    """
    return safe_get(
        url,
        client=client,
        timeout=timeout,
        headers={"User-Agent": ARTICLE_USER_AGENT},
    )


def extract_article_text(html: str) -> str | None:
    """Main article text via trafilatura (no comments, no tables); None if nothing."""
    return trafilatura.extract(html, include_comments=False, include_tables=False)


def looks_like_paywall(text: str) -> bool:
    """True when ``text`` contains a subscription/registration CTA (any length)."""
    low = text.lower()
    return any(marker in low for marker in PAYWALL_MARKERS)


def is_paywall_stub(text: str) -> bool:
    """True when ``text`` is short and carries a paywall CTA.

    Only *short* bodies count: a 5,000-char article that quotes "subscribe to read"
    in its prose is not a paywall.
    """
    return len(text) < MIN_ARTICLE_CHARS and looks_like_paywall(text)


# A free teaser ends with the publisher's own notice that the rest is for subscribers
# (retro#1135). Whole sentences only, matched in the tail: unlike PAYWALL_MARKERS these are
# read on bodies of any length, and "become a subscriber" also closes many complete articles.
# Measured on November 2026's pushed articles: 38 Le Monde teasers and one Substack post, 353
# to 2,505 characters long. Add a phrase when a real teaser shows it.
TEASER_ENDINGS: tuple[str, ...] = (
    "la suite est réservée aux abonnés",
    "subscribe for free to continue reading",
    "subscribe to continue reading",
    "sign in to continue reading",
    "log in to continue reading",
)
TEASER_TAIL_CHARS = 300


def ends_in_paywall_cta(text: str) -> bool:
    """True when ``text`` stops at a "the rest is for subscribers" notice, whatever its length."""
    tail = unicodedata.normalize("NFC", text.rstrip()[-TEASER_TAIL_CHARS:]).lower()
    return any(ending in tail for ending in TEASER_ENDINGS)


# ── page date bound (ported from news-indexer#533) ─────────────────────────────

# A page date more than this far past "now" is dropped. Same value as news-indexer's
# `_MAX_FUTURE_SKEW`. A day-only date reads as midnight UTC, so "tomorrow" passes from
# 18:00 UTC on: a publisher up to UTC+6 keeps its date all evening, one further east
# loses it (None, not a wrong date) between its local midnight and 18:00 UTC.
MAX_FUTURE_SKEW = timedelta(hours=6)


def page_date_params(now: datetime | None = None) -> dict[str, Any]:
    """htmldate parameters for ``trafilatura.extract_metadata(date_config=...)``.

    trafilatura's default caps ``max_date`` at *today in the host's zone* (UTC on
    our boxes). A publisher east of UTC stamps its pages with its local date, which
    runs a day ahead of UTC every evening, so htmldate rejected a correct date as
    future and fell back to a month-level guess (``YYYY-MM-01``) or some other date
    on the page (news-indexer#533). The cap moves to UTC today + 1 day (enough for
    UTC+14); :func:`reject_future_page_date` then drops anything implausibly far
    ahead.

    The dict replaces trafilatura's defaults wholesale, so the other two keys are
    restated. Mirrors news-indexer ``worker.fetcher.page_date_params``.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    ceiling = now.astimezone(timezone.utc) + timedelta(days=1)
    return {"original_date": True, "extensive_search": True, "max_date": ceiling.strftime("%Y-%m-%d")}


def reject_future_page_date(
    day: str | None, url: str, *, now: datetime | None = None
) -> str | None:
    """``day`` (``YYYY-MM-DD``) unless it is unparseable or implausibly in the future.

    A day-only date is read as midnight UTC, as news-indexer's ``parse_page_date``
    does, and dropped when it is more than :data:`MAX_FUTURE_SKEW` past ``now``
    (news-indexer ``reject_future_skew``). An unknown date stays unknown: None, never
    a substitute.
    """
    if not day:
        return None
    try:
        parsed = datetime.strptime(day[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if parsed - now > MAX_FUTURE_SKEW:
        logger.warning("event=page_date_rejected reason=future date=%s url=%s", day[:10], url)
        return None
    return day[:10]


# ── the page's own date (retro#1310) ───────────────────────────────────────────

_REFUSED_STATUSES = frozenset({401, 403, 429, 451})


class PageDate(NamedTuple):
    """``status`` is ``dated`` (then ``date`` is set), ``no_date``, ``refused``
    (the site or the SSRF guard said no) or ``failed`` (timeout, transport error,
    other status, not HTML, redirected to the front page)."""

    status: str
    date: str | None = None


def extract_page_date(html: str, url: str, *, now: datetime | None = None) -> str | None:
    """The publication date the page's markup states (meta, JSON-LD, ``<time>``), or None.

    Same bounds as ``/fetch-url``, but with htmldate's ``extensive_search`` off: that
    search reads free text, so a date mentioned in the story, or a footer copyright
    year (read as ``YYYY-01-01``), would pass for the publication date.
    """
    now = now or datetime.now(timezone.utc)
    params = {**page_date_params(now), "extensive_search": False}
    metadata = trafilatura.extract_metadata(html, date_config=params)
    if not metadata or not metadata.date:
        return None
    return reject_future_page_date(str(metadata.date), url, now=now)


def fetch_page_date(
    url: str, *, timeout: float | httpx.Timeout, now: datetime | None = None
) -> PageDate:
    """Fetch ``url`` once and read :func:`extract_page_date`. Never raises."""
    try:
        resp = fetch_article_page(url, timeout=timeout)
        if resp.status_code in _REFUSED_STATUSES:
            return PageDate("refused")
        if resp.status_code != 200 or "html" not in resp.headers.get("content-type", ""):
            return PageDate("failed")
        # A removed article often redirects to the front page, which has its own date.
        if urlsplit(str(resp.url)).path in ("", "/") and urlsplit(url).path not in ("", "/"):
            return PageDate("failed")
        day = extract_page_date(resp.text, url, now=now)
    except UnsafeURLError:
        return PageDate("refused")
    except Exception as exc:  # noqa: BLE001 - network fetch + HTML parse, no date on failure
        logger.debug("Page date fetch failed for %s: %s", url, exc)
        return PageDate("failed")
    return PageDate("dated", day) if day else PageDate("no_date")
