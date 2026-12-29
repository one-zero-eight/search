"""Chromium egress: a per-site SOCKS proxy plus document URL interception.

The proxy, not Chromium, resolves and dials destinations. It also covers traffic
outside the page CDP session (workers, subframes on separate targets, preconnects).
CDP additionally checks each document hop, including same-origin redirects.
"""

import select
import socket
import socketserver
import struct
import threading
import time
from typing import cast

from catix.docs.sources import network


class _Tunnel(socketserver.StreamRequestHandler):
    def handle(self):
        proxy = cast(_Proxy, self.server)
        self.request.settimeout(10)
        try:
            if self.rfile.read(1) != b"\x05":
                return
            count = self.rfile.read(1)
            if not count or b"\x00" not in self.rfile.read(count[0]):
                return
            self.wfile.write(b"\x05\x00")
            # CONNECT only, with a hostname sent for resolution in this proxy.
            if self.rfile.read(4) != b"\x05\x01\x00\x03":
                return
            length = self.rfile.read(1)
            if not length:
                return
            host = self.rfile.read(length[0]).decode("ascii")
            port, = struct.unpack("!H", self.rfile.read(2))
            target = f"https://{host}/"
            if port != 443 or network.authority(target) != ("https", host.lower().rstrip(".")) or not proxy.allowed(target):
                self.wfile.write(b"\x05\x02\x00\x01" + b"\x00" * 6)
                return
            deadline = time.monotonic() + 10
            addresses = network.resolve(host, port)
            for family, address in addresses:
                with socket.socket(family, socket.SOCK_STREAM) as remote:
                    remaining = deadline - time.monotonic()
                    if proxy.stopping.is_set() or remaining <= 0:
                        break
                    remote.settimeout(remaining)
                    try:
                        remote.connect(address)
                    except OSError:
                        continue
                    self.wfile.write(b"\x05\x00\x00\x01" + b"\x00" * 6)
                    remote.settimeout(5)
                    sockets = (self.request, remote)
                    while not proxy.stopping.is_set():
                        readable, _, _ = select.select(sockets, (), (), 0.5)
                        for source in readable:
                            data = source.recv(network.CHUNK_BYTES)
                            if not data:
                                return
                            (remote if source is self.request else self.request).sendall(data)
                    return
        except (OSError, ValueError, struct.error, network.DestinationDenied):
            return


class _Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, allowed: network.Policy):
        super().__init__(("127.0.0.1", 0), _Tunnel)
        self.allowed = allowed
        self.stopping = threading.Event()
        self.slots = threading.BoundedSemaphore(32)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Egress:
    def __init__(self, allowed: network.Policy):
        self.enabled = False  # no restored tabs or browser startup traffic
        self.proxy = _Proxy(lambda url: self.enabled and allowed(url))
        self.thread = threading.Thread(target=self.proxy.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.proxy.stopping.set()
        self.proxy.shutdown()
        self.proxy.server_close()
        self.thread.join()

    @property
    def args(self) -> list[str]:
        return [f"--proxy-server=socks5://127.0.0.1:{self.proxy.server_address[1]}", "--proxy-bypass-list=<-loopback>",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--disable-quic", "--disable-http2", "--disable-extensions", "--disable-background-networking"]


class Documents:
    def __init__(self, context, page, allowed: network.Policy):
        self.page, self.allowed = page, allowed
        self.denied: str | None = None
        self.cdp = context.new_cdp_session(page)
        main = self.cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

        def check(event):
            url = event["request"]["url"]
            if not self.allowed(url):
                if event["frameId"] == main:
                    self.denied = url
                self.cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
            else:
                self.cdp.send("Fetch.continueRequest", {"requestId": event["requestId"]})

        self.cdp.on("Fetch.requestPaused", check)
        self.cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})

    def goto(self, url: str, **kwargs):
        self.denied = None
        if not self.allowed(url):
            raise network.DestinationDenied(f"untrusted browser navigation: {url}")
        try:
            return self.page.goto(url, **kwargs)
        finally:
            self.check_denied()

    def check_denied(self) -> None:
        if self.denied is not None:
            raise network.DestinationDenied(f"untrusted browser navigation: {self.denied}")

    def content(self) -> tuple[str, str]:
        self.check_denied()
        url = self.page.url
        if not self.allowed(url):
            raise network.DestinationDenied(f"untrusted browser location: {url}")
        # Read the URL and the DOM within the same evaluation (an app can navigate
        # between Playwright calls, including a History API change without a fetch).
        url, html = self.page.evaluate("""limit => {
            const html = document.documentElement?.outerHTML ?? '';
            return [location.href, html.length <= limit ? html : null];
        }""", network.PAGE_BYTES)
        self.check_denied()
        if not self.allowed(url):
            raise network.DestinationDenied(f"untrusted browser location: {url}")
        if html is None or len(html.encode()) > network.PAGE_BYTES:
            raise network.BodyLimit("browser document exceeds its byte limit")
        return url, html
