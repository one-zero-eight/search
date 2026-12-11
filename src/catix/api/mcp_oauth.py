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
    client_name: str | None
    "The client's name: from its metadata document when verified_client_host is set, otherwise chosen by the client itself"
    verified_client_host: str | None
    "The domain of a client identified by its metadata document (CIMD): its name and redirect URIs are published there. None for a self-registered client, whose name is unverified"
    redirect_target: str
    "Where the browser returns to after the answer: scheme and host of the client's redirect URI"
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
    parts = urlsplit(pending.redirect_uri)
    verified = urlsplit(pending.client_id).hostname if pending.client_id.startswith("https://") else None
    return McpConsentRequest(
        client_name=pending.client_name, verified_client_host=verified,
        redirect_target=f"{parts.scheme}://{parts.netloc}", scopes=pending.scopes,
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
