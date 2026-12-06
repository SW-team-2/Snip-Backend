from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from app.api.deps import CurrentUser, OwnedLink
from app.core.cache import LinkCacheDep
from app.core.db import DbSession
from app.schemas.common import DataResponse
from app.schemas.link import Link, LinkCreateRequest, LinkList, LinkSort, LinkUpdateRequest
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


@router.patch(
    "/{linkId}",
    response_model=DataResponse[Link],
    summary="링크 이름 · 만료 시각 수정",
    responses={
        401: {"description": "X-User-Id 헤더 없음 또는 알 수 없는 사용자"},
        404: {"description": "존재하지 않거나, 내 소유가 아니거나, 삭제된 링크"},
    },
)
def update_link(body: LinkUpdateRequest, link: OwnedLink, db: DbSession, cache: LinkCacheDep):
    """보낸 필드만 바꾼다. 생략한 필드는 그대로 둔다.

    name 이 null · 빈 문자열이면 이름을, expiresAt 이 null 이면 만료를 지운다.
    만료된 링크도 연장할 수 있다. 만료를 바꾸면 리다이렉트 캐시를 비워 바로 반영한다.
    """
    if link_service.update_link(db, link, body) and cache:
        cache.invalidate(link.code)
    return DataResponse(data=link_service.to_link(link, link_service.count_clicks(db, link)))


@router.delete(
    "/{linkId}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="링크 삭제 (soft delete)",
    responses={
        401: {"description": "X-User-Id 헤더 없음 또는 알 수 없는 사용자"},
        404: {"description": "존재하지 않거나, 내 소유가 아니거나, 이미 삭제된 링크"},
    },
)
def delete_link(link: OwnedLink, db: DbSession, cache: LinkCacheDep) -> Response:
    """삭제한 링크는 목록·분석에서 빠지고, 단축 주소로 접속하면 410 안내 페이지가 뜬다.

    이미 삭제된 링크를 다시 지우면 404 를 준다. 남의 링크·없는 링크와 구분하지 않는다.
    """
    link_service.delete_link(db, link)
    # 커밋 뒤에 지운다. 먼저 지우면 그 사이 리다이렉트가 삭제 전 값을 다시 채울 수 있다.
    if cache:
        cache.invalidate(link.code)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
