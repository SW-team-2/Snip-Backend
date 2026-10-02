from datetime import datetime

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.core.config import settings
from app.core.deps import CurrentUser, DbSession
from app.core.errors import ApiError
from app.models import Click, Url
from app.schemas.base import Envelope
from app.schemas.link import LinkCreateRequest, LinkListOut, LinkOut
from app.services.codes import generate_unique_code

router = APIRouter(prefix="/api/links", tags=["links"])


def to_out(url: Url, total_clicks: int) -> dict:
    expired = url.expires_at is not None and url.expires_at < datetime.utcnow()
    return {
        "id": url.id,
        "code": url.code,
        "short_url": f"{settings.short_base_url.rstrip('/')}/{url.code}",
        "original_url": url.original_url,
        "created_at": url.created_at,
        "expires_at": url.expires_at,
        "status": "expired" if expired else "active",
        "total_clicks": total_clicks,
    }


@router.post("", response_model=Envelope[LinkOut], status_code=status.HTTP_201_CREATED)
def create_link(body: LinkCreateRequest, db: DbSession, user: CurrentUser):
    if body.custom_code:
        taken = db.scalar(select(Url.id).where(Url.code == body.custom_code))
        if taken is not None:
            raise ApiError(409, "CODE_ALREADY_EXISTS", "이미 사용 중인 코드입니다.", "customCode")
        code = body.custom_code
    else:
        code = generate_unique_code(db)

    url = Url(
        user_id=user.id,
        code=code,
        original_url=str(body.original_url),
        expires_at=body.expires_at,
    )
    db.add(url)
    db.commit()
    db.refresh(url)
    return {"data": to_out(url, 0)}


@router.get("", response_model=Envelope[LinkListOut])
def list_links(
    db: DbSession,
    user: CurrentUser,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100, alias="pageSize"),
    sort: str = Query("createdAtDesc"),
):
    """내 링크만 반환한다. 삭제된 링크는 제외."""
    base = select(Url).where(Url.user_id == user.id, Url.deleted_at.is_(None))

    total = db.scalar(
        select(func.count()).select_from(Url).where(
            Url.user_id == user.id, Url.deleted_at.is_(None)
        )
    ) or 0

    order = {
        "createdAtDesc": Url.created_at.desc(),
        "createdAtAsc": Url.created_at.asc(),
    }.get(sort, Url.created_at.desc())

    urls = list(
        db.scalars(base.order_by(order).offset((page - 1) * page_size).limit(page_size))
    )

    counts = dict(
        db.execute(
            select(Click.url_id, func.count(Click.id))
            .where(Click.url_id.in_([u.id for u in urls] or [0]))
            .group_by(Click.url_id)
        ).all()
    )

    items = [to_out(u, counts.get(u.id, 0)) for u in urls]
    if sort == "clicksDesc":
        items.sort(key=lambda i: i["total_clicks"], reverse=True)

    return {"data": {"items": items, "page": page, "page_size": page_size, "total": total}}
