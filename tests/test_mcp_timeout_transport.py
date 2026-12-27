"""Timeout provenance across the in-process MCP client boundary."""

import asyncio
from contextlib import asynccontextmanager
from threading import Event, Thread

import httpx
import httpx2
import pytest

from catix.innohassle import mcp_client, mcp_server


def test_actions_timeout_survives_real_mcp_with_actual_mock_http(monkeypatch):
    requests = []

    def respond(request):
        requests.append(request.url.path)
        raise httpx.ReadTimeout("private-body synthetic-token", request=request)

    from catix.innohassle import client as backend
    monkeypatch.setattr(backend, "_client", httpx.Client(
        base_url="https://maps.test/", transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(mcp_server.token_verifier, "claims", lambda token: {"uid": "owner"})
    async def run():
        async with mcp_client.catalogue():
            return await mcp_client.request("call_tool", {
                "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
            })

    result = asyncio.run(run())
    assert result.get("code") == "upstream_timeout"
    assert "timed out" in result["error"]
    assert requests == ["/maps/v0/scenes/areas/search"]


def test_mcp_transport_timeout_is_distinct_from_server_timeout(monkeypatch):
    @asynccontextmanager
    async def connection(token, **kwargs):
        class Client:
            async def call_tool(self, *args, **kw):
                raise TimeoutError("private transport diagnostic")
        yield Client()

    monkeypatch.setattr(mcp_client, "_connection", connection)
    result = asyncio.run(mcp_client.request("call_tool", {
        "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
    }))
    assert result.get("code") == "mcp_timeout"
    assert "private" not in str(result)


def test_mcp_deadline_is_classified_without_retry_and_cancellation_propagates(monkeypatch):
    calls = []

    @asynccontextmanager
    async def connection(token, **kwargs):
        class Client:
            async def call_tool(self, *args, **kw):
                calls.append("called")
                await asyncio.sleep(1)
        yield Client()

    monkeypatch.setattr(mcp_client, "_connection", connection)
    monkeypatch.setattr(mcp_client, "TIMEOUT", 0.01)
    result = asyncio.run(mcp_client.request("call_tool", {
        "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
    }))
    assert result.get("code") == "mcp_timeout"
    assert calls == ["called"]

    async def cancelled():
        task = asyncio.create_task(mcp_client.request("call_tool", {
            "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
        }))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancelled())


def test_deadline_returns_unknown_while_a_real_local_write_is_still_running(monkeypatch):
    from catix.innohassle import client as backend

    release = Event()
    writes = []
    monkeypatch.setattr(mcp_server.token_verifier, "claims", lambda token: {"uid": "owner"})
    monkeypatch.setattr(backend, "can_book_room", lambda *args: (True, None))
    monkeypatch.setattr(backend, "room_bookings", lambda *args, **kwargs: [])

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def book(*args):
            writes.append(args)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)
            return {"outlook_booking_id": "booking"}

        monkeypatch.setattr(backend, "book_room", book)
        async with mcp_client.catalogue():
            monkeypatch.setattr(mcp_client, "TIMEOUT", 0.5)
            request = asyncio.create_task(mcp_client.request("call_tool", {"name": "rooms_book_room", "arguments": {
                "room_id": "r", "day": "2099-01-01", "time_from": "10:30", "time_to": "11:30", "title": "Study",
            }}, "user-token"))
            try:
                await asyncio.wait_for(started.wait(), 1.5)
                done, _ = await asyncio.wait({request}, timeout=1.5)
                assert request in done, "The client waited for the synchronous tool to finish"
                assert request.result()["outcome"] == "unknown"
            finally:
                release.set()
                await request

    asyncio.run(run())
    assert len(writes) == 1


def test_sync_deadline_returns_before_local_write_finishes(monkeypatch):
    from catix.innohassle import client as backend

    started, release = Event(), Event()
    replies = []
    monkeypatch.setattr(mcp_server.token_verifier, "claims", lambda token: {"uid": "owner"})
    monkeypatch.setattr(backend, "can_book_room", lambda *args: (True, None))
    monkeypatch.setattr(backend, "room_bookings", lambda *args, **kwargs: [])

    def book(*args):
        started.set()
        assert release.wait(3)
        return {"outlook_booking_id": "booking"}

    monkeypatch.setattr(backend, "book_room", book)
    monkeypatch.setattr(mcp_client, "TIMEOUT", 0.5)
    caller = Thread(target=lambda: replies.append(mcp_client.request_sync("call_tool", {
        "name": "rooms_book_room", "arguments": {
            "room_id": "r", "day": "2099-01-01", "time_from": "10:30", "time_to": "11:30", "title": "Study",
        },
    }, "user-token")))
    caller.start()
    try:
        assert started.wait(1.5)
        caller.join(1.5)
        assert not caller.is_alive(), "The sync client waited for the synchronous tool to finish"
        assert replies[0]["outcome"] == "unknown"
    finally:
        release.set()
        caller.join()


def test_sync_call_propagates_loop_startup_failure(monkeypatch):
    """Regression from transport review: the deadline cannot arm if the worker has no event loop."""
    from concurrent.futures import Future

    def fail():
        raise OSError("cannot open wakeup socket")

    monkeypatch.setattr(asyncio.events, "new_event_loop", fail)
    reply = Future()

    def call():
        try:
            reply.set_result(mcp_client.request_sync("search_tools", {"query": "rooms"}))
        except BaseException as error:
            reply.set_exception(error)

    Thread(target=call, daemon=True).start()
    with pytest.raises(OSError, match="cannot open wakeup socket"):
        reply.result(timeout=2)


def test_sdk_request_timeout_code_is_classified_without_message_parsing(monkeypatch):
    from fastmcp import Client, FastMCP

    root = FastMCP("sdk-timeout")

    @root.tool
    async def call_tool(name: str, arguments: dict) -> dict:
        await asyncio.sleep(0.2)
        return {"ok": True}

    @asynccontextmanager
    async def connection(token, **kwargs):
        async with Client(root, timeout=0.01) as client:
            yield client

    monkeypatch.setattr(mcp_client, "_connection", connection)
    result = asyncio.run(mcp_client.request("call_tool", {
        "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
    }))
    assert result.get("code") == "mcp_timeout"
    assert "timed out" in result["error"]


def test_timeout_controls_and_lost_mutation_response_remain_conservative(monkeypatch, caplog):
    from types import SimpleNamespace

    class Client:
        async def call_tool(self, method, arguments, **kwargs):
            if arguments.get("name") == "maps_scenes_search_areas":
                return SimpleNamespace(is_error=False, data={"ok": True})
            raise httpx2.ReadTimeout("private lost response")

    @asynccontextmanager
    async def connection(token, **kwargs):
        yield Client()

    monkeypatch.setattr(mcp_client, "_connection", connection)
    read = asyncio.run(mcp_client.request("call_tool", {
        "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
    }))
    write = asyncio.run(mcp_client.request("call_tool", {
        "name": "sport_sport_checkin", "arguments": {"training_id": 11},
    }))
    assert read == {"ok": True}
    assert write["done"] is None and write["outcome"] == "unknown"
    assert "Do not retry automatically" in write["error"]
    assert "private" not in caplog.text + str(write)
