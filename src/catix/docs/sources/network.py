"""Pre-connection policy and bounded transfers for untrusted crawl URLs."""

import ipaddress
import socket
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import unquote, urlsplit

import httpcore
import httpx

from catix.docs.sources import hosts

PAGE_BYTES = 8 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
HOPS = 6
TIMEOUT = 60
Policy = Callable[[str], bool]
_deadline: ContextVar[float | None] = ContextVar("crawl_deadline", default=None)
_resolvers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="crawl-dns")
_resolver_slots = threading.BoundedSemaphore(8)


class DestinationDenied(httpx.TransportError):
    pass


class BodyLimit(httpx.TransportError):
    pass


def authority(url: str) -> tuple[str, str] | None:
    """Only unambiguous default-port HTTP(S) authorities reach a network client."""
    if len(url) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in url) or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        if parts.scheme in ("http", "https") and host and parts.netloc.lower() in (host, host + "."):
            return parts.scheme, host
    except ValueError:
        pass
    return None


def path_of(url: str) -> str | None:
    """Policy sees decoded separators and dot segments, regardless of URL spelling."""
    if authority(url) is None:
        return None
    path = urlsplit(url).path
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    else:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in path) or any(c in path for c in "?#"):
        return None
    segments: list[str] = []
    for raw in path.replace("\\", "/").split("/"):
        part = raw.split(";", 1)[0]
        if part == "..":
            if segments:
                segments.pop()
        elif part not in ("", "."):
            segments.append(part)
    return "/" + "/".join(segments) + ("/" if segments and path.endswith("/") else "")


def resolve(host: str, port: int, timeout: float | None = 10) -> list[tuple[int, tuple]]:
    """Filter the DNS answer itself; consumers dial only these numeric addresses."""
    if not _resolver_slots.acquire(blocking=False):
        raise socket.gaierror("crawler DNS resolver is busy")
    try:
        job = _resolvers.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except BaseException:
        _resolver_slots.release()
        raise
    job.add_done_callback(lambda _: _resolver_slots.release())
    try:
        records = job.result(timeout=timeout)
    except TimeoutError as error:
        raise socket.gaierror(f"DNS resolution timed out for {host}") from error
    found = []
    for family, _, _, _, addr in records:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip = ipaddress.ip_address(addr[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False)
                or getattr(ip, "ipv4_mapped", None) is not None
                or any(ip in prefix for prefix in _IPV6_TRANSITION)):
            raise DestinationDenied(f"non-public address for {host}")
        found.append((family, addr))
    if not found:
        raise DestinationDenied(f"no public address for {host}")
    return found


_IPV6_TRANSITION = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16")))


def _remaining(timeout: float | None = None) -> float | None:
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    left = deadline - time.monotonic()
    if left <= 0:
        raise BodyLimit("crawl request exceeded its time limit")
    return left if timeout is None else min(left, timeout)


class _TimedStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream):
        self.stream = stream

    def read(self, max_bytes, timeout=None):
        return self.stream.read(max_bytes, _remaining(timeout))

    def write(self, buffer, timeout=None):
        self.stream.write(buffer, _remaining(timeout))

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return _TimedStream(self.stream.start_tls(ssl_context, server_hostname, _remaining(timeout)))

    def close(self):
        self.stream.close()

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


class _PublicBackend(httpcore.SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addresses = resolve(host, port, _remaining(timeout))
        except OSError as error:
            raise httpcore.ConnectError(str(error)) from error
        for i, (_, addr) in enumerate(addresses):
            try:
                # A numeric address does not resolve the host again. HTTP Core
                # still has the original origin for TLS, certificate checks and pooling.
                return _TimedStream(super().connect_tcp(addr[0], port, _remaining(timeout), local_address, socket_options))
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if i == len(addresses) - 1:
                    raise


def client(**kwargs) -> httpx.Client:
    transport = httpx.HTTPTransport(trust_env=False)
    # HTTPX does not expose httpcore's network_backend constructor argument.
    transport._pool._network_backend = _PublicBackend()
    no_cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
    return httpx.Client(transport=transport, trust_env=False, cookies=no_cookies, **kwargs)


@contextmanager
def stream(client: httpx.Client, method: str, url: str, allowed: Policy, *, headers=None, params=None, pause=hosts.PAUSE,
           timeout=TIMEOUT, visited: list[str] | None = None) -> Iterator[httpx.Response]:
    token = _deadline.set(time.monotonic() + timeout)
    try:
        if authority(url) is None or not allowed(url):
            raise DestinationDenied(f"untrusted crawl URL: {url}")
        request = client.build_request(method, url, params=params, headers={**(headers or {}), "Accept-Encoding": "gzip, identity"})
        for _ in range(HOPS):
            target = str(request.url)
            if authority(target) is None or not allowed(target):
                raise DestinationDenied(f"untrusted crawl URL: {target}")
            hosts.turn(target, pause)
            _remaining()
            if visited is not None:
                visited.append(target)
            with _send(client, request) as response:
                if response.next_request is None:
                    yield response
                    return
                request = response.next_request
        raise DestinationDenied("too many crawl redirects")
    finally:
        _deadline.reset(token)


@contextmanager
def _send(client: httpx.Client, request: httpx.Request) -> Iterator[httpx.Response]:
    response = client.send(request, follow_redirects=False, stream=True)
    try:
        yield response
    finally:
        response.close()


def chunks(response: httpx.Response, limit: int) -> Iterator[bytes]:
    """Cap encoded and decoded bytes before allocating more than one extra chunk."""
    if response.request.method == "HEAD" or response.status_code in (204, 304):
        return
    declared = response.headers.get("content-length", "")
    if declared.isascii() and declared.isdecimal() and (len(declared.lstrip("0")) > len(str(limit)) or int(declared.lstrip("0") or "0") > limit):
        raise BodyLimit("crawl response exceeds its byte limit")
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise BodyLimit(f"unsupported crawl content encoding: {encoding}")
    if response.is_stream_consumed:  # preloaded responses, e.g. HTTPX's in-memory test transports
        if len(response.content) > limit:
            raise BodyLimit("crawl response exceeds its byte limit")
        yield response.content
        return
    decoder = zlib.decompressobj(31) if encoding == "gzip" else None
    wire = decoded = 0
    try:
        for raw in response.iter_raw():
            _remaining()
            wire += len(raw)
            if wire > limit:
                raise BodyLimit("crawl response exceeds its wire-byte limit")
            while raw:
                data = decoder.decompress(raw, min(CHUNK_BYTES, limit - decoded + 1)) if decoder else raw
                decoded += len(data)
                if decoded > limit:
                    raise BodyLimit("crawl response exceeds its decoded-byte limit")
                if data:
                    yield data
                _remaining()
                raw = decoder.unconsumed_tail if decoder else b""
            if decoder and decoder.unused_data:
                raise BodyLimit("unexpected data after gzip response")
        if decoder and not decoder.eof:
            raise BodyLimit("incomplete gzip response")
    except zlib.error as error:
        raise BodyLimit("invalid gzip response") from error


def read(client: httpx.Client, method: str, url: str, allowed: Policy, *, limit=PAGE_BYTES, error_body=False, **kwargs) -> httpx.Response:
    with stream(client, method, url, allowed, **kwargs) as response:
        body = b"".join(chunks(response, limit)) if response.is_success or error_body else b""
        headers = httpx.Headers(response.headers)
        headers.pop("content-encoding", None)  # the body returned here is already decoded
        return httpx.Response(response.status_code, headers=headers, content=body, request=response.request)
