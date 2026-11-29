"""POST /api/links/{linkId}/summary: AI 요약."""

from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.api.deps import OwnedLink
from app.core.config import get_settings
from app.core.db import DbSession
from app.schemas.common import DataResponse
from app.schemas.summary import Summary
from app.services import summary as summary_service

router = APIRouter(prefix="/api/links", tags=["analytics"])


@lru_cache
def _client_for(api_key: str) -> Any:
    return summary_service.make_client(api_key)


def get_claude_client() -> Any | None:
    """API 키가 있으면 Claude 클라이언트를, 없으면 None 을 돌려준다.

    테스트는 이 의존성을 가짜 클라이언트로 바꿔 끼운다.
    """
    api_key = get_settings().anthropic_api_key
    return _client_for(api_key) if api_key else None


ClaudeClient = Annotated[Any, Depends(get_claude_client)]


@router.post(
    "/{linkId}/summary",
    response_model=DataResponse[Summary],
    summary="AI 요약 생성",
    responses={
        401: {"description": "X-User-Id 헤더 없음 또는 알 수 없는 사용자"},
        404: {"description": "존재하지 않거나 내 소유가 아닌 링크"},
        503: {
            "description": "API 키 미설정(SUMMARY_NOT_CONFIGURED) 또는 Claude 호출 실패(SUMMARY_UNAVAILABLE)"
        },
    },
)
def create_summary(link: OwnedLink, db: DbSession, claude: ClaudeClient):
    """최근 7일 분석 집계로 마케팅 관점의 요약을 만든다. 같은 링크는 일정 시간 캐시한다."""
    text, generated_at = summary_service.get_summary(db, link, claude)
    return DataResponse(data=Summary(summary=text, generated_at=generated_at))
