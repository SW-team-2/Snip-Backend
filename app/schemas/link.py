from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl

from app.schemas.base import CamelModel

CODE_PATTERN = r"^[A-Za-z0-9_-]{4,16}$"


class LinkCreateRequest(BaseModel):
    original_url: HttpUrl = Field(alias="originalUrl")
    custom_code: str | None = Field(default=None, alias="customCode", pattern=CODE_PATTERN)
    expires_at: datetime | None = Field(default=None, alias="expiresAt")

    model_config = {"populate_by_name": True}


class LinkOut(CamelModel):
    id: int
    code: str
    short_url: str
    original_url: str
    created_at: datetime
    expires_at: datetime | None
    status: Literal["active", "expired"]
    total_clicks: int


class LinkListOut(CamelModel):
    items: list[LinkOut]
    page: int
    page_size: int
    total: int
