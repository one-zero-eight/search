"""The consent step of the MCP sign-in: the site's page (innohassle.ru/catix/authorize) shows what a client asks for and, with the
user's InNoHassle token, approves or denies it. The OAuth endpoints themselves are served at the root of the public MCP app."""

from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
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
