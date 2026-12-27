"""In-process MCP client; each invocation gets its own session and credentials."""

import asyncio
import json
import logging
from concurrent.futures import Future
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar, copy_context
from threading import Thread
from time import perf_counter

from mcp.shared.exceptions import MCPError
from mcp.types import REQUEST_TIMEOUT
# MCP lazily imports this on the first result. Load its format parsers at startup,
# not inside the first user request; keep SDK output validation fully enabled.
import jsonschema  # noqa: F401
from fastmcp import Client, FastMCP
from fastmcp.telemetry import suppress_fastmcp_telemetry
from opentelemetry import baggage, context

from catix.agent import tracing
from catix.innohassle import mcp_server
from catix.innohassle.mcp_access import CREDENTIAL_MODES, CONFIRMATION_TOOLS

log = logging.getLogger("catix.mcp.client")
TIMEOUT = 40
MAX_OUTPUT_CHARS = 40_000


class PrivateMCPRuntime:
    """One running FastMCP server and its in-flight exchanges."""

    def __init__(self, server: FastMCP):
        self.server = server
        self.exchanges: set[asyncio.Task] = set()
        self.closing = False


_runtime: ContextVar[PrivateMCPRuntime | None] = ContextVar("private_mcp_runtime", default=None)


@contextmanager
def use_catalogue(runtime: PrivateMCPRuntime | None):
    handle = _runtime.set(runtime)
    try:
        yield
    finally:
        _runtime.reset(handle)


@asynccontextmanager
async def catalogue():
    """Own a private catalogue for the application's lifespan."""
    runtime = PrivateMCPRuntime(await mcp_server.build_server())
    # An idle local session keeps the FastMCP lifespan open across requests.
    with suppress_fastmcp_telemetry():
        async with Client(runtime.server, timeout=TIMEOUT, cache=False):
            with use_catalogue(runtime):
                try:
                    yield runtime
                finally:
                    runtime.closing = True
                    if runtime.exchanges:
                        await asyncio.gather(*runtime.exchanges, return_exceptions=True)


def _unknown_outcome() -> dict:
    return {"done": None, "outcome": "unknown",
            "error": "The operation may have completed, but its result could not be confirmed. "
                     "Do not retry automatically; use a fresh read to check the outcome."}


def _safe_operation_name(method: str, arguments: dict) -> str:
    if method != "call_tool":
        return method
    name = arguments.get("name")
    return name if isinstance(name, str) and name in CREDENTIAL_MODES else "unknown"


def _is_timeout(error: Exception) -> bool:
    return (isinstance(error, TimeoutError)
            or isinstance(error, MCPError) and error.code == REQUEST_TIMEOUT)


@asynccontextmanager
async def _connection(token: str | None, *, sport_token: str | None = None):
    runtime = _runtime.get()
    # Standalone graph invocations have no API lifespan.
    root = runtime.server if runtime is not None else await mcp_server.build_server()
    handle = context.attach(baggage.clear())
    try:
        with (tracing.operation("MCP", attributes={"openinference.span.kind": "CHAIN"}),
              mcp_server.credentials(token, sport_token=sport_token), suppress_fastmcp_telemetry()):
            async with Client(root, timeout=TIMEOUT, cache=False) as client:
                yield client
    finally:
        context.detach(handle)


def _data(result):
    if result.is_error:
        # Our adapter produces safe errors. Do not echo arbitrary transport/server diagnostics.
        structured = result.structured_content
        if isinstance(structured, dict) and structured.get("code") == "upstream_timeout":
            return {"code": "upstream_timeout", "error": "The upstream API request timed out; no reliable result was obtained."}
        text = " ".join(getattr(block, "text", "") for block in result.content).casefold()
        if "sign in" in text or "authentication" in text or "401" in text:
            return {"error": "This API operation requires signing in on innohassle.ru with a valid account."}
        return {"error": "The MCP operation was refused or is unavailable. No reliable result was obtained."}
    value = result.data
    if len(json.dumps(value, ensure_ascii=False)) > MAX_OUTPUT_CHARS:
        return {"error": "The MCP response is too large to use safely."}
    return value


