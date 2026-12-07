import secrets
import string
from datetime import UTC, datetime

from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.models import Click, Url, User
from app.schemas.link import (
    RESERVED_CODES,
    Link,
    LinkCreateRequest,
    LinkStatus,
    LinkUpdateRequest,
)

AUTO_CODE_LENGTH = 6
AUTO_CODE_ALPHABET = string.ascii_letters + string.digits
# 6자리 62진수(약 568억 개)에서 연속으로 충돌할 확률은 무시할 수준이므로 몇 번만 재시도한다.
AUTO_CODE_MAX_ATTEMPTS = 5
# OFFSET 으로 보낼 수 있는 최댓값(bigint). 넘으면 DB 가 오류를 낸다.
MAX_OFFSET = 2**63 - 1


def _code_already_exists() -> AppError:
    return AppError(409, "CODE_ALREADY_EXISTS", "이미 사용 중인 코드입니다.", "customCode")


def generate_code() -> str:
    return "".join(secrets.choice(AUTO_CODE_ALPHABET) for _ in range(AUTO_CODE_LENGTH))


def code_exists(db: Session, code: str) -> bool:
    return db.scalar(select(exists().where(Url.code == code)))


def _to_db_time(value: datetime | None) -> datetime | None:
    # DB 컬럼은 시간대 없는 TIMESTAMP 이므로 UTC 로 맞춘 뒤 tzinfo 를 뗀다.
    if value is None:
        return None
    return value.astimezone(UTC).replace(tzinfo=None)


def _insert(db: Session, url: Url) -> bool:
    """저장에 성공하면 True, 코드가 겹쳐 UNIQUE 제약에 걸리면 False."""
    db.add(url)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    db.refresh(url)
    return True


def create_link(db: Session, user: User, req: LinkCreateRequest) -> Url:
    def new_url(code: str) -> Url:
        return Url(
            user_id=user.id,
            code=code,
            original_url=req.original_url,
            name=req.name,
            expires_at=_to_db_time(req.expires_at),
        )

    if req.custom_code is not None:
        if code_exists(db, req.custom_code):
            raise _code_already_exists()
        url = new_url(req.custom_code)
        # 조회와 저장 사이에 다른 요청이 같은 코드를 먼저 저장한 경우
        if not _insert(db, url):
            raise _code_already_exists()
        return url

    for _ in range(AUTO_CODE_MAX_ATTEMPTS):
        code = generate_code()
        if code.lower() in RESERVED_CODES or code_exists(db, code):
            continue
        url = new_url(code)
        if _insert(db, url):
            return url
    raise AppError(500, "INTERNAL_ERROR", "단축 코드를 발급하지 못했습니다. 다시 시도해 주세요.")


def delete_link(db: Session, url: Url) -> None:
    """링크를 소프트 삭제한다. 클릭 기록은 통계 보존을 위해 그대로 둔다.

    deleted_at 만 채우므로 같은 코드는 다시 발급되지 않는다(UNIQUE 유지).
    """
    url.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    db.commit()


def update_link(db: Session, url: Url, req: LinkUpdateRequest) -> bool:
    """요청에 있는 필드만 바꾼다. null 이면 그 값을 지운다.

    만료 시각을 바꿨으면 True (리다이렉트 캐시를 비워야 한다).
    """
    fields = req.model_fields_set
    if "name" in fields:
        url.name = req.name
    expiry_changed = "expires_at" in fields
    if expiry_changed:
        url.expires_at = _to_db_time(req.expires_at)
    db.commit()
    return expiry_changed


def count_clicks(db: Session, url: Url) -> int:
    return db.scalar(select(func.count(Click.id)).where(Click.url_id == url.id)) or 0


def build_short_url(code: str) -> str:
    return f"{get_settings().short_base_url.rstrip('/')}/{code}"


def link_status(url: Url, now: datetime | None = None) -> LinkStatus:
    if url.expires_at is None:
        return "active"
    now = now or datetime.now(UTC)
    expires_at = (
        url.expires_at.replace(tzinfo=UTC) if url.expires_at.tzinfo is None else url.expires_at
    )
    return "expired" if expires_at <= now else "active"


def to_link(url: Url, total_clicks: int) -> Link:
    return Link(
        id=url.id,
        code=url.code,
        name=url.name,
        short_url=build_short_url(url.code),
        original_url=url.original_url,
        created_at=url.created_at,
        expires_at=url.expires_at,
        status=link_status(url),
        total_clicks=total_clicks,
    )


def list_links(
    db: Session,
    user: User,
    *,
    page: int = 1,
    page_size: int = 20,
    sort: str = "createdAtDesc",
) -> tuple[list[Link], int]:
    """내가 만든 링크만 반환한다. 삭제된 링크는 제외. (항목, 전체 개수)."""
    mine = (Url.user_id == user.id, Url.deleted_at.is_(None))

    total = db.scalar(select(func.count()).select_from(Url).where(*mine)) or 0
    # 마지막 페이지 뒤는 빈 목록이다. OFFSET 이 DB 정수 범위를 넘는 page 는 질의하면 500 이 나므로
    # 질의하지 않고 같은 결과를 돌려준다.
    offset = (page - 1) * page_size
    if offset > MAX_OFFSET:
        return [], total

    if sort == "clicksDesc":
        # 클릭 수로 정렬하려면 내 링크 전부의 클릭 수가 필요하다. 내 링크의 클릭만 센다 (#71).
        # 예전에는 clicks 전체를 url_id 로 묶은 뒤 조인해서,
        # 링크가 몇 개 없는 사용자도 모든 클릭을 훑었다.
        click_count = (
            select(Click.url_id, func.count(Click.id).label("clicks"))
            .join(Url, Url.id == Click.url_id)
            .where(*mine)
            .group_by(Click.url_id)
            .subquery()
        )
        clicks = func.coalesce(click_count.c.clicks, 0)
        # 클릭이 한 번도 없는 링크도 0 으로 나와야 하므로 외부 조인한다.
        # 정렬 값이 같을 때 페이지마다 순서가 흔들리지 않도록 PK 로 한 번 더 정렬한다.
        stmt = (
            select(Url, clicks)
            .outerjoin(click_count, click_count.c.url_id == Url.id)
            .where(*mine)
            .order_by(clicks.desc(), Url.id.desc())
            .offset(offset)
            .limit(page_size)
        )
        items = [to_link(url, n) for url, n in db.execute(stmt).all()]
        return items, total

    # 생성일 정렬: 페이지의 링크를 먼저 고르고, 그 링크들의 클릭만 센다 (#71).
    # clicks(url_id, clicked_at) 인덱스로 페이지 크기(최대 100개)만큼만 읽는다.
    order = Url.created_at.asc() if sort == "createdAtAsc" else Url.created_at.desc()
    urls = db.scalars(
        select(Url).where(*mine).order_by(order, Url.id.desc()).offset(offset).limit(page_size)
    ).all()
    counts: dict[int, int] = {}
    if urls:
        counts = dict(
            db.execute(
                select(Click.url_id, func.count(Click.id))
                .where(Click.url_id.in_([url.id for url in urls]))
                .group_by(Click.url_id)
            ).all()
        )
    items = [to_link(url, counts.get(url.id, 0)) for url in urls]
    return items, total
