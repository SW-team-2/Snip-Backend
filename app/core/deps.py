from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.errors import link_not_found, user_required
from app.models import Url, User

DbSession = Annotated[Session, Depends(get_db)]


def get_current_user(
    db: DbSession,
    x_user_id: Annotated[int | None, Header(alias="X-User-Id")] = None,
) -> User:
    """X-User-Id 헤더로 사용자를 식별한다.

    인증이 아니라 식별이다. 비밀번호가 없으므로 타인의 닉네임을 알면
    그 사용자로 진입할 수 있다. 인증 도입은 v1.0 과제.
    """
    if x_user_id is None:
        raise user_required()
    user = db.get(User, x_user_id)
    if user is None:
        raise user_required()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_owned_link(link_id: int, db: DbSession, user: CurrentUser) -> Url:
    url = db.get(Url, link_id)
    if url is None or url.user_id != user.id or url.deleted_at is not None:
        raise link_not_found()
    return url


OwnedLink = Annotated[Url, Depends(get_owned_link)]
