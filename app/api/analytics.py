from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.deps import OwnedLink
from app.core.db import ReadDbSession
from app.core.metrics import observe_analytics_duration
from app.models import Click
from app.schemas.analytics import Analytics, Granularity
from app.schemas.common import DataResponse
from app.services import analytics as analytics_service
from app.services import links as link_service

router = APIRouter(prefix="/api/links", tags=["analytics"])


@router.get(
    "/{linkId}/analytics",
    response_model=DataResponse[Analytics],
    summary="분석 대시보드 데이터 일괄 조회",
    responses={
        401: {"description": "X-User-Id 헤더 없음 또는 알 수 없는 사용자"},
        404: {"description": "존재하지 않거나 내 소유가 아닌 링크"},
    },
)
def get_analytics(
    link: OwnedLink,
    # 소유 확인(OwnedLink)은 primary, 집계는 replica 에서 한다.
    # 방금 클릭은 수 ms~1초 늦게 보일 수 있다.
    db: ReadDbSession,
    visit_time_granularity: Annotated[Granularity, Query(alias="visitTimeGranularity")] = "day",
):
    """대시보드 한 화면에 필요한 데이터를 한 번에 반환한다.

    차트마다 따로 호출하면 집계 시점이 어긋나고 프론트의 로딩 상태 관리도 복잡해진다.
    """
    # 집계 지연은 분석 응답에 필요한 DB 집계 전체(누적 클릭 수 + 대시보드 집계)를 잰다.
    with observe_analytics_duration():
        total_clicks = (
            db.scalar(select(func.count(Click.id)).where(Click.url_id == link.id)) or 0
        )
        data = analytics_service.build(db, link.id, visit_time_granularity)
    data["link"] = link_service.to_link(link, total_clicks)
    return DataResponse(data=Analytics(**data))
