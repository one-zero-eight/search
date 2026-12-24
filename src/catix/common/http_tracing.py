"""Client tracing with bounded backend names; no request data or context propagation."""

import logging
from contextlib import contextmanager

import httpx
from opentelemetry.trace import Span, SpanKind, StatusCode

from catix.agent import tracing

log = logging.getLogger("catix.http")
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def request_span(backend: str, method: str, *, kind: str | None = None, model: str | None = None):
    """Use a fixed backend label, not a URL or a caller-supplied identifier."""
    method = method.upper()
    method = method if method in _METHODS else "_OTHER"
    attrs = {"http.request.method": method}
    if kind is not None:
        attrs["openinference.span.kind"] = kind
        if model is not None:
            attrs[f"{kind.lower()}.model_name"] = model
    return tracing.operation(f"{method} {backend}", kind=SpanKind.CLIENT, attributes=attrs)


def status(span: Span | None, response: httpx.Response, *, refuse_redirects: bool = False) -> None:
    if span is not None:
        span.set_attribute("http.response.status_code", response.status_code)
        if response.status_code >= 400 or (refuse_redirects and 300 <= response.status_code < 400):
            span.set_status(StatusCode.ERROR)


class Client(httpx.Client):
    """Trace buffered requests and streamed bodies without duplicating their spans."""

    def __init__(self, *, backend: str, **kwargs):
        super().__init__(**kwargs)
        self._backend = backend

    @contextmanager
    def _operation(self, method: str):
        with request_span(self._backend, method) as span:
            try:
                yield span
            except httpx.RequestError as error:
                # The exception text and traceback can include the request URL or upstream data.
                log.error("upstream_http_failure backend=%s exception=%s", self._backend, type(error).__name__)
                raise

    def _response_status(self, span: Span | None, response: httpx.Response) -> None:
        status(span, response, refuse_redirects=True)
        if response.is_server_error:
            log.error("upstream_http_failure backend=%s status=%d", self._backend, response.status_code)

    def send(self, request: httpx.Request, *, stream: bool = False, **kwargs) -> httpx.Response:
        if stream:  # Covered by the streaming context manager below.
            return super().send(request, stream=True, **kwargs)
        with self._operation(request.method) as span:
            response = super().send(request, **kwargs)
            self._response_status(span, response)
            return response

    @contextmanager
    def stream(self, method: str, url: httpx.URL | str, **kwargs):
        with self._operation(method) as span:
            with super().stream(method, url, **kwargs) as response:
                self._response_status(span, response)
                yield response
