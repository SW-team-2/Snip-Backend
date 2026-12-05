from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import analytics, links, ops, redirect, summary, users
from app.core.concurrency import ConcurrencyLimitMiddleware
from app.core.config import get_settings
from app.core.db import MAX_CONCURRENT_REQUESTS, engine
from app.core.exceptions import register_exception_handlers
from app.core.logging import RequestContextMiddleware, setup_logging
from app.core.metrics import MetricsMiddleware, register_db_pool_collector, set_build_info
from app.core.rate_limit import RateLimiter, RateLimitMiddleware
from app.core.tracing import setup_tracing

settings = get_settings()
setup_logging(settings.log_format, settings.log_level)
set_build_info(__version__, settings.app_image)
register_db_pool_collector(engine.pool, MAX_CONCURRENT_REQUESTS)

app = FastAPI(title="Snip API", version=__version__)

# 에러 처리 미들웨어가 CORS 보다 안쪽에 있어야 500 응답에도 CORS 헤더가 붙는다.
# (나중에 추가한 미들웨어가 바깥쪽이 된다)
register_exception_handlers(app)
# 동시 처리 요청 수 제한. 가장 안쪽에 두어 CORS preflight 는 기다리지 않고,
# 메트릭의 응답 시간에는 입구에서 기다린 시간까지 포함되게 한다.
# /metrics 는 DB 를 쓰지 않으므로 과부하 중에도 지표를 수집할 수 있게 제외한다.
app.add_middleware(
    ConcurrencyLimitMiddleware,
    limit=MAX_CONCURRENT_REQUESTS,
    exempt_paths=frozenset({"/metrics"}),
)
# IP 별 요청 제한. 동시 처리 제한 바깥에 두어 거절할 요청이 DB 차례를 기다리지 않게 하고,
# CORS · 메트릭 안쪽에 두어 429 에도 CORS 헤더가 붙고 요청 수 · 응답 시간에 집계되게 한다.
# 헬스체크 · 수집은 공격 중에도 동작해야 하므로 제외한다.
rate_limiter = RateLimiter(
    enabled=settings.rate_limit_enabled,
    redirect_rate=settings.rate_limit_redirect_rps,
    redirect_burst=settings.rate_limit_redirect_burst,
    api_rate=settings.rate_limit_api_rps,
    api_burst=settings.rate_limit_api_burst,
    scan_404_limit=settings.rate_limit_scan_404_limit,
    scan_window=settings.rate_limit_scan_window_seconds,
    scan_block=settings.rate_limit_scan_block_seconds,
)
app.add_middleware(
    RateLimitMiddleware,
    limiter=rate_limiter,
    exempt_paths=frozenset({"/healthz", "/metrics"}),
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    # X-User-Id 는 표준 헤더가 아니라 브라우저가 preflight 로 허용 여부를 먼저 묻는다.
    allow_headers=["X-User-Id", "Content-Type"],
    # 브라우저 JS 가 응답의 요청 ID 를 읽어 문의·버그 리포트에 첨부할 수 있게 한다.
    expose_headers=["X-Request-Id"],
    max_age=600,
)
# 메트릭 미들웨어가 CORS 바깥에 있어야 CORS 처리까지 포함한 전체 응답 시간을 잰다.
app.add_middleware(MetricsMiddleware)
# 요청 ID 는 가장 바깥에서 정한다.
# 그래야 안쪽 모든 미들웨어·엔드포인트·백그라운드 작업 로그에 붙는다.
app.add_middleware(RequestContextMiddleware)
# 트레이스 미들웨어는 위 미들웨어들보다도 바깥에 붙는다 (instrument_app 이 맨 바깥을 감싼다).
# 그래서 접근 로그를 남기는 시점에도 요청의 span 이 살아 있어 로그에 trace_id 가 붙는다.
setup_tracing(app, engine, settings)

app.include_router(ops.router)
app.include_router(users.router)
app.include_router(links.router)
app.include_router(analytics.router)
app.include_router(summary.router)
# 리다이렉트 라우터(/{code})는 모든 경로를 받으므로 항상 마지막에 등록한다.
# 새 경로를 추가하면 app/schemas/link.py 의 RESERVED_CODES 도 확인할 것.
app.include_router(redirect.router)
