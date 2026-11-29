"""분석 대시보드 집계.

집계 기준 (2026-09-23 팀 회의 확정, 이후 변경은 openapi.yaml 변경 이력)
- 전체 클릭 수 / 순 방문자 수 : 이번 주(월 00:00 KST ~ 지금)
- 증감률 : 지난주 같은 기간(지난주 월 00:00 ~ 정확히 7일 전 지금) 대비
- 스파크라인 : 최근 7일 일별. 값이 0인 날도 생략하지 않아 항상 7개
- 현재 활성 방문자 : 최근 5분 distinct visitor_hash
- 유입 경로 / 방문 시간대 : 최근 7일 (6일 전 00:00 부터 지금까지, 스파크라인과 같은 7일)
- 유입 경로 이름 : 저장된 호스트를 서비스 이름으로 묶는다 (referrer_name)
- 디바이스 / 브라우저 : 유입 경로와 같은 최근 7일. 상위 N개 + Others 비율(%), 합계 100.0

NOTE: 지금은 최근 2주치 원시 클릭을 읽어 Python 에서 집계한다. 데이터가 늘면
SQL 집계나 일별 집계 테이블로 옮긴다. 그때도 응답 스키마는 바뀌지 않도록 설계했다.
"""

import re
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Click

WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]
TOP_N_REFERRERS = 5
TOP_N_BREAKDOWN = 5  # 디바이스·브라우저 비율에서 따로 보여 줄 항목 수. 나머지는 Others
TREND_DAYS = 7
ACTIVE_WINDOW_MINUTES = 5

# referrer 컬럼이 NULL 이면 주소창 직접 입력 등 유입 경로가 없는 방문이다.
DIRECT = "Direct"
OTHERS = "Others"

# 유입 호스트 -> 서비스 이름. 하위 도메인도 같은 서비스로 본다 (l.instagram.com -> Instagram).
# 목록에 없는 사이트는 www. 만 떼고 호스트를 그대로 보여 준다.
SERVICE_DOMAINS = {
    "instagram.com": "Instagram",
    "facebook.com": "Facebook",
    "fb.com": "Facebook",
    "twitter.com": "X",
    "x.com": "X",
    "t.co": "X",
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "naver.com": "Naver",
    "naver.me": "Naver",
    "daum.net": "Daum",
    "kakao.com": "Kakao",
    "github.com": "GitHub",
    "linkedin.com": "LinkedIn",
    "lnkd.in": "LinkedIn",
    "everytime.kr": "Everytime",
}
# google.com, google.co.kr, google.de 처럼 국가별 도메인이 많아 패턴으로 판별한다.
_GOOGLE = re.compile(r"(^|\.)google\.(com|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2})$")


# 앱 안 브라우저가 Referer 로 남기는 Meta 도메인. 이 경우 Referer 보다 UA 로 판별한 앱을 믿는다
# (인스타그램 링크가 l.facebook.com 을 거쳐 Facebook 으로 잡히던 문제, #65).
_META_DOMAINS = ("facebook.com", "fb.com", "instagram.com")


def _is_meta(host: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in _META_DOMAINS)


def referrer_name(host: str | None, app: str | None = None) -> str:
    """저장된 유입 호스트(와 앱 안 브라우저의 앱 이름)를 화면에 보여 줄 이름으로 바꾼다.

    - 앱 안 브라우저에서 열렸고 Referer 가 없거나 Meta 도메인이면 앱 이름 (KakaoTalk, Instagram …)
    - 다른 사이트 Referer 가 있으면 그 사이트 (카카오톡 안에서 네이버 블로그를 거쳐 왔으면 Naver)
    - 둘 다 없으면 Direct
    """
    host = host.lower().rstrip(".") if host else None
    if app and (not host or _is_meta(host)):
        return app
    if not host:
        return DIRECT
    for domain, name in SERVICE_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return name
    if _GOOGLE.search(host):
        return "Google"
    return host.removeprefix("www.")


