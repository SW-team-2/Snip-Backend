import unicodedata
from datetime import UTC, datetime
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, PlainSerializer, WithJsonSchema
from pydantic.alias_generators import to_camel
from pydantic_core import PydanticCustomError

from app.core.exceptions import USER_MESSAGE_ERROR_TYPE

T = TypeVar("T")


def user_message_error(
    message: str, *, status_code: int = 422, code: str = "VALIDATION_ERROR"
) -> PydanticCustomError:
    """검증기에서 raise 하면 message 가 응답에 그대로 노출된다.

    기본은 422 VALIDATION_ERROR 이며, 명세에 전용 에러가 있는 경우(예: 400 INVALID_URL)
    status_code / code 로 바꿔 응답한다.
    """
    return PydanticCustomError(
        USER_MESSAGE_ERROR_TYPE, message, {"status_code": status_code, "code": code}
    )


def has_control_char(value: str) -> bool:
    """유니코드 제어 문자(Cc: NUL, 탭, 줄바꿈, ESC, DEL 등)가 있는지.

    운영 DB(Postgres) 는 NUL 이 든 문자열을 저장하지 못해 500 이 된다 (#93).
    """
    return any(unicodedata.category(c) == "Cc" for c in value)


def _to_utc_iso(value: datetime) -> str:
    # DB 는 시간대 없는 TIMESTAMP 에 UTC 를 저장하므로, tzinfo 가 없으면 UTC 로 간주한다.
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# 응답 시각은 항상 "2026-09-23T05:12:33Z" 형식(UTC, ISO 8601)으로 내보낸다.
UtcDatetime = Annotated[
    datetime,
    PlainSerializer(_to_utc_iso, return_type=str),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


class CamelModel(BaseModel):
    """코드에서는 snake_case, JSON 에서는 camelCase 로 주고받는 베이스 모델."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class DataResponse(BaseModel, Generic[T]):
    """성공 응답 봉투: { "data": ... }"""

    data: T
