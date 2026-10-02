from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.base import CamelModel


class UserCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=30)


class UserOut(CamelModel):
    id: int
    name: str
    created_at: datetime
