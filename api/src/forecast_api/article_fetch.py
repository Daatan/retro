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

from tm.article_fetch import extract_article_text, fetch_article_page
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
    metadata = trafilatura.extract_metadata(downloaded)
    text = extract_article_text(downloaded) or ""
    date_str: str | None = None
    if metadata and metadata.date:
        # trafilatura returns date as a string already
        date_str = str(metadata.date)[:10]
    return FetchUrlResponse(
        text=text,
        title=metadata.title if metadata else None,
        date=date_str,
        source=metadata.sitename if metadata else None,
    )