async def _exchange(method: str, arguments: dict, token: str | None, sport_token: str | None, mutation: bool) -> dict:
    # Keep the original single-argument connection seam for ordinary reads.
    connection = _connection(token, sport_token=sport_token) if sport_token else _connection(token)
    async with connection as client:
        result = await client.call_tool(method, arguments, raise_on_error=False)
        # Protocol errors/oversized responses do not prove a write never happened.
        value = _data(result)
        if mutation and (result.is_error or not isinstance(value, dict)
                         or not (type(value.get("done")) is bool
                                 or (value.get("done") is None and value.get("outcome") == "unknown"))):
            return _unknown_outcome()
        if method == "search_tools":
            if isinstance(value, dict) and "error" in value:
                return value
            if not isinstance(value, list):
                return {"error": "The MCP server returned an invalid tool catalogue."}
            status = _data(await client.call_tool("service_status", {}, raise_on_error=False))
            return {"tools": value, "services": status}
        return value if isinstance(value, dict) else {"result": value}


def _consume_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


async def request(method: str, arguments: dict, token: str | None = None, *,
                  sport_token: str | None = None) -> dict:
    """Call one of the adapter's fixed interface tools; the model never chooses a URL or transport."""
    if method not in {"search_tools", "call_tool"}:
        return {"error": "Unsupported MCP interface operation."}
    mutation = method == "call_tool" and isinstance(arguments.get("name"), str) and arguments["name"] in CONFIRMATION_TOOLS
    started = perf_counter()
    operation = _safe_operation_name(method, arguments)
    runtime = _runtime.get()
    if runtime is not None and runtime.closing:
        return _unknown_outcome() if mutation else {"error": "The InNoHassle MCP adapter is shutting down."}
    exchange = asyncio.create_task(_exchange(method, arguments, token, sport_token, mutation))
    if runtime is not None:
        runtime.exchanges.add(exchange)
        exchange.add_done_callback(runtime.exchanges.discard)
    try:
        async with asyncio.timeout(TIMEOUT):
            return await asyncio.shield(exchange)
    except Exception as e:  # Transport/protocol errors can contain credentials or private backend diagnostics.
        log.warning("MCP request failed tool=%s exception=%s elapsed_ms=%.1f",
                    operation, type(e).__name__, (perf_counter() - started) * 1000)
        if mutation:
            return _unknown_outcome()
        if _is_timeout(e):
            return {"code": "mcp_timeout", "error": "The MCP adapter request timed out; no reliable result was obtained."}
        return {"error": "The InNoHassle MCP adapter could not answer. Try again later."}
    finally:
        if not exchange.done():
            # A sync tool already executing may finish, but its disconnect must not hold up the caller.
            exchange.add_done_callback(_consume_exception)
            exchange.cancel()
        else:
            _consume_exception(exchange)


def request_sync(method: str, arguments: dict, token: str | None = None, *,
                 sport_token: str | None = None) -> dict:
    """Bridge sync callers; native async callers use request instead.

    A synchronous caller may run on an event-loop thread. Run its request in a
    context-preserving worker rather than nesting loops.
    """
    kwargs = {"sport_token": sport_token} if sport_token else {}

    result: Future[dict] = Future()

    async def invoke():
        try:
            result.set_result(await request(method, arguments, token, **kwargs))
        except BaseException as error:
            result.set_exception(error)

    def run():
        try:
            # The worker has its own event loop; it cannot borrow the API server.
            # Close even if loop startup fails before asyncio.run can await this coroutine.
            with use_catalogue(None), closing(invoke()) as invocation:
                asyncio.run(invocation)
        except BaseException as error:
            if result.done():
                log.warning("MCP worker shutdown failed exception=%s", type(error).__name__)
            else:
                result.set_exception(error)

    # Deliver the result before asyncio.run waits for cancelled session cleanup.
    # A running synchronous tool may still need to finish after the deadline.
    Thread(target=copy_context().run, args=(run,), daemon=True).start()
    return result.result()
