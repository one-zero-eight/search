"""DeepSeek Search & Fetch: HTTP contracts, wiki first, official sites, citations, budgets, cache and failures."""

import base64
import json
import socket
import threading
from types import SimpleNamespace

import httpx
import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import SecretStr, ValidationError

from catix.agent import sources, web_tools
from catix.agent.core import SourcesMiddleware
from catix.settings import Settings, settings
from tests.test_calendar_approval import call
from tests.test_roles import ScriptedModel

NEWS = "https://media.innopolis.university/news/new-building"
BLOG = "https://blog.example.com/innopolis"


def _runtime(*done: str, known: dict | None = None, query: str = "новый корпус"):
    """A tool's runtime after the tools `done` returned."""
    messages = [HumanMessage(f"Поиск в интернете: {query}")]
    for i, name in enumerate(done):
        artifact = {"public_result_urls": [NEWS]} if name == "search_web" else None
        messages.append(ToolMessage(content="{}", tool_call_id=f"c{i}", name=name, artifact=artifact))
    return SimpleNamespace(state={"messages": messages, "sources": known or {}}, config={"configurable": {"thread_id": "web"}},
                           tool_call_id="now", context=None)  # fmt: skip


def _out(command) -> tuple[dict, dict, dict | None]:
    message = command.update["messages"][0]
    return json.loads(message.content), command.update["sources"], message.artifact


@pytest.fixture
def deepseek(monkeypatch):
    asked: list[tuple[str, dict]] = []

    def fake(request):
        path, body = request.url.path, json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer sk-test"
        asked.append((path, body))
        if path == "/v1/tools/search":
            return httpx.Response(200, json={"results": [
                {"title": "Новый корпус", "url": NEWS, "summary": "Корпус откроется 1 декабря.", "content": "", "date": "2026-11-01T10:00:00Z", "rerank_score": 2.4},
                {"title": "Blog", "url": BLOG, "snippet": "Слухи о корпусе.", "date": None, "rerank_score": 1.8},
            ]})  # fmt: skip
        assert path == "/v1/tools/fetch"
        assert body == {"url": NEWS}, "Fetch gets only the URL, never the user's messages"
        return httpx.Response(200, json={"title": "Новый корпус", "content": "Корпус откроется 1 декабря, в 10:00."})

    monkeypatch.setattr(settings, "deepseek_api_key", SecretStr("sk-test"))
    monkeypatch.setattr(web_tools, "_down", (0.0, ""))
    with httpx.Client(base_url="https://api.deepseek.com", transport=httpx.MockTransport(fake)) as client:
        monkeypatch.setattr(web_tools, "_client", lambda: client)
        yield asked


@tool
def search() -> str:
    """Search the private knowledge base for this question."""
    return "Private attachment reference 7A9B"


def _graph(*replies):
    return create_agent(ScriptedModel(responses=[call("search", {}, "local"), *replies, AIMessage("Готово.")]),
                        [search, *web_tools.WEB_TOOLS], middleware=[SourcesMiddleware()])


def _answers(graph, question):
    result = graph.invoke({"messages": [HumanMessage(question)]})
    return {m.tool_call_id: json.loads(m.content) for m in result["messages"]
            if isinstance(m, ToolMessage) and m.name in web_tools.NAMES}


def test_only_the_public_query_from_the_user_reaches_deepseek(deepseek):
    """Scan secf_abc62e2890cd8e181a74508e: private tool context cannot become the outbound query."""
    private = "Private attachment reference 7A9B"
    public = "campus building opening"
    graph = _graph(call("search_web", {"query": private, "anywhere": True}, "private"),
                   call("search_web", {"query": public, "anywhere": True}, "public"))
    results = _answers(graph, f"Web search: {public}")
    assert "error" in results["private"] and private not in results["private"]["error"]
    assert results["public"]["results"][0]["url"] == NEWS
    assert [body["query"] for _, body in deepseek] == [public]


def test_generic_user_text_does_not_authorize_sending_it(deepseek):
    """Scan secf_abc62e2890cd8e181a74508e: matching ordinary question text is not web consent."""
    question = "summarize the private reference"
    graph = _graph(call("search_web", {"query": question, "anywhere": True}, "web"))
    assert "DeepSeek" in _answers(graph, question)["web"]["error"] and not deepseek


