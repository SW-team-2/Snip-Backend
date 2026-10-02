from typing import Literal

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.links import to_out
from app.core.deps import DbSession, OwnedLink
from app.models import Click
from app.schemas.analytics import AnalyticsOut
from app.schemas.base import Envelope
from app.services import analytics as analytics_service

router = APIRouter(prefix="/api/links", tags=["analytics"])


@router.get("/{link_id}/analytics", response_model=Envelope[AnalyticsOut])
def get_analytics(
    link: OwnedLink,
    db: DbSession,
    visit_time_granularity: Literal["hour", "day"] = Query("day", alias="visitTimeGranularity"),
):
    """대시보드 한 화면에 필요한 데이터를 한 번에 반환한다."""
    result = analytics_service.build(db, link.id, visit_time_granularity)
    total_clicks = db.scalar(
        select(func.count(Click.id)).where(Click.url_id == link.id)
    ) or 0
    result["link"] = to_out(link, total_clicks)
    return {"data": result}
