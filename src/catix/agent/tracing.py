"""OTLP tracing: `run_config` is the config for every agent call, `question` is the root span of one question.

The LangChain/LangGraph runs are traced by the OpenInference instrumentation, which sees every run in the process: model calls,
tools, middleware. The root span groups them under one entry with the question, the answer, the session and the user. `span`
adds the steps inside a tool (BM25, vectors, the reranker), so that a trace shows where a search spends its time. Without
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT no spans are exported.
"""

import contextlib
import contextvars
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from catix.settings import settings

log = logging.getLogger("catix.tracing")

_provider = None
_private: contextvars.ContextVar[bool] = contextvars.ContextVar("catix_private_files", default=False)
_wire = TraceContextTextMapPropagator()
_step: contextvars.ContextVar[trace.Span | None] = contextvars.ContextVar("catix_step", default=None)
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE", "CONNECT", "OPTIONS", "TRACE", "PATCH"})


def _setup(endpoint: str, service_name: str):
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    LangChainInstrumentor().instrument(tracer_provider=provider)
    return provider


if settings.otel_exporter_otlp_traces_endpoint:
    _provider = _setup(str(settings.otel_exporter_otlp_traces_endpoint), settings.otel_service_name)


def enabled() -> bool:
    return _provider is not None


@contextlib.contextmanager
def _infrastructure(name: str, kind: trace.SpanKind, context: Context, attributes: Attributes, *, step: bool = False):
    # Infrastructure spans never record exception messages or stack traces, which can include credentials or payloads.
    with _provider.get_tracer("catix").start_as_current_span(
        name, context=context, kind=kind, attributes=attributes, record_exception=False, set_status_on_exception=False,
    ) as current:
        token = _step.set(current if step else None)
        try:
            yield current
        except Exception as error:
            current.set_attribute("error.type", type(error).__name__)
            current.set_status(trace.StatusCode.ERROR)
            raise
        finally:
            _step.reset(token)


@contextlib.contextmanager
def operation(name: str, *, kind: trace.SpanKind = trace.SpanKind.INTERNAL, attributes: Attributes = None,
              allow_root: bool = False):
    """Time an operation under the active trace, unless this instrumented entry point can start a trace itself."""
    parent = _parent()
    if parent is None and not (allow_root and enabled()):
        yield None
        return
    context = trace.set_span_in_context(parent) if parent is not None else Context()
    with _infrastructure(name, kind, context, attributes, step=True) as current:
        yield current


def inject(headers: dict[str, str]) -> None:
    """Pass W3C trace context, not baggage, to a trusted Catix peer."""
    if (parent := _parent()) is not None:
        _wire.inject(headers, context=trace.set_span_in_context(parent))


@contextlib.contextmanager
def consume(name: str, headers: Mapping[str, str], *, attributes: Attributes = None):
    """Continue a request received on a private queue; old messages without context still work."""
    if enabled():
        context = _wire.extract(headers, context=Context())
        if trace.get_current_span(context).get_span_context().is_valid:
            with _infrastructure(name, trace.SpanKind.CONSUMER, context, attributes) as current:
                yield current
            return
    yield None


class HTTPServerMiddleware:
    """Instrument ASGI from request arrival through the last body chunk, including SSE."""

    def __init__(self, app: ASGIApp, *, propagate: bool):
        self.app = app
        self.propagate = propagate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not enabled() or scope["type"] != "http" or scope["path"] == "/health":
            await self.app(scope, receive, send)
            return
        context = Context()
        if self.propagate:
            headers = {key.decode("ascii"): value.decode("latin1") for key, value in scope["headers"]
                       if key in (b"traceparent", b"tracestate")}
            context = _wire.extract(headers, context=context)
        method = scope["method"] if scope["method"] in _HTTP_METHODS else "_OTHER"
        with _infrastructure(method, trace.SpanKind.SERVER, context, {"http.request.method": method}) as current:
            async def response(message: Message) -> None:
                if message["type"] == "http.response.start":
                    status = message["status"]
                    current.set_attribute("http.response.status_code", status)
                    if status >= 500:
                        current.set_status(trace.StatusCode.ERROR)
                await send(message)

            try:
                await self.app(scope, receive, response)
            finally:
                # The route template is safe to export, unlike the path (e.g. calendar credentials) or query.
                route = getattr(scope.get("route"), "path", None)
                if route:
                    current.set_attribute("http.route", route)
                    current.update_name(f"{method} {route}")


