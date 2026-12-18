"""Backend failures remain useful in traces without exporting user or service data."""

import httpx
import pytest
import redis
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from catix.agent import tracing
from catix.common import cache
from catix.innohassle import actions, client as backend


@pytest.fixture
def traces(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_provider", provider)
    yield provider.get_tracer(__name__), exporter
    provider.shutdown()


def test_domain_http_error_exports_status_not_credentials_or_payload(traces, monkeypatch):
    tracer, exporter = traces

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer private-service-token"
        assert "traceparent" not in request.headers and "baggage" not in request.headers
        return httpx.Response(403, json={"detail": "private-service-detail"})

    with backend._http_client("https://private-backend.example/private-path/", transport=httpx.MockTransport(reply)) as client:
        monkeypatch.setattr(backend, "_client", client)
        with tracer.start_as_current_span("request") as parent:
            with pytest.raises(backend.ServiceError) as exc:
                backend.my_music_room_profile("private-service-token")
        assert exc.value.status == 403

    child, = [span for span in exporter.get_finished_spans() if span.kind is SpanKind.CLIENT]
    assert child.parent == parent.get_span_context()
    assert child.status.status_code is StatusCode.ERROR
    assert child.attributes["http.response.status_code"] == 403
    for secret in ("private-service-token", "private-service-detail", "private-backend.example", "private-path"):
        assert secret not in child.to_json()


def test_streamed_domain_timeout_is_part_of_the_same_http_span(traces, monkeypatch):
    tracer, exporter = traces

    class InterruptedBody(httpx.SyncByteStream):
        def __iter__(self):
            raise httpx.ReadTimeout("private-stream-diagnostics")

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=InterruptedBody())

    with backend._http_client("https://private-backend.example/", transport=httpx.MockTransport(reply)) as client:
        monkeypatch.setattr(backend, "_client", client)
        with tracer.start_as_current_span("request"):
            with pytest.raises(httpx.ReadTimeout):
                actions.read("/maps/v0/scenes/areas/search", actions.AreaHit, {}, None, action_id="areas", note="")

    child, = [span for span in exporter.get_finished_spans() if span.kind is SpanKind.CLIENT]
    assert child.status.status_code is StatusCode.ERROR
    assert child.attributes["http.response.status_code"] == 200
    assert "private-stream-diagnostics" not in child.to_json()


def test_redis_connect_failure_is_traced_only_inside_a_request(traces, monkeypatch):
    tracer, exporter = traces

    class BrokenRedis:
        def get(self, key):
            raise redis.ConnectionError(f"private-redis-credentials while reading {key}")

    monkeypatch.setattr(cache, "_redis", BrokenRedis)
    monkeypatch.setattr(cache, "_down_until", 0.0)
    assert cache.get("private-cache-key") == (False, None)
    assert not exporter.get_finished_spans()

    with tracer.start_as_current_span("request"):
        assert cache.get("private-cache-key") == (False, None)

    child, = [span for span in exporter.get_finished_spans() if span.kind is SpanKind.CLIENT]
    assert child.attributes["db.system.name"] == "redis"
    assert child.status.status_code is StatusCode.ERROR
    assert "private-redis-credentials" not in child.to_json()
    assert "private-cache-key" not in child.to_json()
