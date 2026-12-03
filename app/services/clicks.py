"""리다이렉트 시 클릭 이벤트 수집."""

import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, sessionmaker
from user_agents import parse as parse_user_agent

from app.core.config import get_settings
from app.core.metrics import CLICK_RECORD_FAILURES
from app.models import Click

if TYPE_CHECKING:
    from app.services.click_queue import ClickQueue

logger = logging.getLogger(__name__)

# ua-parser 의 브라우저 이름 → 저장 값. 목록에 없으면(인앱 브라우저 등) "Other".
_BROWSER_FAMILIES = {
    "Chrome": "Chrome",
    "Chrome Mobile": "Chrome",
    "Chrome Mobile iOS": "Chrome",
    "Safari": "Safari",
    "Mobile Safari": "Safari",
    "Edge": "Edge",
    "Edge Mobile": "Edge",
    "Firefox": "Firefox",
    "Firefox Mobile": "Firefox",
    "Firefox iOS": "Firefox",
    "Samsung Internet": "Samsung Internet",
    "Whale": "Whale",
}


def parse_device_and_browser(user_agent: str) -> tuple[str, str]:
    """(device, browser) 를 돌려준다.

    device: mobile / desktop / tablet / bot / other
    browser: Chrome / Safari / Edge / Firefox / Samsung Internet / Whale / Other
    """
    ua = parse_user_agent(user_agent or "")
    if ua.is_bot:
        device = "bot"
    elif ua.is_tablet:
        device = "tablet"
    elif ua.is_mobile:
        device = "mobile"
    elif ua.is_pc:
        device = "desktop"
    else:
        device = "other"
    return device, _BROWSER_FAMILIES.get(ua.browser.family, "Other")


# 앱 안 브라우저의 UA 표시 → 앱 이름(유입 경로 화면에 그대로 쓰는 이름). 위에서부터 먼저 맞는 것.
# 앱 안 브라우저는 Referer 를 보내지 않거나(카카오톡) Meta 링크 경유 주소(l.facebook.com)를 남겨서
# Referer 만으로는 유입 앱을 알 수 없다 (#65).
# iOS 카카오톡은 ua-parser 가 앱을 구분하지 못해 UA 원문을 본다.
_IN_APP_PATTERNS = [
    (re.compile(r"KAKAOTALK", re.IGNORECASE), "KakaoTalk"),
    (re.compile(r"\bInstagram\b"), "Instagram"),
    (re.compile(r"\bFB(AN|AV|_IAB)\b"), "Facebook"),
    (re.compile(r"NAVER\(inapp"), "Naver"),
    (re.compile(r"\bLine/\d"), "LINE"),
]


def in_app_name(user_agent: str | None) -> str | None:
    """앱 안 브라우저면 앱 이름을, 아니면 None 을 돌려준다. UA 원문은 저장하지 않는다."""
    if not user_agent:
        return None
    for pattern, name in _IN_APP_PATTERNS:
        if pattern.search(user_agent):
            return name
    return None


def referrer_host(referer: str | None) -> str | None:
    """Referer 헤더에서 호스트만 소문자로 뽑는다. 없거나 깨진 값이면 None(= Direct).

    경로·쿼리에는 검색어나 추적 토큰 같은 개인정보가 있을 수 있어 저장하지 않는다.
    서비스 이름(Instagram 등)으로 묶는 것은 집계 쪽에서 한다.
    """
    if not referer:
        return None
    try:
        host = urlsplit(referer.strip()).hostname
    except ValueError:
        return None
    return host or None


def week_salt(when: datetime) -> str:
    """주 단위로 교체되는 salt.

    순 방문자를 주차별로 집계하므로(openapi.yaml 공통 규칙) 동일인 판별 범위를 한 주로 제한한다.
    주가 바뀌면 같은 방문자도 다른 해시가 되어, 지난 주 방문자와 섞이지 않는다.

    주의 경계는 집계와 같은 월요일 00:00 KST(표시 시간대)다. when(UTC) 의 ISO 주를 그대로 쓰면
    salt 가 월요일 09:00 KST 에 바뀌어, 월요일 00~09시에 온 방문자가 그 주에 다시 오면
    순 방문자 2명으로 집계된다.
    """
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    local = when.astimezone(ZoneInfo(get_settings().tz_display))
    year, week, _ = local.isocalendar()
    return f"{get_settings().visitor_hash_salt}:{year}-W{week:02d}"


def visitor_hash(ip: str, user_agent: str, when: datetime) -> str:
    """sha256(ip + userAgent + 주간 salt). 원본 IP 는 저장하지 않는다."""
    return hashlib.sha256(f"{ip}{user_agent}{week_salt(when)}".encode()).hexdigest()


def build_click(
    *,
    url_id: int,
    clicked_at: datetime,
    ip: str,
    user_agent: str,
    referer: str | None,
) -> dict:
    """저장할 클릭 한 건. 원본 IP · 전체 Referer · User-Agent 는 담지 않는다 (큐에도 남지 않게).

    User-Agent 에서는 앱 이름(referrer_app, #65)만 뽑아 담는다.
    """
    device, browser = parse_device_and_browser(user_agent)
    return {
        "url_id": url_id,
        "clicked_at": clicked_at,
        "referrer": referrer_host(referer),
        "referrer_app": in_app_name(user_agent),
        "device": device,
        "browser": browser,
        "visitor_hash": visitor_hash(ip, user_agent, clicked_at),
    }


def insert_clicks(db: Session, rows: list[dict]) -> None:
    """클릭 여러 건을 한 번에 INSERT 한다. event_id 가 이미 있는 행은 건너뛴다(중복 전달 대비).

    커밋은 호출한 쪽이 한다.
    """
    if not rows:
        return
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:  # 테스트(SQLite)
        from sqlalchemy.dialects.sqlite import insert
    stmt = insert(Click.__table__).on_conflict_do_nothing(index_elements=["event_id"])
    db.execute(stmt, rows)


def record_click(
    session_factory: sessionmaker[Session],
    *,
    url_id: int,
    clicked_at: datetime,
    ip: str,
    user_agent: str,
    referer: str | None,
    queue: "ClickQueue | None" = None,
) -> None:
    """리다이렉트 응답을 보낸 뒤 백그라운드에서 실행된다.

    큐(Write-behind)가 켜져 있으면 Redis Stream 에 넣고 끝낸다.
    click-writer 가 묶어서 DB 에 저장한다.
    큐가 없거나 넣지 못하면 지금처럼 DB 에 바로 저장한다. 클릭을 버리지 않는다.

    요청의 DB 세션은 이미 닫혔으므로 새 세션을 연다.
    명세상 클릭 적재 실패가 리다이렉트에 영향을 주면 안 되므로, 어떤 에러도 밖으로 내보내지 않는다.
    """
    try:
        row = build_click(
            url_id=url_id,
            clicked_at=clicked_at,
            ip=ip,
            user_agent=user_agent,
            referer=referer,
        )
        if queue is not None and queue.enqueue(row):
            return
        with session_factory() as db:
            db.add(Click(**row))
            db.commit()
    except Exception:
        CLICK_RECORD_FAILURES.inc()
        logger.exception("Failed to record click for url_id=%s", url_id)
