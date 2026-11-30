"""Article fetch + extraction for the REST `/fetch-url` route and the MCP tool.

One implementation behind both the REST `/fetch-url` route (main.py) and the MCP
`fetch_article` tool (mcp_server.py). The GET and the extraction call are the
shared ones in `tm.article_fetch` (retro#1119), which `/forecast` and the batch
ingesters use too: tm.net_guard.safe_get (connects to the address that passed the
public-address check, re-checks every redirect hop, caps the body at
net_guard.MAX_BODY_BYTES) rather than trafilatura.fetch_url, which resolves the
host on its own.

What stays here is this endpoint's contract: metadata in the response, an error
instead of a fallback, exactly-200, no paywall rejection (a walled page's title,
date and source are still right) and no news-indexer archive lookup (the route is
unauthenticated, and the archive holds pages that are walled to the public).
"""

import asyncio
import logging
import time
from datetime import datetime, timezone

from tm.article_fetch import (
    extract_article_text,
    fetch_article_page,
    page_date_params,
    reject_future_page_date,
)
from tm.net_guard import UnsafeURLError, is_safe_url

from .models import FetchUrlResponse

logger = logging.getLogger(__name__)

# The URL is caller-supplied: bound its length in the log line.
_LOG_URL_MAX = 300


class ArticleFetchError(Exception):
    """Raised when a URL can't be fetched/extracted. `status` mirrors the HTTP
    status the REST route returns (422 for both unsafe and unfetchable, matching
    the pre-refactor behaviour). `reason` is for the log only — callers see the
    generic `detail`."""

    def __init__(self, detail: str, status: int = 422, reason: str = "-"):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.reason = reason


def _loggable_url(url: str) -> str:
    """One bounded, single-line rendering of a caller-supplied URL."""
    clipped = "".join(ch if ch.isprintable() else "?" for ch in url[:_LOG_URL_MAX])
    return clipped + ("…" if len(url) > _LOG_URL_MAX else "")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def fetch_and_extract(url: str, *, caller: str = "-") -> FetchUrlResponse:
    """Fetch an article URL and extract text/title/date/source via trafilatura.

    Raises ArticleFetchError on a non-public URL, a failed fetch, or an empty
    body — callers map .status/.detail to their transport (HTTP 422 / MCP error).

    Logs one line per call — who asked (`caller`), the outcome and the URL —
    rejections included, since the endpoint is public.
    """
    started = time.monotonic()
    try:
        result = await _fetch_and_extract(url)
    except ArticleFetchError as exc:
        logger.info(
            "article fetch caller=%s outcome=rejected status=%d reason=%s ms=%d url=%s",
            caller, exc.status, exc.reason, _elapsed_ms(started), _loggable_url(url),
        )
        raise
    logger.info(
        "article fetch caller=%s outcome=ok chars=%d title=%s ms=%d url=%s",
        caller, len(result.text), bool(result.title), _elapsed_ms(started), _loggable_url(url),
    )
    return result


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


async def _fetch_and_extract(url: str) -> FetchUrlResponse:
    if not is_safe_url(url):
        raise ArticleFetchError("URL must be a public http(s) address", reason="unsafe_url")

    import trafilatura

    # Sync fetch off the event loop; safe_get enforces the SSRF guard on the
    # host it connects to and on every redirect hop.
    try:
        resp = await asyncio.to_thread(fetch_article_page, url, timeout=10.0)
    except UnsafeURLError as exc:
        raise ArticleFetchError("URL must be a public http(s) address", reason="unsafe_redirect_or_host") from exc
    except Exception as exc:
        raise ArticleFetchError("Could not fetch URL", reason=f"fetch_error:{type(exc).__name__}") from exc

    if resp.status_code != 200:
        raise ArticleFetchError("Could not fetch URL", reason=f"upstream_status:{resp.status_code}")
    if not resp.text:
        raise ArticleFetchError("Could not fetch URL", reason="empty_body")

    downloaded = resp.text
    # The page date is bounded the way news-indexer#533 bounds it: htmldate's ceiling is
    # UTC today + 1 day, not the host's today, so a UTC+ publisher's evening date is not
    # thrown out for some other date on the page; then a date more than 6 h past now is
    # dropped. One `now` for both, so the two halves agree.
    now = _utcnow()
    metadata = trafilatura.extract_metadata(downloaded, date_config=page_date_params(now))
    text = extract_article_text(downloaded) or ""
    date_str: str | None = None
    if metadata and metadata.date:
        # trafilatura returns date as a "YYYY-MM-DD" string already
        date_str = reject_future_page_date(str(metadata.date), url, now=now)
    return FetchUrlResponse(
        text=text,
        title=metadata.title if metadata else None,
        date=date_str,
        source=metadata.sitename if metadata else None,
    )
