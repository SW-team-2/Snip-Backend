from fastapi import APIRouter, Response
from sqlalchemy import text

from app.core.config import settings
from app.core.deps import DbSession

router = APIRouter(tags=["ops"])


@router.get("/healthz")
def healthz(db: DbSession, response: Response):
    """Jenkins 배포 검증 / K8s probe 용. 봉투를 씌우지 않는다."""
    try:
        db.execute(text("SELECT 1"))
        db_status = "ok"
    except Exception:  # noqa: BLE001
        db_status = "degraded"
        response.status_code = 503
    return {"status": "ok" if db_status == "ok" else "degraded",
            "version": settings.version, "db": db_status}


@router.get("/metrics")
def metrics() -> Response:
    """v0.6 Prometheus 단계에서 prometheus-fastapi-instrumentator 로 교체 예정."""
    body = "# HELP snip_up 1 if the service is up\n# TYPE snip_up gauge\nsnip_up 1\n"
    return Response(content=body, media_type="text/plain; version=0.0.4")
