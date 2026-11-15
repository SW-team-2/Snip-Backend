"""Ops 에이전트 HTTP 서버 (#29) + 롤백 승인 버튼 수신 (#30).

Alertmanager 알림을 받아 Claude 가 #28 MCP 도구로 원인을 분석하고 Discord 에 보고한다.
롤백 권장이면 [롤백 승인] / [거절] 버튼을 붙이고, 승인되면 실행 서버로 직접 롤백한다 (approval.py).

  GET  /healthz   살아 있는지 확인
  POST /alerts    Alertmanager webhook. Authorization: Bearer <에이전트 토큰> 필요

HTTP 서버 · Discord gateway · 승인 만료 정리는 한 이벤트 루프에서 함께 돈다.
"""

import asyncio
import hmac
import logging
import os
import sys

import anthropic
import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, status

from snip_ops_agent.alerts import AlertGroup, AlertTriage, Job
from snip_ops_agent.analysis import Analyzer
from snip_ops_agent.approval import ApprovalService, AuditLog, HealthProbe, McpRunner
from snip_ops_agent.config import ConfigError, Settings
from snip_ops_agent.discord import DiscordClient
from snip_ops_agent.handlers import AgentHandler, JobHandler, LoggingHandler
from snip_ops_agent.mcp_tools import connect

log = logging.getLogger("snip_ops_agent")


def create_app(
    settings: Settings,
    *,
    handler: JobHandler | None = None,
    triage: AlertTriage | None = None,
) -> FastAPI:
    # 내부 전용 서비스라 API 문서 페이지(/docs, /openapi.json)는 열지 않는다.
    app = FastAPI(title="snip-ops-agent", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    handler = handler or LoggingHandler()
    triage = triage or AlertTriage(cooldown_seconds=settings.alert_cooldown_minutes * 60)
    app.state.triage = triage
    expected = f"Bearer {settings.agent_token}".encode()

    def require_token(authorization: str = Header(default="")) -> None:
        # 시간 차이로 토큰이 새지 않도록 상수 시간 비교를 쓴다.
        if not hmac.compare_digest(authorization.encode(), expected):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                detail="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )

    async def run_job(job: Job) -> None:
        try:
            await handler.handle(job)
        except Exception:
            # 백그라운드 작업이므로 예외를 밖으로 던지면 그냥 사라진다. 여기서 남긴다.
            log.exception("alert job failed: kind=%s", job.kind)
        finally:
            if job.kind == "analyze":
                triage.finish_analysis()

    app.state.gateway = None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        # gateway 가 끊겨도 알림 분석 · 보고는 동작하므로 상태 코드는 바꾸지 않고 표시만 한다.
        gateway = app.state.gateway
        if gateway is None:
            approval = "disabled"
        else:
            approval = "connected" if gateway.connected else "disconnected"
        return {"status": "ok", "approval_gateway": approval}

    @app.post(
        "/alerts",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_token)],
    )
    async def receive_alerts(group: AlertGroup, background: BackgroundTasks) -> dict:
        # 분석은 수십 초 이상 걸린다. 응답을 붙잡고 있으면 Alertmanager 가 타임아웃으로 보고
        # 같은 알림을 다시 보내므로, 분류만 하고 바로 202 를 돌려준 뒤 백그라운드에서 처리한다.
        jobs = triage.triage(group)
        for job in jobs:
            background.add_task(run_job, job)
        log.info(
            "alerts received: status=%s alerts=%d jobs=%s",
            group.status,
            len(group.alerts),
            [j.kind for j in jobs],
        )
        return {"jobs": [{"kind": j.kind, "alerts": len(j.alerts)} for j in jobs]}

    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        settings = Settings.from_env(os.environ)
    except ConfigError as exc:
        raise SystemExit(f"설정 오류로 시작하지 않습니다:\n{exc}") from exc
    def read_tools():
        return connect(settings.mcp_url, settings.mcp_token)

    analyzer = Analyzer(
        anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key),
        read_tools,
        timeout_seconds=settings.analysis_timeout_seconds,
    )
    discord_client = DiscordClient(settings.discord_bot_token, settings.discord_channel_id)
    approvals = None
    gateway = None
    if settings.approval_enabled:
        from snip_ops_agent.discord_gateway import ApprovalGateway  # discord.py 는 이때만 불러온다

        approvals = ApprovalService(
            discord_client,
            McpRunner(settings.runner_url, settings.runner_token),
            HealthProbe(read_tools),
            secret=settings.rollback_secret.encode(),
            approver_role_id=settings.discord_approver_role_id,
            audit=AuditLog(settings.audit_log_file),
            hidden=[
                settings.anthropic_api_key,
                settings.discord_bot_token,
                settings.agent_token,
                settings.mcp_token,
                settings.runner_token,
            ],
        )
        gateway = ApprovalGateway(settings.discord_bot_token, approvals, settings.discord_channel_id)
        log.info("rollback approval enabled: role=%s", settings.discord_approver_role_id)
    else:
        log.warning("rollback approval disabled: DISCORD_APPROVER_ROLE_ID 가 없어 버튼을 붙이지 않습니다")
    handler = AgentHandler(
        analyzer, discord_client, grafana_url=settings.grafana_url, approvals=approvals
    )
    app = create_app(settings, handler=handler)
    app.state.gateway = gateway
    asyncio.run(_serve(app, gateway, approvals))


async def _serve(app: FastAPI, gateway, approvals: ApprovalService | None) -> None:
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=int(os.environ.get("PORT", "8000")),
            proxy_headers=False,
            server_header=False,
        )
    )
    background = []
    if gateway is not None:
        background.append(asyncio.create_task(gateway.run()))
    if approvals is not None:
        background.append(asyncio.create_task(approvals.run_expiry_loop()))
    try:
        await server.serve()
    finally:
        for task in background:
            task.cancel()
        if gateway is not None:
            await gateway.close()


if __name__ == "__main__":
    main()
