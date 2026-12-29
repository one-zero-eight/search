"""Offline regressions for the HTTP crawl and browser request boundaries."""

import gzip
import io
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from catix.docs.sources import browser, network, sites
from tests.crawl_helpers import stub_network


def test_site_fetch_dns_answer_is_the_address_dialed(monkeypatch):
    """DOCS-CRAWLER-EGRESS: no second name lookup can change the connected peer."""
    resolved, connected = [], []
    sock = network.socket
    address = "93.184.216.34"

    def dns(host, port, **kwargs):
        resolved.append(host)
        ip = address if len(resolved) == 1 else "127.0.0.1"
        return [(sock.AF_INET, sock.SOCK_STREAM, sock.IPPROTO_TCP, "", (ip, port))]

    def connect(self, host, port, *args):
        connected.append((host, port))
        return httpcore.MockStream([b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nok"])

    monkeypatch.setattr(sock, "getaddrinfo", dns)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
    monkeypatch.setattr(sites, "needs_script", lambda *a: False)
    with sites.client() as client:
        site = sites.SITES["hotel"]
        assert sites.get_page(client, site, site.base).text == "ok"
    assert resolved == ["hotel.innopolis.university"] and connected == [(address, 443)]


def test_site_fetch_rejects_mixed_public_and_private_dns_answers_before_dialing(monkeypatch):
    """DOCS-CRAWLER-EGRESS: a rejected address in a DNS answer is never dialed."""
    sock = network.socket
    monkeypatch.setattr(sock, "getaddrinfo", lambda _, port, **k: [
        (sock.AF_INET, sock.SOCK_STREAM, sock.IPPROTO_TCP, "", (ip, port)) for ip in ("93.184.216.34", "127.0.0.1")])
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", lambda *a: pytest.fail("a mixed answer was dialed"))
    with sites.client() as client, pytest.raises(network.DestinationDenied):
        site = sites.SITES["hotel"]
        sites.get_page(client, site, site.base)


def test_sitemaps_cannot_fetch_descendants_on_other_providers():
    """DOCS-CRAWLER-EGRESS: an index entry does not authorize an outbound fetch."""
    site = sites.Site("https://unit.example/", "en", "", "")
    fetched = []

    def response(req):
        fetched.append(req.url.host)
        if req.url.path == "/sitemap.xml":
            children = "".join(f"<sitemap><loc>https://{host}/s.xml</loc></sitemap>" for host in ("external.example", "unit.example"))
            return httpx.Response(200, text=f"<sitemapindex>{children}</sitemapindex>")
        if req.url.path == "/s.xml":
            return httpx.Response(200, text="<urlset><url><loc>https://unit.example/article</loc></url></urlset>")
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        assert sites.sitemap_pages(site, client) == ["https://unit.example/article"]
    assert set(fetched) == {"unit.example"}


@pytest.mark.parametrize("kind", ["wire", "decoded", "elapsed"])
def test_site_fetch_closes_over_budget_stream_without_polling_for_more(monkeypatch, kind):
    """DOCS-EAGER-RESPONSE: reject on encoded bytes, decoded bytes or elapsed time."""
    site = sites.SITES["hotel"]
    monkeypatch.setattr(network.time, "monotonic", lambda: now[0])
    now = [0.0]

    class Body(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            if kind == "elapsed":
                now[0] += 61
                yield b"one byte in budget"
            elif kind == "decoded":
                yield gzip.compress(b"x" * (network.PAGE_BYTES + 1))
            else:
                for _ in range(network.PAGE_BYTES // 65536 + 1):
                    yield b"x" * 65536
            pytest.fail("the crawl kept reading after the budget was exceeded")

        def close(self):
            self.closed = True

    body = Body()
    headers = {"content-encoding": "gzip"} if kind == "decoded" else {}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, headers=headers, stream=body))) as client:
        with pytest.raises(network.BodyLimit):
            sites.get_page(client, site, site.base)
    assert body.closed


def test_browser_proxy_filters_the_requested_host_before_resolving(monkeypatch):
    """DOCS-CRAWLER-EGRESS: non-page browser traffic cannot escape via SOCKS."""
    host = b"unconfigured.example"
    request = bytes([5, 1, 0, 5, 1, 0, 3, len(host)]) + host + bytes([1, 187])
    tunnel = object.__new__(browser._Tunnel)
    tunnel.rfile, tunnel.wfile = io.BytesIO(request), io.BytesIO()
    tunnel.request = SimpleNamespace(settimeout=lambda _: None)
    tunnel.server = SimpleNamespace(allowed=lambda url: sites.site_origin(sites.SITES["hotel"], url))
    monkeypatch.setattr(network, "resolve", lambda *a: pytest.fail("unconfigured browser host was resolved"))
    tunnel.handle()
    assert tunnel.wfile.getvalue()[2:4] == b"\x05\x02"


def test_document_download_stops_reading_when_its_byte_limit_is_reached(monkeypatch, docs_db):
    """DOCS-EAGER-RESPONSE: a document without Content-Length stops before parsing."""
    from contextlib import nullcontext

    from catix.docs import notes
    from catix.docs.sources import opendataloader, regulations

    url = "https://hotel.innopolis.university/upload/oversize.pdf"
    key = "test-oversize"
    monkeypatch.setattr(regulations, "all_docs", lambda: {key: {"url": url, "title": "PDF", "section": "test", "ext": "pdf"}})
    monkeypatch.setattr(regulations, "MAX_BYTES", 16)
    monkeypatch.setattr(opendataloader, "converted", lambda pdfs: nullcontext({}))
    monkeypatch.setattr(regulations, "to_pdf", lambda path: pytest.fail("oversized PDF reached the converter"))

    class Body(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            yield b"%PDF-1.4"
            yield b" " * 16
            pytest.fail("oversized document was buffered")

        def close(self):
            self.closed = True

    body = Body()
    stub_network(monkeypatch, lambda req: httpx.Response(200, stream=body))
    assert not regulations.read_new()
    assert body.closed and "byte limit" in notes.note(key)["skipped"] and not notes.has_text(key)


def test_calendar_does_not_follow_download_urls_from_other_providers(monkeypatch, docs_db):
    """DOCS-CRAWLER-EGRESS: metadata does not grant another host access."""
    from catix.docs.sources import academic_calendar

    docs_db.execute("INSERT INTO eduwiki_pages (pageid, ns, title, revid, wikitext) VALUES (10, 0, %s, 11, %s)",
                    (academic_calendar.PAGE, "[https://disk.yandex.ru/d/catix-test BS 2026/2027]"))

    def respond(request):
        assert request.url.host == "cloud-api.yandex.net"
        return httpx.Response(200, json={"file": "https://unconfigured.example/curriculum.pdf"})

    stub_network(monkeypatch, respond)
    with pytest.raises(network.DestinationDenied):
        academic_calendar.fetch()


def test_browser_checks_a_same_origin_redirect_before_continuing_request(monkeypatch):
    """DOCS-LIVE-PATH-POLICY: Chromium document redirects also pass the path gate."""
    site = sites.SITES["my"]
    initial = site.base + "store"
    forbidden = site.base + "store/%2e%2e/event/my"
    admitted = []

    class CDP:
        def on(self, name, fn):
            self.check = fn

        def send(self, command, params=None):
            if command == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main"}}}
            if command == "Fetch.continueRequest":
                admitted.append(params["requestId"])

    cdp = CDP()

    def navigate(url, **kwargs):
        for target in (url, forbidden):
            cdp.check({"request": {"url": target}, "frameId": "main", "requestId": target})

    documents = browser.Documents(SimpleNamespace(new_cdp_session=lambda _: cdp), SimpleNamespace(goto=navigate),
                                  sites.navigation_policy(site, initial))
    with pytest.raises(network.DestinationDenied):
        documents.goto(initial)
    assert admitted == [initial]
