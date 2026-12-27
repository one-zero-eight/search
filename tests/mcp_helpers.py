"""Isolate the in-process MCP context between tests."""

from contextvars import ContextVar

from catix.innohassle import mcp_client


def isolate_mcp_catalogues(monkeypatch):
    monkeypatch.setattr(mcp_client, "_runtime", ContextVar("test_private_mcp_runtime", default=None))
