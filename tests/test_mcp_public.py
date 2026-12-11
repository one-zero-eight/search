"""The public MCP server (catix-api /mcp): Catix's own OAuth sign-in, per-account scoping and limit, the Catix tools over MCP."""
import asyncio
import base64
import hashlib
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client
from pydantic import HttpUrl, SecretStr

from catix import groups
from catix.api import mcp_oauth as consent_api
from catix.common import cache
from catix.db import academic_calendar, rows
from catix.db import docs as doc_store
from catix.db import store
from catix.innohassle import mcp_oauth, mcp_server
from catix.settings import settings

EMAIL = "alice@innopolis.university"
VERIFIER = "v" * 64


@pytest.fixture
def server(monkeypatch):
    counter = Counter()
    monkeypatch.setattr(settings, "public_api_url", HttpUrl("http://localhost"))
    monkeypatch.setattr(settings, "redis_url", None)
    monkeypatch.setattr(settings, "mcp_oauth_secret", SecretStr("test-secret"))
    asked = []
    monkeypatch.setattr(groups, "integration_groups", lambda email: asked.append(email) or ["B26-DSAI-04"])
    monkeypatch.setattr(groups, "website_chat_ids", lambda verified: {11})
    monkeypatch.setattr(cache, "count", lambda key, seconds: counter.update([key]) or counter[key])
    monkeypatch.setattr(settings, "reranker_route", None)
    mcp_oauth.provider.cache_clear()
    app = mcp_server.public_app()
    app.asked = asked  # ty: ignore[unresolved-attribute]
    yield app
    mcp_oauth.provider.cache_clear()


def _client(app):
    import httpx2
    from fastmcp.utilities.asgi_transport import StreamingASGITransport

    return httpx2.AsyncClient(transport=StreamingASGITransport(app), base_url="http://localhost")


