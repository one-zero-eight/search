"""The public MCP server (catix-api /mcp): Catix's own OAuth sign-in, per-account scoping and limit, the Catix tools over MCP."""
import asyncio
import base64
import contextlib
import hashlib
import json
import time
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
from tests.test_mcp_http_client import exported_spans  # noqa: F401

EMAIL = "alice@innopolis.university"
VERIFIER = "v" * 64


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


@pytest.fixture
def server(monkeypatch):
    _serve_cimd(monkeypatch, CIMD_DOC)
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
    """Authorize (PKCE) as the CIMD client, approve as the consent page would, and exchange the code: the client's token response."""
    redirect = "http://127.0.0.1:33418/callback"
    authorized = _authorize_cimd(app, redirect)
    assert authorized.status_code == 302, authorized.text
    location = authorized.headers["location"]
    assert location.startswith(str(settings.mcp_consent_url))
    request = parse_qs(urlsplit(location).query)["request"][0]

    async def run():
        back = parse_qs(urlsplit(await mcp_oauth.provider().approve_request(request, uid, email)).query)
        assert back["state"] == ["s"]
        async with _client(app) as http:
            token = await http.post("/token", data={
                "grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": redirect,
                "client_id": CIMD_URL, "code_verifier": VERIFIER})
            assert token.status_code == 200, token.text
            return {**token.json(), "client_id": CIMD_URL}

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


def test_a_user_revokes_a_client_and_loses_nothing_else(server, monkeypatch):
    """A sign-in is listed for its user only; revoking it kills its refresh token and its access token, not another sign-in."""
    from catix.innohassle import token as innohassle_token

    users = {"alice-token": {"uid": "alice", "email": EMAIL}, "bob-token": {"uid": "bob", "email": EMAIL}}
    monkeypatch.setattr(innohassle_token, "claims", lambda token: users.get(token))
    consent = FastAPI()
    consent.include_router(consent_api.router)
    http = TestClient(consent)
    alice, bob = {"Authorization": "Bearer alice-token"}, {"Authorization": "Bearer bob-token"}
    first, second, bobs = sign_in(server), sign_in(server), sign_in(server, uid="bob")

    grants = http.get("/mcp-oauth/grants", headers=alice).json()
    assert len(grants) == 2 and {g["verified_client_host"] for g in grants} == {"client.example"}
    assert len(http.get("/mcp-oauth/grants", headers=bob).json()) == 1
    target = next(g for g in grants if g["id"] == mcp_oauth.provider()._jwt.verify_token(first["access_token"])["sid"])
    assert http.delete(f"/mcp-oauth/grants/{target['id']}", headers=bob).status_code == 404
    assert http.delete(f"/mcp-oauth/grants/{target['id']}", headers=alice).status_code == 204
    assert [g["id"] for g in http.get("/mcp-oauth/grants", headers=alice).json()] != [target["id"]] and len(http.get("/mcp-oauth/grants", headers=alice).json()) == 1

    async def refresh(token):
        async with _client(server) as c:
            return await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": CIMD_URL})

    assert asyncio.run(refresh(first["refresh_token"])).status_code in (400, 401)
    assert asyncio.run(mcp_oauth.provider().load_access_token(first["access_token"])) is None
    assert asyncio.run(mcp_oauth.provider().load_access_token(second["access_token"])) is not None
    assert asyncio.run(refresh(second["refresh_token"])).status_code == 200
    assert asyncio.run(mcp_oauth.provider().load_access_token(bobs["access_token"])) is not None


def test_a_refresh_never_outlives_the_absolute_limit_of_the_sign_in(server, monkeypatch):
    """Refreshing resets the refresh token's 30 days, but not the sign-in's: the last refresh before the limit expires with it."""
    tokens = sign_in(server)
    provider = mcp_oauth.provider()
    now = time.time()
    day = 24 * 3600

    async def refresh(token, at):
        monkeypatch.setattr(time, "time", lambda: at)
        async with _client(server) as c:
            return await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": CIMD_URL})

    for days in (29, 58, 87):
        response = asyncio.run(refresh(tokens["refresh_token"], now + days * day))
        assert response.status_code == 200, response.text
        tokens = response.json()
    grant = asyncio.run(provider._refresh.get(key=mcp_oauth._refresh_key(tokens["refresh_token"])))
    sid = next(iter(asyncio.run(provider._index.members("alice"))))
    session = asyncio.run(provider._sessions.get(key=sid))
    assert grant.expires_at == session.expires_at < now + 91 * day


