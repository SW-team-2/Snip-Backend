"""롤백 실행 MCP 서버 (#30). 도구는 rollback_deployment 하나뿐이다.

읽기 전용 도구 4종(server.py, snip-ops-mcp)과 다른 컨테이너(snip-ops-runner)로 띄운다.
이 서버만 운영 배포 폴더와 snip-prod 롤백 권한(ops/k8s/ops-access)을 가진다.

  snip-ops-agent ──Bearer 토큰 + 승인 토큰──▶ snip-ops-runner ──▶ deployctl.sh rollback (#27)

- 실제 롤백(dry_run=false)은 유효한 승인 토큰(approval.py)이 있어야 한다. 승인자는 토큰에서 꺼낸다.
- dry_run=true 는 검사만 하고 아무것도 바꾸지 않으므로 토큰 없이 허용한다(승인 버튼을 띄우기 전 사전 검사).
- 롤백은 한 번에 1건만 실행한다. deployctl.sh 도 Jenkins 배포와 같은 잠금 파일을 쓴다.
- 이 서버는 Claude 에게 제공되지 않는다. 에이전트가 승인 후 직접 호출한다.
"""

import asyncio
import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from snip_ops_mcp.approval import ApprovalError, NonceStore, verify_token
from snip_ops_mcp.redact import redact, secrets_from_env_file

log = logging.getLogger("snip_ops_mcp.runner")

INSTRUCTIONS = """\
Snip 운영 롤백 실행 서버. 사람이 Discord 에서 승인한 롤백만 실행한다.
rollback_deployment 는 ops/scripts/deployctl.sh rollback 을 호출한다.
"""

DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

# Docker 이미지 태그 규칙. deployctl.sh 가 다시 배포 이력과 대조한다.
TAG_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$"
DRY_RUN_BY = "snip-ops-agent (사전 검사)"

# deployctl.sh 종료 코드 → 결과 (ops/scripts/README.md)
RESULTS = {0: "success", 1: "failed", 2: "rejected", 3: "rejected_migration"}
OUTPUT_LINES = 40
OUTPUT_CHARS = 3000
_PLAN = re.compile(r"롤백 계획: (\S+) → (\S+)")


class RunnerBusy(Exception):
    """다른 롤백이 진행 중."""


@dataclass(frozen=True)
class RunOutcome:
    exit_code: int | None  # None: 시간 초과로 결과를 기다리지 못함
    output: str


class Deployctl:
    """deployctl.sh rollback 을 셸 없이 실행한다. 인자는 그대로 argv 로 넘긴다."""

    def __init__(
        self,
        script: str | Sequence[str],
        *,
        timeout_seconds: float = 600,
        lock_wait_seconds: int = 60,
    ):
        # 운영에서는 deployctl.sh 경로. 테스트에서는 [python, 가짜 스크립트] 처럼 명령 앞부분을 준다.
        self.command = [script] if isinstance(script, str) else list(script)
        # 출력에서 가릴 비밀값을 읽어 오는 파일. deployctl.sh 와 같은 폴더의 .env (DB 비밀번호 등)
        self.env_file: Path | None = Path(script).parent / ".env" if isinstance(script, str) else None
        self.timeout = timeout_seconds
        # Jenkins 배포가 진행 중이면 기본 300초를 기다린다. 승인 후 응답이 너무 늦어지지 않게 줄인다.
        self.env = {**os.environ, "LOCK_WAIT": str(lock_wait_seconds)}
        self._lock = asyncio.Lock()
        self._running: asyncio.Future | None = None

    async def rollback(self, tag: str, *, by: str, reason: str, dry_run: bool) -> RunOutcome:
        if self._lock.locked():
            raise RunnerBusy("다른 롤백이 진행 중입니다")
        await self._lock.acquire()
        args = [*self.command, "rollback", tag, "--by", by]
        if reason:  # deployctl.sh 는 빈 값을 받지 않는다
            args += ["--reason", reason]
        if dry_run:
            args.append("--dry-run")
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self.env,
            )
        except BaseException:
            self._lock.release()
            raise
        # 시간 초과가 나도 롤백 도중에 프로세스를 죽이지 않는다(되돌리기 단계가 끊길 수 있다).
        # 끝날 때까지 백그라운드에서 기다리고, 끝나면 잠금을 푼다.
        running = asyncio.ensure_future(proc.communicate())
        running.add_done_callback(lambda _: self._lock.release())
        self._running = running
        try:
            out, _ = await asyncio.wait_for(asyncio.shield(running), self.timeout)
        except TimeoutError:
            log.error("deployctl timed out after %.0fs (still running): %s", self.timeout, tag)
            return RunOutcome(None, "")
        return RunOutcome(proc.returncode, out.decode("utf-8", errors="replace"))

    def secrets(self) -> list[str]:
        """지금 .env 의 비밀값. Jenkins 배포가 .env 를 다시 만들 수 있으므로 매번 읽는다."""
        return secrets_from_env_file(self.env_file) if self.env_file else []


