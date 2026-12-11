"""Catix as the OAuth authorization server of its public MCP server.

MCP clients register, authorize and exchange tokens with Catix only. The user is identified on a consent page of
innohassle.ru, which hands the browser's InNoHassle token to the Catix API (`api/mcp_oauth.py`) once; Catix then issues
its own access JWTs (carrying the uid and email) and rotating refresh tokens. State lives in Redis (or memory without it)."""

import functools
import hashlib
import logging
import secrets
import time
from urllib.parse import urlencode, urlsplit

from fastmcp.server.auth.cimd import CIMDClientManager
from fastmcp.server.auth.auth import ClientRegistrationOptions, OAuthProvider, RevocationOptions
from fastmcp.server.auth.jwt_issuer import JWTIssuer, derive_jwt_key
from joserfc.errors import JoseError
from key_value.aio.adapters.pydantic import PydanticAdapter
from key_value.aio.protocols.key_value import AsyncKeyValue
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.stores.redis import RedisStore
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware
from pydantic import BaseModel
from starlette.routing import Route

from catix.settings import settings

log = logging.getLogger("catix.mcp.oauth")

SCOPE = "catix"
REQUEST_TTL = 600
CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CLIENT_TTL = 90 * 24 * 3600  # longer than REFRESH_TTL: the token endpoint needs the client to refresh; renewed on every token issue


# The consent page sends the browser to the registered redirect URI, so a scheme that runs code or shows a page of the
# attacker (javascript:, data:) on innohassle.ru's origin must never be registered.
_UNSAFE_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "blob", "about", "filesystem", "view-source"})
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
MAX_CLIENT_NAME = 100


def _safe_redirect_uri(uri: str) -> bool:
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if scheme == "https":
        return bool(parts.hostname) and not parts.username
    if scheme == "http":
        return parts.hostname in _LOOPBACK  # a native app's loopback redirect (RFC 8252)
    return bool(scheme) and scheme not in _UNSAFE_SCHEMES  # app schemes: cursor://, vscode://


class _Pending(BaseModel):
    client_id: str
    client_name: str | None
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None
    scopes: list[str]
    resource: str | None


class _Code(AuthorizationCode):
    email: str


class _Grant(BaseModel):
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


class CatixOAuthProvider(OAuthProvider):
    def __init__(self, store: AsyncKeyValue, signing_key: bytes):
        base = str(settings.public_api_url).rstrip("/")
        super().__init__(
            base_url=base,
            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
        )
        self._jwt = JWTIssuer(issuer=base, audience=f"{base}/mcp", signing_key=signing_key)
        self._clients = PydanticAdapter(store, OAuthClientInformationFull, "catix-mcp-oauth-clients", raise_on_validation_error=True)
        self._requests = PydanticAdapter(store, _Pending, "catix-mcp-oauth-requests", raise_on_validation_error=True)
        self._codes = PydanticAdapter(store, _Code, "catix-mcp-oauth-codes", raise_on_validation_error=True)
        self._refresh = PydanticAdapter(store, _Grant, "catix-mcp-oauth-refresh", raise_on_validation_error=True)
        self._cimd = CIMDClientManager(enable_cimd=True, default_scope=SCOPE)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not self._cimd.is_cimd_client_id(client_id):
            return await self._clients.get(key=client_id)
        client = await self._cimd.get_client(client_id)  # None (and a FastMCP warning) when the document is unreachable or invalid
        if client is None:
            return None
        if client.token_endpoint_auth_method != "none":
            log.warning("MCP CIMD client refused: only public clients are supported client_id=%s", client_id)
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
        handler = cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"])
        return [
            Route(route.path, endpoint=handler, methods=route.methods, name=route.name, include_in_schema=route.include_in_schema)
            if isinstance(route, Route) and route.path == "/.well-known/oauth-authorization-server" else route
            for route in routes
        ]

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        options = self.client_registration_options
        if client_info.scope is not None and options is not None and options.valid_scopes is not None:
            invalid = set(client_info.scope.split()) - set(options.valid_scopes)
            if invalid:
                raise ValueError(f"Requested scopes are not valid: {', '.join(sorted(invalid))}")
        if client_info.client_id is None:
            raise ValueError("client_id is required for client registration")
        if not client_info.redirect_uris or not all(_safe_redirect_uri(str(uri)) for uri in client_info.redirect_uris):
            raise RegistrationError("invalid_redirect_uri", "Redirect URIs must be https, http on the loopback, or an app scheme")
        if client_info.client_name is not None:
            client_info.client_name = client_info.client_name[:MAX_CLIENT_NAME]
        await self._clients.put(key=client_info.client_id, value=client_info, ttl=CLIENT_TTL)
        log.info("MCP client registered client_id=%s name=%r", client_info.client_id, client_info.client_name)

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
        return await self._issue(
            client.client_id, authorization_code.scopes, authorization_code.subject or "", authorization_code.email,
            authorization_code.resource,
        )

    async def _issue(self, client_id: str, scopes: list[str], uid: str, email: str, resource: str | None) -> OAuthToken:
        access = self._jwt.issue_access_token(
            client_id=client_id, scopes=scopes, jti=secrets.token_urlsafe(16), expires_in=ACCESS_TTL,
            subject=uid, extra_claims={"email": email},
        )
        client = await self._clients.get(key=client_id)
        if client is not None:  # an active client does not expire; an abandoned registration does
            await self._clients.put(key=client_id, value=client, ttl=CLIENT_TTL)
        refresh = secrets.token_urlsafe(32)
        log.info("MCP tokens issued client_id=%s uid=%s", client_id, uid)
        await self._refresh.put(key=_refresh_key(refresh), ttl=REFRESH_TTL, value=_Grant(
            client_id=client_id, scopes=scopes, uid=uid, email=email, resource=resource, expires_at=int(time.time()) + REFRESH_TTL,
        ))
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes),
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        grant = await self._refresh.get(key=_refresh_key(refresh_token))
        if grant is None or grant.client_id != client.client_id:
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
        requested = scopes or grant.scopes
        if not set(requested) <= set(grant.scopes):
            log.warning("MCP refresh asked scopes beyond the grant client_id=%s", grant.client_id)
            raise TokenError("invalid_scope", "Requested scopes exceed the granted ones")
        return await self._issue(grant.client_id, requested, grant.uid, grant.email, grant.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        try:
            payload = self._jwt.verify_token(token)
        except JoseError:
            return None
        return AccessToken(
            token=token, client_id=payload["client_id"], scopes=payload["scope"].split(), expires_at=int(payload["exp"]),
            claims=payload,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        return await self.load_access_token(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, RefreshToken):
            await self._refresh.delete(key=_refresh_key(token.token))
            log.info("MCP refresh token revoked client_id=%s", token.client_id)
        # An access token is self-contained and lives at most ACCESS_TTL.


@functools.cache
def provider() -> CatixOAuthProvider:
    store = RedisStore(url=settings.redis_url) if settings.redis_url else MemoryStore()
    if settings.mcp_oauth_secret is None:
        log.warning("MCP_OAUTH_SECRET is not set: MCP sign-ins end when catix-api restarts")
        secret = secrets.token_hex(32)
    else:
        secret = settings.mcp_oauth_secret.get_secret_value()
    return CatixOAuthProvider(store, derive_jwt_key(high_entropy_material=secret, salt="catix-mcp-oauth"))
