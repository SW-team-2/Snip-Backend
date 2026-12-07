import re
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator

from app.schemas.common import CamelModel, UtcDatetime, has_control_char, user_message_error

ORIGINAL_URL_MAX_LENGTH = 2048
# 최대 길이는 DB 컬럼 urls.code(VARCHAR(10)) 와 같아야 한다. 늘리려면 마이그레이션부터.
CODE_MIN_LENGTH = 4
CODE_MAX_LENGTH = 10
CODE_PATTERN = re.compile(rf"^[A-Za-z0-9_-]{{{CODE_MIN_LENGTH},{CODE_MAX_LENGTH}}}$")

# 서버가 이미 쓰는 경로와 겹치는 코드. GET /{code} 보다 먼저 매칭되어 리다이렉트가 안 된다.
# 코드 패턴(4~10자, 영숫자·_·-)에 맞는 경로만 적는다. 새 경로를 추가하면 여기도 추가할 것.
RESERVED_CODES = frozenset({"docs", "redoc", "healthz", "metrics"})

# DB 컬럼 urls.name(VARCHAR(50)) 과 같아야 한다.
LINK_NAME_MAX_LENGTH = 50


def _invalid_url(message: str):
    return user_message_error(message, status_code=400, code="INVALID_URL")


def _normalize_link_name(value: str | None) -> str | None:
    """링크 이름: 앞뒤 공백을 지우고, 비면 None(이름 없음)."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if len(value) > LINK_NAME_MAX_LENGTH:
        raise user_message_error(f"링크 이름은 {LINK_NAME_MAX_LENGTH}자 이하여야 합니다.")
    if has_control_char(value):
        raise user_message_error("링크 이름에 사용할 수 없는 문자가 있습니다.")
    return value


def _validate_expires_at(value: datetime | None) -> datetime | None:
    """만료 시각: 시간대가 없으면 UTC 로 보고, 현재 이후만 받는다. None 은 만료 없음."""
    if value is None:
        return None
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if value <= datetime.now(UTC):
        raise user_message_error("만료 시각은 현재 이후여야 합니다.")
    return value


# 길이 제한은 한국어 메시지를 내기 위해 검증기에서 직접 검사하고, 문서에만 표기한다.
_LINK_NAME_DESCRIPTION = (
    f"링크 이름. 앞뒤 공백을 지운 뒤 {LINK_NAME_MAX_LENGTH}자 이하. "
    "null · 빈 문자열(공백만 포함)이면 이름 없음."
)


class LinkCreateRequest(CamelModel):
    original_url: str = Field(
        json_schema_extra={"format": "uri", "maxLength": ORIGINAL_URL_MAX_LENGTH},
        description="http/https 스킴만 허용",
        examples=["https://www.sogang.ac.kr/very/long/path?utm_source=instagram"],
    )
    custom_code: str | None = Field(
        default=None,
        json_schema_extra={"pattern": CODE_PATTERN.pattern},
        description="직접 지정할 코드. 생략 시 서버가 6자리로 자동 발급.",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="만료 시각(UTC). null 이면 만료 없음. 시간대가 없으면 UTC 로 간주한다.",
    )
    name: str | None = Field(
        default=None,
        json_schema_extra={"maxLength": LINK_NAME_MAX_LENGTH},
        description=_LINK_NAME_DESCRIPTION,
        examples=["인스타 프로필 링크"],
    )

    @field_validator("original_url")
    @classmethod
    def validate_original_url(cls, value: str) -> str:
        value = value.strip()
        if len(value) > ORIGINAL_URL_MAX_LENGTH:
            raise _invalid_url(f"URL은 {ORIGINAL_URL_MAX_LENGTH}자 이하여야 합니다.")
        try:
            parts = urlsplit(value)
        except ValueError:
            raise _invalid_url("올바른 URL 형식이 아닙니다.") from None
        if parts.scheme.lower() not in ("http", "https"):
            raise _invalid_url("http 또는 https 로 시작하는 URL 이어야 합니다.")
        if not parts.hostname or any(c.isspace() for c in value) or has_control_char(value):
            raise _invalid_url("올바른 URL 형식이 아닙니다.")
        return value

    @field_validator("custom_code")
    @classmethod
    def validate_custom_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not CODE_PATTERN.fullmatch(value):
            raise user_message_error(
                f"코드는 영문, 숫자, _, - 를 사용해 "
                f"{CODE_MIN_LENGTH}~{CODE_MAX_LENGTH}자로 입력해 주세요.",
                status_code=400,
                code="INVALID_CODE_FORMAT",
            )
        if value.lower() in RESERVED_CODES:
            raise user_message_error(
                "이미 사용 중인 코드입니다.", status_code=409, code="CODE_ALREADY_EXISTS"
            )
        return value

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: datetime | None) -> datetime | None:
        return _validate_expires_at(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _normalize_link_name(value)


class LinkUpdateRequest(CamelModel):
    """PATCH /api/links/{linkId}. 보낸 필드만 바꾼다 (생략한 필드는 그대로)."""

    name: str | None = Field(
        default=None,
        json_schema_extra={"maxLength": LINK_NAME_MAX_LENGTH},
        description=_LINK_NAME_DESCRIPTION + " 링크 이름을 지우려면 null 을 보낸다.",
        examples=["인스타 프로필 링크"],
    )
    expires_at: datetime | None = Field(
        default=None,
        description="만료 시각(UTC). 현재 이후만 받는다. 만료를 없애려면 null 을 보낸다. "
        "시간대가 없으면 UTC 로 간주한다.",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _normalize_link_name(value)

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: datetime | None) -> datetime | None:
        return _validate_expires_at(value)

    @model_validator(mode="after")
    def require_any_field(self) -> "LinkUpdateRequest":
        # 생략과 null 을 구분한다: null 은 지우기, 생략은 그대로 두기.
        if not self.model_fields_set:
            raise user_message_error("바꿀 항목(name 또는 expiresAt)을 보내 주세요.")
        return self


LinkStatus = Literal["active", "expired"]


class Link(CamelModel):
    id: int = Field(description="DB PK. `/api/links/{linkId}/...` 경로에 사용")
    code: str = Field(description="단축 코드. 리다이렉트 경로에 사용")
    name: str | None = Field(description="링크 이름. 없으면 null")
    short_url: str
    original_url: str
    created_at: UtcDatetime
    expires_at: UtcDatetime | None
    status: LinkStatus
    total_clicks: int = Field(description="누적 클릭 수")


LinkSort = Literal["createdAtDesc", "createdAtAsc", "clicksDesc"]


class LinkList(CamelModel):
    """목록 조회 응답. 삭제된 링크는 포함하지 않는다."""

    items: list[Link]
    page: int
    page_size: int
    total: int = Field(description="필터를 적용한 전체 개수(이 페이지 개수가 아니다)")
