from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import __version__
from app.core.db import MAX_CONCURRENT_REQUESTS, get_db
from app.core.metrics import image_tag_of, set_build_info
from app.main import app
from app.services.clicks import record_click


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


# ── 장애 신호 메트릭 ────────────────────────────────────────────


def _sample(body: str, prefix: str) -> float:
    """exposition 본문에서 prefix 로 시작하는 줄의 값. 없으면 0."""
    for line in body.splitlines():
        if line.startswith(prefix):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


@pytest.mark.parametrize(
    ("image", "tag"),
    [
        ("hjkim18/snip-backend:prod-31", "prod-31"),
        ("registry.local:5000/snip-backend:dev-7", "dev-7"),
        ("registry.local:5000/snip-backend", "unknown"),
        ("", "unknown"),
    ],
)
def test_image_tag_of(image, tag):
    assert image_tag_of(image) == tag


def test_build_info_exposes_version_and_image_tag():
    set_build_info(__version__, "hjkim18/snip-backend:prod-31")
    try:
        body = _client_with(FakeSession()).get("/metrics").text
    finally:
        set_build_info(__version__, "")

    assert f'snip_build_info{{image_tag="prod-31",version="{__version__}"}} 1.0' in body
    # 이전 값이 남아 시계열이 두 개가 되면 안 된다
    assert body.count("snip_build_info{") == 1


def test_unhandled_exception_is_counted_by_type():
    class BrokenSession:
        def __getattr__(self, name):
            raise RuntimeError("db exploded")

    app.dependency_overrides[get_db] = lambda: BrokenSession()
    client = TestClient(app)
    prefix = 'snip_unhandled_exceptions_total{exc_type="RuntimeError"}'
    before = _sample(client.get("/metrics").text, prefix)

    res = client.get("/api/links", headers={"X-User-Id": "1"})

    assert res.status_code == 500
    assert _sample(client.get("/metrics").text, prefix) == before + 1


def test_click_record_failure_is_counted(monkeypatch):
    def broken_factory():
        raise RuntimeError("pool exhausted")

    client = _client_with(FakeSession())
    prefix = "snip_click_record_failures_total"
    before = _sample(client.get("/metrics").text, prefix)

    record_click(
        broken_factory,
        url_id=1,
        clicked_at=datetime(2026, 11, 12),
        ip="1.2.3.4",
        user_agent="",
        referer=None,
    )

    assert _sample(client.get("/metrics").text, prefix) == before + 1


def test_db_pool_metrics_are_exposed():
    body = _client_with(FakeSession()).get("/metrics").text

    assert _sample(body, "snip_db_pool_connections_max") == MAX_CONCURRENT_REQUESTS
    assert "snip_db_pool_connections_in_use " in body


def test_db_pool_defaults_keep_concurrency_limit_at_15():
    # 부하 테스트 기준선 · 확장 단계 비교의 전제 (loadtest/README.md). 바꾸면 측정 조건이 달라진다.
    from app.core.config import Settings

    s = Settings(visitor_hash_salt="x")
    assert (s.db_pool_size, s.db_max_overflow) == (5, 10)
    assert MAX_CONCURRENT_REQUESTS == 15