def test_consent_api_approves_once_and_denies(server, monkeypatch):
    from catix.innohassle import token as innohassle_token

    monkeypatch.setattr(innohassle_token, "claims", lambda token: {"uid": "alice", "email": EMAIL} if token == "alice-token" else None)
    consent = FastAPI()
    consent.include_router(consent_api.router)
    http = TestClient(consent)
    bearer = {"Authorization": "Bearer alice-token"}

    def authorize() -> str:
        location = _authorize_cimd(server, "http://127.0.0.1:33418/callback").headers["location"]
        return parse_qs(urlsplit(location).query)["request"][0]

    request = authorize()
    assert http.get(f"/mcp-oauth/requests/{request}").status_code == 401
    assert http.post(f"/mcp-oauth/requests/{request}/approve").status_code == 401
    detail = http.get(f"/mcp-oauth/requests/{request}", headers=bearer).json()
    assert detail["redirect_uri"] == "http://127.0.0.1:33418/callback" and detail["client_id"] == CIMD_URL and detail["verified_client_host"] == "client.example"
    approved = http.post(f"/mcp-oauth/requests/{request}/approve", headers=bearer)
    assert approved.status_code == 200
    back = parse_qs(urlsplit(approved.json()["redirect_to"]).query)
    assert back["state"] == ["s"] and back["code"]
    assert http.post(f"/mcp-oauth/requests/{request}/approve", headers=bearer).status_code == 404

    denied = http.post(f"/mcp-oauth/requests/{authorize()}/deny", headers=bearer)
    assert parse_qs(urlsplit(denied.json()["redirect_to"]).query)["error"] == ["access_denied"]


def _authorize_cimd(app, redirect, client_id=CIMD_URL):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()

    async def run():
        async with _client(app) as http:
            return await http.get("/authorize", params={
                "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s", "scope": "catix"})

    return asyncio.run(run())


def test_cimd_proxy_rejects_non_http_proxy(monkeypatch):
    from catix.innohassle import mcp_oauth

    monkeypatch.setattr(settings, "proxy", SecretStr("socks5://proxy.example:1080"))
    with pytest.raises(ValueError, match="PROXY for MCP OAuth must be an HTTP"):
        mcp_oauth._ProxiedCIMDClientManager()


def test_cimd_fetch_and_jwks_validation_use_only_proxy(monkeypatch):
    import json
    from types import SimpleNamespace

    from fastmcp.server.auth import cimd, ssrf
    from fastmcp.server.auth.ssrf import SSRFFetchResponse

    from catix.innohassle import mcp_oauth

    proxy = "https://user:password@proxy.example:8443"
    monkeypatch.setattr(settings, "proxy", SecretStr(proxy))

    async def fetch(url, **kwargs):
        assert url == CIMD_URL
        target = mcp_oauth._cimd_fetch_targets(ssrf.ValidatedURL(
            original_url=url,
            hostname="client.example",
            port=443,
            path="/oauth/client.json",
            resolved_ips=["93.184.216.34"],
        ))[0]
        assert target.proxy_url == proxy
        assert target.url == "https://93.184.216.34:443/oauth/client.json"
        return SSRFFetchResponse(
            content=json.dumps(CIMD_DOC).encode(), status_code=200, headers={}
        )

    monkeypatch.setattr(cimd, "ssrf_safe_fetch_response", fetch)
    manager = mcp_oauth._ProxiedCIMDClientManager()
    assert asyncio.run(manager.get_client(CIMD_URL)) is not None
    assert mcp_oauth._cimd_proxy.get() is None

    async def validate(*args):
        assert mcp_oauth._cimd_proxy.get() == proxy
        return True

    monkeypatch.setattr(manager._assertion_validator, "validate_assertion", validate)
    client = SimpleNamespace(
        client_id=CIMD_URL,
        cimd_document=SimpleNamespace(token_endpoint_auth_method="private_key_jwt"),
    )
    assert asyncio.run(manager.validate_private_key_jwt("assertion", client, "https://api.example/token"))
    assert mcp_oauth._cimd_proxy.get() is None


