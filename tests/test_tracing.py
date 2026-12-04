"""분산 트레이스(app/core/tracing.py)와 로그의 trace_id."""

import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.logging import JsonFormatter, RequestContextMiddleware
from app.core.tracing import setup_tracing


def _settings(**overrides) -> Settings:
    return Settings(visitor_hash_salt="t", **overrides)


def test_disabled_without_endpoint():
    app = FastAPI()
    engine = create_engine("sqlite://")
    assert setup_tracing(app, engine, _settings()) is False
    assert setup_tracing(app, engine, _settings(otel_exporter_otlp_endpoint="  ")) is False


@pytest.fixture
def traced(monkeypatch):
    """트레이스를 켠 작은 앱. 전역 provider 는 테스트 사이에 남지 않게 등록을 막는다."""
    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/ping")
    def ping():
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"ok": True}

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    exporter = InMemorySpanExporter()
    settings = _settings(otel_exporter_otlp_endpoint="http://collector:4318/", deploy_env="dev")
    assert setup_tracing(app, engine, settings, exporter=exporter) is True
    app.state.engine = engine
    try:
        yield TestClient(app), exporter
    finally:
        FastAPIInstrumentor.uninstrument_app(app)
        SQLAlchemyInstrumentor().uninstrument()


def _server_span(exporter, name):
    spans = [s for s in exporter.get_finished_spans() if s.name == name]
    assert spans, [s.name for s in exporter.get_finished_spans()]
    return spans[0]


def test_request_and_db_spans(traced):
    client, exporter = traced
    assert client.get("/ping", headers={"X-Request-Id": "req-1"}).status_code == 200

    server = _server_span(exporter, "GET /ping")
    assert server.attributes["snip.request_id"] == "req-1"
    assert server.resource.attributes["service.name"] == "snip-api"
    assert server.resource.attributes["deployment.environment.name"] == "dev"

    db = [s for s in exporter.get_finished_spans() if s.name.startswith("SELECT")]
    assert db, "DB 쿼리 span 이 없습니다"
    assert db[0].context.trace_id == server.context.trace_id


def test_healthz_not_traced(traced):
    client, exporter = traced
    assert client.get("/healthz").status_code == 200
    assert not any("/healthz" in s.name for s in exporter.get_finished_spans())


def test_access_log_has_trace_id(traced, caplog):
    client, exporter = traced
    with caplog.at_level(logging.INFO, logger="snip.access"):
        client.get("/ping")
    server = _server_span(exporter, "GET /ping")
    record = next(r for r in caplog.records if r.name == "snip.access")
    assert record.trace_id == format(server.context.trace_id, "032x")

    entry = json.loads(JsonFormatter().format(record))
    assert entry["trace_id"] == record.trace_id
    assert len(entry["span_id"]) == 16


def test_log_without_span_has_no_trace_id():
    record = logging.getLogger("snip.test").makeRecord(
        "snip.test", logging.INFO, __file__, 1, "msg", None, None
    )
    assert "trace_id" not in json.loads(JsonFormatter().format(record))


def test_client_address_not_exported(traced):
    """방문자 IP 를 저장하지 않는다는 원칙: 내보내는 span 에 접속 주소가 없다."""
    from app.core.tracing import CLIENT_ADDRESS_ATTRIBUTES

    client, exporter = traced
    client.get("/ping", headers={"X-Forwarded-For": "203.0.113.7"})
    spans = exporter.get_finished_spans()
    assert spans
    for span in spans:
        leaked = CLIENT_ADDRESS_ATTRIBUTES & set(span.attributes or {})
        assert not leaked, (span.name, leaked)
        assert "203.0.113.7" not in str(dict(span.attributes or {}))


def test_no_asgi_inner_spans(traced):
    client, exporter = traced
    client.get("/ping")
    names = [s.name for s in exporter.get_finished_spans()]
    assert not [n for n in names if n.endswith((" http receive", " http send"))], names


def test_db_query_outside_request_not_traced(traced):
    """요청 밖의 쿼리(readinessProbe 의 DB 확인 등)는 부모 없는 트레이스를 만들지 않는다."""
    client, exporter = traced
    with client.app.state.engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    assert exporter.get_finished_spans() == ()

    client.get("/ping")  # 요청 안의 쿼리는 그대로 남는다
    assert any(s.name.startswith("SELECT") for s in exporter.get_finished_spans())