def test_parallel_searches_reserve_only_the_remaining_slot(deepseek):
    """Scan secf_7942a9f362baef7760e03ac8: two siblings must not use the same remaining search."""
    query = "parallel research topic"
    args = {"query": query, "anywhere": True}
    batch = AIMessage("", tool_calls=[
        {"name": "search_web", "args": {"query": query}, "id": "admitted"},
        {"name": "search_web", "args": args, "id": "over-quota"},
    ])
    graph = _graph(call("search_web", args, "prior"), batch)
    results = _answers(graph, f"Search the web for {query}")
    assert results["admitted"]["results"] and "No more web searches" in results["over-quota"]["error"]
    assert all(body["query"] == query or body["query"].startswith(f"{query} site:") for _, body in deepseek)


def test_parallel_page_reads_reserve_only_one_slot(deepseek):
    """Scan secf_7942a9f362baef7760e03ac8: even when two found URLs are eligible, only one fetch is dispatched."""
    query = "public conference news"
    batch = AIMessage("", tool_calls=[
        {"name": "read_web_page", "args": {"url": NEWS}, "id": "admitted"},
        {"name": "read_web_page", "args": {"url": BLOG}, "id": "over-quota"},
    ])
    graph = _graph(call("search_web", {"query": query, "anywhere": True}, "web"), batch)
    results = _answers(graph, f"Web search: {query}")
    assert results["admitted"]["url"] == NEWS and "No more web reads" in results["over-quota"]["error"]
    assert [body["url"] for path, body in deepseek if path.endswith("/fetch")] == [NEWS]


def test_the_web_is_searched_only_after_the_knowledge_base(deepseek):
    payload, new, _ = _out(web_tools.search_web.func("новый корпус Иннополис", _runtime()))
    assert payload == {"error": web_tools.WIKI_FIRST} and not new and not deepseek
    payload, _, _ = _out(web_tools.search_web.func("новый корпус", _runtime("search", "search_web", "search_web")))
    assert "No more web searches" in payload["error"] and not deepseek


def test_a_web_search_keeps_to_the_official_sites_and_gives_refs(deepseek):
    payload, new, artifact = _out(web_tools.search_web.func("новый корпус", _runtime("search")))
    queries = [body["query"] for _, body in deepseek]
    assert all(q.startswith("новый корпус site:") and len(q) <= 128 for q in queries)
    assert {word.removeprefix("site:") for q in queries for word in q.split() if word.startswith("site:")} == set(web_tools.OFFICIAL_SITES)
    assert [(r["url"], r["official_site"], r["date"]) for r in payload["results"]] == [(NEWS, True, "2026-11-01")]
    ref = payload["results"][0]["ref"]
    assert new[ref] == {"key": f"web:{NEWS}", "web": True, "title": "Новый корпус", "link": NEWS, "official_site": True}
    assert artifact["relevant"] == [ref]

    payload, _, _ = _out(web_tools.search_web.func("новый корпус", _runtime("search"), anywhere=True))
    assert deepseek[-1] == ("/v1/tools/search", {"query": "новый корпус", "count": web_tools.MAX_RESULTS, "need_content": False})
    assert [r["official_site"] for r in payload["results"]] == [True, False] and "may be wrong" in payload["note"]


@pytest.mark.parametrize(("query", "anywhere"), [("", False), ("я" * 129, True)])
def test_invalid_queries_are_refused_without_truncation_or_a_request(deepseek, query, anywhere):
    payload, _, _ = _out(web_tools.search_web.func(query, _runtime("search"), anywhere=anywhere))
    assert "nonblank search query" in payload["error"] and not deepseek


