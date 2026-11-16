"""여러 라우터가 공유하는 요청 의존성."""

import logging
from typing import Annotated

from fastapi import Depends, Header

from app.core.db import DbSession
from app.core.exceptions import AppError
from app.models import Url, User

logger = logging.getLogger(__name__)

# users.id · urls.id 는 INTEGER(int4) 다. 이 범위를 벗어난 값으로 조회하면 DB 가 오류를 내
# 500 이 되므로, 조회하지 않고 "없는 사용자 · 없는 링크" 로 처리한다.
MAX_DB_ID = 2**31 - 1


def _user_required() -> AppError:
    return AppError(401, "USER_REQUIRED", "닉네임을 먼저 등록해 주세요.")


def get_current_user(
    db: DbSession,
    x_user_id: Annotated[
        str | None,
        Header(description="`POST /api/users` 응답의 `id`. 식별용이며 인증이 아니다."),
    ] = None,
) -> User:
    """X-User-Id 헤더로 요청한 사용자를 찾는다. 식별일 뿐 인증이 아니다.

    헤더가 없거나, 정수가 아니거나("null", "undefined" 등), 없는 사용자면 모두 401 을 준다.
    DB 정수 범위를 벗어난 값도 없는 사용자로 본다.
    """
    if x_user_id is None:
        raise _user_required()
    try:
        user_id = int(x_user_id.strip())
    except ValueError:
        logger.info("Invalid X-User-Id header: %r", x_user_id)
        raise _user_required() from None
    if not 0 < user_id <= MAX_DB_ID:
        raise _user_required()

    user = db.get(User, user_id)
    if user is None:
        raise _user_required()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_owned_link(linkId: int, db: DbSession, user: CurrentUser) -> Url:  # noqa: N803
    """경로의 linkId 가 가리키는 링크를 가져온다. 내 링크가 아니면 404.

    403 을 주면 "그 id 의 링크는 존재한다" 는 사실이 노출되므로, 없는 링크와
    남의 링크를 구분하지 않는다 (openapi.yaml v0.2 공통 규칙).
    """
    url = db.get(Url, linkId) if 0 < linkId <= MAX_DB_ID else None
    if url is None or url.user_id != user.id or url.deleted_at is not None:
        raise AppError(404, "LINK_NOT_FOUND", "존재하지 않는 링크입니다.")
    return url


OwnedLink = Annotated[Url, Depends(get_owned_link)]
