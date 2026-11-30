"""분석 대시보드 응답 스키마 (MVP 지표 5개 + 디바이스·브라우저 비율)."""

from datetime import date
from typing import Literal

from pydantic import Field

from app.schemas.common import CamelModel, UtcDatetime
from app.schemas.link import Link

Granularity = Literal["hour", "day"]


class MetricCard(CamelModel):
    """숫자 카드 하나. 이번 주 값 + 지난주 같은 기간 대비 증감률 + 최근 7일 스파크라인."""

    value: int
    change_rate: float = Field(
        description="지난주 같은 기간 대비 증감률(%). 지난주가 0이면 100 또는 0"
    )
    trend: list[int] = Field(description="최근 7일 일별 값. 0인 날도 생략하지 않는다", min_length=7)


class ActiveVisitors(CamelModel):
    value: int
    window_minutes: int = Field(default=5, description="집계 구간(분)")


class AnalyticsSummary(CamelModel):
    total_clicks: MetricCard
    unique_visitors: MetricCard
    active_visitors: ActiveVisitors


class NamedValue(CamelModel):
    name: str
    value: int


class NamedPercentage(CamelModel):
    name: str
    percentage: float


class ReferrerPoint(CamelModel):
    date: date
    day: str = Field(description="요일 한 글자 (월~일)")
    items: list[NamedValue]


class ReferrerRange(CamelModel):
    days: int
    from_: date = Field(alias="from")
    to: date


class Referrers(CamelModel):
    range: ReferrerRange
    series: list[ReferrerPoint]
    categories: list[NamedPercentage] = Field(
        description="상위 N개 유입경로 + Others 비율. 합계 100. 서버가 계산해 보낸다"
    )


class VisitTimePoint(CamelModel):
    label: str
    value: int


class VisitTimes(CamelModel):
    granularity: Granularity
    series: list[VisitTimePoint]


class Distribution(CamelModel):
    """디바이스·브라우저처럼 값별 비율을 보여 주는 지표."""

    categories: list[NamedPercentage] = Field(
        description="최근 7일 상위 N개 + Others 비율. 합계 100. 클릭이 없으면 빈 배열"
    )


class Analytics(CamelModel):
    link: Link
    generated_at: UtcDatetime
    summary: AnalyticsSummary
    referrers: Referrers
    visit_times: VisitTimes
    devices: Distribution
    browsers: Distribution