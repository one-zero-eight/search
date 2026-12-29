"""Exact archive previews: the metadata of the store, real ZIP decoder and synthetic HTTP."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
import httpx
from fastapi.testclient import TestClient

from catix.api import search
from catix.api.app import app
from catix.db.docs import DocHit, page as read_wiki_page
from catix.innohassle import token
from catix.settings import settings
from tests.test_archive_preview_download import zipped

AUTH = {"Authorization": "Bearer good"}
ARCHIVE = "https://innopolis.university/documents/programmes.zip"
PDF = b"%PDF-1.7\noriginal first member\n%%EOF"
MEMBER = "2026/Первая программа.pdf"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    from catix.docs.sources import network

    monkeypatch.setattr(settings, "archive_preview_cache", tmp_path / "api-cache")
    key = "rpd-" + hashlib.sha1(f"{ARCHIVE}/{MEMBER}".encode()).hexdigest()[:8] + "-first"
    digest = hashlib.sha256(PDF).hexdigest()
    path = f"course-programmes/{key}"
    hit = DocHit(id=1, path=path, seq=0, heading="Chapter", clause="", sha="chunk", text="Original text.", cites=[],
                 title="First programme", type="course-programme", trust="official", audience=[], resource=ARCHIVE,
                 status=None, review=None, source_warning=None, stale_after=None, issued=None, page_sha="a1b2c3d4e5f60718",
                 archive_member=MEMBER, archive_sha256=digest)
    hits = {path: hit}
    monkeypatch.setattr(search.doc_store, "page", lambda value: [hits[value]] if value in hits else [])
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "u1", "email": "a@innopolis.university"} if value == "good" else None)
    remote = {"body": zipped([("other.pdf", b"%PDF-1.7\nother"), (MEMBER, PDF)]), "status": 200, "redirects": {}}
    asked = []

    def handle(request):
        asked.append(request)
        url = str(request.url)
        if before := remote.get("before"):
            before(url)
        if target := remote["redirects"].get(url):
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(remote["status"], content=remote["body"])

    monkeypatch.setattr(network, "client", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handle), **kwargs))
    return SimpleNamespace(hit=hit, hits=hits, key=key, digest=digest, remote=remote, asked=asked,
                           params={"page": path, "revision": hit.page_sha})


def test_open_exact_archive_pdf(archive):
    response = TestClient(app).get("/search/archive-document", params=archive.params, headers=AUTH)
    assert response.status_code == 200
    assert response.content == PDF
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"].startswith("inline; filename*=UTF-8''%D0%9F")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in response.headers["cache-control"]


def test_cache_does_not_serve_a_blocked_source(archive):
    """Regression: secf_a1058b5e63bb35354b02d7e7."""
    from catix.docs.sources import sites

    client = TestClient(app)
    assert client.get("/search/archive-document", params=archive.params, headers=AUTH).content == PDF
    raw = sites.load_config()
    raw["blocked"].append("innopolis.university")
    sites.save_catalog(raw)

    assert client.get("/search/archive-document", params=archive.params, headers=AUTH).status_code == 404
    assert [str(request.url) for request in archive.asked] == [ARCHIVE]


def test_cache_does_not_serve_an_archive_from_a_revoked_redirect(archive):
    """Regression: secf_a1058b5e63bb35354b02d7e7, previously approved redirect provenance."""
    from catix.docs.sources import crawl, sites

    alias = "mirrors.example"
    redirected = f"https://{alias}/programmes.zip"
    raw = sites.load_config()
    provider = crawl.provider(ARCHIVE)
    record = raw["sites"][provider]
    record["aliases"] = [*record.get("aliases", []), alias]
    sites.save_catalog(raw)
    archive.remote["redirects"][ARCHIVE] = redirected
    client = TestClient(app)
    assert client.get("/search/archive-document", params=archive.params, headers=AUTH).content == PDF

    raw["blocked"].append(alias)
    sites.save_catalog(raw)
    response = client.get("/search/archive-document", params=archive.params, headers=AUTH)
    assert response.status_code == 502
    assert [str(request.url) for request in archive.asked] == [ARCHIVE, redirected, ARCHIVE]


def test_slow_preview_coalesces_same_archive_without_blocking_another(archive, monkeypatch):
    """Regression: secf_42c52213e018e098ac5b871b."""
    from catix.docs import preview_cache

    started = Event()
    pending = Event()
    release = Event()
    other_url = "https://innopolis.university/documents/other.zip"
    other_page = "course-programmes/another"
    archive.hits[other_page] = replace(archive.hit, path=other_page, resource=other_url)

    def stall(url):
        if url == ARCHIVE:
            started.set()
            assert release.wait(5)

    real_read = preview_cache.read

    def observe_pending(*args):
        try:
            return real_read(*args)
        except preview_cache.PreviewPending:
            if args[0] == ARCHIVE:
                pending.set()
            raise

    monkeypatch.setattr(preview_cache, "read", observe_pending)
    archive.remote["before"] = stall

    def open_pdf(params):
        return TestClient(app).get("/search/archive-document", params=params, headers=AUTH)

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(open_pdf, archive.params)
        try:
            assert started.wait(3)
            second = pool.submit(open_pdf, archive.params)
            assert pending.wait(3)
            other = pool.submit(open_pdf, {**archive.params, "page": other_page}).result(timeout=3)
            assert other.status_code == 200 and other.content == PDF
        finally:
            release.set()
        for result in (first.result(timeout=3), second.result(timeout=3)):
            assert result.status_code == 200 and result.content == PDF
    assert [str(request.url) for request in archive.asked] == [ARCHIVE, other_url]


def test_saturated_decoder_does_not_block_cached_preview(archive, monkeypatch):
    """Regression: secf_42c52213e018e098ac5b871b, bounded decoder admission."""
    from catix.docs import preview_cache

    monkeypatch.setattr(preview_cache, "MAX_WORKERS", 1)
    started = Event()
    release = Event()
    for name in ("slow", "cold"):
        path = f"course-programmes/{name}"
        archive.hits[path] = replace(archive.hit, path=path, resource=f"https://innopolis.university/{name}.zip")

    def open_pdf(params):
        return TestClient(app).get("/search/archive-document", params=params, headers=AUTH)

    assert open_pdf(archive.params).content == PDF

    def stall(url):
        if url.endswith("/slow.zip"):
            started.set()
            assert release.wait(5)

    archive.remote["before"] = stall
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(open_pdf, {**archive.params, "page": "course-programmes/slow"})
        try:
            assert started.wait(3)
            cold = pool.submit(open_pdf, {**archive.params, "page": "course-programmes/cold"}).result(timeout=3)
            assert cold.status_code == 503
            assert "retry-after" in cold.headers
            warm = pool.submit(open_pdf, archive.params).result(timeout=3)
            assert warm.status_code == 200 and warm.content == PDF
        finally:
            release.set()
        assert slow.result(timeout=3).status_code == 200
    assert all(not str(request.url).endswith("/cold.zip") for request in archive.asked)


def test_stale_revision_is_briefly_cached_as_unavailable(archive, monkeypatch):
    """Regression: secf_42c52213e018e098ac5b871b, repeated stale requests."""
    from catix.docs import preview_cache

    original = archive.remote["body"]
    archive.remote["body"] = zipped([(MEMBER, b"%PDF-1.7\nreplacement revision")])
    client = TestClient(app)
    for _ in range(2):
        assert client.get("/search/archive-document", params=archive.params, headers=AUTH).status_code == 404
    assert len(archive.asked) == 1

    monkeypatch.setattr(preview_cache, "MISS_TTL", 0)
    archive.remote["body"] = original
    response = client.get("/search/archive-document", params=archive.params, headers=AUTH)
    assert response.status_code == 200 and response.content == PDF
    assert len(archive.asked) == 2


@pytest.mark.parametrize("problem", ["server_error", "not_archive", "unsafe_archive"])
def test_download_failures_have_a_safe_http_error(archive, problem):
    if problem == "server_error":
        archive.remote["status"] = 503
    elif problem == "not_archive":
        archive.remote["body"] = b"<html>Login</html>"
    else:
        archive.remote["body"] = zipped([(MEMBER, PDF), ("../escape.pdf", PDF)])
    response = TestClient(app).get("/search/archive-document", params=archive.params, headers=AUTH)
    assert response.status_code == 502
    assert response.json()["detail"] == "The archive could not be downloaded or opened"
    assert len(archive.asked) == 1


@pytest.mark.parametrize("error,status", [(httpx.ReadTimeout("private path"), 504), (PermissionError("private path"), 503)])
def test_timeout_and_cache_error_are_not_internal_server_errors(archive, monkeypatch, error, status):
    from catix.docs import preview_cache

    def fail(*args):
        raise error

    monkeypatch.setattr(preview_cache, "read", fail)
    response = TestClient(app).get("/search/archive-document", params=archive.params, headers=AUTH)
    assert response.status_code == status
    assert "private path" not in response.text


def test_search_and_answer_sources_keep_the_exact_member(archive, monkeypatch):
    from catix.agent.sources import Collector, cite

    expected = {**archive.params, "member": MEMBER}
    monkeypatch.setattr(search.doc_store, "search", lambda *args, **kwargs: [archive.hit])
    monkeypatch.setattr(search, "_chats", lambda *args, **kwargs: [])  # the documents only, whatever chats the local database holds
    monkeypatch.setattr(search.settings, "reranker_route", None)  # each source keeps its own order: no reranker call
    response = TestClient(app).get("/search/search", params={"query": "programme", "response_types": "pdf"}, headers=AUTH)
    card = response.json()["responses"][0]["source"]
    assert card.get("archive_document") == expected
    assert card["url"] == ARCHIVE

    runtime = SimpleNamespace(state={"sources": {}}, config={"configurable": {"thread_id": "archive-card"}})
    collector = Collector(runtime)
    ref = collector.add_wiki(archive.hit)
    assert collector.new[ref]["archive_document"] == expected
    saved = cite(f"Programme [{ref}].", collector.new).sources[0].model_dump()
    assert saved["archive_document"] == expected
    assert "file" not in saved["archive_document"]
    assert saved["url"] == ARCHIVE


@pytest.mark.parametrize("change", ["file_changed", "file_missing", "index_changed", "wrong_revision", "wrong_digest"])
def test_never_substitute_a_different_member_or_revision(archive, change):
    params = dict(archive.params)
    if change == "file_changed":
        archive.remote["body"] = zipped([(MEMBER, b"%PDF-1.7\nnew version\n%%EOF")])
    elif change == "file_missing":
        archive.remote["body"] = zipped([("other.pdf", PDF)])
    elif change == "index_changed":
        archive.hit.page_sha = "f" * 16  # (the page was indexed again: the old revision is gone)
    elif change == "wrong_revision":
        params["revision"] = "f" * 16
    else:
        archive.hit.archive_sha256 = "f" * 63  # (not a digest: closed)
    response = TestClient(app).get("/search/archive-document", params=params, headers=AUTH)
    assert response.status_code == 404
    assert "unavailable" in response.json()["detail"]


def test_authentication_precedes_lookup(archive, monkeypatch):
    monkeypatch.setattr(search.doc_store, "page", lambda value: pytest.fail("must authenticate first"))
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert TestClient(app).get("/search/archive-document", params=archive.params, headers=headers).status_code == 401


@pytest.mark.parametrize("page", ["../outside.md"])
def test_unknown_page_is_not_found_and_downloads_nothing(archive, page):
    response = TestClient(app).get("/search/archive-document", params={**archive.params, "page": page}, headers=AUTH)
    assert response.status_code == 404
    assert not archive.asked


def test_non_pdf_is_not_served_even_with_a_matching_digest(archive):
    body = b"<html>Not a PDF</html>"
    archive.remote["body"] = zipped([(MEMBER, body)])
    archive.hit.archive_sha256 = hashlib.sha256(body).hexdigest()
    assert TestClient(app).get("/search/archive-document", params=archive.params, headers=AUTH).status_code == 404


def test_saved_answer_sources_keep_their_identity_when_the_page_is_indexed_again(archive):
    from catix.agent.sources import Collector, cite
    from catix.api.schemas import AskResponses

    collector = Collector(SimpleNamespace(state={"sources": {}}, config={}))
    ref = collector.add_wiki(archive.hit)
    cited = cite(f"Answer [{ref}].", collector.new)
    response = AskResponses(query="programme", answer=cited.answer, sources=cited.sources, messages=[])
    saved = response.model_dump_json()
    archive.hit.page_sha = "e" * 16
    restored = AskResponses.model_validate_json(saved)
    descriptor = restored.sources[0].archive_document
    assert descriptor is not None
    assert descriptor.revision == archive.params["revision"]
    assert TestClient(app).get("/search/archive-document", params={"page": descriptor.page, "revision": descriptor.revision}, headers=AUTH).status_code == 404


def test_real_sql_index_to_archive_preview(archive, monkeypatch):
    """An opt-in disposable PostgreSQL; real store writer, DocHit query and HTTP endpoint."""
    import psycopg
    from psycopg.rows import dict_row
    from catix.db import pg
    from catix.docs import store
    from catix.docs.chunks import cut
    from tests.conftest import DOCS_SCHEMA

    url = os.environ.get("ARCHIVE_PREVIEW_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires a disposable ARCHIVE_PREVIEW_TEST_DATABASE_URL")
    document = store.Document(
        path=archive.hit.path,
        meta={"type": "course-programme", "title": "First programme", "resource": ARCHIVE, "archive_member": MEMBER,
              "archive_sha256": archive.digest, "sources": [{"resource": ARCHIVE, "id": archive.digest[:12]}]},
        body="# First programme\n\nOriginal text.\n")
    revision = store.fingerprint(document)
    with psycopg.connect(url, row_factory=dict_row) as conn:
        # TEMP tables shadow any public names and disappear on close.
        conn.execute(DOCS_SCHEMA)
        store.write_page(conn, document, revision, cut(document.body))

        @contextmanager
        def connection():
            yield conn

        monkeypatch.setattr(pg, "connection", connection)
        monkeypatch.setattr(search.doc_store, "page", read_wiki_page)
        hits = read_wiki_page(document.path)
        assert hits[0].page_sha == revision and (hits[0].archive_member, hits[0].archive_sha256) == (MEMBER, archive.digest)
        source = search.to_source(hits[0])
        assert source.archive_document.page == document.path
        response = TestClient(app).get("/search/archive-document", params={"page": document.path, "revision": revision}, headers=AUTH)
        assert response.status_code == 200 and response.content == PDF
        assert TestClient(app).get("/search/archive-document", params={"page": "regulations/none", "revision": revision}, headers=AUTH).status_code == 404
