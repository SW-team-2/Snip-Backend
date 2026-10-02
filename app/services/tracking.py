"""클릭 이벤트 수집 보조 함수."""
import hashlib
from datetime import datetime
from urllib.parse import urlparse

from user_agents import parse as parse_ua_string

from app.core.config import settings

BROWSERS = {"Chrome", "Safari", "Edge", "Firefox", "Samsung Internet", "Whale"}


def week_salt(now: datetime) -> str:
    """주 단위로 교체되는 salt.

    순 방문자를 주차별로 집계하므로 동일인 판별 범위를 한 주로 제한한다.
    salt 를 바꾸면 그 주의 집계가 초기화된다.
    """
    year, week, _ = now.isocalendar()
    return f"{settings.visitor_hash_salt}:{year}-W{week:02d}"


def visitor_hash(ip: str | None, user_agent: str | None, now: datetime) -> str:
    """sha256(ip + userAgent + 주간 salt). 원본 IP 는 저장하지 않는다."""
    raw = f"{ip or ''}|{user_agent or ''}|{week_salt(now)}"
    return hashlib.sha256(raw.encode()).hexdigest()


def parse_device_browser(user_agent: str | None) -> tuple[str, str]:
    if not user_agent:
        return "unknown", "Other"
    ua = parse_ua_string(user_agent)
    if ua.is_bot:
        device = "bot"
    elif ua.is_tablet:
        device = "tablet"
    elif ua.is_mobile:
        device = "mobile"
    elif ua.is_pc:
        device = "desktop"
    else:
        device = "unknown"
    family = ua.browser.family or "Other"
    browser = family if family in BROWSERS else "Other"
    return device, browser


def normalize_referrer(referer_header: str | None) -> str:
    """호스트만 남긴다. 값이 없으면 Direct."""
    if not referer_header:
        return "Direct"
    host = urlparse(referer_header).hostname or ""
    if not host:
        return "Direct"
    return host[4:] if host.startswith("www.") else host
