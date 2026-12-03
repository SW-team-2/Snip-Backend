"""GET /{code}: 방문자 브라우저가 직접 호출한다. JSON 이 아니라 302 / HTML 로 응답한다."""

from datetime import UTC, datetime
from html import escape

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.core.cache import CachedLink, LinkCacheDep
from app.core.db import DbSession, SessionFactory
from app.models import Url
from app.schemas.link import CODE_PATTERN
from app.services import clicks as click_service
from app.services.click_queue import ClickQueueDep
from app.services.links import link_status

router = APIRouter(tags=["redirect"])

# 만료·삭제가 즉시 반영되도록 브라우저·프록시가 응답을 저장하지 못하게 한다.
_NO_STORE = {"Cache-Control": "no-store"}

_PAGE_TEMPLATE = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title} - Snip</title>
<style>
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         font-family: system-ui, -apple-system, "Apple SD Gothic Neo", sans-serif;
         background: #f6f7f9; color: #1f2328; }}
  main {{ text-align: center; padding: 24px; }}
  h1 {{ font-size: 1.25rem; margin: 0 0 8px; }}
  p {{ margin: 0; color: #59636e; }}
</style>
</head>
<body>
<main>
<h1>{title}</h1>
<p>{message}</p>
</main>
</body>
</html>
"""


def page(status_code: int, title: str, message: str) -> HTMLResponse:
    html = _PAGE_TEMPLATE.format(title=escape(title), message=escape(message))
    return HTMLResponse(html, status_code=status_code, headers=_NO_STORE)


def _not_found() -> HTMLResponse:
    return page(404, "존재하지 않는 링크입니다", "주소가 올바른지 다시 확인해 주세요.")


def _expired() -> HTMLResponse:
    return page(410, "만료된 링크입니다", "이 링크는 사용 기간이 지나 더 이상 열 수 없습니다.")


def _deleted() -> HTMLResponse:
    return page(410, "삭제된 링크입니다", "만든 사람이 이 링크를 삭제해 더 이상 열 수 없습니다.")


@router.api_route(
    "/{code}",
    methods=["GET", "HEAD"],
    summary="단축 코드 리다이렉트",
    response_class=RedirectResponse,
    status_code=302,
    responses={
        404: {"description": "존재하지 않는 코드 → 안내 페이지 (HTML)"},
        410: {"description": "만료되었거나 삭제된 링크 → 안내 페이지 (HTML)"},
        429: {"description": "요청 제한 초과 → 안내 페이지 (HTML), Retry-After 헤더"},
    },
)
def redirect(
    code: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DbSession,
    session_factory: SessionFactory,
    cache: LinkCacheDep,
    click_queue: ClickQueueDep,
):
    # 클릭 시각은 저장 시점이 아니라 요청이 들어온 시점으로 기록한다.
    clicked_at = datetime.now(UTC).replace(tzinfo=None)

    # 형식이 맞지 않는 경로(/favicon.ico 등)는 DB 를 조회하지 않고 404 안내 페이지로 응답한다.
    if not CODE_PATTERN.fullmatch(code):
        return _not_found()

    # 캐시에 있으면 DB 를 조회하지 않는다. 세션은 첫 질의 때 연결을 잡으므로 연결도 쓰지 않는다.
    url = cache.get(code) if cache else None
    if url is None:
        row = db.scalars(select(Url).where(Url.code == code)).first()
        if row is None:
            return _not_found()
        url = CachedLink(
            id=row.id,
            original_url=row.original_url,
            expires_at=row.expires_at,
            deleted=row.deleted_at is not None,
        )
        if cache:
            cache.put(code, url)
    # 삭제된 링크는 "있었지만 지금은 없음" 이므로 만료와 같은 410 으로 안내한다.
    # (관리 API 는 존재 여부를 숨기려고 404 를 주지만, 방문자에게는 이유를 알려 주는 편이 낫다.)
    if url.deleted:
        return _deleted()
    if link_status(url) == "expired":
        return _expired()

    # HEAD 는 링크 확인용 요청이므로 클릭으로 세지 않는다.
    if request.method == "GET":
        background_tasks.add_task(
            click_service.record_click,
            session_factory,
            url_id=url.id,
            clicked_at=clicked_at,
            # 프록시 뒤에서는 uvicorn 이 FORWARDED_ALLOW_IPS 기준으로 실제 방문자 IP 로 바꿔 준다.
            ip=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent", ""),
            referer=request.headers.get("referer"),
            queue=click_queue,
        )
    return RedirectResponse(url.original_url, status_code=302, headers=_NO_STORE)
