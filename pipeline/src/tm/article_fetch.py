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

What each caller does on top stays with the caller, because the contracts differ:
``/forecast`` (``forecast_api.forecaster._fetch_article_text``) falls back to
title+snippet and news-indexer's archived text and never raises; ``/fetch-url`` and
the MCP ``fetch_article`` tool (``forecast_api.article_fetch``) return metadata and
raise on failure; the batch ingesters keep their own clients, headers and archive
fallbacks. It lives in ``tm`` rather than ``forecast_api`` because ``api`` depends
on ``tm`` and never the reverse, so this is the one place both lanes can import.
"""

import httpx
import trafilatura

from .net_guard import safe_get

ARTICLE_USER_AGENT = "Mozilla/5.0 (compatible; TruthMachine/1.0)"

# Below this many extracted characters a body is short enough that a paywall CTA in it
# means the page is the wall, not the article. Real news leads are always >> 400 chars;
# shorter extractions are almost always 404 stubs, paywalls or cookie-wall interstitials.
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

