"""Catix as the OAuth authorization server of its public MCP server.

MCP clients identify themselves by a metadata document URL (CIMD, no registration), authorize and exchange tokens with Catix only. The user is identified on a consent page of
innohassle.ru, which hands the browser's InNoHassle token to the Catix API (`api/mcp_oauth.py`) once; Catix then issues
its own access JWTs (carrying the uid, email and the id of the sign-in `sid`) and rotating refresh tokens. State lives in Redis (or memory without it).

A sign-in (one approved consent) is a session: it lives SESSION_TTL at most however often it is refreshed, is listed per user and can
be revoked by the user. Revoking deletes the session: its refresh tokens stop working at once, its access token at the next call."""

import functools
import hashlib
import logging
import secrets
import time
from contextvars import ContextVar
from dataclasses import replace
from typing import Protocol
from urllib.parse import urlencode, urlsplit

from fastmcp import settings as fastmcp_settings
from fastmcp.server.auth import ssrf
from fastmcp.server.auth.auth import (
    ClientRegistrationOptions,
    OAuthProvider,
    PrivateKeyJWTClientAuthenticator,
    RevocationOptions,
    TokenHandler,
)
from fastmcp.server.auth.cimd import ASSERTION_ALGORITHMS, CIMDClientManager
from fastmcp.server.auth.jwt_issuer import JWTIssuer, derive_jwt_key
from joserfc.errors import JoseError
from key_value.aio.adapters.pydantic import PydanticAdapter
from key_value.aio.protocols.key_value import AsyncKeyValue
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.stores.redis import RedisStore
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import BaseModel
from redis.asyncio import Redis
from starlette.routing import Route

from catix.settings import settings

log = logging.getLogger("catix.mcp.oauth")

SCOPE = "catix"
REQUEST_TTL = 600
CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
SESSION_TTL = 90 * 24 * 3600  # an absolute limit of a sign-in: a client in use is asked for a new consent after it


class _Pending(BaseModel):
    client_id: str
    client_name: str | None
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None
    scopes: list[str]
    resource: str | None



class _Session(BaseModel):
    id: str
    uid: str
    client_id: str
    client_name: str | None
    created_at: int
    expires_at: int


class _SessionIndex(Protocol):
    """The session ids of each user, for listing."""

    async def add(self, uid: str, sid: str) -> None: ...
    async def remove(self, uid: str, sid: str) -> None: ...
    async def members(self, uid: str) -> list[str]: ...


class _Code(AuthorizationCode):
    email: str


class _Grant(BaseModel):
    sid: str
    client_id: str
    scopes: list[str]
    uid: str
    email: str
    resource: str | None
    expires_at: int


class ConsentRequestGone(Exception):
    """An unknown, expired or already used consent request."""


def _refresh_key(refresh_token: str) -> str:
    return hashlib.sha256(refresh_token.encode()).hexdigest()


_cimd_proxy: ContextVar[str | None] = ContextVar("cimd_proxy", default=None)
_fastmcp_fetch_targets = ssrf._build_fetch_targets


def _cimd_fetch_targets(validated: ssrf.ValidatedURL) -> list[ssrf._FetchTarget]:
    # FastMCP 4.1 has no per-fetch proxy option. Change only how the already validated
    # targets are dialed; keep their pinned IP, Host/SNI, TLS and response checks.
    targets = _fastmcp_fetch_targets(validated)
    proxy = _cimd_proxy.get()
    if proxy is None:
        return targets
    if not validated.resolved_ips:
        raise ssrf.SSRFError("The CIMD proxy requires DNS pinning")
    return [replace(target, proxy_url=proxy) for target in targets]


