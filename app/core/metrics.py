"""Prometheus 메트릭 수집기와 미들웨어. 노출(/metrics)은 app/api/ops.py 가 맡는다."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import perf_counter

from prometheus_client import CollectorRegistry, Counter, Histogram
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# 기본 전역 레지스트리를 쓰면 테스트끼리 값이 섞이고 재등록 시 중복 에러가 난다.
REGISTRY = CollectorRegistry()

REQUEST_COUNT = Counter(
    "snip_http_requests_total",
    "HTTP 요청 수",
    ["method", "path", "status"],
    registry=REGISTRY,
)

REQUEST_LATENCY = Histogram(
    "snip_http_request_duration_seconds",
    "HTTP 응답 시간(초)",
    ["method", "path"],
    registry=REGISTRY,
)

ANALYTICS_DURATION = Histogram(
    "snip_analytics_duration_seconds",
    "분석 집계 질의 소요 시간(초)",
    registry=REGISTRY,
)


def _path_template(request: Request) -> str:
    """라벨에 실제 경로 대신 라우트 템플릿을 쓴다.

    /{code} 는 단축 코드마다 경로가 달라지므로 실제 경로를 라벨로 쓰면
    시계열이 무한히 늘어난다(카디널리티 폭발).
    """
    route = request.scope.get("route")
    return getattr(route, "path", "__unmatched__")


class MetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        started = perf_counter()
        response = await call_next(request)
        elapsed = perf_counter() - started

        path = _path_template(request)
        # /metrics 자신은 집계에서 뺀다. 스크레이프 주기마다 수치가 부풀기 때문.
        if path != "/metrics":
            REQUEST_COUNT.labels(request.method, path, str(response.status_code)).inc()
            REQUEST_LATENCY.labels(request.method, path).observe(elapsed)

        return response


@contextmanager
def observe_analytics_duration() -> Iterator[None]:
    """분석 집계 구간을 감싸 집계 지연을 기록한다."""
    started = perf_counter()
    try:
        yield
    finally:
        ANALYTICS_DURATION.observe(perf_counter() - started)
