"""SSRF guard tests for the pipeline — ``is_safe_url`` classification and the
redirect re-validation in ``safe_get`` / ``safe_get_async``. ``httpx.MockTransport``
keeps them offline; IP-literal / ``localhost`` hosts resolve without network DNS."""

import gzip
import socket
import ssl

import httpcore
import httpx
import pytest

from tm import net_guard
from tm.net_guard import UnsafeURLError, is_safe_url, safe_get, safe_get_async, unsafe_reason


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "example.com/no-scheme",
        "gopher://127.0.0.1:8001/",
        "",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/",
        "http://localhost:8001/health",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://0.0.0.0/",
    ],
)
def test_is_safe_url_rejects(url):
    assert not is_safe_url(url)


@pytest.mark.parametrize("url", ["http://93.184.216.34/", "https://8.8.8.8/path"])
def test_is_safe_url_accepts_public(url):
    assert is_safe_url(url)


@pytest.mark.parametrize("url", ["http://93.184.216.34/", "https://8.8.8.8/path"])
def test_unsafe_reason_is_none_for_public(url):
    assert unsafe_reason(url) is None


def test_unsafe_reason_separates_dead_link_from_ssrf_attempt():
    """The whole point of the reason: these two must not read the same in a log.

    ``.invalid`` is reserved by RFC 2606 and never resolves, so this stays offline.
    """
    dead_link = unsafe_reason("http://x.invalid")
    ssrf = unsafe_reason("http://169.254.169.254/latest/meta-data/")

    assert dead_link is not None and "does not resolve" in dead_link
    assert ssrf is not None and "non-public address" in ssrf
    assert dead_link != ssrf


@pytest.mark.parametrize(
    "url,expected",
    [
        ("file:///etc/passwd", "scheme not allowed"),
        ("example.com/no-scheme", "scheme not allowed"),
        ("http://", "no host"),
        ("http://127.0.0.1/", "non-public address"),
    ],
)
def test_unsafe_reason_classifies(url, expected):
    reason = unsafe_reason(url)
    assert reason is not None and expected in reason


def test_safe_get_error_names_the_reason():
    with _sync_client(lambda r: httpx.Response(200)) as c:
        with pytest.raises(UnsafeURLError, match="non-public address"):
            safe_get("http://127.0.0.1/secrets", client=c)


def _sync_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _async_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_safe_get_blocks_initial_internal():
    with _sync_client(lambda r: httpx.Response(200)) as c:
        with pytest.raises(UnsafeURLError):
            safe_get("http://127.0.0.1/secrets", client=c)


def test_safe_get_blocks_redirect_to_internal():
    def handler(request):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/"})

    with _sync_client(handler) as c:
        with pytest.raises(UnsafeURLError):
            safe_get("http://93.184.216.34/start", client=c)


def test_safe_get_follows_safe_redirect():
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "http://8.8.8.8/final"})
        return httpx.Response(200, text="ok")

    with _sync_client(handler) as c:
        assert safe_get("http://93.184.216.34/start", client=c).text == "ok"


def test_safe_get_returns_direct_response():
    with _sync_client(lambda r: httpx.Response(200, text="hi")) as c:
        assert safe_get("http://93.184.216.34/", client=c).text == "hi"


def test_safe_get_caps_redirects():
    # A public host looping through public hops never trips is_safe_url, so the
    # hop cap is the only thing that stops it.
    def handler(request):
        return httpx.Response(302, headers={"location": "http://8.8.8.8/loop"})

    with _sync_client(handler) as c:
        with pytest.raises(UnsafeURLError):
            safe_get("http://8.8.8.8/loop", client=c, max_redirects=2)


def test_safe_get_opens_its_own_client_when_none_given(monkeypatch):
    # forecast_api's /fetch-url calls safe_get(url) with no client; the guard has
    # to open (and close) one itself, and it must be a guarded one.
    built = []

    def _transport():
        built.append(1)
        return httpx.MockTransport(lambda r: httpx.Response(200, text="hi"))

    monkeypatch.setattr(net_guard, "_PinnedTransport", _transport)
    assert safe_get("http://93.184.216.34/").text == "hi"
    assert built == [1]


