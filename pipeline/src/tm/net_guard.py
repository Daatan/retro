"""SSRF guard for every outbound fetch in this repo.

Both the pipeline (third-party search results, GDELT/GNews JSON, scraped
sitemaps) and the api's public ``/fetch-url`` proxy fetch attacker-influenceable
URLs, so every such fetch must refuse non-http(s) schemes and any host that
resolves to a non-public address (loopback, RFC1918, link-local incl. the cloud
metadata IP 169.254.169.254, reserved/multicast/unspecified, and anything else
``ipaddress`` does not call global).

Three layers:

- ``unsafe_reason`` / ``is_safe_url`` classify a URL before any request is made.
- :class:`GuardedClient` / :class:`GuardedAsyncClient` are ``httpx`` clients whose
  transport resolves the hostname once per connection, checks every address, and
  connects to a checked address. The address that is dialled is the address that
  was checked; TLS SNI, certificate verification and the ``Host`` header still use
  the hostname from the URL.
- ``safe_get`` / ``safe_get_async`` follow redirects manually and re-validate each
  hop, because a validated public host can still 30x-redirect to an internal one.
  They stream the body and refuse one larger than ``max_bytes`` (default
  :data:`MAX_BODY_BYTES`) with :class:`ResponseTooLargeError`.

Pass ``safe_get``/``safe_get_async`` a guarded client (``safe_get`` opens one itself
when given none). A plain ``httpx`` client still gets the per-hop URL check, but its
connection resolves the host again on its own.

This is the single copy. ``forecast_api`` imports it from here: the api declares
``truthmachine-pipeline`` as a dependency (``api/pyproject.toml`` [tool.uv.sources]
→ ``../pipeline``, editable), so ``tm`` is always present in the api's venv. Keep
it that way — a second copy means a DNS-rebinding fix can land in one and not the
other. news-indexer carries a hand-synced copy of ``unsafe_reason``,
``is_safe_url`` and ``_resolve_public``; its nightly drift check compares every
module-level function here except the fetch wrappers, so keep any new helper
inside a class or a wrapper, or add it there too.
"""

import ipaddress
import logging
import socket
import typing
from urllib.parse import urljoin, urlparse

import anyio
import httpcore
import httpx

logger = logging.getLogger(__name__)

_ALLOWED_SCHEMES = ("http", "https")
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)

#: Largest response body, in decoded bytes, that ``safe_get``/``safe_get_async``
#: will hold. Measured 2026-11-29: the largest article page among the sources we
#: fetch was 4.9 MB (CNN), the largest homepage 7.0 MB and the largest sitemap
#: 4.8 MB. Override per call with ``max_bytes``.
MAX_BODY_BYTES = 10 * 1024 * 1024

# httpx's own defaults (httpx._config.DEFAULT_LIMITS), restated because the
# guarded transports build their connection pool themselves.
_POOL_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)


class UnsafeURLError(Exception):
    """Raised when a URL (or a redirect target) is not a public http(s) endpoint."""


class ResponseTooLargeError(httpx.HTTPError):
    """Raised when a response body is larger than the caller's ``max_bytes``.

    An ``httpx.HTTPError``, so a caller that already treats a failed fetch as
    "no content" handles this the same way.
    """


