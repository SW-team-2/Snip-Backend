from fastapi import APIRouter, Response, status

from app.core.db import DbSession
from app.schemas.common import DataResponse
from app.schemas.user import User, UserCreateRequest
from app.services import users as user_service

router = APIRouter(prefix="/api/users", tags=["users"])


@router.post(
    "",
    response_model=DataResponse[User],
    summary="닉네임 등록 / 재진입",
    responses={
        status.HTTP_200_OK: {"description": "기존 닉네임으로 재진입"},
        status.HTTP_201_CREATED: {"description": "신규 사용자 생성"},
    },
)
def register_or_enter(body: UserCreateRequest, response: Response, db: DbSession):
    user, created = user_service.register_or_enter(db, body.name)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return DataResponse(data=User(id=user.id, name=user.username, created_at=user.created_at))
