"""분류된 알림 작업을 처리하는 쪽.

지금은 로그만 남기는 LoggingHandler 만 있다. Claude 분석(4단계)과 Discord 보고(5단계)가
이 자리를 채운다.
"""

import logging
from typing import Protocol

from snip_ops_agent.alerts import Job

log = logging.getLogger("snip_ops_agent.handlers")


class JobHandler(Protocol):
    async def handle(self, job: Job) -> None: ...


class LoggingHandler:
    async def handle(self, job: Job) -> None:
        names = sorted({a.name for a in job.alerts})
        log.info("alert job: kind=%s alerts=%d names=%s", job.kind, len(job.alerts), names)
