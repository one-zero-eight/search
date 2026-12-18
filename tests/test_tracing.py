"""Exercise the configured OTLP/HTTP exporter without a running Tempo or model."""

import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import SimpleQueue
from threading import Thread

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


def test_question_and_langchain_spans_reach_otlp():
    received = SimpleQueue()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.put((self.path, self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.end_headers()

    with ThreadingHTTPServer(('127.0.0.1', 0), Receiver) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        try:
            run = subprocess.run(
                [sys.executable, '-c', '''
from concurrent.futures import ThreadPoolExecutor

from catix.agent import tracing
from langchain_core.runnables import RunnableLambda
from opentelemetry.trace import get_current_span

def uppercase(text):
    with ThreadPoolExecutor(max_workers=1) as pool:
        def work():
            # OTel-only consumers see the LangChain context too, not just Catix's span helpers.
            parent = get_current_span().get_span_context()
            with tracing.operation('thread-work') as operation:
                assert operation.get_span_context().trace_id == parent.trace_id
                return text.upper()
        return pool.submit(tracing.carry(work)).result()

with tracing.question('synthetic-chat', 'synthetic-user', 'A question') as question:
    result = RunnableLambda(uppercase, name='uppercase-answer').invoke(
        'An answer', tracing.run_config('synthetic-chat', 'synthetic-user')
    )
    question.answer(result)
tracing.flush()
print(question.trace_id)
'''],
                env={
                    **{k: v for k, v in os.environ.items() if not k.startswith('OTEL_')},
                    'OTEL_EXPORTER_OTLP_TRACES_ENDPOINT': f'http://127.0.0.1:{server.server_port}/v1/traces',
                    'OTEL_SERVICE_NAME': 'test-otlp-export',
                },
                capture_output=True, text=True, timeout=15, check=True,
            )
        finally:
            server.shutdown()
            thread.join()

    resources = []
    while not received.empty():
        path, body = received.get_nowait()
        assert path == '/v1/traces'
        resources.extend(ExportTraceServiceRequest.FromString(body).resource_spans)
    spans = {span.name: span for resource in resources for scope in resource.scope_spans for span in scope.spans}
    root = spans['question']
    child = spans['uppercase-answer']
    assert root.trace_id.hex() == run.stdout.strip()
    assert child.trace_id == root.trace_id
    assert child.parent_span_id == root.span_id
    assert spans['thread-work'].parent_span_id == child.span_id
    attributes = {attr.key: attr.value.string_value for attr in root.attributes}
    assert attributes['session.id'] == 'synthetic-chat'
    assert attributes['user.id'] == 'synthetic-user'
    assert attributes['input.value'] == 'A question'
    assert attributes['output.value'] == 'AN ANSWER'
    assert {attr.value.string_value for resource in resources for attr in resource.resource.attributes
            if attr.key == 'service.name'} == {'test-otlp-export'}
