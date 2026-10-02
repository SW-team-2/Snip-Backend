from fastapi import APIRouter, Response, status
from sqlalchemy import select

from app.core.deps import DbSession
from app.models import User
from app.schemas.base import Envelope
from app.schemas.user import UserCreateRequest, UserOut

router = APIRouter(prefix="/api/users", tags=["users"])


@router.post("", response_model=Envelope[UserOut])
def register_or_enter(body: UserCreateRequest, db: DbSession, response: Response):
    """닉네임 등록(201) / 기존 닉네임으로 재진입(200).

    닉네임은 유일하다. 비밀번호가 없으므로 이는 인증이 아니라 식별이다.
    """
    name = body.name.strip()
    user = db.scalar(select(User).where(User.name == name))
    if user is None:
        user = User(name=name)
        db.add(user)
        db.commit()
        db.refresh(user)
        response.status_code = status.HTTP_201_CREATED
    else:
        response.status_code = status.HTTP_200_OK
    return {"data": user}