def percentages(counts: list[int]) -> list[float]:
    """counts 의 비율(%)을 소수 첫째 자리까지 구한다. 합계는 항상 정확히 100.0 이다.

    각자 반올림하면 33.3 * 3 = 99.9 처럼 합이 어긋나므로, 내림한 뒤 남은 0.1 단위를
    버림 폭이 큰 항목부터 하나씩 나눠 준다 (최대 잔여 방식).
    """
    total = sum(counts)
    if total == 0:
        return [0.0 for _ in counts]
    raw = [count * 1000 / total for count in counts]  # 0.1% 단위
    tenths = [int(value) for value in raw]
    order = sorted(range(len(raw)), key=lambda i: raw[i] - tenths[i], reverse=True)
    for i in order[: 1000 - sum(tenths)]:
        tenths[i] += 1
    return [value / 10 for value in tenths]


# clicks 테이블의 device 는 소문자(mobile/desktop/tablet/bot/other)로 저장된다 (services/clicks.py).
DEVICE_LABELS = {"mobile": "Mobile", "desktop": "Desktop", "tablet": "Tablet", "bot": "Bot"}


def device_label(value: str | None) -> str:
    """저장된 device 값을 화면에 보여 줄 이름으로 바꾼다. 없거나 other 이면 Others."""
    return DEVICE_LABELS.get((value or "").lower(), OTHERS)


def browser_label(value: str | None) -> str:
    """저장된 browser 값을 화면 이름으로 바꾼다. 저장 값은 모르는 브라우저를 'Other' 로 둔다."""
    return OTHERS if not value or value == "Other" else value


def distribution(counter: Counter, top_n: int = TOP_N_BREAKDOWN) -> list[dict]:
    """값별 개수를 상위 N개 + Others 의 비율(%) 목록으로 바꾼다. 합계는 100.0 이다.

    클릭이 하나도 없으면 빈 목록이다. 프론트는 빈 목록을 "아직 집계된 데이터가 없어요" 로 보여 준다.
    저장된 값이 Others 인 항목도 나머지와 합쳐 Others 하나로만 나온다.
    """
    if not counter:
        return []
    named = [(name, count) for name, count in counter.most_common() if name != OTHERS][:top_n]
    items = [{"name": name, "value": count} for name, count in named]
    others = sum(counter.values()) - sum(count for _, count in named)
    if others:
        items.append({"name": OTHERS, "value": others})
    return [
        {"name": item["name"], "percentage": pct}
        for item, pct in zip(items, percentages([item["value"] for item in items]), strict=True)
    ]


def _tz() -> ZoneInfo:
    return ZoneInfo(get_settings().tz_display)


