from pydantic import Field, field_validator

from app.schemas.common import CamelModel, UtcDatetime, has_control_char, user_message_error

NAME_MIN_LENGTH = 2
NAME_MAX_LENGTH = 30


class UserCreateRequest(CamelModel):
    # 길이 제한은 한국어 메시지를 내기 위해 검증기에서 직접 검사하고, 문서에만 표기한다.
    name: str = Field(
        json_schema_extra={"minLength": NAME_MIN_LENGTH, "maxLength": NAME_MAX_LENGTH},
        examples=["홍길동"],
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) < NAME_MIN_LENGTH:
            raise user_message_error(f"닉네임은 {NAME_MIN_LENGTH}자 이상이어야 합니다.")
        if len(value) > NAME_MAX_LENGTH:
            raise user_message_error(f"닉네임은 {NAME_MAX_LENGTH}자 이하여야 합니다.")
        if has_control_char(value):
            raise user_message_error("닉네임에 사용할 수 없는 문자가 있습니다.")
        return value


class User(CamelModel):
    id: int
    name: str
    created_at: UtcDatetime