def _resolve_public(host: str) -> list[str]:
    """Resolve ``host`` once; return its addresses if every one of them is public.

    Returns ``[]`` when the host does not resolve. Raises :class:`UnsafeURLError`
    when any address is not public — requiring all of them guards the basic
    DNS-rebinding trick of returning one public and one private record.

    The test is positive: an address must be ``is_global``, and must not be in
    any of the special-purpose classes either (``is_global`` alone admits
    multicast). An IPv4-mapped IPv6 address is judged, and returned, as the IPv4
    address it carries.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, ValueError):
        return []
    addresses: list[str] = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            raise UnsafeURLError(f"unparsable resolved address for {host!r}") from None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise UnsafeURLError(f"host resolves to non-public address {ip}")
        if str(ip) not in addresses:
            addresses.append(str(ip))
    return addresses


def unsafe_reason(url: str) -> str | None:
    """``None`` if ``url`` is a public http(s) endpoint, else why it was rejected.

    The reason exists so callers can log the two rejection classes apart. A host
    that does not resolve is a dead link; a host that resolves into private space
    is an SSRF attempt. Both are refused, but reporting them identically buries
    the second in a stream of the first.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return "malformed URL"
    if parsed.scheme not in _ALLOWED_SCHEMES:
        return f"scheme not allowed: {parsed.scheme!r}"
    host = parsed.hostname
    if not host:
        return "no host"
    try:
        addresses = _resolve_public(host)
    except UnsafeURLError as exc:
        return str(exc)
    if not addresses:
        return f"host does not resolve: {host!r}"
    return None


def is_safe_url(url: str) -> bool:
    """True iff ``url`` is http(s) and its host resolves entirely to public IPs."""
    return unsafe_reason(url) is None


class _PinnedBackend(httpcore.SyncBackend):
    """Dial only an address that :func:`_resolve_public` has just checked.

    httpcore calls ``connect_tcp`` with the URL's hostname. Resolving it here,
    once, and connecting to the checked address leaves no second lookup between
    check and connect. TLS is untouched: httpcore passes the hostname, not the
    address, to ``start_tls``, so SNI and certificate verification are for the
    name in the URL. A host that stops resolving is a connect error, as it would
    be without the guard.
    """

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        addresses = _resolve_public(host)
        if not addresses:
            raise httpcore.ConnectError(f"host does not resolve: {host!r}")
        # Every address passed, so try them in resolver order (as
        # socket.create_connection would) and report the last failure.
        for address in addresses[:-1]:
            try:
                return super().connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                continue
        return super().connect_tcp(addresses[-1], port, timeout, local_address, socket_options)


class _AsyncPinnedBackend(httpcore.AnyIOBackend):
    """Async counterpart of :class:`_PinnedBackend`; the lookup runs in a worker thread."""

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await anyio.to_thread.run_sync(_resolve_public, host)
        if not addresses:
            raise httpcore.ConnectError(f"host does not resolve: {host!r}")
        for address in addresses[:-1]:
            try:
                return await super().connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                continue
        return await super().connect_tcp(addresses[-1], port, timeout, local_address, socket_options)


class _PinnedTransport(httpx.HTTPTransport):
    """``httpx.HTTPTransport`` whose connections go through :class:`_PinnedBackend`.

    httpx has no public argument for the network backend, so this replaces the
    pool it builds with an identical one that carries ours.
    ``test_net_guard.py`` drives a request through this class down to the
    backend, so an httpx/httpcore change that breaks the swap fails CI.
    """

    def __init__(self) -> None:
        ssl_context = httpx.create_ssl_context()
        super().__init__(verify=ssl_context)
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=_POOL_LIMITS.max_connections,
            max_keepalive_connections=_POOL_LIMITS.max_keepalive_connections,
            keepalive_expiry=_POOL_LIMITS.keepalive_expiry,
            network_backend=_PinnedBackend(),
        )


class _AsyncPinnedTransport(httpx.AsyncHTTPTransport):
    """Async counterpart of :class:`_PinnedTransport`."""

    def __init__(self) -> None:
        ssl_context = httpx.create_ssl_context()
        super().__init__(verify=ssl_context)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=_POOL_LIMITS.max_connections,
            max_keepalive_connections=_POOL_LIMITS.max_keepalive_connections,
            keepalive_expiry=_POOL_LIMITS.keepalive_expiry,
            network_backend=_AsyncPinnedBackend(),
        )


# Arguments that would route requests around the guarded transport.
_ROUTING_ARGS = ("transport", "mounts", "proxy")


