"""The production client only connects to an independently running HTTP server."""

import pytest
from pydantic import ValidationError

from catix.settings import Settings


def test_mcp_endpoint_cannot_disable_http():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, innohassle_mcp_url=None)


def test_unavailable_http_never_imports_or_constructs_an_adapter(monkeypatch, caplog):
    import builtins
    import httpx2
    from catix.innohassle import mcp_client, mcp_server

    constructed, imported, requests = [], [], []
    original_import = builtins.__import__
    original_http = mcp_client._http_client

    def import_guard(name, *args, **kwargs):
        if name == "catix.innohassle.mcp_server":
            imported.append(name)
            raise AssertionError("the production client must not import the server")
        return original_import(name, *args, **kwargs)

    def adapter_guard():
        constructed.append(True)
        raise AssertionError("the production client must not create a server")

    def unavailable(request):
        requests.append(request)
        raise httpx2.ConnectError("synthetic-token private diagnostic", request=request)

    monkeypatch.delenv("INNOHASSLE_MCP_URL", raising=False)
    endpoint = Settings(_env_file=None).innohassle_mcp_url
    monkeypatch.setattr(mcp_client.settings, "innohassle_mcp_url", endpoint)
    monkeypatch.setattr(mcp_server, "adapter", adapter_guard)
    monkeypatch.setattr(builtins, "__import__", import_guard)
    monkeypatch.setattr(mcp_client, "_http_client", lambda **kwargs: original_http(transport=httpx2.MockTransport(unavailable), **kwargs))
    result = mcp_client.request_sync("search_tools", {"query": "calendar"}, "synthetic-token")
    assert "error" in result
    assert not constructed and not imported
    assert requests and all(str(request.url) == str(endpoint) for request in requests)
    assert "synthetic-token" not in str(result) + caplog.text
    assert "private diagnostic" not in str(result) + caplog.text


def test_allowed_http_endpoint():
    from catix.innohassle.mcp_client import validate_url

    assert validate_url("http://mcp:8010/mcp") is None


@pytest.mark.parametrize("url", [
    "http://outside.example/mcp", "http://mcp:8011/mcp", "http://mcp:8010/mcp/",
    "https://user:secret@adapter.example/mcp", "http://mcp:8010/mcp?token=secret",
])
def test_url_credentials_and_nonapproved_http_endpoints_are_rejected(url):
    from catix.innohassle.mcp_client import validate_url

    with pytest.raises(ValueError):
        validate_url(url)


@pytest.mark.parametrize("url", [
    "https://@adapter.example/mcp", "https://user:secret@adapter.example/mcp", "http://mcp:8010/mcp?",
])
def test_settings_reject_url_context_before_httpurl_normalizes_it(url):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, innohassle_mcp_url=url)
