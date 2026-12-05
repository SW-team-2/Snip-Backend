"""분산 트레이스 (OpenTelemetry → Alloy → Tempo).

요청 하나가 API · DB · 외부 호출(Claude API)에서 각각 얼마나 걸렸는지 span 으로 남긴다.
OTEL_EXPORTER_OTLP_ENDPOINT 가 비어 있으면 아무것도 하지 않는다 (로컬 · 테스트 기본값).

  OTEL_EXPORTER_OTLP_ENDPOINT  OTLP/HTTP 수집 주소 (예: http://172.17.0.1:4318)
  OTEL_SERVICE_NAME            Tempo 에서 보이는 서비스 이름 (기본 snip-api)
  OTEL_TRACES_SAMPLER_ARG      남길 요청 비율 0~1 (기본 1.0 = 모두)
  DEPLOY_ENV                   prod / dev. Jenkins 가 .env 에 넣는다 (deployment.environment.name)

로그 JSON 의 trace_id 필드(app/core/logging.py)로 Grafana 에서 로그 ↔ 트레이스를 오간다.

방문자 IP 는 저장하지 않는다는 원칙(README)에 따라, span 에 붙는 접속 IP 속성은
SpanExporter 로 내보내기 전에 지운다 (_strip_client_address).
"""

import logging
from typing import TYPE_CHECKING

from fastapi import FastAPI
from sqlalchemy.engine import Engine

from app import __version__
from app.core.config import Settings

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.trace.export import SpanExporter

logger = logging.getLogger(__name__)

# 15초마다 수집되거나 5초마다 probe 가 부르는 경로는 트레이스를 만들지 않는다 (정규식, 쉼표 구분).
EXCLUDED_URLS = "/healthz$,/metrics$"

# 방문자를 식별할 수 있는 접속 주소 속성. 옛 · 새 semantic convention 이름을 모두 지운다.
CLIENT_ADDRESS_ATTRIBUTES = frozenset(
    {
        "net.peer.ip",
        "net.peer.port",
        "net.sock.peer.addr",
        "net.sock.peer.port",
        "http.client_ip",
        "client.address",
        "client.port",
        "network.peer.address",
        "network.peer.port",
    }
)


def _strip_client_address(span: "ReadableSpan") -> "ReadableSpan":
    attributes = span.attributes or {}
    if CLIENT_ADDRESS_ATTRIBUTES.isdisjoint(attributes):
        return span
    from opentelemetry.sdk.trace import ReadableSpan

    kept = {k: v for k, v in attributes.items() if k not in CLIENT_ADDRESS_ATTRIBUTES}
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=kept,
        events=span.events,
        links=span.links,
        kind=span.kind,
        status=span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class _ClientAddressStripper:
    """내보내기 직전에 접속 IP 속성을 지우고 실제 exporter 로 넘긴다."""

    def __init__(self, exporter: "SpanExporter") -> None:
        self._exporter = exporter

    def export(self, spans):
        return self._exporter.export([_strip_client_address(s) for s in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)


def setup_tracing(
    app: FastAPI, engine: Engine, settings: Settings, exporter: "SpanExporter | None" = None
) -> bool:
    """설정돼 있으면 트레이스를 켜고 True 를 돌려준다.

    exporter 는 테스트용이다. 주면 OTLP 대신 그곳으로 즉시(동기) 보낸다.
    """
    endpoint = settings.otel_exporter_otlp_endpoint.strip().rstrip("/")
    if not endpoint:
        return False

    # 켤 때만 SDK 를 불러온다. 꺼진 상태(테스트 · 로컬)에서는 import 비용도 없다.
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    from opentelemetry.sdk.trace.sampling import (
        Decision,
        ParentBased,
        Sampler,
        SamplingResult,
        TraceIdRatioBased,
    )
    from opentelemetry.trace import SpanKind

    class RequestRootSampler(Sampler):
        """트레이스는 들어온 요청(SERVER span)에서만 시작한다.

        요청 밖의 DB 쿼리(readinessProbe 의 /healthz DB 확인 등)는 트레이스로 만들지 않는다.
        /healthz 요청은 EXCLUDED_URLS 로 빠지지만, 그 안의 쿼리가 부모 없는 트레이스로
        5초마다 남았다.
        """

        def __init__(self, rate: float) -> None:
            self._ratio = TraceIdRatioBased(rate)

        def should_sample(self, parent_context, trace_id, name, kind=None, **kwargs):
            if kind is not SpanKind.SERVER:
                return SamplingResult(Decision.DROP)
            return self._ratio.should_sample(parent_context, trace_id, name, kind, **kwargs)

        def get_description(self) -> str:
            return f"RequestRootSampler{{{self._ratio.get_description()}}}"

    attributes = {"service.name": settings.otel_service_name, "service.version": __version__}
    if settings.deploy_env:
        attributes["deployment.environment.name"] = settings.deploy_env
    ratio = min(max(settings.otel_traces_sampler_arg, 0.0), 1.0)
    provider = TracerProvider(
        resource=Resource.create(attributes),
        # 들어온 요청에 이미 트레이스가 있으면 그 결정을 따르고, 없으면 요청만 비율대로 고른다.
        sampler=ParentBased(root=RequestRootSampler(ratio)),
    )
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(_ClientAddressStripper(exporter)))
    else:
        # 수집 서버가 죽어도 요청은 기다리지 않는다: 별도 스레드가 모아서 보내고, 넘치면 버린다.
        otlp = OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces", timeout=5)
        provider.add_span_processor(BatchSpanProcessor(_ClientAddressStripper(otlp)))
    # 전역으로 등록한다. anthropic SDK 는 등록된 provider 로 Claude API 호출마다 span 을 남긴다
    # (요청 · 응답 본문은 넣지 않는 metadata_only 가 기본).
    trace.set_tracer_provider(provider)

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls=EXCLUDED_URLS,
        # 요청마다 생기는 ASGI 내부 span(http receive / http send)은 정보가 없어 화면만 복잡하다
        exclude_spans=["receive", "send"],
    )
    SQLAlchemyInstrumentor().instrument(engine=engine, tracer_provider=provider)

    logger.info(
        "트레이스 수집 켜짐",
        extra={"otlp_endpoint": endpoint, "sample_ratio": ratio, "deploy_env": settings.deploy_env},
    )
    return True
