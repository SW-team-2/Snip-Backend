"""AI 요약 응답 스키마."""

from pydantic import Field

from app.schemas.common import CamelModel, UtcDatetime


class Summary(CamelModel):
    summary: str = Field(
        description="마케팅 관점의 요약. 줄마다 '- ' 로 시작하고 마지막 줄은 '제안:' 으로 시작한다"
    )
    generated_at: UtcDatetime = Field(
        description="요약이 만들어진 시각. 캐시된 요약이면 처음 만든 시각"
    )