def sign_in(app, uid="alice", email=EMAIL) -> dict:
    """Register, authorize (PKCE), approve as the consent page would, and exchange the code: the client's token response."""
    redirect = "http://127.0.0.1:33418/callback"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()

    async def run():
        async with _client(app) as http:
            registered = await http.post("/register", json={
                "redirect_uris": [redirect], "client_name": "Claude Code", "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "scope": "catix"})
            assert registered.status_code == 201, registered.text
            client_id = registered.json()["client_id"]
            authorized = await http.get("/authorize", params={
                "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "xyz", "scope": "catix"})
            assert authorized.status_code == 302, authorized.text
            location = authorized.headers["location"]
            assert location.startswith(str(settings.mcp_consent_url))
            request = parse_qs(urlsplit(location).query)["request"][0]
            back = parse_qs(urlsplit(await mcp_oauth.provider().approve_request(request, uid, email)).query)
            assert back["state"] == ["xyz"]
            token = await http.post("/token", data={
                "grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": redirect,
                "client_id": client_id, "code_verifier": VERIFIER})
            assert token.status_code == 200, token.text
            return {**token.json(), "client_id": client_id}

    return asyncio.run(run())


@asynccontextmanager
async def connection(app, token=None):
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport
    from fastmcp.utilities.asgi_transport import StreamingASGITransport, run_asgi_lifespan

    def factory(headers=None, timeout=None, auth=None, **kwargs):
        return httpx2.AsyncClient(transport=StreamingASGITransport(app), headers=headers, timeout=timeout, auth=auth, **kwargs)

    async with run_asgi_lifespan(app):
        transport = StreamableHttpTransport(
            "http://localhost/mcp", headers={"Authorization": f"Bearer {token}"} if token else {}, httpx_client_factory=factory)
        async with Client(transport) as client:
            yield client


def call(app, name, arguments, *, token=None):
    """One tool call as the signed-in `alice` (a fresh sign-in unless a token is given)."""
    token = token or sign_in(app)["access_token"]

    async def run():
        async with connection(app, token) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)
    return asyncio.run(run())


def test_unauthenticated_mcp_discovers_catix_as_its_own_authorization_server(server):
    async def run():
        async with _client(server) as http:
            refused = await http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert refused.status_code == 401
            header = refused.headers["www-authenticate"]
            assert "resource_metadata" in header
            metadata_url = header.split('resource_metadata="')[1].split('"')[0]
            resource = await http.get(urlsplit(metadata_url).path)
            assert resource.status_code == 200
            assert [s.rstrip("/") for s in resource.json()["authorization_servers"]] == ["http://localhost"]
            issuer = (await http.get("/.well-known/oauth-authorization-server")).json()
            assert issuer["authorization_endpoint"] == "http://localhost/authorize"
            assert issuer["token_endpoint"] == "http://localhost/token"

    asyncio.run(run())


def test_chat_search_is_scoped_to_the_groups_of_the_signed_in_account(server, monkeypatch):
    seen = []
    row = rows.MessageHit(
        ref_id=5, chat_id=11, msg_id=1, date=datetime(2026, 12, 1, tzinfo=timezone.utc), edit_date=None, sender_name="Bob",
        reply_to=None, text="Экзамен в среду", link=None, chat_title="DSAI chat", chat_official=False, chat_groups=["B26-DSAI-04"],
        parent_sender=None, parent_text=None)
    monkeypatch.setattr(store, "search", lambda queries, **kw: seen.append(kw["chat_ids"]) or [row])
    source = rows.SourceRow(id=5, date=row.date, sender_name="Bob", sender_link=None, link="https://t.me/c/1/1", text=row.text,
                            chat_official=False, chat_link=None, chat_title="DSAI chat")
    monkeypatch.setattr(store, "message_sources", lambda ids: {5: source})

    result = call(server, "search", {"queries": ["экзамен"], "sources": ["chat"]}).structured_content
    assert seen == [frozenset({11})]
    assert server.asked == [EMAIL]
    assert result["chat"]["messages"][0]["ref"] == "m0"
    assert result["sources"]["m0"]["url"] == "https://t.me/c/1/1"
    assert result["sources"]["m0"]["kind"] == "chat"


@pytest.mark.parametrize("uri,accepted", [
    ("javascript:alert(document.cookie)//", False), ("data:text/html,x", False), ("http://evil.example/cb", False),
    ("https://chatgpt.com/connector/oauth/abc", True), ("http://127.0.0.1:33418/callback", True), ("cursor://anysphere/oauth", True),
])
def test_only_safe_redirect_uris_register(server, uri, accepted):
    """The consent page sends the browser to the registered redirect URI: a script URI would run on innohassle.ru."""
    async def run():
        async with _client(server) as http:
            return await http.post("/register", json={
                "redirect_uris": [uri], "client_name": "x", "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code"], "response_types": ["code"], "scope": "catix"})

    response = asyncio.run(run())
    assert (response.status_code == 201) is accepted
    if not accepted:
        assert response.json()["error"] == "invalid_redirect_uri"


def test_refresh_tokens_rotate(server):
    tokens = sign_in(server)

    async def refresh(token):
        async with _client(server) as http:
            return await http.post("/token", data={
                "grant_type": "refresh_token", "refresh_token": token, "client_id": tokens["client_id"]})

    renewed = asyncio.run(refresh(tokens["refresh_token"]))
    assert renewed.status_code == 200
    assert renewed.json()["refresh_token"] != tokens["refresh_token"]
    reused = asyncio.run(refresh(tokens["refresh_token"]))
    assert reused.status_code == 401 and reused.json()["error"] == "invalid_grant"


def test_consent_api_approves_once_and_denies(server, monkeypatch):
    from catix.innohassle import token as innohassle_token

    monkeypatch.setattr(innohassle_token, "claims", lambda token: {"uid": "alice", "email": EMAIL} if token == "alice-token" else None)
    consent = FastAPI()
    consent.include_router(consent_api.router)
    http = TestClient(consent)
    bearer = {"Authorization": "Bearer alice-token"}

    async def authorize() -> str:
        async with _client(server) as c:
            registered = await c.post("/register", json={
                "redirect_uris": ["http://127.0.0.1:33418/callback"], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code"], "response_types": ["code"], "scope": "catix"})
            location = (await c.get("/authorize", params={
                "response_type": "code", "client_id": registered.json()["client_id"], "state": "s1", "scope": "catix",
                "redirect_uri": "http://127.0.0.1:33418/callback", "code_challenge": "c" * 43, "code_challenge_method": "S256",
            })).headers["location"]
            return parse_qs(urlsplit(location).query)["request"][0]

    request = asyncio.run(authorize())
    assert http.get(f"/mcp-oauth/requests/{request}").status_code == 401
    assert http.post(f"/mcp-oauth/requests/{request}/approve").status_code == 401
    detail = http.get(f"/mcp-oauth/requests/{request}", headers=bearer).json()
    assert detail["redirect_target"] == "http://127.0.0.1:33418" and detail["verified_client_host"] is None
    approved = http.post(f"/mcp-oauth/requests/{request}/approve", headers=bearer)
    assert approved.status_code == 200
    back = parse_qs(urlsplit(approved.json()["redirect_to"]).query)
    assert back["state"] == ["s1"] and back["code"]
    assert http.post(f"/mcp-oauth/requests/{request}/approve", headers=bearer).status_code == 404

    denied = http.post(f"/mcp-oauth/requests/{asyncio.run(authorize())}/deny", headers=bearer)
    assert parse_qs(urlsplit(denied.json()["redirect_to"]).query)["error"] == ["access_denied"]


CIMD_URL = "https://client.example/oauth/client.json"
CIMD_DOC = {
    "client_id": CIMD_URL, "client_name": "Example", "redirect_uris": ["http://127.0.0.1:*/callback"],
    "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none",
}


def _serve_cimd(monkeypatch, doc):
    import json

    from fastmcp.server.auth import cimd
    from fastmcp.server.auth.ssrf import SSRFFetchResponse

    async def fetch(url, **kwargs):
        assert url == CIMD_URL
        return SSRFFetchResponse(content=json.dumps(doc).encode(), status_code=200, headers={})

    monkeypatch.setattr(cimd, "ssrf_safe_fetch_response", fetch)


def _authorize_cimd(app, redirect):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()

    async def run():
        async with _client(app) as http:
            return await http.get("/authorize", params={
                "response_type": "code", "client_id": CIMD_URL, "redirect_uri": redirect, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s", "scope": "catix"})

    return asyncio.run(run())


def test_discovery_advertises_cimd(server):
    async def run():
        async with _client(server) as http:
            return await http.get("/.well-known/oauth-authorization-server")

    assert asyncio.run(run()).json()["client_id_metadata_document_supported"] is True


def test_cimd_client_signs_in_without_registering(server, monkeypatch):
    from catix.innohassle import token as innohassle_token

    monkeypatch.setattr(innohassle_token, "claims", lambda token: {"uid": "alice", "email": EMAIL})
    _serve_cimd(monkeypatch, CIMD_DOC)
    redirect = "http://127.0.0.1:5555/callback"
    authorized = _authorize_cimd(server, redirect)
    assert authorized.status_code == 302, authorized.text
    location = authorized.headers["location"]
    assert location.startswith(str(settings.mcp_consent_url))
    request = parse_qs(urlsplit(location).query)["request"][0]
    consent = FastAPI()
    consent.include_router(consent_api.router)
    detail = TestClient(consent).get(f"/mcp-oauth/requests/{request}", headers={"Authorization": "Bearer t"}).json()
    assert detail["verified_client_host"] == "client.example" and detail["client_name"] == "Example"

    async def exchange():
        back = parse_qs(urlsplit(await mcp_oauth.provider().approve_request(request, "alice", EMAIL)).query)
        async with _client(server) as http:
            return await http.post("/token", data={
                "grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": redirect,
                "client_id": CIMD_URL, "code_verifier": VERIFIER})

    token = asyncio.run(exchange())
    assert token.status_code == 200, token.text
    assert token.json()["access_token"] and token.json()["refresh_token"]


@pytest.mark.parametrize("doc,redirect", [
    (CIMD_DOC, "https://evil.example/cb"),
    ({**CIMD_DOC, "client_id": "https://client.example/other.json"}, "http://127.0.0.1:5555/callback"),
    ({**CIMD_DOC, "token_endpoint_auth_method": "private_key_jwt"}, "http://127.0.0.1:5555/callback"),
], ids=["foreign-redirect", "client-id-mismatch", "private-key-jwt"])
def test_cimd_client_is_refused(server, monkeypatch, doc, redirect):
    _serve_cimd(monkeypatch, doc)
    response = _authorize_cimd(server, redirect)
    assert not response.headers.get("location", "").startswith(str(settings.mcp_consent_url))
    assert response.status_code == 400, response.text


def test_calls_are_limited_per_account(server, monkeypatch):
    token = sign_in(server)["access_token"]
    monkeypatch.setattr(settings, "public_mcp_calls_per_minute", 1)
    found = []
    monkeypatch.setattr(doc_store, "find_page", lambda name: found.append(name) or None)
    first = call(server, "read_wiki", {"page": "x"}, token=token)
    second = call(server, "read_wiki", {"page": "x"}, token=token)
    assert not first.is_error
    assert second.is_error and "Too many calls" in second.content[0].text
    assert found == ["x"]


def test_a_signed_in_call_is_one_span_of_its_user(server, monkeypatch):
    from contextlib import contextmanager

    from catix.agent import tracing

    spans = []

    @contextmanager
    def question(thread_id, user_id, text, name="question", kind="AGENT"):
        spans.append((thread_id, user_id, text, name))
        yield tracing.Question()

    monkeypatch.setattr(tracing, "question", question)
    monkeypatch.setattr(doc_store, "find_page", lambda name: None)
    call(server, "read_wiki", {"page": "x"}, token=token)
    assert spans == [("mcp-alice", "alice", "read_wiki", "mcp read_wiki")]
    call(server, "read_wiki", {"page": "x"}, token=None)
    assert len(spans) == 1


def test_a_signed_in_call_is_one_span_of_its_user(server, monkeypatch):
    from contextlib import contextmanager

    from catix.agent import tracing

    spans = []

    @contextmanager
    def question(thread_id, user_id, text, name="question", kind="AGENT"):
        spans.append((thread_id, user_id, text, name))
        yield tracing.Question()

    monkeypatch.setattr(tracing, "question", question)
    monkeypatch.setattr(doc_store, "find_page", lambda name: None)
    call(server, "read_wiki", {"page": "x"})
    assert spans == [("mcp-alice", "alice", "read_wiki", "mcp read_wiki")]


def test_academic_calendar_of_a_named_group(server, monkeypatch):
    asked = []
    monkeypatch.setattr(academic_calendar, "lookup", lambda names, start, end: asked.append(list(names)) or {"calendars": []})
    monkeypatch.setattr(doc_store, "page", lambda path: [])
    result = call(server, "get_academic_calendar", {"group": "B25-CSE-01"})
    assert not result.is_error
    assert asked == [["B25-CSE-01"]]


def test_a_token_issue_renews_the_clients_expiry(server):
    """An active client must outlive its refresh tokens; an abandoned registration expires."""
    async def ttl(client_id):
        store = mcp_oauth.provider()._clients._key_value
        entry = await store.ttl(key=client_id, collection="catix-mcp-oauth-clients")
        return entry[1]

    tokens = sign_in(server)
    first = asyncio.run(ttl(tokens["client_id"]))
    assert first is not None and first <= mcp_oauth.CLIENT_TTL
    # age the registration, then refresh: the expiry is back to the full period
    async def age_and_refresh():
        provider = mcp_oauth.provider()
        client = await provider.get_client(tokens["client_id"])
        await provider._clients.put(key=tokens["client_id"], value=client, ttl=60)
        async with _client(server) as http:
            await http.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                            "client_id": tokens["client_id"]})
        return await ttl(tokens["client_id"])

    assert asyncio.run(age_and_refresh()) > 3600