async def test_safe_get_async_blocks_redirect_to_internal():
    def handler(request):
        return httpx.Response(302, headers={"location": "http://127.0.0.1/"})

    async with _async_client(handler) as c:
        with pytest.raises(UnsafeURLError):
            await safe_get_async(c, "http://93.184.216.34/start")


async def test_safe_get_async_follows_safe_redirect():
    def handler(request):
        if request.url.path == "/s":
            return httpx.Response(302, headers={"location": "http://8.8.8.8/f"})
        return httpx.Response(200, text="ok")

    async with _async_client(handler) as c:
        r = await safe_get_async(c, "http://93.184.216.34/s")
        assert r.text == "ok"


# ── classification ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://100.64.0.1/",
        "http://224.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:10.0.0.1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
    ],
)
def test_is_safe_url_rejects_non_global(url):
    assert not is_safe_url(url)


def test_ipv4_mapped_public_address_is_judged_as_ipv4():
    # The same answer on every Python version (3.12.3 classifies the mapped form
    # differently from 3.11 and 3.13).
    assert unsafe_reason("http://[::ffff:8.8.8.8]/") is None


# ── connecting to the checked address ─────────────────────────────────────────
#
# These drive real GuardedClient / GuardedAsyncClient instances down to the
# network backend: only the resolver and the final socket connect are faked.
# A change in httpx/httpcore that bypasses the pinned backend fails them.

_OK = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n\r\n{"ok": true}'


