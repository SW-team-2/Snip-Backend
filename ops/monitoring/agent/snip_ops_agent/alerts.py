"""Alertmanager webhook 형식과 분류 규칙.

Alertmanager 는 group_by(alertname) 로 묶은 알림을 한 요청에 담아 보낸다.
분류 결과는 세 가지 작업(Job)이 된다.

  analyze   처음 보는(또는 쿨다운이 지난) firing 알림 → Claude 분석 후 보고
  resolved  해결된 알림 → 분석 없이 보고만
  busy      다른 분석이 진행 중일 때 온 새 firing 알림 → 분석 없이 "진행 중" 보고만

쿨다운 안에 다시 온 firing 알림(Alertmanager 의 repeat_interval 재전송 등)은 작업을 만들지 않는다.
상태는 메모리에만 둔다. 재시작하면 지워지고, 그 직후 같은 알림이 한 번 더 분석될 수 있다.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Alert(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: str = Field(default="", alias="startsAt")
    ends_at: str = Field(default="", alias="endsAt")
    generator_url: str = Field(default="", alias="generatorURL")
    fingerprint: str = Field(min_length=1)

    @property
    def name(self) -> str:
        return self.labels.get("alertname", "unknown")


class AlertGroup(BaseModel):
    """Alertmanager webhook 본문 (version 4)."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    status: Literal["firing", "resolved"]
    receiver: str = ""
    group_labels: dict[str, str] = Field(default_factory=dict, alias="groupLabels")
    common_labels: dict[str, str] = Field(default_factory=dict, alias="commonLabels")
    common_annotations: dict[str, str] = Field(default_factory=dict, alias="commonAnnotations")
    external_url: str = Field(default="", alias="externalURL")
    alerts: list[Alert] = Field(min_length=1)


@dataclass(frozen=True)
class Job:
    kind: Literal["analyze", "resolved", "busy"]
    group: AlertGroup
    alerts: list[Alert] = field(default_factory=list)


class AlertTriage:
    """중복 제거와 동시 분석 1건 제한.

    분류(triage)와 분석 중 표시(busy)는 이벤트 루프 안에서 await 없이 한 번에 처리하므로
    동시에 들어온 요청이 둘 다 분석으로 넘어가는 일은 없다.
    """

    def __init__(self, cooldown_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.cooldown = cooldown_seconds
        self.clock = clock
        self._analyzed_at: dict[str, float] = {}
        self.busy = False

    def triage(self, group: AlertGroup) -> list[Job]:
        now = self.clock()
        resolved = [a for a in group.alerts if a.status == "resolved"]
        firing = [a for a in group.alerts if a.status == "firing"]

        jobs: list[Job] = []
        if resolved:
            for alert in resolved:
                # 해결되면 기록을 지운다. 다시 발생하면 새 장애로 보고 분석한다.
                self._analyzed_at.pop(alert.fingerprint, None)
            jobs.append(Job("resolved", group, resolved))

        fresh = [a for a in firing if not self._recently_analyzed(a.fingerprint, now)]
        if not fresh:
            return jobs
        if self.busy:
            # 분석했다고 기록하지 않는다. 다음 재전송 때 분석될 수 있다.
            jobs.append(Job("busy", group, fresh))
            return jobs

        self.busy = True
        for alert in fresh:
            self._analyzed_at[alert.fingerprint] = now
        jobs.append(Job("analyze", group, fresh))
        return jobs

    def finish_analysis(self) -> None:
        self.busy = False

    def _recently_analyzed(self, fingerprint: str, now: float) -> bool:
        at = self._analyzed_at.get(fingerprint)
        return at is not None and now - at < self.cooldown
