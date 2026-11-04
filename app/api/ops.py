"""운영용 엔드포인트. 봉투({ "data": ... })를 씌우지 않는다."""

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import __version__
from app.core.db import DbSession
from app.core.metrics import REGISTRY

router = APIRouter(tags=["ops"])


@router.get("/healthz")
def healthz(db: DbSession) -> JSONResponse:
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        return JSONResponse(
            status_code=503,
            content={"status": "error", "version": __version__, "db": "degraded"},
        )
    return JSONResponse(content={"status": "ok", "version": __version__, "db": "ok"})


@router.get(
    "/metrics",
    summary="Prometheus 메트릭",
    response_class=Response,
    responses={
        200: {"description": "Prometheus text exposition format", "content": {"text/plain": {}}}
    },
)
def metrics() -> Response:
    """요청 수 / 응답 시간 / 집계 지연. 봉투도 JSON도 아니다."""
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