def test_cimd_proxy_only_routes_validated_targets():
    from fastmcp.server.auth import ssrf

    from catix.innohassle import mcp_oauth

    target = ssrf.ValidatedURL(
        original_url="https://client.example/oauth/client.json",
        hostname="client.example",
        port=443,
        path="/oauth/client.json",
        resolved_ips=["93.184.216.34"],
    )

    direct = mcp_oauth._cimd_fetch_targets(target)
    assert len(direct) == 1
    assert direct[0].url == "https://93.184.216.34:443/oauth/client.json"
    assert direct[0].host_header == "client.example"
    assert direct[0].sni_hostname == "client.example"
    assert direct[0].proxy_url is None

    token = mcp_oauth._cimd_proxy.set("https://proxy.example:8443")
    try:
        proxied = mcp_oauth._cimd_fetch_targets(target)
        unpinned = ssrf.ValidatedURL(
            original_url=target.original_url,
            hostname=target.hostname,
            port=target.port,
            path=target.path,
            resolved_ips=[],
        )
        with pytest.raises(ssrf.SSRFError, match="requires DNS pinning"):
            mcp_oauth._cimd_fetch_targets(unpinned)
    finally:
        mcp_oauth._cimd_proxy.reset(token)

    assert len(proxied) == 1
    assert proxied[0].url == direct[0].url
    assert proxied[0].host_header == direct[0].host_header
    assert proxied[0].sni_hostname == direct[0].sni_hostname
    assert proxied[0].proxy_url == "https://proxy.example:8443"


def test_discovery_advertises_cimd(server):
    async def run():
        async with _client(server) as http:
            return await http.get("/.well-known/oauth-authorization-server")

    metadata = asyncio.run(run()).json()
    assert metadata["client_id_metadata_document_supported"] is True
    assert "none" in metadata["token_endpoint_auth_methods_supported"]
    assert "registration_endpoint" not in metadata


def test_clients_cannot_register_dynamically(server):
    async def run():
        async with _client(server) as http:
            return await http.post("/register", json={"redirect_uris": ["http://127.0.0.1:1/cb"]})

    assert asyncio.run(run()).status_code == 404


def test_cimd_client_authenticates_with_private_key_jwt(server, monkeypatch):
    """ChatGPT's CIMD document asks for private_key_jwt: the token request must carry an assertion signed by the published key."""
    import time

    from joserfc import jwt
    from joserfc.jwk import RSAKey

    key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
    doc = {**CIMD_DOC, "token_endpoint_auth_method": "private_key_jwt", "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
           "jwks": {"keys": [key.as_dict(private=False)]}}
    _serve_cimd(monkeypatch, doc)
    redirect = "http://127.0.0.1:5555/callback"
    request = parse_qs(urlsplit(_authorize_cimd(server, redirect).headers["location"]).query)["request"][0]

    def assertion(signer, aud="http://localhost/token", jti="j1"):
        claims = {"iss": CIMD_URL, "sub": CIMD_URL, "aud": aud, "exp": int(time.time()) + 60, "jti": jti}
        return jwt.encode({"alg": "RS256", "kid": "k1"}, claims, signer)

    async def exchange(client_assertion):
        back = parse_qs(urlsplit(await mcp_oauth.provider().approve_request(request, "alice", EMAIL)).query)
        async with _client(server) as http:
            return await http.post("/token", data={
                "grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": redirect, "client_id": CIMD_URL,
                "code_verifier": VERIFIER, "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": client_assertion})

    forged = asyncio.run(exchange(assertion(RSAKey.generate_key(2048, parameters={"kid": "k1"}))))
    assert forged.status_code == 401, forged.text
    request = parse_qs(urlsplit(_authorize_cimd(server, redirect).headers["location"]).query)["request"][0]
    accepted = asyncio.run(exchange(assertion(key, jti="j2")))
    assert accepted.status_code == 200, accepted.text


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


