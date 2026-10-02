from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.deps import DbSession
from app.models import Click, Url
from app.services.tracking import normalize_referrer, parse_device_browser, visitor_hash

router = APIRouter(tags=["redirect"])

NOT_FOUND_HTML = "<h1>존재하지 않는 주소입니다</h1>"
GONE_HTML = "<h1>만료된 링크입니다</h1>"


def record_click(url_id: int, ip: str | None, ua: str | None, referer: str | None) -> None:
    """클릭 적재는 fire-and-forget. 실패해도 리다이렉트를 막지 않는다."""
    now = datetime.utcnow()
    device, browser = parse_device_browser(ua)
    db = SessionLocal()
    try:
        db.add(
            Click(
                url_id=url_id,
                clicked_at=now,
                referrer=normalize_referrer(referer),
                device=device,
                browser=browser,
                visitor_hash=visitor_hash(ip, ua, now),
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    finally:
        db.close()


@router.get("/{code}")
def redirect(code: str, request: Request, db: DbSession, background: BackgroundTasks):
    url = db.scalar(select(Url).where(Url.code == code))
    if url is None:
        return HTMLResponse(NOT_FOUND_HTML, status_code=404)
    if url.deleted_at is not None or (url.expires_at and url.expires_at < datetime.utcnow()):
        return HTMLResponse(GONE_HTML, status_code=410)

    background.add_task(
        record_click,
        url.id,
        request.client.host if request.client else None,
        request.headers.get("user-agent"),
        request.headers.get("referer"),
    )
    return RedirectResponse(
        url.original_url, status_code=302, headers={"Cache-Control": "no-store"}
    )
