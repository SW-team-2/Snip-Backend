"""분석 대시보드 집계.

집계 기준 (2026-09-23 확정)
- 전체 클릭 수 / 순 방문자 수 : 이번 주 (월 00:00 KST 시작), 증감률은 지난 주 대비
- 스파크라인 : 최근 7일 일별, 값이 0인 날도 포함해 항상 7개
- 현재 활성 방문자 : 최근 5분 distinct visitor_hash
- 유입 경로 : 최근 7일

NOTE: 지금은 최근 7일치 원시 클릭을 읽어 Python 에서 집계한다.
데이터가 커지면 SQL 집계 또는 일별 집계 테이블로 옮겨야 한다.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Click

WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]
TOP_N_REFERRERS = 5


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz_display)


def week_start(now_local: datetime) -> datetime:
    monday = now_local - timedelta(days=now_local.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def _change_rate(current: int, previous: int) -> float:
    if previous == 0:
        return 100.0 if current > 0 else 0.0
    return round((current - previous) / previous * 100, 2)


ClickRow = tuple[datetime, str | None, str | None]


def _rows(db: Session, url_id: int, since_utc: datetime) -> list[ClickRow]:
    stmt = (
        select(Click.clicked_at, Click.referrer, Click.visitor_hash)
        .where(Click.url_id == url_id, Click.clicked_at >= since_utc)
        .order_by(Click.clicked_at)
    )
    return list(db.execute(stmt).all())


def build(db: Session, url_id: int, granularity: str = "day") -> dict:
    tz = _tz()
    now_local = datetime.now(tz)
    now_utc = now_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    this_week_local = week_start(now_local)
    last_week_local = this_week_local - timedelta(days=7)
    since_utc = last_week_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    rows = _rows(db, url_id, since_utc)

    this_week_clicks = 0
    last_week_clicks = 0
    this_week_visitors: set[str] = set()
    last_week_visitors: set[str] = set()

    daily_clicks: dict[date, int] = defaultdict(int)
    daily_visitors: dict[date, set[str]] = defaultdict(set)
    referrer_by_day: dict[date, Counter] = defaultdict(Counter)
    referrer_total: Counter = Counter()
    visit_times: Counter = Counter()

    seven_days_ago_local = now_local - timedelta(days=7)

    for clicked_at, referrer, vhash in rows:
        local = clicked_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
        day = local.date()

        if local >= this_week_local:
            this_week_clicks += 1
            if vhash:
                this_week_visitors.add(vhash)
        else:
            last_week_clicks += 1
            if vhash:
                last_week_visitors.add(vhash)

        if local >= seven_days_ago_local:
            daily_clicks[day] += 1
            if vhash:
                daily_visitors[day].add(vhash)
            name = referrer or "Direct"
            referrer_by_day[day][name] += 1
            referrer_total[name] += 1
            label = WEEKDAY_KO[local.weekday()] if granularity == "day" else f"{local.hour:02d}"
            visit_times[label] += 1

    # 최근 5분 활성 방문자
    active = db.scalar(
        select(func.count(func.distinct(Click.visitor_hash))).where(
            Click.url_id == url_id,
            Click.clicked_at >= now_utc - timedelta(minutes=5),
        )
    ) or 0

    days = [(now_local - timedelta(days=i)).date() for i in range(6, -1, -1)]

    # 상위 N개 + 나머지는 Others
    top_names = [n for n, _ in referrer_total.most_common(TOP_N_REFERRERS)]

    def fold(counter: Counter) -> list[dict]:
        items = [{"name": n, "value": counter.get(n, 0)} for n in top_names]
        others = sum(v for n, v in counter.items() if n not in top_names)
        if others:
            items.append({"name": "Others", "value": others})
        return items

    total_referrer_clicks = sum(referrer_total.values())
    categories = [
        {
            "name": name,
            "percentage": round(count / total_referrer_clicks * 100, 1)
            if total_referrer_clicks
            else 0.0,
        }
        for name, count in referrer_total.most_common(TOP_N_REFERRERS)
    ]

    if granularity == "day":
        labels = [WEEKDAY_KO[d.weekday()] for d in days]
    else:
        labels = [f"{h:02d}" for h in range(24)]

    return {
        "generated_at": now_utc,
        "summary": {
            "total_clicks": {
                "value": this_week_clicks,
                "change_rate": _change_rate(this_week_clicks, last_week_clicks),
                "trend": [daily_clicks.get(d, 0) for d in days],
            },
            "unique_visitors": {
                "value": len(this_week_visitors),
                "change_rate": _change_rate(len(this_week_visitors), len(last_week_visitors)),
                "trend": [len(daily_visitors.get(d, set())) for d in days],
            },
            "active_visitors": {"value": active, "window_minutes": 5},
        },
        "referrers": {
            "range": {"days": 7, "from": days[0], "to": days[-1]},
            "series": [
                {
                    "date": d,
                    "day": WEEKDAY_KO[d.weekday()],
                    "items": fold(referrer_by_day.get(d, Counter())),
                }
                for d in days
            ],
            "categories": categories,
        },
        "visit_times": {
            "granularity": granularity,
            "series": [{"label": label, "value": visit_times.get(label, 0)} for label in labels],
        },
    }