def is_private() -> bool:
    """The current question may contain private uploaded material, including follow-ups and tool arguments."""
    return _private.get()


@contextlib.contextmanager
def private(active: bool = True) -> Iterator[None]:
    """Mark a file conversation so application logs can redact content; tracing remains enabled."""
    if not active or is_private():
        yield
        return
    token = _private.set(True)
    try:
        yield
    finally:
        _private.reset(token)


def run_config(thread_id: str, user_id: str | None = None, name: str | None = None) -> dict:
    """Config for one LLM run: the conversation thread and, when tracing is on, the session and user of the trace and its name."""
    config: dict = {"configurable": {"thread_id": thread_id}}
    if name:
        config["run_name"] = name
    if enabled():  # OpenInference reads `session_id` and `user_id` from the run metadata
        config["metadata"] = {"session_id": thread_id, **({"user_id": user_id} if user_id else {})}
    return config


@dataclass
class Question:
    """The root span of one question. The trace ID is absent when tracing is off."""

    trace_id: str | None = None
    _span: object | None = field(default=None, repr=False)

    def answer(self, text: str) -> None:
        if self._span is not None:
            self._span.set_attribute("output.value", text)  # type: ignore[attr-defined]


@contextlib.contextmanager
def question(
    thread_id: str, user_id: str | None, text: str, name: str = "question", kind: str = "AGENT", *, trace_kind: str | None = None,
) -> Iterator[Question]:
    """Create a question root span; optionally attach a product-specific trace kind."""
    if not enabled():
        yield Question()
        return
    attributes = {"openinference.span.kind": kind, "session.id": thread_id, "input.value": text}
    if trace_kind is not None:
        attributes["catix.trace.kind"] = trace_kind
    if user_id:
        attributes["user.id"] = user_id
    with _provider.get_tracer("catix").start_as_current_span(name, attributes=attributes) as span:
        context = span.get_span_context()
        yield Question(trace_id=format(context.trace_id, "032x"), _span=span)


def _parent():
    """The span a step belongs to: the step it is inside of, else the LangChain run (a tool) it is called from. The
    OpenInference spans of LangChain runs are not the current OpenTelemetry span, so a step would hang off the question."""
    if not enabled():
        return None
    step = _step.get()
    if step is not None and step.is_recording():
        return step
    import langchain_core.runnables.config  # noqa: F401 - get_current_span reads it as an attribute, which needs the import
    from openinference.instrumentation.langchain import get_current_span

    for candidate in (get_current_span(), trace.get_current_span()):
        if candidate is not None and candidate.is_recording():
            return candidate
    return None


@contextlib.contextmanager
def span(name: str, kind: str = "CHAIN", input: object = None, **attributes) -> Iterator[Callable[[object], None]]:
    """`with tracing.span("bm25", "RETRIEVER", input=words) as done: ...; done(result)`: one step of a search as a child of
    the tool that runs it, with its time. `done` records what the step gave (a count or a short value).

    Only inside a traced question: the worker's embeddings and the experiments make no traces of their own."""
    parent = _parent()
    if parent is None:
        yield lambda _: None
        return
    attrs = {"openinference.span.kind": kind, **{k: v for k, v in attributes.items() if v is not None}}
    if input is not None:
        attrs["input.value"] = input if isinstance(input, str) else json.dumps(input, ensure_ascii=False, default=str)
    with _provider.get_tracer("catix").start_as_current_span(name, context=trace.set_span_in_context(parent), attributes=attrs) as current:
        token = _step.set(current)
        try:
            yield lambda output: current.set_attribute(
                "output.value", output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, default=str)
            )
        finally:
            _step.reset(token)


def carry(fn: Callable) -> Callable:
    """`fn` that runs inside the current step in another thread: a thread pool does not carry the context, and the steps
    run there would hang off nothing."""
    parent = _parent()
    if parent is None:
        return fn

    def run(*args, **kwargs):
        token = _step.set(parent)
        try:
            with trace.use_span(parent, record_exception=False, set_status_on_exception=False):
                return fn(*args, **kwargs)
        finally:
            _step.reset(token)

    return run


def log_status() -> None:
    """Say at startup (after logging is configured) whether and where traces go."""
    if enabled():
        log.info("OTLP tracing on (%s, service %s)", settings.otel_exporter_otlp_traces_endpoint, settings.otel_service_name)
    else:
        log.info("tracing is off: set OTEL_EXPORTER_OTLP_TRACES_ENDPOINT to enable it")


def flush() -> None:
    if _provider is not None:
        _provider.force_flush()