class GuardedClient(httpx.Client):
    """``httpx.Client`` that connects only to addresses that pass the public-address check.

    Takes any ``httpx.Client`` argument (headers, timeout, follow_redirects, …)
    except ``transport``, ``mounts`` and ``proxy``.
    """

    def __init__(self, **kwargs: typing.Any) -> None:
        if refused := [name for name in _ROUTING_ARGS if name in kwargs]:
            raise TypeError(f"GuardedClient does not take {', '.join(refused)}")
        super().__init__(transport=_PinnedTransport(), **kwargs)


class GuardedAsyncClient(httpx.AsyncClient):
    """Async counterpart of :class:`GuardedClient`."""

    def __init__(self, **kwargs: typing.Any) -> None:
        if refused := [name for name in _ROUTING_ARGS if name in kwargs]:
            raise TypeError(f"GuardedAsyncClient does not take {', '.join(refused)}")
        super().__init__(transport=_AsyncPinnedTransport(), **kwargs)


def _next_hop(resp: httpx.Response, current: str) -> str | None:
    if resp.status_code in _REDIRECT_STATUSES and "location" in resp.headers:
        return urljoin(current, resp.headers["location"])
    return None


def safe_get(
    url: str,
    *,
    client: httpx.Client | None = None,
    max_redirects: int = 5,
    max_bytes: int = MAX_BODY_BYTES,
    **kwargs: typing.Any,
) -> httpx.Response:
    """Sync GET with SSRF validation on the initial URL and every redirect hop.

    Reuses ``client`` (preserving its headers/timeout) if given — overriding its
    redirect behaviour per request — otherwise opens a short-lived
    :class:`GuardedClient`. Pass a :class:`GuardedClient` so the connection goes
    to the address that was checked.

    The body is streamed and read here; the response comes back fully read, as
    from ``client.get``. Raises :class:`UnsafeURLError` on any non-public http(s)
    hop or after ``max_redirects`` hops, and :class:`ResponseTooLargeError` when
    the decoded body exceeds ``max_bytes``.
    """
    owned = client is None
    client = client or GuardedClient()
    try:
        current = url
        for _ in range(max_redirects + 1):
            if (reason := unsafe_reason(current)) is not None:
                raise UnsafeURLError(f"{current}: {reason}")
            with client.stream("GET", current, follow_redirects=False, **kwargs) as resp:
                nxt = _next_hop(resp, current)
                if nxt is None:
                    chunks: list[bytes] = []
                    size = 0
                    for chunk in resp.iter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            logger.warning("event=fetch_body_cap url=%s max_bytes=%d", current, max_bytes)
                            exc = ResponseTooLargeError(f"response body exceeds {max_bytes} bytes: {current}")
                            exc.request = resp.request
                            raise exc
                        chunks.append(chunk)
                    # What Response.read() does; the stream is spent, so set it directly.
                    resp._content = b"".join(chunks)
                    return resp
            current = nxt
        raise UnsafeURLError(f"too many redirects starting from {url}")
    finally:
        if owned:
            client.close()


async def safe_get_async(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_redirects: int = 5,
    max_bytes: int = MAX_BODY_BYTES,
    **kwargs: typing.Any,
) -> httpx.Response:
    """Async counterpart of :func:`safe_get`, reusing an existing ``AsyncClient``
    (its redirect behaviour is overridden per request). Pass a
    :class:`GuardedAsyncClient` so the connection goes to the address that was
    checked."""
    current = url
    for _ in range(max_redirects + 1):
        if (reason := unsafe_reason(current)) is not None:
            raise UnsafeURLError(f"{current}: {reason}")
        async with client.stream("GET", current, follow_redirects=False, **kwargs) as resp:
            nxt = _next_hop(resp, current)
            if nxt is None:
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        logger.warning("event=fetch_body_cap url=%s max_bytes=%d", current, max_bytes)
                        exc = ResponseTooLargeError(f"response body exceeds {max_bytes} bytes: {current}")
                        exc.request = resp.request
                        raise exc
                    chunks.append(chunk)
                resp._content = b"".join(chunks)
                return resp
        current = nxt
    raise UnsafeURLError(f"too many redirects starting from {url}")
