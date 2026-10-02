from fastapi import FastAPI

from app.api import analytics, links, ops, redirect, users
from app.core.config import settings
from app.core.errors import register_error_handlers

app = FastAPI(
    title="Snip API",
    version=settings.version,
    description="단축 URL 생성 · 리다이렉트 · 클릭 수집 · 분석 대시보드 API",
)

register_error_handlers(app)

app.include_router(users.router)
app.include_router(links.router)
app.include_router(analytics.router)
app.include_router(ops.router)
# 리다이렉트는 /{code} 라 가장 마지막에 등록한다.
app.include_router(redirect.router)