def week_start(now_local: datetime) -> datetime:
    """집계 기준 주의 시작(월요일 00:00, 표시 시간대 기준)."""
    monday = now_local - timedelta(days=now_local.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def change_rate(current: int, previous: int) -> float:
    """지난주 같은 기간 대비 증감률(%). 지난주가 0이면 비율을 낼 수 없어 100 또는 0 으로 둔다."""
    if previous == 0:
        return 100.0 if current > 0 else 0.0
    return round((current - previous) / previous * 100, 2)


def _to_naive_utc(value: datetime) -> datetime:
    """DB 의 시간대 없는 TIMESTAMP(UTC) 와 비교할 수 있게 맞춘다."""
    return value.astimezone(UTC).replace(tzinfo=None)


def _rows(db: Session, url_id: int, since_utc: datetime) -> list[tuple]:
    stmt = (
        select(
            Click.clicked_at,
            Click.referrer,
            Click.referrer_app,
            Click.visitor_hash,
            Click.device,
            Click.browser,
        )
        .where(Click.url_id == url_id, Click.clicked_at >= since_utc)
        .order_by(Click.clicked_at)
    )
    return list(db.execute(stmt).all())


def _active_visitors(db: Session, url_id: int, now_utc: datetime) -> int:
    since = now_utc - timedelta(minutes=ACTIVE_WINDOW_MINUTES)
    return (
        db.scalar(
            select(func.count(func.distinct(Click.visitor_hash))).where(
                Click.url_id == url_id,
                Click.clicked_at >= since,
                Click.visitor_hash.is_not(None),
            )
        )
        or 0
    )


def build(db: Session, url_id: int, granularity: str = "day", now: datetime | None = None) -> dict:
    tz = _tz()
    now_local = (now or datetime.now(UTC)).astimezone(tz)
    now_utc = _to_naive_utc(now_local)

    this_week = week_start(now_local)
    since_utc = _to_naive_utc(this_week - timedelta(days=7))
    # 증감률은 지난주 같은 기간과 비교한다. 진행 중인 이번 주를 끝난 지난주 전체와 비교하면
    # 월요일 오전엔 거의 항상 -100% 근처가 나온다.
    last_week_cutoff = now_local - timedelta(days=7)
    # 최근 7일 = 6일 전 00:00 ~ 지금. now - 7일로 자르면 지난주 같은 요일의 클릭이 섞여
    # 요일별 방문 시간대의 오늘 막대가 부풀고, 스파크라인(days)과 범위가 어긋난다.
    days = [(now_local - timedelta(days=i)).date() for i in range(TREND_DAYS - 1, -1, -1)]
    trend_start = datetime.combine(days[0], time.min, tzinfo=tz)

    this_clicks = last_clicks = 0
    this_visitors: set[str] = set()
    last_visitors: set[str] = set()

    daily_clicks: dict[date, int] = defaultdict(int)
    daily_visitors: dict[date, set[str]] = defaultdict(set)
    referrer_by_day: dict[date, Counter] = defaultdict(Counter)
    referrer_total: Counter = Counter()
    device_total: Counter = Counter()
    browser_total: Counter = Counter()
    visit_times: Counter = Counter()

    rows = _rows(db, url_id, since_utc)
    for clicked_at, referrer, referrer_app, visitor, device, browser in rows:
        local = clicked_at.replace(tzinfo=UTC).astimezone(tz)

        if local >= this_week:
            this_clicks += 1
            if visitor:
                this_visitors.add(visitor)
        elif local < last_week_cutoff:
            last_clicks += 1
            if visitor:
                last_visitors.add(visitor)

        if local < trend_start:
            continue

        day = local.date()
        daily_clicks[day] += 1
        if visitor:
            daily_visitors[day].add(visitor)

        name = referrer_name(referrer, referrer_app)
        referrer_by_day[day][name] += 1
        referrer_total[name] += 1
        # 값이 없거나 알 수 없는 클릭(User-Agent 를 알 수 없는 경우 등)은 Others 로 센다.
        device_total[device_label(device)] += 1
        browser_total[browser_label(browser)] += 1
        visit_times[
            WEEKDAY_KO[local.weekday()] if granularity == "day" else f"{local.hour:02d}"
        ] += 1

    top_names = [name for name, _ in referrer_total.most_common(TOP_N_REFERRERS)]

    def fold(counter: Counter) -> list[dict]:
        """상위 N개는 그대로, 나머지는 Others 로 합산한다."""
        items = [{"name": name, "value": counter.get(name, 0)} for name in top_names]
        others = sum(value for name, value in counter.items() if name not in top_names)
        if others:
            items.append({"name": OTHERS, "value": others})
        return items

    # series 와 같은 기준(상위 N + Others)으로 기간 전체 비율을 낸다. 합계는 100.0.
    # 프론트에서 재계산하면 반올림 때문에 값이 달라지므로 서버가 계산해 보낸다.
    totals = fold(referrer_total)
    categories = [
        {"name": item["name"], "percentage": pct}
        for item, pct in zip(totals, percentages([item["value"] for item in totals]), strict=True)
    ]

    if granularity == "day":
        labels = [WEEKDAY_KO[day.weekday()] for day in days]
    else:
        labels = [f"{hour:02d}" for hour in range(24)]

    return {
        "generated_at": now_utc,
        "summary": {
            "total_clicks": {
                "value": this_clicks,
                "change_rate": change_rate(this_clicks, last_clicks),
                "trend": [daily_clicks.get(day, 0) for day in days],
            },
            "unique_visitors": {
                "value": len(this_visitors),
                "change_rate": change_rate(len(this_visitors), len(last_visitors)),
                "trend": [len(daily_visitors.get(day, set())) for day in days],
            },
            "active_visitors": {
                "value": _active_visitors(db, url_id, now_utc),
                "window_minutes": ACTIVE_WINDOW_MINUTES,
            },
        },
        "referrers": {
            "range": {"days": TREND_DAYS, "from": days[0], "to": days[-1]},
            "series": [
                {
                    "date": day,
                    "day": WEEKDAY_KO[day.weekday()],
                    "items": fold(referrer_by_day.get(day, Counter())),
                }
                for day in days
            ],
            "categories": categories,
        },
        "visit_times": {
            "granularity": granularity,
            "series": [{"label": label, "value": visit_times.get(label, 0)} for label in labels],
        },
        "devices": {"categories": distribution(device_total)},
        "browsers": {"categories": distribution(browser_total)},
    }