"""분석 대시보드 집계.

집계 기준 (2026-09-23 팀 회의 확정, openapi.yaml v0.2)
- 전체 클릭 수 / 순 방문자 수 : 이번 주(월 00:00 KST 시작), 증감률은 지난 주 대비
- 스파크라인 : 최근 7일 일별. 값이 0인 날도 생략하지 않아 항상 7개
- 현재 활성 방문자 : 최근 5분 distinct visitor_hash
- 유입 경로 / 방문 시간대 : 최근 7일

NOTE: 지금은 최근 2주치 원시 클릭을 읽어 Python 에서 집계한다. 데이터가 늘면
SQL 집계나 일별 집계 테이블로 옮긴다. 그때도 응답 스키마는 바뀌지 않도록 설계했다.
"""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Click

WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]
TOP_N_REFERRERS = 5
TREND_DAYS = 7
ACTIVE_WINDOW_MINUTES = 5

# referrer 컬럼이 NULL 이면 주소창 직접 입력 등 유입 경로가 없는 방문이다.
DIRECT = "Direct"
OTHERS = "Others"


def _tz() -> ZoneInfo:
    return ZoneInfo(get_settings().tz_display)


def week_start(now_local: datetime) -> datetime:
    """집계 기준 주의 시작(월요일 00:00, 표시 시간대 기준)."""
    monday = now_local - timedelta(days=now_local.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def change_rate(current: int, previous: int) -> float:
    """지난 주 대비 증감률(%). 지난 주가 0이면 비율을 낼 수 없어 100 또는 0 으로 둔다."""
    if previous == 0:
        return 100.0 if current > 0 else 0.0
    return round((current - previous) / previous * 100, 2)


def _to_naive_utc(value: datetime) -> datetime:
    """DB 의 시간대 없는 TIMESTAMP(UTC) 와 비교할 수 있게 맞춘다."""
    return value.astimezone(UTC).replace(tzinfo=None)


def _rows(db: Session, url_id: int, since_utc: datetime) -> list[tuple]:
    stmt = (
        select(Click.clicked_at, Click.referrer, Click.visitor_hash)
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
    trend_since = now_local - timedelta(days=TREND_DAYS)

    this_clicks = last_clicks = 0
    this_visitors: set[str] = set()
    last_visitors: set[str] = set()

    daily_clicks: dict[date, int] = defaultdict(int)
    daily_visitors: dict[date, set[str]] = defaultdict(set)
    referrer_by_day: dict[date, Counter] = defaultdict(Counter)
    referrer_total: Counter = Counter()
    visit_times: Counter = Counter()

    for clicked_at, referrer, visitor in _rows(db, url_id, since_utc):
        local = clicked_at.replace(tzinfo=UTC).astimezone(tz)

        if local >= this_week:
            this_clicks += 1
            if visitor:
                this_visitors.add(visitor)
        else:
            last_clicks += 1
            if visitor:
                last_visitors.add(visitor)

        if local < trend_since:
            continue

        day = local.date()
        daily_clicks[day] += 1
        if visitor:
            daily_visitors[day].add(visitor)

        name = referrer or DIRECT
        referrer_by_day[day][name] += 1
        referrer_total[name] += 1
        visit_times[
            WEEKDAY_KO[local.weekday()] if granularity == "day" else f"{local.hour:02d}"
        ] += 1

    days = [(now_local - timedelta(days=i)).date() for i in range(TREND_DAYS - 1, -1, -1)]
    top_names = [name for name, _ in referrer_total.most_common(TOP_N_REFERRERS)]

    def fold(counter: Counter) -> list[dict]:
        """상위 N개는 그대로, 나머지는 Others 로 합산한다."""
        items = [{"name": name, "value": counter.get(name, 0)} for name in top_names]
        others = sum(value for name, value in counter.items() if name not in top_names)
        if others:
            items.append({"name": OTHERS, "value": others})
        return items

    total_referrals = sum(referrer_total.values())
    categories = [
        {
            "name": name,
            # 프론트에서 재계산하면 Others 합산 때문에 값이 달라지므로 서버가 계산해 보낸다.
            "percentage": round(count / total_referrals * 100, 1) if total_referrals else 0.0,
        }
        for name, count in referrer_total.most_common(TOP_N_REFERRERS)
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
    }
