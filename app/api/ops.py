"""운영용 엔드포인트. 봉투({ "data": ... })를 씌우지 않는다."""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import __version__
from app.core.db import DbSession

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
