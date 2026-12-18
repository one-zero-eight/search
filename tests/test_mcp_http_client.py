"""Exercise Catix's configured HTTP client branch against the actual adapter ASGI app."""

import asyncio
import json

import httpx2
import pytest
from fastmcp.utilities.asgi_transport import StreamingASGITransport, run_asgi_lifespan
from opentelemetry import baggage, context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from catix.agent import tracing
from catix.innohassle import mcp_client, mcp_server, token
from catix.settings import settings
from tests.test_mcp_server import policy  # noqa: F401 - reviewed synthetic upstream fixture


@pytest.fixture
def exported_spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_provider", provider)
    return exporter.get_finished_spans


def test_private_mcp_traces_real_tool_call_through_its_http_boundary(policy, monkeypatch, exported_spans):
    wire = []
    original = mcp_client._http_client
    endpoint = "http://127.0.0.1/mcp"
    adapter_token, sport_token = "trace-test-account-token", "trace-test-sport-token"
    query = f"trace-test-room {adapter_token} {sport_token}"
    monkeypatch.setattr(settings, "innohassle_mcp_url", endpoint)
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "trace-test-account"} if value == adapter_token else None)

    class RecordWire(StreamingASGITransport):
        async def handle_async_request(self, request):
            wire.append((request.headers, await request.aread()))
            return await super().handle_async_request(request)

    async def run():
        async with mcp_server.adapter() as root:
            app = root.http_app(stateless_http=True, middleware=list(mcp_server._ADAPTER_HTTP_MIDDLEWARE))
            monkeypatch.setattr(mcp_client, "_http_client", lambda **kwargs: original(transport=RecordWire(app), **kwargs))
            async with run_asgi_lifespan(app):
                handle = context.attach(baggage.set_baggage("private", "trace-test-baggage"))
                try:
                    with tracing.question("trace-chat", None, "Find a room"):
                        reply = await mcp_client.request(
                            "call_tool", {"name": "maps_scenes_search_areas", "arguments": {"query": query}},
                            adapter_token, sport_token=sport_token,
                        )
                finally:
                    context.detach(handle)
                assert reply["data"][0]["scene_id"] == "floor3"

    asyncio.run(run())
    spans = {span.context.span_id: span for span in exported_spans()}
    tool, = [span for span in spans.values() if span.name == "mcp maps_scenes_search_areas"]
    server = spans[tool.parent.span_id]
    client = spans[server.parent.span_id]
    question = spans[client.parent.span_id]
    assert tool.kind == SpanKind.INTERNAL
    assert server.kind == SpanKind.SERVER and server.parent.is_remote
    assert client.kind == SpanKind.CLIENT and question.name == "question"
    assert tool.context.trace_id == server.context.trace_id == client.context.trace_id == question.context.trace_id
    flags = client.context.trace_flags
    expected_wire_parent = f"00-{client.context.trace_id:032x}-{client.context.span_id:016x}-{flags:02x}"
    assert any(headers.get("traceparent") == expected_wire_parent and body and json.loads(body)["method"] == "tools/call"
               for headers, body in wire)
    assert all("baggage" not in headers and b"trace-test-baggage" not in body for headers, body in wire)
    assert json.loads(tool.attributes["input.value"]) == {"query": "trace-test-room [redacted] [redacted]"}
    assert json.loads(tool.attributes["output.value"])["data"][0]["scene_id"] == "floor3"
    assert all("input.value" not in span.attributes and "output.value" not in span.attributes for span in (client, server))
    diagnostics = repr([(span.name, dict(span.attributes), span.events) for span in spans.values()])
    assert all(secret not in diagnostics for secret in (adapter_token, sport_token, "trace-test-baggage"))


def test_public_api_does_not_trust_caller_trace_context(exported_spans):
    from catix.api.app import app

    forged_trace_id = "1234567890abcdef1234567890abcdef"

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://testserver") as client:
            response = await client.get(
                "/docs?access_key=trace-test-query-secret",
                headers={"traceparent": f"00-{forged_trace_id}-1234567890abcdef-01", "tracestate": "external=secret"},
            )
            assert response.status_code == 200

    asyncio.run(run())
    server = next(span for span in exported_spans() if span.kind == SpanKind.SERVER)
    assert server.parent is None and f"{server.context.trace_id:032x}" != forged_trace_id
    assert not server.context.trace_state
    assert server.attributes["http.route"] == "/docs"
    assert "trace-test-query-secret" not in repr((server.name, dict(server.attributes), server.events))