class _ProxiedCIMDClientManager(CIMDClientManager):
    def __init__(self):
        raw = settings.proxy.get_secret_value().strip() if settings.proxy is not None else ""
        try:
            url = urlsplit(raw)
            valid = url.scheme in ("http", "https") and bool(url.hostname and url.port)
        except ValueError:
            valid = False
        if raw and not valid:
            raise ValueError("PROXY for MCP OAuth must be an HTTP(S) CONNECT proxy with a host and port")
        if fastmcp_settings.ssrf_trust_proxy:
            raise ValueError("MCP OAuth requires FastMCP SSRF checks; disable FASTMCP_SSRF_TRUST_PROXY")
        super().__init__(default_scope=SCOPE)
        self._proxy = raw or None
        ssrf._build_fetch_targets = _cimd_fetch_targets

    async def get_client(self, client_id_url: str):
        token = _cimd_proxy.set(self._proxy)
        try:
            return await super().get_client(client_id_url)
        finally:
            _cimd_proxy.reset(token)

    async def validate_private_key_jwt(self, assertion: str, client, token_endpoint: str) -> bool:
        token = _cimd_proxy.set(self._proxy)
        try:
            return await super().validate_private_key_jwt(assertion, client, token_endpoint)
        finally:
            _cimd_proxy.reset(token)


