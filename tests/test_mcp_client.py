"""Catix uses in-process MCP sessions without giving credentials to the model."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.transforms.search import BM25SearchTransform


@pytest.fixture
def mcp_connection(monkeypatch):
    from catix.innohassle import mcp_client

    server = FastMCP("test", transforms=[BM25SearchTransform(always_visible=["service_status"])])
    tokens, calls = [], []

    @server.tool
    def maps_rooms(query: str) -> dict:
        """Find rooms by number on the campus map."""
        calls.append(query)
        return {"data": [{"room": query}], "total": 1, "truncated": False}

    @server.tool
    def service_status() -> dict:
        return {"available": ["maps"], "unavailable": ["clubs"]}

    @asynccontextmanager
    async def connection(token):
        tokens.append(token)
        async with Client(server, cache=False) as client:
            yield client

    monkeypatch.setattr(mcp_client, "_connection", connection)
    return tokens, calls


def test_client_search_and_call_go_through_real_mcp_and_report_partial_catalogue(mcp_connection):
    from catix.innohassle import mcp_client

    found = mcp_client.request_sync("search_tools", {"query": "rooms"}, "private-user-token")
    assert found["tools"][0]["name"] == "maps_rooms"
    assert found["tools"][0]["inputSchema"]["required"] == ["query"]
    assert found["services"]["unavailable"] == ["clubs"]
    result = mcp_client.request_sync("call_tool", {"name": "maps_rooms", "arguments": {"query": "301"}}, "private-user-token")
    assert result["data"] == [{"room": "301"}]
    assert mcp_connection == (["private-user-token", "private-user-token"], ["301"])
    assert "private-user-token" not in str(found) + str(result)


def test_async_client_handles_simultaneous_users_without_shared_credentials(mcp_connection):
    from catix.innohassle import mcp_client

    async def run():
        return await asyncio.gather(*(mcp_client.request("call_tool", {"name": "maps_rooms", "arguments": {"query": room}}, token)
                                      for room, token in [("301", "user-a"), ("302", "user-b")]))

    results = asyncio.run(run())
    assert {r["data"][0]["room"] for r in results} == {"301", "302"}
    assert sorted(mcp_connection[0]) == ["user-a", "user-b"]


def test_nested_catalogues_restore_the_outer_catalogue(monkeypatch):
    from catix.innohassle import mcp_client

    builds = []
    original = mcp_client.mcp_server.build_server

    async def build():
        server = await original()
        builds.append(server)
        return server

    monkeypatch.setattr(mcp_client.mcp_server, "build_server", build)

    async def run():
        async with mcp_client.catalogue():
            assert (await mcp_client.request("search_tools", {"query": "maps"}))["services"]["maps"]["registered"]
            async with mcp_client.catalogue():
                assert (await mcp_client.request("search_tools", {"query": "maps"}))["services"]["maps"]["registered"]
            assert (await mcp_client.request("search_tools", {"query": "maps"}))["services"]["maps"]["registered"]
        assert len(builds) == 2

    asyncio.run(run())


def test_api_lifespan_reuses_catalogue_and_stops_detached_answer_before_closing(monkeypatch):
    """Regression from private MCP review: detached answers must not outlive their runtime."""
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from catix.api import app as api, ask
    from catix.innohassle import mcp_client

    events = []
    original = mcp_client.mcp_server.build_server

    async def build():
        events.append("build")
        return await original()

    @asynccontextmanager
    async def memory():
        try:
            yield
        finally:
            events.append("memory closed")

    @asynccontextmanager
    async def public_lifespan(app):
        yield

    monkeypatch.setattr(mcp_client.mcp_server, "build_server", build)
    monkeypatch.setattr(ask, "memory", memory)
    monkeypatch.setattr(api, "public_mcp", SimpleNamespace(lifespan=public_lifespan))
    app = FastAPI(lifespan=api.lifespan)
    app.add_middleware(api._PrivateMCPContext)

    @app.get("/search")
    async def search():
        result = await mcp_client.request("search_tools", {"query": "maps"})
        return {"registered": result["services"]["maps"]["registered"]}

    @app.post("/detached")
    async def detached():
        started = asyncio.Event()

        async def answer():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                result = await mcp_client.request("search_tools", {"query": "maps"})
                if result["services"]["maps"]["registered"]:
                    events.append("answer stopped")

        task = asyncio.create_task(answer())
        ask.background.add(task)
        task.add_done_callback(ask.background.discard)
        await started.wait()
        return {}

    with TestClient(app) as client:
        assert client.get("/search").json() == {"registered": True}
        assert client.get("/search").json() == {"registered": True}
        assert client.post("/detached").status_code == 200
        assert events == ["build"]
    assert events == ["build", "answer stopped", "memory closed"]


def test_mutation_validation_is_definite_refusal_before_upstream(monkeypatch, caplog):
    from catix.innohassle import client as api, mcp_client, mcp_server

    reads, writes = [], []
    monkeypatch.setattr(mcp_server.token_verifier, 'claims',
                        lambda token: {'uid': 'owner'} if token == 'ih' else None)
    monkeypatch.setattr(api, 'can_book_room', lambda *a: reads.append(a) or (True, None))
    monkeypatch.setattr(api, 'room_bookings', lambda *a, **kw: reads.append((a, kw)) or [])
    monkeypatch.setattr(api, 'book_room', lambda *a: writes.append(a) or {'outlook_booking_id': 'booking'})
    valid = {'room_id': 'r', 'day': '2099-01-01', 'time_from': '10:30',
             'time_to': '11:30', 'title': 'Study'}

    async def run():
        async with mcp_client.catalogue():
            result = await mcp_client.request('call_tool', {'name': 'rooms_book_room', 'arguments': {
                **valid, 'time_to': '10:00', 'title': 'private-input-secret'}}, 'ih')
            assert result['done'] is False and result['code'] == 'invalid_arguments'
            assert not reads and not writes
            allowed = await mcp_client.request('call_tool', {
                'name': 'rooms_book_room', 'arguments': valid}, 'ih')
            assert allowed['done'] is True

    asyncio.run(run())
    assert len(reads) == 2 and len(writes) == 1
    assert reads == [('ih', 'r', *writes[0][3:]), (('ih', *writes[0][3:]), {'room_id': 'r'})]
    assert 'private-input-secret' not in caplog.text


def test_mutation_transport_failure_is_unknown_and_not_retryable(monkeypatch):
    from catix.innohassle import mcp_client

    attempted = []

    @asynccontextmanager
    async def broken(token, *, sport_token=None):
        attempted.append((token, sport_token))
        raise RuntimeError("private-token internal diagnostic")
        yield

    monkeypatch.setattr(mcp_client, "_connection", broken)
    result = mcp_client.request_sync("call_tool", {"name": "sport_sport_checkin", "arguments": {"training_id": 11}},
                                     "private-token", sport_token="sport-token")
    assert result["done"] is None and result["outcome"] == "unknown"
    assert "Do not retry automatically" in result["error"]
    assert "private-token" not in str(result) and "diagnostic" not in str(result)
    assert attempted == [("private-token", "sport-token")]


def test_mutation_protocol_error_after_execution_is_unknown(monkeypatch):
    from fastmcp.exceptions import ToolError
    from catix.innohassle import mcp_client

    writes = []
    server = FastMCP("uncertain", transforms=[BM25SearchTransform()])

    @server.tool
    def music_book_music_room() -> dict:
        writes.append("committed")
        raise ToolError("private-backend-diagnostic")

    @asynccontextmanager
    async def connection(token, **kwargs):
        async with Client(server, cache=False) as client:
            yield client

    monkeypatch.setattr(mcp_client, "_connection", connection)
    result = mcp_client.request_sync("call_tool", {"name": "music_book_music_room", "arguments": {}},
                                     "test-token")
    assert writes == ["committed"]
    assert result["done"] is None and result["outcome"] == "unknown"
    assert "Do not retry automatically" in result["error"] and "private-backend" not in str(result)


@pytest.mark.parametrize("value", [{"done": "true"}, {"done": True, "data": "x" * 40_001}])
def test_malformed_or_oversized_mutation_result_is_unknown_without_retry(monkeypatch, value):
    from types import SimpleNamespace
    from catix.innohassle import mcp_client

    called = []

    class Client:
        async def call_tool(self, method, arguments, **kwargs):
            called.append((method, arguments))
            return SimpleNamespace(is_error=False, data=value)

    @asynccontextmanager
    async def connection(token):
        yield Client()

    monkeypatch.setattr(mcp_client, "_connection", connection)
    result = mcp_client.request_sync("call_tool", {"name": "rooms_book_room", "arguments": {}}, "ih")
    assert result["done"] is None and result["outcome"] == "unknown"
    assert len(called) == 1