@pytest.mark.parametrize("client_id", ["0b6c1f0e-7d5a-4c52-9a43-2f6a0f4b7c11", "http://client.example/oauth/client.json"])
def test_a_client_id_that_is_not_a_public_https_url_is_refused(server, client_id):
    response = _authorize_cimd(server, "http://127.0.0.1:5555/callback", client_id)
    assert response.status_code == 400, response.text


@pytest.mark.parametrize("doc,redirect", [
    (CIMD_DOC, "https://evil.example/cb"),
    ({**CIMD_DOC, "redirect_uris": ["javascript:alert(document.cookie)//"]}, "javascript:alert(document.cookie)//"),
    ({**CIMD_DOC, "client_id": "https://client.example/other.json"}, "http://127.0.0.1:5555/callback"),
], ids=["foreign-redirect", "script-redirect", "client-id-mismatch"])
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


def test_large_tool_payload_is_truncated_only_in_the_trace(server, monkeypatch, exported_spans):
    token = sign_in(server)["access_token"]
    monkeypatch.setattr(doc_store, "find_page", lambda name: None)
    page = "ё" * 17_000
    result = call(server, "read_wiki", {"page": page}, token=token)
    assert page in result.structured_content["error"]

    span, = exported_spans()
    for field in ("input", "output"):
        assert span.attributes[f"{field}.truncated"] is True
        assert span.attributes[f"{field}.mime_type"] == "text/plain"
        assert len(span.attributes[f"{field}.value"].encode("utf-8")) <= 32 * 1024


@pytest.mark.parametrize(("flag", "hidden", "visible"), [
    ("OPENINFERENCE_HIDE_INPUTS", "input", "output"),
    ("OPENINFERENCE_HIDE_OUTPUTS", "output", "input"),
])
def test_mcp_honors_payload_privacy_flags(server, monkeypatch, exported_spans, flag, hidden, visible):
    monkeypatch.setenv(flag, "true")
    monkeypatch.setattr(doc_store, "find_page", lambda name: None)
    mcp_server._tool_trace_config.cache_clear()
    try:
        call(server, "read_wiki", {"page": "missing-page"}, token=sign_in(server)["access_token"])
    finally:
        mcp_server._tool_trace_config.cache_clear()

    span, = exported_spans()
    assert f"{hidden}.value" not in span.attributes
    assert f"{visible}.value" in span.attributes


def test_mcp_traces_use_the_tool_name_and_record_a_rate_limit_error(server, monkeypatch, exported_spans):
    from opentelemetry.trace import StatusCode

    from catix.agent import tracing

    monkeypatch.setattr(settings, "public_mcp_calls_per_minute", 1)
    monkeypatch.setattr(doc_store, "find_page", lambda name: None)

    token = sign_in(server)["access_token"]
    result = call(server, "read_wiki", {"page": "x"}, token=token)
    assert not result.is_error
    assert call(server, "read_wiki", {"page": "x"}, token=token).is_error

    success, refused = (span for span in exported_spans() if span.parent is None)
    assert json.loads(success.attributes["input.value"]) == {"page": "x"}
    assert json.loads(success.attributes["output.value"]) == result.structured_content
    for span in (success, refused):
        assert span.name == "read_wiki"
        assert span.attributes["openinference.span.kind"] == "TOOL"
        assert span.attributes["catix.trace.kind"] == "mcp"
        assert span.attributes["user.id"] == "alice"
        assert span.attributes["session.id"] == "mcp-alice"
    assert success.status.status_code != StatusCode.ERROR
    assert refused.status.status_code == StatusCode.ERROR
    with tracing.question("ordinary-chat", "alice", "question") as question:
        question.answer("answer")
    chat_span = next(span for span in exported_spans() if span.name == "question")
    assert chat_span.attributes["openinference.span.kind"] == "AGENT"
    assert "catix.trace.kind" not in chat_span.attributes


