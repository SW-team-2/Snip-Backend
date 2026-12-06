"""Prometheus 메트릭 수집기와 미들웨어. 노출(/metrics)은 app/api/ops.py 가 맡는다."""

from collections.abc import Iterator
from contextlib import contextmanager
from time import perf_counter

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy.pool import Pool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# prometheus_client 의 기본 레지스트리 대신 전용 레지스트리를 쓴다.
# 기본 레지스트리에는 프로세스·GC 수집기가 자동으로 붙어 /metrics 출력에 섞이기 때문.
# 이 레지스트리도 모듈 전역이라 테스트 사이에 값이 누적된다. 테스트는 절대값 대신
# 호출 전후의 증가분을 비교해야 한다.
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


# 장애 분석 시 "그때 어떤 버전이 돌고 있었나"를 배포 이력과 맞춰 보는 데 쓴다. 값은 항상 1.
BUILD_INFO = Gauge(
    "snip_build_info",
    "실행 중인 앱 버전과 이미지 태그",
    ["version", "image_tag"],
    registry=REGISTRY,
)

# 500 INTERNAL_ERROR 로 바뀐 예외. 라벨은 예외 클래스 이름이라 종류가 한정된다.
UNHANDLED_EXCEPTIONS = Counter(
    "snip_unhandled_exceptions_total",
    "처리되지 않은 예외 수",
    ["exc_type"],
    registry=REGISTRY,
)

# 클릭 저장은 응답 뒤 백그라운드에서 실행되어 실패해도 응답 코드에 드러나지 않는다.
CLICK_RECORD_FAILURES = Counter(
    "snip_click_record_failures_total",
    "클릭 이벤트 저장 실패 수",
    registry=REGISTRY,
)


# 리다이렉트 캐시(app/core/cache.py) 결과. hit 비율로 캐시 효과를, error 로 Redis 장애를 본다.
#   hit · miss · error(Redis 호출 실패) · skipped(실패 직후 Redis 를 건너뛴 요청)
REDIRECT_CACHE = Counter(
    "snip_redirect_cache_total",
    "리다이렉트 캐시 조회 결과",
    ["result"],
    registry=REGISTRY,
)


# 클릭 Write-behind (app/services/click_queue.py).
# fallback 은 큐에 넣지 못해 DB 에 바로 저장한 건수.
CLICK_QUEUE = Counter(
    "snip_click_queue_total",
    "클릭 큐 적재 결과",
    ["result"],
    registry=REGISTRY,
)


# 요청 제한(#75)으로 429 를 준 요청. rate: 초당 한도 초과 / scan_block: 404 연속으로 차단된 IP
RATE_LIMITED = Counter(
    "snip_rate_limited_total",
    "요청 제한으로 거절한 요청 수",
    ["reason"],
    registry=REGISTRY,
)


def image_tag_of(image: str) -> str:
    """'hjkim18/snip-backend:prod-31' → 'prod-31'. 태그가 없으면 'unknown'.

    레지스트리 주소의 포트(registry:5000/img)를 태그로 오인하지 않도록 마지막 '/' 뒤에서만 찾는다.
    """
    name = image.rsplit("/", 1)[-1]
    return name.split(":", 1)[1] if ":" in name else "unknown"


def set_build_info(version: str, image: str) -> None:
    BUILD_INFO.clear()
    BUILD_INFO.labels(version, image_tag_of(image)).set(1)


class DbPoolCollector(Collector):
    """수집할 때마다 연결 풀 상태를 읽는다.

    사용 중인 연결이 최대치에 붙어 있으면 요청이 입구(ConcurrencyLimitMiddleware)에서
    기다리는 중이다.
    """

    def __init__(self, pool: Pool, max_connections: int):
        self.pool = pool
        self.max_connections = max_connections

    def collect(self):
        in_use = GaugeMetricFamily("snip_db_pool_connections_in_use", "사용 중인 DB 연결 수")
        in_use.add_metric([], self.pool.checkedout())
        yield in_use
        limit = GaugeMetricFamily(
            "snip_db_pool_connections_max", "열 수 있는 최대 DB 연결 수 (pool_size + max_overflow)"
        )
        limit.add_metric([], self.max_connections)
        yield limit


_db_pool_collector: DbPoolCollector | None = None


def register_db_pool_collector(pool: Pool, max_connections: int) -> None:
    """앱 시작 시 한 번 부른다. 다시 부르면 앞의 수집기를 교체한다."""
    global _db_pool_collector
    if _db_pool_collector is not None:
        REGISTRY.unregister(_db_pool_collector)
    _db_pool_collector = DbPoolCollector(pool, max_connections)
    REGISTRY.register(_db_pool_collector)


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
