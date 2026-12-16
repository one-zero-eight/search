import httpx
import pytest

from catix.docs import build
from catix.docs.sources import guide
from catix.docs.store import Document


REMOTE_MARKDOWN = """import { Example } from \"./Example\";

## Guide title

Paragraph with a [relative link](/account/apps).

### Section

Useful details.

<div className=\"not-prose\">
  <RequireAuth><PrivateList /></RequireAuth>
</div>
"""


def _client(monkeypatch, response_for):
    real_client = httpx.Client

    def make_client(*, timeout):
        def respond(request):
            return response_for(request)

        return real_client(transport=httpx.MockTransport(respond), timeout=timeout)

    monkeypatch.setattr(guide.httpx, "Client", make_client)


def test_website_and_local_guides_are_compiled_for_both_languages(monkeypatch):
    urls = []

    def respond(request):
        urls.append(str(request.url))
        return httpx.Response(200, text=REMOTE_MARKDOWN)

    _client(monkeypatch, respond)
    documents, keep = guide.compile_all()

    assert keep == ()
    assert [doc.path for doc in documents] == sorted(
        f"guide/{topic}.{lang}"
        for topic in (*guide.LINKS,)
        for lang in ("ru", "en")
    )
    remote = next(doc for doc in documents if doc.path == "guide/how-it-works.ru")
    assert remote.meta["title"] == "Guide title"
    assert remote.meta["resource"] == guide.LINKS["how-it-works"]
    assert "# Guide title" in remote.body
    assert "## Section" in remote.body
    assert "https://innohassle.ru/account/apps" in remote.body
    assert "PrivateList" not in remote.body and "./Example" not in remote.body
    assert len(urls) == 4
    assert all(url.endswith(("/how-it-works.mdx", "/how-it-works.ru.mdx", "/mcp.mdx", "/mcp.ru.mdx")) for url in urls)


def test_unavailable_website_pages_are_kept_out_of_pruning(monkeypatch):
    def respond(request):
        if request.url.path.endswith("/mcp.ru.mdx"):
            return httpx.Response(503, request=request)
        return httpx.Response(200, text=REMOTE_MARKDOWN)

    _client(monkeypatch, respond)
    documents, keep = guide.compile_all()

    assert "guide/mcp.ru" in keep
    assert not any(doc.path == "guide/mcp.ru" for doc in documents)
    assert "guide/mcp.en" not in keep


def test_failed_refresh_retains_the_existing_indexed_document(docs_db, monkeypatch):
    from catix.docs import store

    previous = Document(
        "guide/mcp.ru",
        {"title": "Existing MCP guide", "type": "guide"},
        "# Existing MCP guide\n\n## Sign in\n\nExisting indexed instructions.\n",
    )
    store.sync("guide/", [previous])

    def unavailable(request):
        return httpx.Response(503, request=request)

    _client(monkeypatch, unavailable)
    documents, keep = guide.compile_all()
    store.sync("guide/", documents, keep)

    row = docs_db.execute("SELECT title FROM documents WHERE path = %s", ("guide/mcp.ru",)).fetchone()
    assert row["title"] == "Existing MCP guide"


@pytest.mark.parametrize("name, text, message", [
    ("x.md", "# T\n", "guide file name"),
    ("telegram.ru.md", "no title\n", "without a # title"),
    ("other.ru.md", "# T\n", "without a link"),
])
def test_a_broken_local_guide_is_refused(tmp_path, monkeypatch, name, text, message):
    (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(guide, "FOLDER", tmp_path)
    with pytest.raises(ValueError, match=message):
        guide.compile_all()


def test_a_malformed_website_page_is_kept_out_of_pruning(monkeypatch):
    def respond(request):
        text = "Unexpected MDX" if request.url.path.endswith("/mcp.mdx") else REMOTE_MARKDOWN
        return httpx.Response(200, text=text)

    _client(monkeypatch, respond)
    documents, keep = guide.compile_all()

    assert "guide/mcp.en" in keep
    assert not any(doc.path == "guide/mcp.en" for doc in documents)