def _tail(output: str) -> str:
    lines = output.strip().splitlines()[-OUTPUT_LINES:]
    text = "\n".join(lines)
    return text[-OUTPUT_CHARS:]


def _audit(event: str, **fields: Any) -> None:
    line = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "event": event, **fields}
    log.info("audit: %s", json.dumps(line, ensure_ascii=False))


def build_runner_server(
    deployctl: Deployctl,
    secret: bytes,
    nonces: NonceStore,
    *,
    hidden: Sequence[str] = (),
) -> MCPServer:
    """hidden: 출력에서 추가로 가릴 값 (실행 서버 토큰 · 서명 키)."""
    server = MCPServer("snip-ops-runner", instructions=INSTRUCTIONS)
    own_secrets = [secret.decode("utf-8", errors="ignore"), *hidden]

    @server.tool(annotations=DESTRUCTIVE)
    async def rollback_deployment(
        image_tag: Annotated[
            str, Field(pattern=TAG_PATTERN, description="되돌릴 이미지 태그 (예: prod-56)")
        ],
        approval_token: Annotated[
            str | None,
            Field(max_length=2048, description="Discord 승인 후 에이전트가 발급한 일회용 토큰"),
        ] = None,
        dry_run: Annotated[
            bool, Field(description="true 면 검사만 하고 아무것도 바꾸지 않는다 (토큰 불필요)")
        ] = False,
        reason: Annotated[str, Field(max_length=200, description="배포 이력에 남길 사유")] = "",
    ) -> dict[str, Any]:
        """운영 snip-api 를 배포 이력에 있는 이전 이미지 태그로 되돌린다 (deployctl.sh rollback).

        검사: 배포 이력에 있는 태그만 · 이미 실행 중인 태그 거부 · DB 리비전이 다르면 거부(마이그레이션 보호).
        교체 후 /healthz 가 실패하면 원래 이미지로 복귀한다. 결과는 배포 이력에 기록된다.
        실제 실행은 Discord 승인 토큰이 있어야 한다.
        """
        message_id = ""
        if dry_run:
            approved_by = DRY_RUN_BY
        else:
            if not approval_token:
                _audit("rollback_refused", image_tag=image_tag, reason="no_token")
                raise ToolError("승인 토큰이 없습니다. 롤백은 Discord 승인 후에만 실행합니다.")
            try:
                approval = verify_token(approval_token, secret, image_tag)
            except ApprovalError as exc:
                _audit("rollback_refused", image_tag=image_tag, reason=str(exc))
                raise ToolError(str(exc)) from exc
            try:
                fresh = nonces.consume(approval.nonce, approval.expires_at)
            except OSError as exc:
                # 사용 기록을 남기지 못하면 재사용을 막을 수 없으므로 실행하지 않는다.
                log.error("nonce store write failed: %s", exc)
                raise ToolError("승인 토큰 사용 기록을 저장하지 못해 실행하지 않았습니다") from exc
            if not fresh:
                _audit("rollback_refused", image_tag=image_tag, reason="token_reused")
                raise ToolError("이미 사용한 승인 토큰입니다")
            approved_by = approval.approved_by
            message_id = approval.message_id

        _audit(
            "rollback_started",
            image_tag=image_tag,
            dry_run=dry_run,
            approved_by=approved_by,
            message_id=message_id,
        )
        try:
            outcome = await deployctl.rollback(
                image_tag, by=approved_by, reason=reason, dry_run=dry_run
            )
        except RunnerBusy as exc:
            raise ToolError(str(exc)) from exc
        except OSError as exc:
            log.error("deployctl could not start: %s", exc)
            raise ToolError(f"deployctl.sh 를 실행하지 못했습니다: {exc.strerror or exc}") from exc

        if outcome.exit_code is None:
            result = "timeout"
        elif dry_run and outcome.exit_code == 0:
            result = "dry_run_passed"
        else:
            result = RESULTS.get(outcome.exit_code, "failed")
        plan = _PLAN.search(outcome.output)
        body = {
            "image_tag": image_tag,
            "dry_run": dry_run,
            "result": result,
            "exit_code": outcome.exit_code,
            "from_image_tag": plan.group(1) if plan else None,
            "approved_by": approved_by,
            # 전체를 먼저 가린 뒤 자른다 (비밀값이 잘림 경계에 걸려 일부만 남지 않도록)
            "output": _tail(redact(outcome.output, [*deployctl.secrets(), *own_secrets])),
        }
        _audit(
            "rollback_finished",
            image_tag=image_tag,
            dry_run=dry_run,
            result=result,
            exit_code=outcome.exit_code,
            from_image_tag=body["from_image_tag"],
            approved_by=approved_by,
            message_id=message_id,
        )
        return body

    return server