def test_official_results_are_filtered_deduplicated_and_ranked_before_the_limit(monkeypatch, deepseek):
    requests = []

    def respond(request):
        requests.append(request)
        hits = [{"url": BLOG, "rerank_score": 3}] * web_tools.MAX_RESULTS
        hits += [{"url": f"https://innopolis.ru/news/{i}", "summary": "я" * 1000, "rerank_score": i / 10} for i in range(8)]
        return httpx.Response(200, json={"results": hits})

    with httpx.Client(base_url=web_tools.DEEPSEEK, transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(web_tools, "_client", lambda: client)
        payload, known, _ = _out(web_tools.search_web.func("новости", _runtime("search", query="новости")))
        assert payload["total"] == len(known) == web_tools.MAX_RESULTS
        assert [r["url"] for r in payload["results"]] == [f"https://innopolis.ru/news/{i}" for i in range(7, 2, -1)]
        assert all(r["text"] == "я" * web_tools.TEXT_CHARS + " [...cut]" for r in payload["results"])
        count = len(requests)
        cached, _, _ = _out(web_tools.search_web.func("новости", _runtime("search", known=known, query="новости")))
        assert cached == payload and len(requests) == count


@pytest.mark.parametrize("status", [429])
def test_provider_failures_pause_requests_but_keep_cached_results(monkeypatch, deepseek, status):
    first, known, _ = _out(web_tools.search_web.func("cached", _runtime("search", query="cached"), anywhere=True))
    requests = []

    def fail(request):
        requests.append(request)
        return httpx.Response(status, json={"error": {"message": "private provider diagnostic"}})

    with httpx.Client(base_url=web_tools.DEEPSEEK, transport=httpx.MockTransport(fail)) as client:
        monkeypatch.setattr(web_tools, "_client", lambda: client)
        failed, _, _ = _out(web_tools.search_web.func("fails", _runtime("search", query="fails"), anywhere=True))
        assert "error" in failed and "private provider diagnostic" not in failed["error"]
        cached, _, _ = _out(web_tools.search_web.func("cached", _runtime("search", known=known, query="cached"), anywhere=True))
        assert cached == first
        paused, _, _ = _out(web_tools.search_web.func("another", _runtime("search", query="another"), anywhere=True))
        assert paused == failed and len(requests) == 1


@pytest.mark.parametrize("status", [404])
def test_fetch_page_failure_does_not_disable_other_searches(monkeypatch, deepseek, status):
    known = {"m3": {"key": f"web:{NEWS}", "web": True, "title": "Новый корпус", "link": NEWS, "official_site": True}}

    def respond(request):
        return httpx.Response(status if request.url.path.endswith("/fetch") else 200, json={"results": []})

    with httpx.Client(base_url=web_tools.DEEPSEEK, transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(web_tools, "_client", lambda: client)
        payload, _, _ = _out(web_tools.read_web_page.func(NEWS, _runtime("search_web", known=known)))
        assert "page could not be read" in payload["error"]
        payload, _, _ = _out(web_tools.search_web.func("another", _runtime("search", query="another"), anywhere=True))
        assert payload["total"] == 0 and "error" not in payload


def test_only_a_page_the_search_found_is_read(deepseek):
    known = {"m3": {"key": f"web:{NEWS}", "web": True, "title": "Новый корпус", "link": NEWS, "official_site": True}}
    payload, _, _ = _out(web_tools.read_web_page.func("https://evil.example.com/page", _runtime("search_web", known=known)))
    assert "Only a page that search_web found" in payload["error"] and not deepseek
    payload, _, _ = _out(web_tools.read_web_page.func(NEWS, _runtime(known=known)))
    assert "Only a page that search_web found" in payload["error"] and not deepseek
    payload, new, _ = _out(web_tools.read_web_page.func(NEWS, _runtime("search_web", known=known)))
    assert payload["ref"] == "m3" and "1 декабря" in payload["text"] and not new, "the same page keeps its ref"
    assert deepseek == [("/v1/tools/fetch", {"url": NEWS})]
    payload, _, _ = _out(web_tools.read_web_page.func(NEWS, _runtime("search_web", "read_web_page", known=known)))
    assert "No more web reads" in payload["error"]


@pytest.mark.parametrize("content", ["page " * 1000])
def test_fetch_handles_empty_pages_and_bounds_the_text(monkeypatch, deepseek, content):
    known = {"m3": {"key": f"web:{NEWS}", "web": True, "title": "Новый корпус", "link": NEWS, "official_site": True}}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"title": "Page", "content": content}))
    with httpx.Client(base_url=web_tools.DEEPSEEK, transport=transport) as client:
        monkeypatch.setattr(web_tools, "_client", lambda: client)
        payload, _, _ = _out(web_tools.read_web_page.func(NEWS, _runtime("search_web", known=known)))
        if content:
            assert payload["ref"] == "m3" and payload["text"] == content[:web_tools.PAGE_CHARS].rstrip() + " [...cut]"
        else:
            assert "page could not be read" in payload["error"]


