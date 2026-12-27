"""The in-process MCP transport keeps accounts and traces isolated."""

import asyncio
import json

import httpx2
import pytest
from opentelemetry import baggage, context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from catix.agent import tracing
from catix.innohassle import mcp_client, token
from tests.test_mcp_server import policy  # noqa: F401


@pytest.fixture
def exported_spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_provider", provider)
    return exporter.get_finished_spans


def test_local_mcp_isolates_concurrent_credentials_and_traces(policy, monkeypatch, exported_spans):
    monkeypatch.setattr(token, "claims", lambda value: {"uid": value} if value in {"alice", "bob"} else None)

    async def run():
        async with mcp_client.catalogue():
            handle = context.attach(baggage.set_baggage("private", "trace-test-baggage"))
            try:
                with tracing.question("trace-chat", None, "Find printers"):
                    replies = await asyncio.gather(*(
                        mcp_client.request("call_tool", {"name": "printers_print_get_printers_status", "arguments": {}}, user)
                        for user in ("alice", "bob")
                    ))
                    assert all(reply["data"][0]["paper_percentage"] == 0 for reply in replies)
                    public = await mcp_client.request("call_tool", {
                        "name": "maps_scenes_search_areas", "arguments": {"query": "301"}}, "alice")
                    assert public["data"][0]["scene_id"] == "floor3"
                    denied = await mcp_client.request("call_tool", {
                        "name": "printers_print_get_printers_status", "arguments": {}})
                    assert "signing in" in denied["error"]
                    found = await mcp_client.request("search_tools", {"query": "maps"})
                    assert found["tools"] and found["services"]["maps"]["registered"]
            finally:
                context.detach(handle)

    asyncio.run(run())
    assert sorted(call[2] for call in policy.calls if call[0] == "printers_print_get_printers_status") == ["alice", "bob"]
    assert all(call[2] is None for call in policy.calls if call[0] == "maps_scenes_search_areas")
    spans = exported_spans()
    question = next(span for span in spans if span.name == "question")
    tool = next(span for span in spans if span.name == "mcp maps_scenes_search_areas")
    assert tool.context.trace_id == question.context.trace_id
    assert tool.attributes["catix.trace.kind"] == "mcp"
    assert json.loads(tool.attributes["input.value"]) == {"query": "301"}
    assert "trace-test-baggage" not in repr([(span.name, dict(span.attributes)) for span in spans])


def test_local_mcp_uses_each_users_sport_token_without_leaking(monkeypatch, caplog):
    from catix.innohassle import sport

    writes = []
    monkeypatch.setattr(token, "claims", lambda value: {"uid": value} if value in {"alice", "bob"} else None)
    monkeypatch.setattr(sport, "check_in", lambda *args: writes.append(args))

    async def run():
        async with mcp_client.catalogue():
            replies = await asyncio.gather(*(
                mcp_client.request("call_tool", {
                    "name": "sport_sport_checkin", "arguments": {"training_id": 11}},
                    user, sport_token=sport_token)
                for user, sport_token in (("alice", "sport-alice"), ("bob", "sport-bob"))
            ))
            assert all(reply["done"] is True for reply in replies)
            denied = await mcp_client.request("call_tool", {
                "name": "sport_sport_checkin", "arguments": {"training_id": 11}}, "alice")
            assert "error" in denied

    asyncio.run(run())
    assert sorted(writes) == [("sport-alice", 11, True), ("sport-bob", 11, True)]
    assert "sport-alice" not in caplog.text and "sport-bob" not in caplog.text


def test_invalid_mcp_output_does_not_export_response_diagnostics(monkeypatch, exported_spans):
    from fastmcp import FastMCP
    from fastmcp.tools import ToolResult

    private = "private-response-fragment"
    root = FastMCP("malformed-response")

    @root.tool(output_schema={
        "type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"],
    })
    def call_tool(name: str, arguments: dict) -> ToolResult:
        return ToolResult(structured_content={"count": private})

    async def build_server():
        return root

    monkeypatch.setattr(mcp_client.mcp_server, "build_server", build_server)

    async def run():
        with tracing.question("trace-chat", None, "Find rooms"):
            return await mcp_client.request("call_tool", {
                "name": "maps_scenes_search_areas", "arguments": {"query": "301"},
            })

    reply = asyncio.run(run())
    assert "error" in reply and private not in str(reply)
    span = next(span for span in exported_spans() if span.name == "MCP")
    assert span.status.is_ok is False
    assert private not in repr((dict(span.attributes), span.status.description,
                                [dict(event.attributes or {}) for event in span.events]))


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
