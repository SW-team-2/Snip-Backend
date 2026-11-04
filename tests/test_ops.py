from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import __version__
from app.core.db import get_db
from app.main import app


class FakeSession:
    def __init__(self, fail: bool = False):
        self.fail = fail

    def execute(self, *args, **kwargs):
        if self.fail:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))


def _client_with(session: FakeSession) -> TestClient:
    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


def teardown_function():
    app.dependency_overrides.clear()


def test_healthz_ok():
    res = _client_with(FakeSession()).get("/healthz")

    assert res.status_code == 200
    assert res.json() == {"status": "ok", "version": __version__, "db": "ok"}


def test_healthz_db_down_returns_503():
    res = _client_with(FakeSession(fail=True)).get("/healthz")

    assert res.status_code == 503
    assert res.json()["db"] == "degraded"


def test_metrics_returns_prometheus_text():
    res = _client_with(FakeSession()).get("/metrics")

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    # 봉투를 씌우지 않는다 — JSON 이 아니라 exposition format 이어야 한다.
    assert "snip_http_requests_total" in res.text


def test_metrics_counts_requests_by_route_template():
    client = _client_with(FakeSession())
    client.get("/healthz")

    body = client.get("/metrics").text

    assert 'snip_http_requests_total{method="GET",path="/healthz",status="200"}' in body


def test_metrics_does_not_count_itself():
    client = _client_with(FakeSession())
    client.get("/metrics")

    body = client.get("/metrics").text

    assert 'path="/metrics"' not in body


def test_metrics_records_latency():
    client = _client_with(FakeSession())
    client.get("/healthz")

    body = client.get("/metrics").text

    assert 'snip_http_request_duration_seconds_count{method="GET",path="/healthz"}' in body


def test_metrics_is_documented_in_openapi():
    # 스펙 원본(openapi.yaml)에 있는 경로이므로 Swagger 에도 보여야 한다.
    assert "/metrics" in app.openapi()["paths"]


def test_metrics_exposes_analytics_duration():
    body = _client_with(FakeSession()).get("/metrics").text

    assert "snip_analytics_duration_seconds" in body