def test_academic_calendar_of_a_named_group(server, monkeypatch):
    asked = []
    monkeypatch.setattr(academic_calendar, "lookup", lambda names, start, end: asked.append(list(names)) or {"calendars": []})
    monkeypatch.setattr(doc_store, "page", lambda path: [])
    result = call(server, "get_academic_calendar", {"group": "B25-CSE-01"})
    assert not result.is_error
    assert asked == [["B25-CSE-01"]]


def test_moodle_pages_come_as_images(server, monkeypatch):
    from catix import moodle_files, moodle_sync
    from catix.moodle_files import MoodleFile

    monkeypatch.setattr(moodle_sync, "scopes", lambda uid, groups, ids=None: [moodle_sync.Scope("alice", 1, True)])
    monkeypatch.setattr(moodle_files, "files", lambda found, words=None, sha256=None: [MoodleFile(
        "ab" * 32, "Lecture 5.pdf", "Course one", "Course one › Lecture 5.pdf", "https://m/x.pdf", 2048, None, "read", 4, None, [],
        False, True)])
    monkeypatch.setattr(moodle_files, "page_images", lambda sha, a, b: (4, [b"\xff\xd8one", b"\xff\xd8two"]))
    result = call(server, "view_moodle_file", {"file": "ab" * 6, "page_from": 2, "page_to": 3})
    assert not result.is_error
    images = [c for c in result.content if c.type == "image"]
    assert len(images) == 2 and all(c.mimeType == "image/jpeg" for c in images)
    assert base64.b64decode(images[0].data) == b"\xff\xd8one"
    assert result.structured_content["shown"] == [2, 3] and "ocr" in result.structured_content
    refused = call(server, "view_moodle_file", {"file": "ab" * 6, "page_from": 1, "page_to": 6})
    assert refused.structured_content["error"].startswith("At most 5 pages")


def test_download_moodle_files_returns_each_original_to_the_signed_in_client(server, monkeypatch):
    from catix import moodle_files, moodle_sync

    documents = {"ab" * 32: ("Lecture.pdf", ".pdf", b"%PDF-1.7\n"), "cd" * 32: ("Exercise.txt", ".txt", b"exercise")}
    monkeypatch.setattr(moodle_sync, "scopes", lambda uid, groups: [moodle_sync.Scope(uid, 1, True)])
    monkeypatch.setattr(moodle_files, "files", lambda found, *, sha256: [
        moodle_files.MoodleFile(sha256, documents[sha256][0], "Course", "Week 1", "https://m.example/file", None,
                                None, "queued", None, None, None, False)
    ] if found[0].owner == "alice" and sha256 in documents else [])

    @contextlib.contextmanager
    def connection():
        class Database:
            def execute(self, query, parameters):
                _, suffix, data = documents[parameters[-1]]
                return type("RowResult", (), {"fetchone": lambda self: {"suffix": suffix, "data": data}})()
        yield Database()

    monkeypatch.setattr(moodle_files.pg, "connection", connection)
    token = sign_in(server)["access_token"]
    for sha256, (filename, suffix, original) in documents.items():
        result = call(server, "download_moodle_file", {"sha256": sha256}, token=token)
        assert not result.is_error, result.content
        [block] = [item for item in result.content if item.type == "resource"]
        assert base64.b64decode(block.resource.blob) == original
        [metadata] = [item.text for item in result.content if item.type == "text"]
        assert json.loads(metadata)["filename"] == filename
        assert result.structured_content["filename"] == filename
        assert result.structured_content["mime_type"] == moodle_files.SUFFIXES[suffix]

    other = sign_in(server, uid="bob", email="bob@innopolis.university")["access_token"]
    refused = call(server, "download_moodle_file", {"sha256": next(iter(documents))}, token=other)
    assert refused.is_error and all(block.type != "resource" for block in refused.content)


def test_download_moodle_file_reports_transfer_limit(server, monkeypatch):
    from catix import moodle_files

    def too_large(*args, **kwargs):
        raise moodle_files.BlobTooLarge

    monkeypatch.setattr(moodle_files, "get_blob", too_large)
    result = call(server, "download_moodle_file", {"sha256": "ab" * 32})
    assert result.is_error
    assert "Moodle link" in result.content[0].text
