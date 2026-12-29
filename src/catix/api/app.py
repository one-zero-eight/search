"""The HTTP API (`catix-api`): the paths and JSON of the InNoHassle search service, answered by Catix.

    GET  /search/search                    cards from the wiki          POST /ask/   the agent, a conversation by chat_id
    POST /search/search/{id}/feedback      likes of the cards           POST /act/   mock (Catix has no actions)
    POST /ask/{id}/feedback                vote and optional comment kept with the answer in Postgres
    GET  /ask/chats, /ask/chats/{id}       the user's chats with the assistant, to come back to one (kept in Postgres)
    PATCH /ask/chats/{id}                  the user renames a chat (the model names it by its first question)
    DELETE /ask/chats/{id}                 the user deletes a chat with the agent's memory of it
    POST /{section}/parse                a request for the wiki's own run (Redis queue)   GET /parse/{id}   where it is
    POST /sites/new                      a new site for the wiki's run (Redis queue)
    GET  /users/my-calendar.ics          the user's personal calendar (the events they added under the answers)
    GET/POST/PUT/DELETE /admin/*          the Catix admin panel of the site (/search/admin): admins, Telegram and MAX sources, proposals, abuse
    POST /users/my-calendar/events/{id}  the "➕ В мой календарь" button under an answer of /ask/ (its calendar_events)
    POST /mcp                            the public MCP server (OAuth issued by Catix itself): search, chats, wiki, calendar, Moodle
    /authorize, /token, /revoke, /.well-known/*   its OAuth endpoints and metadata
    GET/POST /mcp-oauth/requests/*       the consent page of innohassle.ru approves or denies an MCP client with the user's token
    GET /mcp-oauth/grants, DELETE .../{id}   the user's signed-in MCP clients and ending one
"""

import contextlib
import logging
import re

import uvicorn
from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import RedirectResponse
from fastapi.routing import APIRoute
from prometheus_client import start_http_server
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from catix.agent import tracing
from catix.api import admin, ask, attachments, mcp_oauth, metrics, moodle, parsers, search, sources, users
from catix.common import logs
from catix.innohassle import mcp_client, mcp_server
from catix.settings import settings

log = logging.getLogger("catix.api")

public_mcp = mcp_server.public_app()


class _CalendarExportAccessLogFilter(logging.Filter):
    """Keep the reusable subscription credential out of Uvicorn's request-target log field."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            target = args[2]
            path = target.split("?", 1)[0]
            if path.endswith("/users/calendar-export.ics"):
                record.args = (*args[:2], path, *args[3:])
        return True


_calendar_export_log_filter = _CalendarExportAccessLogFilter()
logging.getLogger("uvicorn.access").addFilter(_calendar_export_log_filter)


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    async with mcp_client.catalogue() as private_mcp, ask.memory(), public_mcp.lifespan(_app):
        try:
            yield {"private_mcp": private_mcp}
        finally:
            await ask.stop_background()


class _PrivateMCPContext:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # ASGI runs lifespan and HTTP requests in separate tasks. State carries
        # the runtime across that boundary; context carries it into agent tasks.
        if scope["type"] == "http" and (runtime := scope.get("state", {}).get("private_mcp")) is not None:
            with mcp_client.use_catalogue(runtime):
                await self.app(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def unique_operation_id(route: APIRoute) -> str:
    """operationId = tag + function name: clients generate their code from it."""
    operation_id = f"{route.tags[0]}_{route.name}".lower() if route.tags else route.name.lower()
    return re.sub(r"\W+", "_", operation_id)


app = FastAPI(
    title="InNoHassle Search API",
    summary="Search service for InNoHassle ecosystem.",
    description="Answers questions about Innopolis University with Catix: its wiki, the chats and the campus.\n\n"
    "Note: API is unstable. Endpoints and models may change in the future.",
    version="0.1.0",
    contact={"name": "one-zero-eight (Telegram)", "url": "https://t.me/one_zero_eight"},
    license_info={"name": "MIT License", "identifier": "MIT"},
    servers=[
        {"url": settings.api_root_path, "description": "Current"},
        {"url": "https://api.innohassle.ru/catix/v0", "description": "Production environment"},
        {"url": "https://api.innohassle.ru/catix/staging-v0", "description": "Staging environment"},
    ],
    root_path=settings.api_root_path,
    root_path_in_servers=False,
    generate_unique_id_function=unique_operation_id,
    docs_url=None,
    redoc_url=None,
    redirect_slashes=False,
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=settings.api_cors_allow_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def protect_calendar_export_access_log(request: Request, call_next):
    # Uvicorn may configure logging after importing this module (its CLI path does). Install before it logs this request.
    access_logger = logging.getLogger("uvicorn.access")
    if _calendar_export_log_filter not in access_logger.filters:
        access_logger.addFilter(_calendar_export_log_filter)
    return await call_next(request)


app.add_middleware(_PrivateMCPContext)
app.add_middleware(tracing.HTTPServerMiddleware, propagate=False)
if settings.api_metrics_host:
    app.add_middleware(metrics.HTTPMetrics)


@app.get("/", tags=["Root"], include_in_schema=False)
async def redirect_to_docs(request: Request):
    return RedirectResponse(url=request.url_for("swagger_ui_html").path)


@app.get("/docs", tags=["System"], include_in_schema=False)
async def swagger_ui_html(request: Request):
    root_path = request.scope.get("root_path", "").rstrip("/")
    return get_swagger_ui_html(
        openapi_url=root_path + app.openapi_url,
        title=app.title + " - Swagger UI",
        swagger_js_url="https://api.innohassle.ru/swagger/swagger-ui-bundle.js",
        swagger_css_url="https://api.innohassle.ru/swagger/swagger-ui.css",
        swagger_favicon_url="https://api.innohassle.ru/swagger/favicon.png",
        swagger_ui_parameters={"tryItOutEnabled": True, "persistAuthorization": True, "filter": True},
    )


for _router in (admin.router, search.router, attachments.router, ask.router, parsers.router, users.router, sources.router, moodle.router, mcp_oauth.router):
    app.include_router(_router)
for _route in public_mcp.routes:  # /mcp, the OAuth endpoints and their metadata
    app.add_route(_route.path, public_mcp, include_in_schema=False)  # ty: ignore[invalid-argument-type]  # an ASGI app, not a view


def main() -> None:
    logs.setup()
    if settings.api_metrics_host:
        try:
            start_http_server(9464, addr=settings.api_metrics_host, registry=metrics.REGISTRY)
        except OSError:
            log.exception("Could not start the private API metrics listener")
    uvicorn.run(app, host=settings.api_host, port=settings.api_port, proxy_headers=False, log_config=None)
