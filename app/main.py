from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api import analytics, links, ops, redirect, users
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.metrics import MetricsMiddleware

app = FastAPI(title="Snip API", version=__version__)

# 에러 처리 미들웨어가 CORS 보다 안쪽에 있어야 500 응답에도 CORS 헤더가 붙는다.
# (나중에 추가한 미들웨어가 바깥쪽이 된다)
register_exception_handlers(app)
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_methods=["GET", "POST", "DELETE"],
    # X-User-Id 는 표준 헤더가 아니라 브라우저가 preflight 로 허용 여부를 먼저 묻는다.
    allow_headers=["X-User-Id", "Content-Type"],
    max_age=600,
)
# 메트릭 미들웨어가 가장 바깥에 있어야 CORS 처리까지 포함한 전체 응답 시간을 잰다.
app.add_middleware(MetricsMiddleware)

app.include_router(ops.router)
app.include_router(users.router)
app.include_router(links.router)
app.include_router(analytics.router)
# 리다이렉트 라우터(/{code})는 모든 경로를 받으므로 항상 마지막에 등록한다.
# 새 경로를 추가하면 app/schemas/link.py 의 RESERVED_CODES 도 확인할 것.
app.include_router(redirect.router)
