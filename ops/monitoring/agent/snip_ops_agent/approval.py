"""롤백 승인 흐름 (#30). AI 는 제안만 하고, 롤백은 사람이 Discord 에서 승인한 뒤에만 실행한다.

  분석 결과 action=rollback (태그는 배포 이력에서 확인된 것만, #29)
    └─ precheck: 실행 서버에 dry_run 요청 → 통과하면 보고에 [롤백 승인] / [거절] 버튼
  버튼 클릭 (discord_gateway.py → handle_click)
    ├─ 지정 역할이 없으면 거부, 10분 지났으면 만료, 이미 처리된 요청이면 무시 (한 번만 처리)
    ├─ 승인: 일회용 토큰 발급 → 실행 서버 rollback_deployment 를 에이전트가 직접 호출 (Claude 거치지 않음)
    │        → 결과를 보고 메시지의 스레드에 올리고, 5분 뒤 에러율 · 컨테이너 상태를 같은 스레드에 올린다
    └─ 거절: 버튼을 닫고 스레드에 기록
  모든 결정(승인 · 거절 · 권한 없음 · 만료 · 실행 결과)은 감사 로그에 남긴다.

상태는 메모리에만 둔다. 에이전트가 재시작되면 대기 중이던 승인은 사라지고, 버튼을 눌러도 "대기 정보 없음" 으로 답한다.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from snip_ops_agent.mcp_tools import McpToolbox, McpUnavailable, connect

log = logging.getLogger("snip_ops_agent.approval")

APPROVAL_TTL_SECONDS = 600  # 버튼 유효 시간과 승인 토큰 만료 (이슈 #30: 10분)
POST_CHECK_DELAY_SECONDS = 300  # 롤백 후 에러율을 다시 보는 시점 (5분)
EXPIRY_SWEEP_SECONDS = 30
KEEP_FINISHED = 100  # 끝난 승인 기록을 메모리에 남겨 두는 개수 (중복 클릭 응답용)

APPROVE = "snip-rollback:approve"
REJECT = "snip-rollback:reject"
ROLLBACK_TOOL = "rollback_deployment"
RUNNER_TIMEOUT_SECONDS = 660  # 실행 서버의 deployctl 대기(600초)보다 길게


# ── 승인 토큰 (형식은 ops/monitoring/mcp/snip_ops_mcp/approval.py 와 같다) ──────────


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def mint_token(
    secret: bytes,
    *,
    image_tag: str,
    approved_by: str,
    message_id: str,
    ttl: int = APPROVAL_TTL_SECONDS,
    now: float | None = None,
) -> str:
    now = time.time() if now is None else now
    body = {
        "tag": image_tag,
        "by": approved_by[:100],
        "exp": int(now + ttl),
        "nonce": secrets.token_urlsafe(24),
        "msg": message_id,
    }
    payload = _b64(json.dumps(body, ensure_ascii=False).encode())
    signature = hmac.new(secret, f"v1.{payload}".encode(), hashlib.sha256).digest()
    return f"v1.{payload}.{_b64(signature)}"


# ── Discord 버튼 ──────────────────────────────────────────────────────────


def approval_buttons() -> list[dict[str, Any]]:
    return [
        {
            "type": 1,
            "components": [
                {"type": 2, "style": 3, "label": "롤백 승인", "custom_id": APPROVE},
                {"type": 2, "style": 4, "label": "거절", "custom_id": REJECT},
            ],
        }
    ]


def closed_button(label: str) -> list[dict[str, Any]]:
    """결정이 끝난 뒤 버튼 자리에 남기는 비활성 표시."""
    return [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 2,
                    "label": label[:80],
                    "custom_id": "snip-rollback:closed",
                    "disabled": True,
                }
            ],
        }
    ]


# ── 감사 로그 ─────────────────────────────────────────────────────────────


class AuditLog:
    """JSON 한 줄씩 파일과 로그에 남긴다. 파일 쓰기에 실패해도 흐름은 멈추지 않는다(로그에는 남는다)."""

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None

    def write(self, event: str, **fields: Any) -> None:
        line = json.dumps(
            {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "event": event, **fields},
            ensure_ascii=False,
        )
        log.info("audit: %s", line)
        if self.path is None:
            return
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as exc:
            log.error("audit log write failed: %s (%s)", self.path, exc)


# ── 실행 서버 · 지표 조회 ─────────────────────────────────────────────────


class RunnerUnavailable(Exception):
    """실행 서버에 접속하지 못했거나 도중에 끊김. 실제로 실행됐는지 알 수 없다."""


class RollbackRefused(Exception):
    """실행 서버가 요청을 거부함 (토큰 · 잠금 · 입력 검사). 아무것도 바뀌지 않았다."""


class Runner(Protocol):
    async def rollback(
        self,
        image_tag: str,
        *,
        approval_token: str | None = None,
        dry_run: bool = False,
        reason: str = "",
    ) -> dict[str, Any]: ...


class McpRunner:
    """snip-ops-runner 의 rollback_deployment 를 MCP 로 호출한다."""

    def __init__(self, url: str, token: str, *, timeout: float = RUNNER_TIMEOUT_SECONDS):
        self.url = url
        self.token = token
        self.timeout = timeout

    async def rollback(
        self,
        image_tag: str,
        *,
        approval_token: str | None = None,
        dry_run: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"image_tag": image_tag, "dry_run": dry_run, "reason": reason[:200]}
        if approval_token:
            args["approval_token"] = approval_token
        try:
            async with connect(
                self.url, self.token, timeout=self.timeout, allowed=(ROLLBACK_TOOL,)
            ) as toolbox:
                outcome = await toolbox.call(ROLLBACK_TOOL, args)
        except McpUnavailable as exc:
            raise RunnerUnavailable(str(exc)) from exc
        except BaseExceptionGroup as eg:
            raise RunnerUnavailable("; ".join(str(e) for e in eg.exceptions)) from eg
        if outcome.is_error:
            raise RollbackRefused(outcome.text)
        try:
            return json.loads(outcome.text)
        except json.JSONDecodeError as exc:
            raise RunnerUnavailable(f"실행 서버 응답을 읽지 못했습니다: {outcome.text[:200]}") from exc


ToolboxFactory = Callable[[], AbstractAsyncContextManager[McpToolbox]]


class HealthProbe:
    """롤백 후 상태 요약. 읽기 전용 MCP 서버(#28)의 도구를 에이전트가 직접 부른다 (Claude 거치지 않음)."""

    def __init__(self, toolbox_factory: ToolboxFactory):
        self.toolbox_factory = toolbox_factory

    async def summary(self, minutes: int = 5) -> str:
        async with self.toolbox_factory() as toolbox:
            # get_service_metrics 는 5분 이상만 받는다
            errors = await toolbox.call(
                "get_service_metrics", {"metric": "error_rate", "minutes": max(5, minutes)}
            )
            pods = await toolbox.call("get_pod_status", {})
        return "\n".join([_error_rate_line(errors), _pod_line(pods)])


def _error_rate_line(outcome: Any) -> str:
    if outcome.is_error:
        return f"• 5xx 비율: 조회 실패 ({outcome.text[:200]})"
    try:
        series = json.loads(outcome.text)["series"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return "• 5xx 비율: 응답을 읽지 못했습니다"
    if not series or series[0].get("current") is None:
        return "• 5xx 비율: 값 없음 (요청 없음)"
    s = series[0]
    return f"• 5xx 비율: 현재 {s['current'] * 100:.2f}% · 최대 {s['max'] * 100:.2f}% · 평균 {s['avg'] * 100:.2f}%"


def _pod_line(outcome: Any) -> str:
    if outcome.is_error:
        return f"• 컨테이너: 조회 실패 ({outcome.text[:200]})"
    try:
        containers = json.loads(outcome.text)["containers"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return "• 컨테이너: 응답을 읽지 못했습니다"
    parts = []
    for c in containers:
        detail = c.get("state", "?")
        if c.get("health") not in (None, "none"):
            detail += f"/{c['health']}"
        if c.get("image_tag"):
            detail += f" `{c['image_tag']}`"
        if c.get("restart_count"):
            detail += f" (재시작 {c['restart_count']}회)"
        parts.append(f"{c.get('name')} {detail}")
    return "• 컨테이너: " + (", ".join(parts) or "-")


# ── 승인 흐름 ─────────────────────────────────────────────────────────────


class Notifier(Protocol):
    async def edit_components(self, message_id: str, components: list) -> None: ...
    async def start_thread(self, message_id: str, name: str) -> str: ...
    async def post(self, content: str, channel_id: str | None = None) -> str: ...


@dataclass(frozen=True)
class Precheck:
    ok: bool  # True 면 승인 버튼을 붙인다
    text: str  # 보고서 "롤백 사전 검사" 칸에 쓸 내용


@dataclass
class PendingApproval:
    message_id: str
    image_tag: str
    alert_names: list[str]
    expires_at: float
    state: Literal["pending", "approved", "rejected", "expired"] = "pending"
    decided_by: str | None = None
    thread_id: str | None = None
    created_at: float = field(default_factory=time.time)


STATE_TEXT = {"approved": "승인됨", "rejected": "거절됨", "expired": "만료됨"}

_ANTHROPIC_KEY = re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}")


def hide_secrets(text: str, secrets: Sequence[str]) -> str:
    """Discord 에 올리기 직전 마지막 확인. 실행 서버가 이미 가리지만(redact.py), 에이전트가 아는
    자기 비밀값(API 키 · 봇 토큰 · 내부 토큰)은 여기서 한 번 더 가린다."""
    for value in sorted({s for s in secrets if len(s) >= 8}, key=len, reverse=True):
        text = text.replace(value, "***")
    return _ANTHROPIC_KEY.sub("sk-ant-***", text)


class ApprovalService:
    def __init__(
        self,
        notifier: Notifier,
        runner: Runner,
        probe: HealthProbe | None,
        *,
        secret: bytes,
        approver_role_id: str,
        audit: AuditLog,
        ttl: float = APPROVAL_TTL_SECONDS,
        post_check_delay: float = POST_CHECK_DELAY_SECONDS,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        hidden: Sequence[str] = (),
    ):
        self.hidden = [*hidden, secret.decode("utf-8", errors="ignore")]
        self.notifier = notifier
        self.runner = runner
        self.probe = probe
        self.secret = secret
        self.approver_role_id = approver_role_id
        self.audit = audit
        self.ttl = ttl
        self.post_check_delay = post_check_delay
        self.clock = clock
        self.sleep = sleep
        self.approvals: dict[str, PendingApproval] = {}
        self._tasks: set[asyncio.Task] = set()

    # 보고 전 ─────────────────────────────────────────────────────────────

    async def precheck(self, image_tag: str) -> Precheck:
        """dry_run 으로 롤백 가능 여부를 먼저 본다. 통과할 때만 승인 버튼을 띄운다."""
        try:
            res = await self.runner.rollback(image_tag, dry_run=True, reason="승인 전 사전 검사")
        except RollbackRefused as exc:
            check = Precheck(False, f"❌ 실행 서버가 거부했습니다: {exc}")
        except RunnerUnavailable as exc:
            check = Precheck(False, f"❌ 실행 서버에 접속하지 못했습니다: {exc}")
        else:
            result = res.get("result")
            if result == "dry_run_passed":
                minutes = int(self.ttl // 60)
                current = res.get("from_image_tag") or "?"
                check = Precheck(
                    True,
                    f"✅ 통과 — `{current}` → `{image_tag}` 로 되돌릴 수 있습니다.\n"
                    f"승인 권한이 있는 사람만 아래 버튼을 누를 수 있습니다 ({minutes}분 안).",
                )
            elif result == "rejected_migration":
                check = Precheck(
                    False,
                    "❌ 마이그레이션 보호: 지금 DB 리비전과 대상 태그 배포 때 리비전이 달라 "
                    "자동 롤백할 수 없습니다. 사람이 직접 판단하세요.",
                )
            else:
                check = Precheck(False, f"❌ 사전 검사 실패 ({result}): {_last_line(res)}")
        check = Precheck(check.ok, hide_secrets(check.text, self.hidden))
        self.audit.write("precheck", image_tag=image_tag, ok=check.ok, detail=check.text)
        return check

    def register(self, message_id: str, image_tag: str, alert_names: Sequence[str]) -> None:
        """버튼을 붙인 보고 메시지를 승인 대기로 등록한다."""
        self._prune()
        self.approvals[message_id] = PendingApproval(
            message_id=message_id,
            image_tag=image_tag,
            alert_names=list(alert_names),
            expires_at=self.clock() + self.ttl,
        )

    # 버튼 클릭 ───────────────────────────────────────────────────────────

    def handle_click(
        self,
        *,
        custom_id: str,
        message_id: str,
        user_id: str,
        user_name: str,
        role_ids: Sequence[str],
    ) -> str:
        """클릭을 처리하고, 누른 사람에게만 보일 답(ephemeral)을 돌려준다.

        Discord 는 3초 안에 응답을 받아야 하므로 여기서는 기다리지 않는다. 메시지 수정 · 실행은 백그라운드로.
        검사부터 상태 변경까지 await 이 없어서, 두 사람이 동시에 눌러도 한 번만 처리된다.
        """
        p = self.approvals.get(message_id)
        who = {"user_id": user_id, "user_name": user_name, "message_id": message_id}
        tag = p.image_tag if p else None
        if self.approver_role_id not in role_ids:
            self.audit.write("denied", image_tag=tag, button=custom_id, **who)
            return "롤백 승인 권한이 없습니다. 지정된 역할을 가진 사람만 승인 · 거절할 수 있습니다."
        if p is None:
            return (
                "승인 대기 정보가 없습니다 (만료됐거나 에이전트가 재시작됨). "
                "필요하면 서버에서 `./deployctl.sh rollback <태그>` 로 직접 실행하세요."
            )
        if p.state != "pending":
            by = f" ({p.decided_by})" if p.decided_by else ""
            return f"이미 처리된 요청입니다: {STATE_TEXT[p.state]}{by}"
        if self.clock() >= p.expires_at:
            self._mark_expired(p)
            return f"승인 시간({int(self.ttl // 60)}분)이 지나 만료되었습니다."

        p.decided_by = user_name
        if custom_id == APPROVE:
            p.state = "approved"
            self.audit.write("approved", image_tag=p.image_tag, alert_names=p.alert_names, **who)
            self._spawn(self._execute(p, user_id, user_name))
            return f"`{p.image_tag}` 롤백을 승인했습니다. 실행 결과는 보고 메시지의 스레드에 올라옵니다."
        p.state = "rejected"
        self.audit.write("rejected", image_tag=p.image_tag, alert_names=p.alert_names, **who)
        self._spawn(self._reject(p, user_id, user_name))
        return "롤백 제안을 거절했습니다."

    # 만료 ────────────────────────────────────────────────────────────────

    async def run_expiry_loop(self) -> None:
        """대기 시간이 지난 승인 요청의 버튼을 닫는다."""
        while True:
            await asyncio.sleep(EXPIRY_SWEEP_SECONDS)
            self.expire_due()

    def expire_due(self) -> list[PendingApproval]:
        now = self.clock()
        due = [p for p in self.approvals.values() if p.state == "pending" and now >= p.expires_at]
        for p in due:
            self._mark_expired(p)
        return due

    def _mark_expired(self, p: PendingApproval) -> None:
        p.state = "expired"
        self.audit.write("expired", image_tag=p.image_tag, message_id=p.message_id)
        self._spawn(self._close(p, "⌛ 승인 시간 만료"))

    # 백그라운드 작업 ─────────────────────────────────────────────────────

    async def _execute(self, p: PendingApproval, user_id: str, user_name: str) -> None:
        await self._close(p, f"✅ 승인됨 · {user_name}")
        await self._say(p, f"🔁 <@{user_id}> 님이 `{p.image_tag}` 롤백을 승인했습니다. 실행합니다…")
        token = mint_token(
            self.secret, image_tag=p.image_tag, approved_by=user_name, message_id=p.message_id
        )
        reason = f"{', '.join(p.alert_names)} — Discord 승인 ({user_name})"
        who = {"approved_by": user_name, "message_id": p.message_id}
        try:
            res = await self.runner.rollback(p.image_tag, approval_token=token, reason=reason)
        except RollbackRefused as exc:
            detail = hide_secrets(str(exc), self.hidden)
            self.audit.write(
                "executed", image_tag=p.image_tag, result="refused", detail=detail, **who
            )
            await self._say(p, f"❌ 실행 서버가 거부했습니다. 아무것도 바뀌지 않았습니다.\n{exc}")
            return
        except RunnerUnavailable as exc:
            detail = hide_secrets(str(exc), self.hidden)
            self.audit.write(
                "executed", image_tag=p.image_tag, result="unknown", detail=detail, **who
            )
            await self._say(
                p,
                "⚠️ 실행 서버와 연결이 끊겨 결과를 확인하지 못했습니다. 롤백이 실행됐을 수 있습니다.\n"
                f"서버에서 `./deployctl.sh history 3` 로 확인하세요.\n({exc})",
            )
            return

        result = res.get("result")
        self.audit.write(
            "executed",
            image_tag=p.image_tag,
            from_image_tag=res.get("from_image_tag"),
            result=result,
            exit_code=res.get("exit_code"),
            **who,
        )
        await self._say(p, _result_text(p.image_tag, res, self.post_check_delay))
        if result == "success" and self.probe is not None:
            await self.sleep(self.post_check_delay)
            await self._post_check(p)

    async def _post_check(self, p: PendingApproval) -> None:
        minutes = max(1, round(self.post_check_delay / 60))
        try:
            text = await self.probe.summary(minutes=minutes)
        except Exception as exc:  # 점검 실패도 사람에게 알린다
            log.exception("post-rollback check failed")
            text = f"• 조회 실패: {type(exc).__name__} {exc}"
        self.audit.write("post_check", image_tag=p.image_tag, message_id=p.message_id, summary=text)
        await self._say(p, f"📈 롤백 {minutes}분 후 상태\n{text}")

    async def _reject(self, p: PendingApproval, user_id: str, user_name: str) -> None:
        await self._close(p, f"🚫 거절됨 · {user_name}")
        await self._say(p, f"🚫 <@{user_id}> 님이 `{p.image_tag}` 롤백 제안을 거절했습니다.")

    async def _close(self, p: PendingApproval, label: str) -> None:
        try:
            await self.notifier.edit_components(p.message_id, closed_button(label))
        except Exception as exc:
            log.error("closing approval buttons failed: %s (%s)", p.message_id, exc)

    async def _say(self, p: PendingApproval, text: str) -> None:
        """보고 메시지의 스레드에 올린다. 스레드를 만들지 못하면 보고 채널에 올린다."""
        if p.thread_id is None:
            try:
                p.thread_id = await self.notifier.start_thread(
                    p.message_id, f"롤백 {p.image_tag} · {', '.join(p.alert_names)}"
                )
            except Exception as exc:
                log.error("creating thread failed: %s (%s)", p.message_id, exc)
                p.thread_id = ""  # 다시 시도하지 않는다
        try:
            await self.notifier.post(hide_secrets(text, self.hidden), p.thread_id or None)
        except Exception as exc:
            log.error("posting rollback update failed: %s (%s)", p.message_id, exc)

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)  # 참조를 잡아 두지 않으면 작업이 중간에 사라질 수 있다

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("approval task failed", exc_info=t.exception())

        task.add_done_callback(done)

    async def wait_idle(self) -> None:
        """테스트용: 백그라운드 작업이 모두 끝날 때까지 기다린다."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _prune(self) -> None:
        """끝난 기록은 최근 KEEP_FINISHED 건만 남긴다 (대기 중인 것은 지우지 않는다)."""
        finished = sorted(
            (p for p in self.approvals.values() if p.state != "pending"),
            key=lambda p: p.created_at,
        )
        for p in finished[: max(len(finished) - KEEP_FINISHED, 0)]:
            del self.approvals[p.message_id]


def _last_line(res: dict[str, Any]) -> str:
    lines = (res.get("output") or "").strip().splitlines()
    return lines[-1] if lines else "-"


def _code_block(text: str, limit: int = 1200) -> str:
    text = text.strip()[-limit:].replace("```", "'''")
    return f"```\n{text}\n```" if text else ""


def _result_text(tag: str, res: dict[str, Any], post_check_delay: float) -> str:
    result = res.get("result")
    current = res.get("from_image_tag") or "?"
    if result == "success":
        minutes = max(1, round(post_check_delay / 60))
        return (
            f"✅ 롤백 완료: `{current}` → `{tag}` · /healthz 정상 확인.\n"
            f"{minutes}분 뒤 에러율과 컨테이너 상태를 이 스레드에 올립니다.\n"
            "⚠️ 다음 deploy 배포가 이 롤백을 덮어씁니다. 원인을 고친 커밋이 준비될 때까지 "
            "deploy 릴리스를 멈추세요."
        )
    if result == "failed":
        return (
            f"❌ 롤백 실패 (종료 코드 {res.get('exit_code')}). 교체 · 헬스 체크에 실패하면 "
            f"원래 이미지(`{current}`)로 되돌립니다. 직접 확인이 필요합니다.\n"
            + _code_block(res.get("output", ""))
        )
    if result == "timeout":
        return (
            "⚠️ 실행 시간이 초과되어 결과를 받지 못했습니다. 롤백은 계속 진행 중일 수 있습니다.\n"
            "서버에서 `./deployctl.sh history 3` 로 확인하세요."
        )
    if result == "rejected_migration":
        return "❌ 마이그레이션 보호로 거부되었습니다. 아무것도 바뀌지 않았습니다.\n" + _code_block(
            res.get("output", "")
        )
    return f"❌ 롤백이 거부되었습니다 ({result}). 아무것도 바뀌지 않았습니다.\n" + _code_block(
        res.get("output", "")
    )