def test_a_web_source_names_its_site_and_one_off_the_official_ones_is_from_the_web():
    registry = {
        "m0": {"key": f"web:{NEWS}", "web": True, "title": "Новый корпус", "link": NEWS, "official_site": True},
        "m1": {"key": f"web:{BLOG}", "web": True, "title": "Blog", "link": BLOG, "official_site": False},
    }
    cited = sources.cite("Корпус откроется 1 декабря [m0], а в блоге пишут иначе [m1].", registry)
    assert cited.answer == "Корпус откроется 1 декабря [1], а в блоге пишут иначе [2]."
    assert [(source.number, source.title, source.url, source.kind, source.official) for source in cited.sources] == [
        (1, "Новый корпус", NEWS, "web", True), (2, "Blog", BLOG, "web", False),
    ]


@pytest.mark.parametrize(("url", "official"), [
    ("https://innopolis.university/abiturientam", True), ("https://innopolis.university.evil.com/x", False),
])  # fmt: skip
def test_the_official_sites_are_the_universitys_and_the_citys_with_their_subdomains(url, official):
    assert web_tools.official(url) is official


@pytest.mark.parametrize("url", ["http://bot:hunter2@host-without-port"])
def test_a_proxy_that_is_not_an_http_one_stops_the_start_without_showing_its_password(url):
    with pytest.raises(ValidationError, match="DEEPSEEK_PROXY is an HTTP proxy") as e:
        Settings(_env_file=None, deepseek_proxy=url)  # type: ignore[call-arg]
    assert "hunter2" not in str(e.value) and "u:p" not in str(e.value)


def _proxy(reply: bytes | None) -> tuple[str, list[bytes]]:
    """A proxy on 127.0.0.1 that keeps what it is asked and answers `reply`; None: nobody listens on its port."""
    server = socket.create_server(("127.0.0.1", 0))
    port, seen = server.getsockname()[1], []
    if reply is None:
        server.close()
        return f"http://bot:secret@127.0.0.1:{port}", seen

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                seen.append(conn.recv(4096))
                conn.sendall(reply)

    threading.Thread(target=serve, daemon=True).start()
    return f"http://bot:secret@127.0.0.1:{port}", seen


@pytest.mark.parametrize("reply", [None], ids=["nobody"])
def test_deepseek_is_asked_through_the_proxy_and_one_that_does_not_work_stops_the_web_for_a_while(monkeypatch, reply):
    url, seen = _proxy(reply)
    monkeypatch.setattr(settings, "deepseek_api_key", SecretStr("sk-test"))
    monkeypatch.setattr(settings, "deepseek_proxy", SecretStr(url))
    monkeypatch.setattr(settings, "redis_url", None)  # (nothing cached)
    monkeypatch.setattr(web_tools, "_down", (0.0, ""))
    web_tools._client.cache_clear()
    try:
        payload, _, _ = _out(web_tools.search_web.func("новый корпус", _runtime("search")))
        assert payload == {"error": "The web search is not available now (it cannot be reached): report without it."}
        if reply is not None:
            assert seen[0].startswith(b"CONNECT api.deepseek.com:443 ")
            assert b"Proxy-Authorization: Basic " + base64.b64encode(b"bot:secret") in seen[0]
        payload, _, _ = _out(web_tools.search_web.func("другой запрос", _runtime("search", query="другой запрос")))
        assert "cannot be reached" in payload["error"] and len(seen) == (0 if reply is None else 1), "not asked again yet"
    finally:
        web_tools._client.cache_clear()
