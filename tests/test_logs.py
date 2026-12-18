"""Trace context appears in both standard-library and structlog messages."""

import json
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("format", ["json", "console"])
def test_only_logs_in_a_span_get_its_trace_id(format):
    run = subprocess.run(
        [sys.executable, "-c", """
import logging
import structlog
from opentelemetry.sdk.trace import TracerProvider
from catix.common import logs

logs.setup()
tracer = TracerProvider().get_tracer('test-logs')
with tracer.start_as_current_span('operation') as span:
    print(f'{span.get_span_context().trace_id:032x}')
    logging.getLogger('test').info('stdlib message')
    structlog.get_logger('test').info('structlog message')
logging.getLogger('test').info('outside span')
"""],
        env={**os.environ, "LOG_FORMAT": format}, capture_output=True, text=True, timeout=10, check=True,
    )
    trace_id = run.stdout.strip()
    inside_stdlib, inside_structlog, outside = run.stderr.splitlines()
    if format == "json":
        assert json.loads(inside_stdlib)["trace_id"] == trace_id
        assert json.loads(inside_structlog)["trace_id"] == trace_id
        assert "trace_id" not in json.loads(outside)
    else:
        assert f"trace_id={trace_id}" in inside_stdlib
        assert f"trace_id={trace_id}" in inside_structlog
        assert "trace_id=" not in outside
