"""The consent step of the MCP sign-in: the site's page (innohassle.ru/catix/authorize) shows what a client asks for and, with the
user's InNoHassle token, approves or denies it. The OAuth endpoints themselves are served at the root of the public MCP app."""

from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from catix.api.auth import VerifiedDep
from catix.innohassle import mcp_oauth

router = APIRouter(prefix="/mcp-oauth", tags=["MCP OAuth"])

_GONE = HTTPException(404, "The request expired or was already used")


class McpConsentRequest(BaseModel):
    client_id: str
    "The URL of the client's metadata document (CIMD)"
    client_name: str | None
    "The name from the client's metadata document"
    verified_client_host: str
    "The domain that publishes the client's metadata document: it proves who the client is"
    redirect_uri: str
    "Where the browser returns to after the answer, from the client's metadata document"
    scopes: list[str]


class McpGrant(BaseModel):
    id: str
    client_id: str
    "The URL of the client's metadata document (CIMD)"
    client_name: str | None
    verified_client_host: str
    created_at: int
    "Unix time of the consent"
    expires_at: int
    "Unix time after which the client must ask for a new consent, however often it refreshes"


class McpConsentRedirect(BaseModel):
    redirect_to: str
    "The client's redirect URI with the code (approved) or the error (denied); the page sends the browser there"


@router.get("/requests/{request_id}")
async def get_request(request_id: str, user: VerifiedDep) -> McpConsentRequest:
    try:
        pending = await mcp_oauth.provider().describe_request(request_id)
    except mcp_oauth.ConsentRequestGone:
        raise _GONE from None
    return McpConsentRequest(
        client_id=pending.client_id, client_name=pending.client_name,
        verified_client_host=urlsplit(pending.client_id).hostname or pending.client_id,
        redirect_uri=pending.redirect_uri, scopes=pending.scopes,
    )


@router.post("/requests/{request_id}/approve")
async def approve_request(request_id: str, user: VerifiedDep) -> McpConsentRedirect:
    try:
        return McpConsentRedirect(redirect_to=await mcp_oauth.provider().approve_request(request_id, user.innohassle_id, user.email))
    except mcp_oauth.ConsentRequestGone:
        raise _GONE from None


@router.post("/requests/{request_id}/deny")
async def deny_request(request_id: str, user: VerifiedDep) -> McpConsentRedirect:
    try:
        return McpConsentRedirect(redirect_to=await mcp_oauth.provider().deny_request(request_id))
    except mcp_oauth.ConsentRequestGone:
        raise _GONE from None


@router.get("/grants")
async def list_grants(user: VerifiedDep) -> list[McpGrant]:
    """The MCP clients the user signed in and that still have access."""
    sessions = await mcp_oauth.provider().list_sessions(user.innohassle_id)
    return [McpGrant(id=s.id, client_id=s.client_id, client_name=s.client_name, created_at=s.created_at, expires_at=s.expires_at,
                     verified_client_host=urlsplit(s.client_id).hostname or s.client_id) for s in sessions]


@router.delete("/grants/{grant_id}", status_code=204, responses={404: {"description": "No such sign-in of this user"}})
async def revoke_grant(grant_id: str, user: VerifiedDep) -> Response:
    """Ends the client's access: its refresh token stops working at once, its access token at its next call."""
    if not await mcp_oauth.provider().revoke_session(user.innohassle_id, grant_id):
        raise HTTPException(404, "No such sign-in")
    return Response(status_code=204)