def test_configured_http_client_isolates_tokens_refuses_cookies_and_closes_connections(policy, monkeypatch):
    requests, clients = [], []
    original = mcp_client._http_client
    monkeypatch.setattr(settings, "innohassle_mcp_url", "http://127.0.0.1/mcp")
    monkeypatch.setattr(token, "claims", lambda value: {"uid": value} if value in {"alice", "bob"} else None)

    class InjectCookie:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                requests.append(headers)

            async def reply(message):
                if message["type"] == "http.response.start":
                    message = {**message, "headers": [*message["headers"], (b"set-cookie", b"session=must-not-be-replayed; Path=/; HttpOnly")]}
                await send(message)

            await self.app(scope, receive, reply)

    async def run():
        async with mcp_server.adapter() as root:
            app = root.http_app(stateless_http=True)
            app.add_middleware(InjectCookie)

            def factory(**kwargs):
                client = original(transport=StreamingASGITransport(app), **kwargs)
                clients.append(client)
                return client

            monkeypatch.setattr(mcp_client, "_http_client", factory)
            async with run_asgi_lifespan(app):
                responses = await asyncio.gather(*(
                    mcp_client.request("call_tool", {"name": "printers_print_get_printers_status", "arguments": {}}, identity)
                    for identity in ("alice", "bob")
                ))
                assert all(response["data"][0]["paper_percentage"] == 0 for response in responses)
                public = await mcp_client.request("call_tool", {"name": "maps_scenes_search_areas", "arguments": {"query": "301"}}, "alice")
                assert public["data"][0]["scene_id"] == "floor3"
                found = await mcp_client.request("search_tools", {"query": "maps"})
                assert found["tools"] and found["services"]["maps"]["registered"]
                denied = await mcp_client.request("call_tool", {"name": "printers_print_get_printers_status", "arguments": {}})
                assert "signing in" in denied["error"]
        assert clients and all(client.is_closed for client in clients)
        assert all(not list(client.cookies.jar) for client in clients)

    asyncio.run(run())
    assert sorted(call[2] for call in policy.calls if call[0] == "printers_print_get_printers_status") == ["alice", "bob"]
    assert all(call[2] is None for call in policy.calls if call[0] == "maps_scenes_search_areas")
    assert requests and all(b"cookie" not in headers and b"authorization" not in headers for headers in requests)


def test_http_client_sends_only_service_credentials_out_of_band(monkeypatch):
    from catix.innohassle import sport
    from tests.test_sport import VOLLEYBALL

    requests, writes = [], []
    original = mcp_client._http_client

    monkeypatch.setattr(settings, "innohassle_mcp_url", "http://127.0.0.1/mcp")
    monkeypatch.setattr(token, "claims", lambda value: {"uid": "u1"} if value == "user-token" else None)
    monkeypatch.setattr(sport, "training", lambda access, ident: VOLLEYBALL)
    monkeypatch.setattr(sport, "check_in", lambda *args: writes.append(args))

    args = {"training_id": 11, "cancel": False}

    class RecordRequests:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                requests.append(dict(scope["headers"]))
            await self.app(scope, receive, send)

    async def run():
        async with mcp_server.adapter() as root:
            app = root.http_app(stateless_http=True)
            app.add_middleware(RecordRequests)
            monkeypatch.setattr(mcp_client, "_http_client", lambda **kwargs: original(transport=StreamingASGITransport(app), **kwargs))
            async with run_asgi_lifespan(app):
                result = await mcp_client.request("call_tool", {"name": "sport_sport_checkin", "arguments": args},
                                                  "user-token", sport_token="sport-token")
                assert result["done"] is True and writes == [("sport-token", 11, True)]
                assert all(secret not in str(result) for secret in ("user-token", "sport-token"))
                repeated = await mcp_client.request("call_tool", {"name": "sport_sport_checkin", "arguments": args},
                                                  "user-token", sport_token="sport-token")
                assert repeated["done"] is True and writes == [("sport-token", 11, True)] * 2
                await mcp_client.request("search_tools", {"query": "calendar"}, "user-token")

    asyncio.run(run())
    assert any(headers.get(b"x-sport-token") == b"sport-token" for headers in requests)
    assert b"x-sport-token" not in requests[-1]
    assert all(b"cookie" not in headers and b"authorization" not in headers for headers in requests)
