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
from datetime import datetime, timezone

from tm.article_fetch import (
    extract_article_text,
    fetch_article_page,
    page_date_params,
    reject_future_page_date,
)
from tm.net_guard import UnsafeURLError, is_safe_url

from .models import FetchUrlResponse


class ArticleFetchError(Exception):
    """Raised when a URL can't be fetched/extracted. `status` mirrors the HTTP
    status the REST route returns (422 for both unsafe and unfetchable, matching
    the pre-refactor behaviour)."""

    def __init__(self, detail: str, status: int = 422):
        super().__init__(detail)
        self.detail = detail
        self.status = status


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def fetch_and_extract(url: str) -> FetchUrlResponse:
    """Fetch an article URL and extract text/title/date/source via trafilatura.

    Raises ArticleFetchError on a non-public URL, a failed fetch, or an empty
    body — callers map .status/.detail to their transport (HTTP 422 / MCP error).
    """
    if not is_safe_url(url):
        raise ArticleFetchError("URL must be a public http(s) address")

    import trafilatura

    # Sync fetch off the event loop; safe_get enforces the SSRF guard on the
    # host it connects to and on every redirect hop.
    try:
        resp = await asyncio.to_thread(fetch_article_page, url, timeout=10.0)
    except UnsafeURLError as exc:
        raise ArticleFetchError("URL must be a public http(s) address") from exc
    except Exception as exc:
        raise ArticleFetchError("Could not fetch URL") from exc

    if resp.status_code != 200 or not resp.text:
        raise ArticleFetchError("Could not fetch URL")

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
