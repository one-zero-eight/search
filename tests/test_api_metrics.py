from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from catix.api.metrics import HTTPMetrics, REGISTRY


def test_api_metrics_record_status_and_route_template_without_request_values():
    app = FastAPI()
    app.add_middleware(HTTPMetrics)

    @app.get('/metrics-test/{item}')
    def lookup(item: str):
        return {'item': item}

    with TestClient(app) as client:
        assert client.get('/metrics-test/private-item?token=private-query').status_code == 200
        assert client.get('/private-missing-path').status_code == 404
    rendered = generate_latest(REGISTRY).decode()
    assert 'catix_api_http_request_duration_seconds_count{method="GET",route="/metrics-test/{item}",status="200"} 1.0' in rendered
    assert 'catix_api_http_request_duration_seconds_count{method="GET",route="unmatched",status="404"}' in rendered
    assert 'private-' not in rendered
