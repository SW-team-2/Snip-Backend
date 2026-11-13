"""분류된 알림 작업을 처리하는 쪽.

  analyze   Claude 분석(analysis.py) → 결과와 토큰 사용량을 로그에 남긴다
  resolved  로그만
  busy      로그만

Discord 보고(5단계)가 들어오면 세 작업 모두 Discord 로 보고한다.
"""

import json
import logging
from dataclasses import asdict
from typing import Protocol

from snip_ops_agent.alerts import Job
from snip_ops_agent.analysis import AnalysisFailed, Analyzer

log = logging.getLogger("snip_ops_agent.handlers")


class JobHandler(Protocol):
    async def handle(self, job: Job) -> None: ...


def _names(job: Job) -> list[str]:
    return sorted({a.name for a in job.alerts})


class LoggingHandler:
    async def handle(self, job: Job) -> None:
        log.info("alert job: kind=%s alerts=%d names=%s", job.kind, len(job.alerts), _names(job))


class AgentHandler:
    def __init__(self, analyzer: Analyzer):
        self.analyzer = analyzer

    async def handle(self, job: Job) -> None:
        if job.kind != "analyze":
            log.info("alert job: kind=%s names=%s", job.kind, _names(job))
            return
        try:
            result = await self.analyzer.analyze(job.group, job.alerts)
        except AnalysisFailed as exc:
            log.error("analysis failed: names=%s reason=%s", _names(job), exc)
            return
        log.info(
            "analysis done: names=%s model=%s tool_calls=%d hit_limit=%s fallback=%s "
            "rejected_rollback_tag=%s report=%s",
            _names(job),
            result.model,
            len(result.tool_calls),
            result.hit_tool_limit,
            result.fallback_used,
            result.rejected_rollback_tag,
            result.report.model_dump_json(),
        )
        # 비용 확인용. requests 는 Claude 호출 횟수.
        log.info("analysis usage: %s", json.dumps(asdict(result.usage)))
