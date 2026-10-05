from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import CurrentUser
from app.core.db import DbSession
from app.schemas.common import DataResponse
from app.schemas.link import Link, LinkCreateRequest, LinkList, LinkSort
from app.services import links as link_service

router = APIRouter(prefix="/api/links", tags=["links"])


@router.post(
    "",
    response_model=DataResponse[Link],
    status_code=status.HTTP_201_CREATED,
    summary="단축 링크 생성",
    responses={
        400: {"description": "잘못된 URL(INVALID_URL) 또는 코드 형식(INVALID_CODE_FORMAT)"},
        401: {"description": "X-User-Id 헤더 없음 또는 알 수 없는 사용자"},
        409: {"description": "요청한 customCode 가 이미 사용 중이거나 예약어"},
    },
)
def create_link(body: LinkCreateRequest, user: CurrentUser, db: DbSession):
    url = link_service.create_link(db, user, body)
    # 방금 만든 링크이므로 클릭 수는 0 이다.
    return DataResponse(data=link_service.to_link(url, total_clicks=0))


@router.get(
    "",
    response_model=DataResponse[LinkList],
    summary="내 링크 목록 조회",
    responses={401: {"description": "X-User-Id 헤더 없음 또는 알 수 없는 사용자"}},
)
def list_links(
    user: CurrentUser,
    db: DbSession,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, alias="pageSize")] = 20,
    sort: LinkSort = "createdAtDesc",
):
    items, total = link_service.list_links(
        db, user, page=page, page_size=page_size, sort=sort
    )
    return DataResponse(data=LinkList(items=items, page=page, page_size=page_size, total=total))