def _addrinfo(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", (ip, 0))


class _Resolver:
    """Fake ``getaddrinfo``: each host gets a queue of answers, one per lookup."""

    def __init__(self, answers):
        self._answers = {host: list(seq) for host, seq in answers.items()}
        self.lookups = []

    def __call__(self, host, *args, **kwargs):
        self.lookups.append(host)
        queue = self._answers.get(host)
        if not queue:
            raise socket.gaierror(f"no answer for {host}")
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        return [_addrinfo(ip) for ip in answer]


class _Wire:
    """Records what the pinned backend dials and what TLS is asked to verify."""

    def __init__(self, responses, refuse=()):
        self.responses = list(responses)
        self.refuse = set(refuse)
        self.dialled = []
        self.tls = []
        self.sent = []

    def sync_stream(self, buffer):
        wire = self

        class _Stream(httpcore.MockStream):
            def start_tls(self, ssl_context, server_hostname=None, timeout=None):
                wire.tls.append((server_hostname, ssl_context))
                return self

            def write(self, buffer, timeout=None):
                wire.sent.append(buffer)

        return _Stream(buffer)

    def async_stream(self, buffer):
        wire = self

        class _Stream(httpcore.AsyncMockStream):
            async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
                wire.tls.append((server_hostname, ssl_context))
                return self

            async def write(self, buffer, timeout=None):
                wire.sent.append(buffer)

        return _Stream(buffer)

    def connect(self, host):
        self.dialled.append(host)
        if host in self.refuse:
            raise httpcore.ConnectError(f"refused: {host}")
        return [self.responses.pop(0)]


@pytest.fixture
def wire(monkeypatch):
    def install(resolver, responses, refuse=()):
        w = _Wire(responses, refuse)

        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            return w.sync_stream(w.connect(host))

        async def aconnect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            return w.async_stream(w.connect(host))

        monkeypatch.setattr(net_guard.socket, "getaddrinfo", resolver)
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", aconnect_tcp)
        return w

    return install


def test_guarded_client_dials_the_address_its_own_lookup_checked(wire):
    # Pre-flight sees one public address, the connection's lookup another, and a
    # third lookup would return loopback. The address dialled must be the one the
    # connection's lookup checked, and there must be no lookup after it.
    resolver = _Resolver({"news.example": [["93.184.216.34"], ["8.8.8.8"], ["127.0.0.1"]]})
    w = wire(resolver, [_OK])
    with net_guard.GuardedClient() as c:
        r = safe_get("https://news.example/a", client=c)
    assert w.dialled == ["8.8.8.8"]
    assert resolver.lookups == ["news.example", "news.example"]
    assert r.json() == {"ok": True}


def test_guarded_client_refuses_when_connection_lookup_is_private(wire):
    resolver = _Resolver({"news.example": [["93.184.216.34"], ["127.0.0.1"]]})
    w = wire(resolver, [_OK])
    with net_guard.GuardedClient() as c:
        with pytest.raises(UnsafeURLError, match="non-public address 127.0.0.1"):
            safe_get("https://news.example/a", client=c)
    assert w.dialled == []


def test_guarded_client_refuses_mixed_answer_at_connect(wire):
    # A direct client.get (no safe_get pre-flight): the transport alone refuses.
    resolver = _Resolver({"news.example": [["8.8.8.8", "10.0.0.7"]]})
    w = wire(resolver, [_OK])
    with net_guard.GuardedClient() as c:
        with pytest.raises(UnsafeURLError):
            c.get("https://news.example/a")
    assert w.dialled == []


def test_tls_is_verified_for_the_hostname_not_the_address(wire):
    resolver = _Resolver({"news.example": [["8.8.8.8"]]})
    w = wire(resolver, [_OK])
    with net_guard.GuardedClient() as c:
        r = safe_get("https://news.example/a?b=1", client=c)
    (server_hostname, ssl_context), = w.tls
    assert server_hostname == "news.example"
    assert ssl_context.check_hostname is True
    assert ssl_context.verify_mode == ssl.CERT_REQUIRED
    assert b"Host: news.example\r\n" in b"".join(w.sent)
    assert str(r.url) == "https://news.example/a?b=1"


def test_guarded_client_tries_each_checked_address_in_order(wire):
    resolver = _Resolver({"news.example": [["2606:4700::1111", "8.8.8.8"]]})
    w = wire(resolver, [_OK], refuse={"2606:4700::1111"})
    with net_guard.GuardedClient() as c:
        assert safe_get("https://news.example/", client=c).status_code == 200
    assert w.dialled == ["2606:4700::1111", "8.8.8.8"]


def test_connection_lookup_failure_is_a_connect_error(wire):
    resolver = _Resolver({"news.example": [["8.8.8.8"], []]})
    wire(resolver, [_OK])
    with net_guard.GuardedClient() as c:
        with pytest.raises(httpx.ConnectError):
            safe_get("https://news.example/", client=c)


def test_redirect_hops_each_dial_their_own_checked_address(wire):
    resolver = _Resolver({"a.example": [["8.8.8.8"]], "b.example": [["8.8.4.4"]]})
    hop = b"HTTP/1.1 302 Found\r\nLocation: https://b.example/final\r\nContent-Length: 0\r\n\r\n"
    w = wire(resolver, [hop, _OK])
    with net_guard.GuardedClient() as c:
        r = safe_get("https://a.example/start", client=c)
    assert w.dialled == ["8.8.8.8", "8.8.4.4"]
    assert [name for name, _ in w.tls] == ["a.example", "b.example"]
    assert str(r.url) == "https://b.example/final"


def test_redirect_to_host_that_resolves_private_is_refused(wire):
    resolver = _Resolver({"a.example": [["8.8.8.8"]], "b.example": [["10.1.2.3"]]})
    hop = b"HTTP/1.1 302 Found\r\nLocation: https://b.example/x\r\nContent-Length: 0\r\n\r\n"
    w = wire(resolver, [hop, _OK])
    with net_guard.GuardedClient() as c:
        with pytest.raises(UnsafeURLError, match="non-public address 10.1.2.3"):
            safe_get("https://a.example/start", client=c)
    assert w.dialled == ["8.8.8.8"]


async def test_guarded_async_client_dials_the_address_its_own_lookup_checked(wire):
    resolver = _Resolver({"news.example": [["93.184.216.34"], ["8.8.8.8"], ["127.0.0.1"]]})
    w = wire(resolver, [_OK])
    async with net_guard.GuardedAsyncClient() as c:
        r = await safe_get_async(c, "https://news.example/a")
    assert w.dialled == ["8.8.8.8"]
    assert resolver.lookups == ["news.example", "news.example"]
    assert [name for name, _ in w.tls] == ["news.example"]
    assert r.json() == {"ok": True}


async def test_guarded_async_client_refuses_when_connection_lookup_is_private(wire):
    resolver = _Resolver({"news.example": [["93.184.216.34"], ["127.0.0.1"]]})
    w = wire(resolver, [_OK])
    async with net_guard.GuardedAsyncClient() as c:
        with pytest.raises(UnsafeURLError):
            await safe_get_async(c, "https://news.example/a")
    assert w.dialled == []


async def test_async_redirect_to_host_that_resolves_private_is_refused(wire):
    resolver = _Resolver({"a.example": [["8.8.8.8"]], "b.example": [["127.0.0.1"]]})
    hop = b"HTTP/1.1 301 Moved\r\nLocation: http://b.example/\r\nContent-Length: 0\r\n\r\n"
    w = wire(resolver, [hop, _OK])
    async with net_guard.GuardedAsyncClient() as c:
        with pytest.raises(UnsafeURLError):
            await safe_get_async(c, "https://a.example/")
    assert w.dialled == ["8.8.8.8"]


@pytest.mark.parametrize("arg", ["transport", "mounts", "proxy"])
def test_guarded_clients_refuse_routing_arguments(arg):
    value = {"transport": httpx.MockTransport(lambda r: httpx.Response(200)), "mounts": {}, "proxy": "http://p:1"}[arg]
    with pytest.raises(TypeError):
        net_guard.GuardedClient(**{arg: value})
    with pytest.raises(TypeError):
        net_guard.GuardedAsyncClient(**{arg: value})


# ── body cap ──────────────────────────────────────────────────────────────────


def test_body_at_the_cap_is_returned_whole():
    body = b"x" * 1000
    with _sync_client(lambda r: httpx.Response(200, content=body)) as c:
        r = safe_get("http://93.184.216.34/", client=c, max_bytes=1000)
    assert r.content == body


def test_body_over_the_cap_raises():
    with _sync_client(lambda r: httpx.Response(200, content=b"x" * 1001)) as c:
        with pytest.raises(net_guard.ResponseTooLargeError) as info:
            safe_get("http://93.184.216.34/", client=c, max_bytes=1000)
    # Callers treat it as a failed fetch, not as a refused URL.
    assert isinstance(info.value, httpx.HTTPError)
    assert not isinstance(info.value, UnsafeURLError)
    assert info.value.request.url == "http://93.184.216.34/"


def test_cap_counts_decoded_bytes():
    raw = gzip.compress(b"x" * 50_000)
    assert len(raw) < 1000

    def handler(request):
        return httpx.Response(200, content=raw, headers={"content-encoding": "gzip"})

    with _sync_client(handler) as c:
        with pytest.raises(net_guard.ResponseTooLargeError):
            safe_get("http://93.184.216.34/", client=c, max_bytes=10_000)
        assert len(safe_get("http://93.184.216.34/", client=c, max_bytes=50_000).content) == 50_000


def test_default_cap_is_max_body_bytes():
    assert net_guard.MAX_BODY_BYTES == 10 * 1024 * 1024
    assert safe_get.__kwdefaults__["max_bytes"] == net_guard.MAX_BODY_BYTES
    assert safe_get_async.__kwdefaults__["max_bytes"] == net_guard.MAX_BODY_BYTES


async def test_async_body_over_the_cap_raises():
    async with _async_client(lambda r: httpx.Response(200, content=b"x" * 2048)) as c:
        with pytest.raises(net_guard.ResponseTooLargeError):
            await safe_get_async(c, "http://93.184.216.34/", max_bytes=2047)
        assert len((await safe_get_async(c, "http://93.184.216.34/", max_bytes=2048)).content) == 2048


def test_capped_read_returns_a_normal_response():
    def handler(request):
        return httpx.Response(404, json={"a": [1, 2]}, headers={"x-k": "v"})

    with _sync_client(handler) as c:
        r = safe_get("http://93.184.216.34/p", client=c, params={"q": "1"})
    assert r.status_code == 404
    assert r.json() == {"a": [1, 2]}
    assert r.text == '{"a":[1,2]}'
    assert r.headers["x-k"] == "v"
    assert str(r.url) == "http://93.184.216.34/p?q=1"
    with pytest.raises(httpx.HTTPStatusError):
        r.raise_for_status()


async def test_async_capped_read_returns_a_normal_response():
    async with _async_client(lambda r: httpx.Response(200, text="héllo")) as c:
        r = await safe_get_async(c, "http://93.184.216.34/")
    assert r.text == "héllo"
    assert r.is_closed
