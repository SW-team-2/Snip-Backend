"""분류된 알림 작업을 처리하는 쪽.

  analyze   Claude 분석 → Discord 보고 (실패하면 "자동 분석 실패" 보고)
  resolved  Discord 에 "해결됨" 보고
  busy      Discord 에 "분석 중이라 건너뜀" 보고

결과는 로그에도 남긴다. Discord 전송이 실패해도 에이전트는 멈추지 않는다.
보낸 메시지는 최근 100건을 메모리에 기록해 둔다.

롤백 권장(#30): 승인 기능이 켜져 있으면 실행 서버에 사전 검사(dry_run)를 요청하고,
통과하면 보고에 [롤백 승인] / [거절] 버튼을 붙여 승인 대기로 등록한다. 실행은 사람이 누른 뒤에만.
운영이 아닌 namespace(예: 장애 실험 snip-chaos) 경보에는 사전 검사도 버튼도 없이 이유만 적는다.
"""

import json
import logging
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from snip_ops_agent import reports
from snip_ops_agent.alerts import Job
from snip_ops_agent.analysis import AnalysisFailed, AnalysisResult, Analyzer
from snip_ops_agent.approval import ApprovalService, Precheck, approval_buttons
from snip_ops_agent.discord import DiscordError

log = logging.getLogger("snip_ops_agent.handlers")

REPORT_HISTORY = 100
PROD_NAMESPACE = "snip-prod"


class JobHandler(Protocol):
    async def handle(self, job: Job) -> None: ...


class Reporter(Protocol):
    async def send(self, embed: dict[str, Any], components: list | None = None) -> str: ...


def _names(job: Job) -> list[str]:
    return sorted({a.name for a in job.alerts})


def non_prod_namespaces(job: Job) -> list[str]:
    """운영(snip-prod)이 아닌 namespace 라벨 값.

    라벨이 없으면 운영으로 본다 (운영 API 수집 대상에는 namespace 라벨이 없다).

    하나라도 있으면 롤백 버튼을 붙이지 않는다. 운영과 실험 경보가 한 묶음으로 와도 마찬가지다.
    """
    return sorted(
        {ns for a in job.alerts if (ns := a.labels.get("namespace")) and ns != PROD_NAMESPACE}
    )


class LoggingHandler:
    async def handle(self, job: Job) -> None:
        log.info("alert job: kind=%s alerts=%d names=%s", job.kind, len(job.alerts), _names(job))


@dataclass(frozen=True)
class ReportRecord:
    message_id: str
    kind: str  # analysis | failure | resolved | busy
    alert_names: list[str]
    fingerprints: list[str]
    action: str | None = None
    rollback_tag: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class AgentHandler:
    def __init__(
        self,
        analyzer: Analyzer,
        reporter: Reporter,
        *,
        grafana_url: str | None = None,
        approvals: ApprovalService | None = None,
    ):
        self.analyzer = analyzer
        self.reporter = reporter
        self.grafana_url = grafana_url
        self.approvals = approvals
        self.records: deque[ReportRecord] = deque(maxlen=REPORT_HISTORY)

    async def handle(self, job: Job) -> None:
        if job.kind == "resolved":
            log.info("alert resolved: names=%s", _names(job))
            await self._send(job, "resolved", reports.resolved_embed(job, self.grafana_url))
            return
        if job.kind == "busy":
            log.info("alert skipped (analysis in progress): names=%s", _names(job))
            await self._send(job, "busy", reports.busy_embed(job, self.grafana_url))
            return

        try:
            result = await self.analyzer.analyze(job.group, job.alerts)
        except AnalysisFailed as exc:
            log.error("analysis failed: names=%s reason=%s", _names(job), exc)
            await self._send(job, "failure", reports.failure_embed(job, str(exc), self.grafana_url))
            return
        except Exception as exc:
            # 예상하지 못한 오류여도 알림은 사람에게 전달돼야 한다.
            log.exception("analysis crashed: names=%s", _names(job))
            reason = f"에이전트 내부 오류 ({type(exc).__name__})"
            await self._send(job, "failure", reports.failure_embed(job, reason, self.grafana_url))
            return

        self._log_result(job, result)
        tag = result.report.rollback_tag
        precheck = None
        components = None
        other_ns = non_prod_namespaces(job)
        if result.report.action == "rollback" and tag and other_ns:
            # 롤백은 운영 배포(deployctl / snip-prod)를 되돌린다.
            # 실험 환경 경보로 운영을 건드리지 않게 사전 검사도 하지 않고 버튼도 붙이지 않는다.
            log.info("rollback button skipped: non-prod namespace=%s tag=%s", other_ns, tag)
            names = ", ".join(f"`{ns}`" for ns in other_ns)
            precheck = Precheck(
                False,
                f"🧪 운영이 아닌 환경({names})의 경보라 롤백 버튼을 붙이지 않았습니다. "
                "버튼의 롤백은 운영 배포를 되돌립니다.",
            )
        elif result.report.action == "rollback" and tag and self.approvals is not None:
            try:
                precheck = await self.approvals.precheck(tag)
            except Exception as exc:
                # 사전 검사가 어떻게 실패해도 장애 보고는 나가야 한다. 버튼만 붙이지 않는다.
                log.exception("rollback precheck crashed: tag=%s", tag)
                precheck = Precheck(False, f"❌ 사전 검사 중 내부 오류 ({type(exc).__name__})")
            if precheck.ok:
                components = approval_buttons()
        message_id = await self._send(
            job,
            "analysis",
            reports.analysis_embed(
                job, result, self.grafana_url, precheck=precheck.text if precheck else None
            ),
            components=components,
            action=result.report.action,
            rollback_tag=tag or None,
        )
        if components and message_id and self.approvals is not None:
            self.approvals.register(message_id, tag, _names(job))

    async def _send(
        self,
        job: Job,
        kind: str,
        embed: dict[str, Any],
        components: list | None = None,
        **extra: Any,
    ) -> str | None:
        try:
            if components:
                message_id = await self.reporter.send(embed, components)
            else:
                message_id = await self.reporter.send(embed)
        except DiscordError as exc:
            log.error("discord report failed: kind=%s names=%s reason=%s", kind, _names(job), exc)
            return None
        record = ReportRecord(
            message_id=message_id,
            kind=kind,
            alert_names=_names(job),
            fingerprints=[a.fingerprint for a in job.alerts],
            **extra,
        )
        self.records.append(record)
        log.info("discord report sent: %s", json.dumps(asdict(record), ensure_ascii=False))
        return message_id

    @staticmethod
    def _log_result(job: Job, result: AnalysisResult) -> None:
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