class CatixOAuthProvider(OAuthProvider):
    def __init__(self, store: AsyncKeyValue, signing_key: bytes, index: _SessionIndex):
        base = str(settings.public_api_url).rstrip("/")
        super().__init__(
            base_url=base,
            client_registration_options=ClientRegistrationOptions(enabled=False, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
        )
        self._jwt = JWTIssuer(issuer=base, audience=f"{base}/mcp", signing_key=signing_key)
        self._requests = PydanticAdapter(store, _Pending, "catix-mcp-oauth-requests", raise_on_validation_error=True)
        self._codes = PydanticAdapter(store, _Code, "catix-mcp-oauth-codes", raise_on_validation_error=True)
        self._refresh = PydanticAdapter(store, _Grant, "catix-mcp-oauth-refresh", raise_on_validation_error=True)
        self._sessions = PydanticAdapter(store, _Session, "catix-mcp-oauth-sessions", raise_on_validation_error=True)
        self._index = index
        self._cimd = _ProxiedCIMDClientManager()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not self._cimd.is_cimd_client_id(client_id):  # the manager would try to fetch whatever it is given
            return None
        client = await self._cimd.get_client(client_id)  # None (and a FastMCP warning) when the document is unreachable or invalid
        if client is None:
            return None
        if client.token_endpoint_auth_method == "private_key_jwt" and not (client.cimd_document.jwks_uri or client.cimd_document.jwks):  # ty: ignore[unresolved-attribute]
            log.warning("MCP CIMD client refused: private_key_jwt without a key set client_id=%s", client_id)
            return None
        client.scope = SCOPE
        return client

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        assert self.base_url is not None
        metadata = build_metadata(
            self.base_url, self.service_documentation_url,
            self.client_registration_options or ClientRegistrationOptions(), self.revocation_options or RevocationOptions(),
        )
        metadata.issuer = self.issuer_url  # ty: ignore[invalid-assignment]
        metadata.client_id_metadata_document_supported = True
        metadata.token_endpoint_auth_methods_supported = ["none", "private_key_jwt"]
        metadata.token_endpoint_auth_signing_alg_values_supported = sorted(ASSERTION_ALGORITHMS)
        handler = cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"])
        token_handler = TokenHandler(
            provider=self,
            client_authenticator=PrivateKeyJWTClientAuthenticator(self, self._cimd, f"{str(self.base_url).rstrip('/')}/token"),
        )
        token = cors_middleware(token_handler.handle, ["POST", "OPTIONS"])
        patched: list[Route] = []
        for route in routes:
            if isinstance(route, Route) and route.path == "/.well-known/oauth-authorization-server":
                route = Route(route.path, endpoint=handler, methods=route.methods, name=route.name, include_in_schema=route.include_in_schema)
            elif isinstance(route, Route) and route.path == "/token":
                route = Route("/token", endpoint=token, methods=["POST", "OPTIONS"])
            patched.append(route)
        return patched

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        assert client.client_id is not None
        request_id = secrets.token_urlsafe(32)
        await self._requests.put(key=request_id, ttl=REQUEST_TTL, value=_Pending(
            client_id=client.client_id, client_name=client.client_name, redirect_uri=str(params.redirect_uri),
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, code_challenge=params.code_challenge,
            state=params.state, scopes=params.scopes or [SCOPE], resource=params.resource,
        ))
        log.info("MCP consent requested client_id=%s name=%r", client.client_id, client.client_name)
        return f"{settings.mcp_consent_url}?{urlencode({'request': request_id})}"

    async def describe_request(self, request_id: str) -> _Pending:
        pending = await self._requests.get(key=request_id)
        if pending is None:
            raise ConsentRequestGone
        return pending

    async def _take_request(self, request_id: str) -> _Pending:
        pending = await self._requests.get(key=request_id)
        if pending is None or not await self._requests.delete(key=request_id):  # single use, also under a race
            log.warning("MCP consent request is unknown, expired or already used")
            raise ConsentRequestGone
        return pending

    async def approve_request(self, request_id: str, uid: str, email: str) -> str:
        pending = await self._take_request(request_id)
        code = secrets.token_urlsafe(32)
        await self._codes.put(key=code, ttl=CODE_TTL, value=_Code(
            code=code, scopes=pending.scopes, expires_at=time.time() + CODE_TTL, client_id=pending.client_id,
            code_challenge=pending.code_challenge, redirect_uri=pending.redirect_uri,  # ty: ignore[invalid-argument-type]
            redirect_uri_provided_explicitly=pending.redirect_uri_provided_explicitly, resource=pending.resource,
            subject=uid, email=email,
        ))
        log.info("MCP consent approved client_id=%s uid=%s", pending.client_id, uid)
        return construct_redirect_uri(pending.redirect_uri, code=code, state=pending.state)

    async def deny_request(self, request_id: str) -> str:
        pending = await self._take_request(request_id)
        log.info("MCP consent denied client_id=%s", pending.client_id)
        return construct_redirect_uri(pending.redirect_uri, error="access_denied", state=pending.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        code = await self._codes.get(key=authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at <= time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        if not isinstance(authorization_code, _Code) or not await self._codes.delete(key=authorization_code.code):
            log.warning("MCP authorization code reused or invalid")
            raise TokenError("invalid_grant", "Authorization code already used")
        assert client.client_id is not None
        uid = authorization_code.subject or ""
        now = int(time.time())
        session = _Session(id=secrets.token_urlsafe(16), uid=uid, client_id=client.client_id, client_name=client.client_name,
                           created_at=now, expires_at=now + SESSION_TTL)
        await self._sessions.put(key=session.id, value=session, ttl=SESSION_TTL)
        await self._index.add(uid, session.id)
        return await self._issue(session, authorization_code.scopes, authorization_code.email, authorization_code.resource)

    async def list_sessions(self, uid: str) -> list[_Session]:
        sessions = []
        for sid in await self._index.members(uid):
            session = await self._sessions.get(key=sid)
            if session is None:  # expired: drop it from the index
                await self._index.remove(uid, sid)
            elif session.uid == uid:
                sessions.append(session)
        return sorted(sessions, key=lambda s: -s.created_at)

    async def revoke_session(self, uid: str, sid: str) -> bool:
        """Ends a sign-in of this user: its refresh tokens and access tokens stop working. False for an unknown one or another user's."""
        session = await self._sessions.get(key=sid)
        if session is None or session.uid != uid:
            return False
        await self._sessions.delete(key=sid)
        await self._index.remove(uid, sid)
        log.info("MCP session revoked client_id=%s uid=%s", session.client_id, uid)
        return True

    async def _issue(self, session: _Session, scopes: list[str], email: str, resource: str | None) -> OAuthToken:
        access = self._jwt.issue_access_token(
            client_id=session.client_id, scopes=scopes, jti=secrets.token_urlsafe(16), expires_in=ACCESS_TTL,
            subject=session.uid, extra_claims={"email": email, "sid": session.id},
        )
        refresh = secrets.token_urlsafe(32)
        log.info("MCP tokens issued client_id=%s uid=%s", session.client_id, session.uid)
        now = int(time.time())
        expires_at = min(now + REFRESH_TTL, session.expires_at)
        await self._refresh.put(key=_refresh_key(refresh), ttl=max(expires_at - now, 1), value=_Grant(
            sid=session.id, client_id=session.client_id, scopes=scopes, uid=session.uid, email=email, resource=resource, expires_at=expires_at,
        ))
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes),
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        grant = await self._refresh.get(key=_refresh_key(refresh_token))
        if grant is None or grant.client_id != client.client_id or await self._sessions.get(key=grant.sid) is None:
            return None
        return RefreshToken(
            token=refresh_token, client_id=grant.client_id, scopes=grant.scopes, expires_at=grant.expires_at,
        )

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        key = _refresh_key(refresh_token.token)
        grant = await self._refresh.get(key=key)
        if grant is None or not await self._refresh.delete(key=key):  # rotation: the old refresh token dies
            log.warning("MCP refresh token reused or unknown client_id=%s", refresh_token.client_id)
            raise TokenError("invalid_grant", "Refresh token already used")
        session = await self._sessions.get(key=grant.sid)
        if session is None:
            log.warning("MCP refresh token of an ended session client_id=%s", grant.client_id)
            raise TokenError("invalid_grant", "The sign-in was revoked or expired")
        requested = scopes or grant.scopes
        if not set(requested) <= set(grant.scopes):
            log.warning("MCP refresh asked scopes beyond the grant client_id=%s", grant.client_id)
            raise TokenError("invalid_scope", "Requested scopes exceed the granted ones")
        return await self._issue(session, requested, grant.email, grant.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        try:
            payload = self._jwt.verify_token(token)
        except JoseError:
            return None
        sid = payload.get("sid")
        if not isinstance(sid, str) or await self._sessions.get(key=sid) is None:  # revoked or past SESSION_TTL
            return None
        return AccessToken(
            token=token, client_id=payload["client_id"], scopes=payload["scope"].split(), expires_at=int(payload["exp"]),
            claims=payload,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        return await self.load_access_token(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """RFC 7009: revoking either token ends the whole sign-in, so the client keeps neither of them."""
        if isinstance(token, RefreshToken):
            grant = await self._refresh.get(key=_refresh_key(token.token))
            await self._refresh.delete(key=_refresh_key(token.token))
            if grant is not None:
                await self.revoke_session(grant.uid, grant.sid)
        else:
            claims = getattr(token, "claims", {})
            if claims.get("sid") and claims.get("sub"):
                await self.revoke_session(claims["sub"], claims["sid"])
        log.info("MCP token revoked client_id=%s", token.client_id)


class _MemoryIndex:
    """The user's session ids without Redis. Single event loop and no await inside, so each operation is atomic."""

    def __init__(self) -> None:
        self._ids: dict[str, set[str]] = {}

    async def add(self, uid: str, sid: str) -> None:
        self._ids.setdefault(uid, set()).add(sid)

    async def remove(self, uid: str, sid: str) -> None:
        ids = self._ids.get(uid)
        if ids is not None:
            ids.discard(sid)
            if not ids:
                del self._ids[uid]

    async def members(self, uid: str) -> list[str]:
        return list(self._ids.get(uid, ()))


class _RedisIndex:
    """The user's session ids as a Redis set: SADD and SREM are atomic, so concurrent sign-ins and revocations never overwrite each other."""

    def __init__(self, url: str) -> None:
        self._redis = Redis.from_url(url, decode_responses=True)

    @staticmethod
    def _key(uid: str) -> str:
        return f"catix-mcp-oauth-user-sessions:{uid}"

    async def add(self, uid: str, sid: str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.sadd(self._key(uid), sid)
            pipe.expire(self._key(uid), SESSION_TTL)
            await pipe.execute()

    async def remove(self, uid: str, sid: str) -> None:
        await self._redis.srem(self._key(uid), sid)

    async def members(self, uid: str) -> list[str]:
        return list(await self._redis.smembers(self._key(uid)))


@functools.cache
def provider() -> CatixOAuthProvider:
    store = RedisStore(url=settings.redis_url) if settings.redis_url else MemoryStore()
    index = _RedisIndex(settings.redis_url) if settings.redis_url else _MemoryIndex()
    if settings.mcp_oauth_secret is None:
        log.warning("MCP_OAUTH_SECRET is not set: MCP sign-ins end when catix-api restarts")
        secret = secrets.token_hex(32)
    else:
        secret = settings.mcp_oauth_secret.get_secret_value()
    return CatixOAuthProvider(store, derive_jwt_key(high_entropy_material=secret, salt="catix-mcp-oauth"), index)
