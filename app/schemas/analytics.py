from datetime import date, datetime
from typing import Literal

from pydantic import Field

from app.schemas.base import CamelModel
from app.schemas.link import LinkOut


class MetricCard(CamelModel):
    value: int
    change_rate: float
    trend: list[int]


class ActiveVisitors(CamelModel):
    value: int
    window_minutes: int = 5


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
    day: str
    items: list[NamedValue]


class ReferrerRange(CamelModel):
    days: int
    from_: date = Field(alias="from")
    to: date


class Referrers(CamelModel):
    range: ReferrerRange
    series: list[ReferrerPoint]
    categories: list[NamedPercentage]


class VisitTimePoint(CamelModel):
    label: str
    value: int


class VisitTimes(CamelModel):
    granularity: Literal["hour", "day"]
    series: list[VisitTimePoint]


class AnalyticsOut(CamelModel):
    link: LinkOut
    generated_at: datetime
    summary: AnalyticsSummary
    referrers: Referrers
    visit_times: VisitTimes
