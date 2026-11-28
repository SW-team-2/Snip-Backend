"""롤백 승인 흐름(#30): 사전 검사, 권한 · 만료 · 한 번만 처리, 실행 결과 보고, 감사 로그.

Discord · 실행 서버 · 지표 조회는 가짜다. 실제로 롤백하거나 Discord 에 보내지 않는다.
"""

import asyncio
import base64
import hashlib
import hmac
import json
from contextlib import asynccontextmanager

import pytest

from snip_ops_agent import approval as approval_module
from snip_ops_agent.alerts import AlertGroup, Job
from snip_ops_agent.analysis import AnalysisResult, Report, Usage
from snip_ops_agent.approval import (
    APPROVE,
    REJECT,
    ApprovalService,
    AuditLog,
    HealthProbe,
    McpRunner,
    RollbackRefused,
    RunnerUnavailable,
    mint_token,
)
from snip_ops_agent.handlers import AgentHandler
from snip_ops_agent.mcp_tools import McpUnavailable, ToolOutcome

SECRET = b"k" * 40
ROLE = "900"
MSG = "5001"


class FakeNotifier:
    def __init__(self, thread_fails=False):
        self.edits: list[tuple[str, list]] = []
        self.threads: list[tuple[str, str]] = []
        self.posts: list[tuple[str, str | None]] = []
        self.thread_fails = thread_fails

    async def edit_components(self, message_id, components):
        self.edits.append((message_id, components))

    async def start_thread(self, message_id, name):
        if self.thread_fails:
            raise RuntimeError("Missing Permissions")
        self.threads.append((message_id, name))
        return "thread-1"

    async def post(self, content, channel_id=None):
        self.posts.append((content, channel_id))
        return "p"

    def labels(self) -> list[str]:
        return [c[0]["components"][0]["label"] for _, c in self.edits]

    def texts(self) -> list[str]:
        return [text for text, _ in self.posts]


class FakeRunner:
    def __init__(self, dry=None, real=None):
        self.calls: list[dict] = []
        self.dry = dry or {"result": "dry_run_passed", "from_image_tag": "prod-57", "output": ""}
        self.real = real or {
            "result": "success",
            "exit_code": 0,
            "from_image_tag": "prod-57",
            "output": "",
        }

    async def rollback(self, image_tag, *, approval_token=None, dry_run=False, reason=""):
        self.calls.append(
            {"tag": image_tag, "token": approval_token, "dry_run": dry_run, "reason": reason}
        )
        outcome = self.dry if dry_run else self.real
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeProbe:
    def __init__(self):
        self.calls = 0

    async def summary(self, minutes=5):
        self.calls += 1
        return f"• 5xx 비율: 현재 0.00% ({minutes}분)"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def parts(tmp_path):
    notifier, runner, probe, clock = FakeNotifier(), FakeRunner(), FakeProbe(), Clock()
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    audit_path = tmp_path / "audit.jsonl"
    service = ApprovalService(
        notifier,
        runner,
        probe,
        secret=SECRET,
        approver_role_id=ROLE,
        audit=AuditLog(str(audit_path)),
        clock=clock,
        sleep=sleep,
    )
    return {
        "service": service,
        "notifier": notifier,
        "runner": runner,
        "probe": probe,
        "clock": clock,
        "slept": slept,
        "audit": audit_path,
    }


def audit_events(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def click(service, custom_id=APPROVE, user="u1", name="홍길동", roles=(ROLE,), message=MSG):
    return service.handle_click(
        custom_id=custom_id,
        message_id=message,
        user_id=user,
        user_name=name,
        role_ids=list(roles),
    )


def run(coro):
    return asyncio.run(coro)


def decode(token: str) -> dict:
    head, payload, sig = token.split(".")
    expected = hmac.new(SECRET, f"{head}.{payload}".encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)) == expected
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


# ── 토큰 ──────────────────────────────────────────────────────────────────


def test_token_is_signed_and_expires_in_ten_minutes():
    token = mint_token(SECRET, image_tag="prod-56", approved_by="홍길동", message_id=MSG, now=1000)
    body = decode(token)
    assert token.startswith("v1.")
    assert body["tag"] == "prod-56" and body["by"] == "홍길동" and body["msg"] == MSG
    assert body["exp"] == 1600
    assert len(body["nonce"]) >= 16


def test_each_token_has_a_new_nonce():
    a = mint_token(SECRET, image_tag="t", approved_by="x", message_id="1")
    b = mint_token(SECRET, image_tag="t", approved_by="x", message_id="1")
    assert decode(a)["nonce"] != decode(b)["nonce"]


# ── 사전 검사 ─────────────────────────────────────────────────────────────


def test_precheck_passes_with_dry_run_and_no_token(parts):
    check = run(parts["service"].precheck("prod-56"))
    assert check.ok
    assert "`prod-57` → `prod-56`" in check.text
    assert parts["runner"].calls == [
        {"tag": "prod-56", "token": None, "dry_run": True, "reason": "승인 전 사전 검사"}
    ]
    assert audit_events(parts["audit"])[0]["event"] == "precheck"


@pytest.mark.parametrize(
    ("dry", "expected"),
    [
        ({"result": "rejected_migration", "output": "x"}, "마이그레이션 보호"),
        ({"result": "rejected", "output": "a\n배포 이력에 없는 태그입니다"}, "배포 이력에 없는"),
        (RunnerUnavailable("connection refused"), "접속하지 못했습니다"),
        (RollbackRefused("다른 롤백이 진행 중입니다"), "진행 중"),
    ],
)
def test_precheck_failures_give_no_buttons(parts, dry, expected):
    parts["runner"].dry = dry
    check = run(parts["service"].precheck("prod-56"))
    assert not check.ok
    assert expected in check.text


# ── 클릭 ──────────────────────────────────────────────────────────────────


def test_approve_runs_rollback_and_reports_in_thread(parts):
    service, notifier, runner = parts["service"], parts["notifier"], parts["runner"]

    async def scenario():
        service.register(MSG, "prod-56", ["SnipHigh5xxRate"])
        reply = click(service)
        await service.wait_idle()
        return reply

    reply = run(scenario())
    assert "승인했습니다" in reply

    # 버튼은 닫히고, 실행 서버에는 승인 토큰과 함께 요청한다 (dry_run 아님)
    assert notifier.labels() == ["✅ 승인됨 · 홍길동"]
    call = runner.calls[-1]
    assert call["dry_run"] is False
    assert decode(call["token"])["by"] == "홍길동"
    assert decode(call["token"])["tag"] == "prod-56"
    assert "SnipHigh5xxRate" in call["reason"]

    # 스레드에 시작 · 결과 · 5분 후 상태가 순서대로 올라간다
    assert notifier.threads == [(MSG, "롤백 prod-56 · SnipHigh5xxRate")]
    texts = notifier.texts()
    assert "<@u1> 님이 `prod-56` 롤백을 승인" in texts[0]
    assert "롤백 완료: `prod-57` → `prod-56`" in texts[1]
    assert "deploy 릴리스를 멈추세요" in texts[1]
    assert texts[2].startswith("📈 롤백 5분 후 상태")
    assert all(channel == "thread-1" for _, channel in notifier.posts)
    assert parts["slept"] == [300]

    events = audit_events(parts["audit"])
    assert [e["event"] for e in events] == ["approved", "executed", "post_check"]
    assert events[0]["user_name"] == "홍길동" and events[0]["image_tag"] == "prod-56"
    assert events[1]["result"] == "success" and events[1]["from_image_tag"] == "prod-57"


def test_user_without_role_is_denied_and_audited(parts):
    service = parts["service"]

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        reply = click(service, roles=("1", "2"), name="외부인")
        await service.wait_idle()
        return reply

    assert "권한이 없습니다" in run(scenario())
    assert parts["runner"].calls == []
    assert parts["notifier"].edits == []
    assert service.approvals[MSG].state == "pending"  # 권한 있는 사람은 여전히 누를 수 있다
    event = audit_events(parts["audit"])[0]
    assert event["event"] == "denied" and event["user_name"] == "외부인"


def test_second_click_is_ignored_so_rollback_runs_once(parts):
    service = parts["service"]

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        first = click(service, user="u1", name="A")
        second = click(service, user="u2", name="B")
        third = click(service, custom_id=REJECT, user="u3", name="C")
        await service.wait_idle()
        return first, second, third

    first, second, third = run(scenario())
    assert "승인했습니다" in first
    assert "이미 처리된 요청입니다: 승인됨 (A)" == second
    assert "이미 처리된" in third
    assert len([c for c in parts["runner"].calls if not c["dry_run"]]) == 1


def test_reject_closes_buttons_without_running(parts):
    service, notifier = parts["service"], parts["notifier"]

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        reply = click(service, custom_id=REJECT)
        await service.wait_idle()
        return reply

    assert "거절했습니다" in run(scenario())
    assert parts["runner"].calls == []
    assert notifier.labels() == ["🚫 거절됨 · 홍길동"]
    assert "거절했습니다" in notifier.texts()[0]
    assert [e["event"] for e in audit_events(parts["audit"])] == ["rejected"]


def test_click_after_ten_minutes_expires(parts):
    service, clock = parts["service"], parts["clock"]

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        clock.now += 600
        reply = click(service)
        await service.wait_idle()
        return reply

    assert "만료" in run(scenario())
    assert parts["runner"].calls == []
    assert parts["notifier"].labels() == ["⌛ 승인 시간 만료"]
    assert [e["event"] for e in audit_events(parts["audit"])] == ["expired"]


def test_expiry_sweep_closes_buttons(parts):
    service, clock = parts["service"], parts["clock"]

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        service.register("other", "prod-55", ["B"])
        clock.now += 599
        assert service.expire_due() == []
        clock.now += 1
        expired = service.expire_due()
        await service.wait_idle()
        return expired

    assert {p.message_id for p in run(scenario())} == {MSG, "other"}
    assert parts["notifier"].labels() == ["⌛ 승인 시간 만료", "⌛ 승인 시간 만료"]


def test_unknown_message_explains_restart(parts):
    reply = click(parts["service"], message="nope")
    assert "대기 정보가 없습니다" in reply
    assert "deployctl.sh rollback" in reply


# ── 실행 결과 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("real", "expected", "audit_result"),
    [
        (
            {"result": "failed", "exit_code": 1, "from_image_tag": "prod-57", "output": "boom"},
            "롤백 실패",
            "failed",
        ),
        ({"result": "timeout", "exit_code": None, "output": ""}, "시간이 초과", "timeout"),
        (
            {"result": "rejected_migration", "exit_code": 3, "output": "보호"},
            "마이그레이션 보호",
            "rejected_migration",
        ),
        (RollbackRefused("이미 사용한 승인 토큰입니다"), "거부했습니다", "refused"),
        (RunnerUnavailable("connection reset"), "실행됐을 수 있습니다", "unknown"),
    ],
)
def test_failed_rollback_is_reported_without_post_check(parts, real, expected, audit_result):
    service, notifier = parts["service"], parts["notifier"]
    parts["runner"].real = real

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        click(service)
        await service.wait_idle()

    run(scenario())
    assert expected in notifier.texts()[1]
    assert parts["probe"].calls == 0
    assert parts["slept"] == []
    executed = [e for e in audit_events(parts["audit"]) if e["event"] == "executed"]
    assert executed[0]["result"] == audit_result


def test_output_is_quoted_safely(parts):
    parts["runner"].real = {"result": "failed", "exit_code": 1, "output": "x ``` @everyone"}
    service = parts["service"]

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        click(service)
        await service.wait_idle()

    run(scenario())
    text = parts["notifier"].texts()[1]
    assert text.count("```") == 2  # 출력 안의 ``` 로 코드 블록이 깨지지 않는다


def test_posts_fall_back_to_channel_when_thread_fails(parts, tmp_path):
    notifier = FakeNotifier(thread_fails=True)
    service = ApprovalService(
        notifier,
        FakeRunner(),
        None,
        secret=SECRET,
        approver_role_id=ROLE,
        audit=AuditLog(None),
    )

    async def scenario():
        service.register(MSG, "prod-56", ["A"])
        click(service)
        await service.wait_idle()

    run(scenario())
    assert notifier.posts and all(channel is None for _, channel in notifier.posts)


def test_finished_records_are_pruned(parts, monkeypatch):
    monkeypatch.setattr(approval_module, "KEEP_FINISHED", 2)
    service = parts["service"]
    for i in range(5):
        service.register(str(i), "prod-56", ["A"])
        service.approvals[str(i)].state = "rejected"
        service.approvals[str(i)].created_at = i
    service.register("pending", "prod-56", ["A"])
    assert set(service.approvals) == {"3", "4", "pending"}


# ── 지표 요약 · 실행 서버 클라이언트 ──────────────────────────────────────


class FakeToolbox:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = []

    async def call(self, name, args):
        self.calls.append((name, args))
        return self.outcomes[name]


def test_health_probe_formats_error_rate_and_pods():
    toolbox = FakeToolbox(
        {
            "get_service_metrics": ToolOutcome(
                json.dumps({"series": [{"current": 0.001, "max": 0.02, "avg": 0.005}]}), False
            ),
            "get_pod_status": ToolOutcome(
                json.dumps(
                    {
                        "containers": [
                            {"name": "snip-api", "state": "running", "health": "none",
                             "image_tag": "prod-56", "restart_count": 0},
                            {"name": "snip-db", "state": "running", "health": "healthy"},
                        ]
                    }
                ),
                False,
            ),
        }
    )

    @asynccontextmanager
    async def factory():
        yield toolbox

    text = run(HealthProbe(factory).summary(minutes=5))
    assert "현재 0.10% · 최대 2.00% · 평균 0.50%" in text
    assert "snip-api running `prod-56`" in text
    assert "snip-db running/healthy" in text
    assert toolbox.calls[0] == ("get_service_metrics", {"metric": "error_rate", "minutes": 5})


def test_health_probe_reports_tool_errors():
    toolbox = FakeToolbox(
        {
            "get_service_metrics": ToolOutcome("Prometheus 에 연결하지 못했습니다", True),
            "get_pod_status": ToolOutcome(json.dumps({"containers": []}), False),
        }
    )

    @asynccontextmanager
    async def factory():
        yield toolbox

    assert "조회 실패 (Prometheus" in run(HealthProbe(factory).summary())


def _fake_connect(outcome=None, error=None, seen=None):
    @asynccontextmanager
    async def connect(url, token, timeout=30.0, allowed=()):
        if seen is not None:
            seen.update(url=url, token=token, timeout=timeout, allowed=allowed)
        if error:
            raise error
        toolbox = FakeToolbox({"rollback_deployment": outcome})
        yield toolbox
        if seen is not None:
            seen["calls"] = toolbox.calls

    return connect


def test_mcp_runner_calls_only_rollback_tool(monkeypatch):
    seen: dict = {}
    body = {"result": "dry_run_passed"}
    monkeypatch.setattr(
        approval_module, "connect", _fake_connect(ToolOutcome(json.dumps(body), False), seen=seen)
    )
    result = run(McpRunner("http://runner/mcp", "t" * 40).rollback("prod-56", dry_run=True))
    assert result == body
    assert seen["allowed"] == ("rollback_deployment",)
    assert seen["timeout"] > 600
    assert seen["calls"] == [
        ("rollback_deployment", {"image_tag": "prod-56", "dry_run": True, "reason": ""})
    ]


def test_mcp_runner_maps_errors(monkeypatch):
    monkeypatch.setattr(approval_module, "connect", _fake_connect(ToolOutcome("거부", True)))
    with pytest.raises(RollbackRefused, match="거부"):
        run(McpRunner("u", "t").rollback("prod-56", approval_token="x"))

    monkeypatch.setattr(approval_module, "connect", _fake_connect(error=McpUnavailable("down")))
    with pytest.raises(RunnerUnavailable, match="down"):
        run(McpRunner("u", "t").rollback("prod-56", dry_run=True))


# ── 보고 흐름에 연결 ──────────────────────────────────────────────────────

GROUP = AlertGroup.model_validate(
    {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "SnipHigh5xxRate"},
                "startsAt": "2026-11-13T12:00:00Z",
                "fingerprint": "fp1",
            }
        ],
    }
)


class FakeAnalyzer:
    def __init__(self, action="rollback", tag="prod-56"):
        self.action, self.tag = action, tag

    async def analyze(self, group, alerts):
        return AnalysisResult(
            report=Report(
                cause="prod-57 배포 이후 KeyError",
                evidence=["KeyError 120건"],
                impact="리다이렉트 전체",
                action=self.action,
                rollback_tag=self.tag,
                confidence="high",
            ),
            model="claude-opus-5-5",
            usage=Usage(),
        )


class FakeReporter:
    def __init__(self):
        self.sent: list[tuple[dict, list | None]] = []

    async def send(self, embed, components=None):
        self.sent.append((embed, components))
        return MSG


def handle(parts, analyzer):
    reporter = FakeReporter()
    handler = AgentHandler(analyzer, reporter, approvals=parts["service"])
    run(handler.handle(Job("analyze", GROUP, GROUP.alerts)))
    return reporter


def test_rollback_report_gets_buttons_after_precheck(parts):
    reporter = handle(parts, FakeAnalyzer())
    embed, components = reporter.sent[0]
    assert [b["custom_id"] for b in components[0]["components"]] == [APPROVE, REJECT]
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "통과" in fields["권장 조치"]
    pending = parts["service"].approvals[MSG]
    assert pending.image_tag == "prod-56" and pending.alert_names == ["SnipHigh5xxRate"]


def test_failed_precheck_reports_reason_without_buttons(parts):
    parts["runner"].dry = {"result": "rejected_migration", "output": ""}
    reporter = handle(parts, FakeAnalyzer())
    embed, components = reporter.sent[0]
    assert components is None
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "마이그레이션 보호" in fields["권장 조치"]
    assert parts["service"].approvals == {}


def group_with_namespaces(*namespaces):
    alerts = []
    for i, ns in enumerate(namespaces):
        labels = {"alertname": "SnipHigh5xxRate"}
        if ns is not None:
            labels["namespace"] = ns
        alerts.append(
            {
                "status": "firing",
                "labels": labels,
                "startsAt": "2026-11-13T12:00:00Z",
                "fingerprint": f"fp{i}",
            }
        )
    return AlertGroup.model_validate({"status": "firing", "alerts": alerts})


@pytest.mark.parametrize(
    "namespaces", [("snip-chaos",), (None, "snip-chaos"), ("snip-prod", "snip-dev")]
)
def test_non_prod_alert_gets_no_rollback_button_or_precheck(parts, namespaces):
    group = group_with_namespaces(*namespaces)
    reporter = FakeReporter()
    handler = AgentHandler(FakeAnalyzer(), reporter, approvals=parts["service"])
    run(handler.handle(Job("analyze", group, group.alerts)))

    embed, components = reporter.sent[0]
    assert components is None
    assert parts["runner"].calls == []  # 운영 대상 사전 검사도 하지 않는다
    assert parts["service"].approvals == {}
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "롤백 버튼을 붙이지 않았습니다" in fields["권장 조치"]
    assert "`prod-56`" in fields["권장 조치"]  # AI 판단은 그대로 보여 준다 (평가용)


@pytest.mark.parametrize("namespaces", [(None,), ("snip-prod",), (None, "snip-prod")])
def test_prod_alert_still_gets_rollback_button(parts, namespaces):
    group = group_with_namespaces(*namespaces)
    reporter = FakeReporter()
    handler = AgentHandler(FakeAnalyzer(), reporter, approvals=parts["service"])
    run(handler.handle(Job("analyze", group, group.alerts)))
    assert reporter.sent[0][1] is not None


@pytest.mark.parametrize(("action", "tag"), [("observe", ""), ("rollback", "")])
def test_no_precheck_without_rollback_tag(parts, action, tag):
    reporter = handle(parts, FakeAnalyzer(action, tag))
    assert parts["runner"].calls == []
    assert reporter.sent[0][1] is None


# ── 비밀값 가리기 ─────────────────────────────────────────────────────────


def test_own_secrets_never_reach_discord(tmp_path):
    api_key = "sk-ant-api03-" + "Z" * 30
    bot_token = "bot-token-" + "B" * 30
    notifier = FakeNotifier()
    runner = FakeRunner(
        dry={"result": "rejected", "output": f"boom {bot_token}"},
        real={"result": "failed", "exit_code": 1, "output": f"x {api_key} y {bot_token}"},
    )
    service = ApprovalService(
        notifier,
        runner,
        None,
        secret=SECRET,
        approver_role_id=ROLE,
        audit=AuditLog(str(tmp_path / "audit.jsonl")),
        hidden=[api_key, bot_token],
    )

    async def scenario():
        check = await service.precheck("prod-56")
        service.register(MSG, "prod-56", ["A"])
        click(service)
        await service.wait_idle()
        return check

    check = run(scenario())
    everything = check.text + "\n".join(notifier.texts())
    everything += (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert bot_token not in everything
    assert api_key not in everything and "Z" * 30 not in everything
    assert "***" in everything


def test_hide_secrets_masks_unknown_anthropic_keys():
    assert approval_module.hide_secrets("k=sk-ant-api03-abcdefghijk", []) == "k=sk-ant-***"


def test_report_is_sent_even_if_precheck_crashes(parts):
    async def boom(tag):
        raise KeyError("bug")

    parts["service"].precheck = boom
    reporter = handle(parts, FakeAnalyzer())
    embed, components = reporter.sent[0]
    assert components is None
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "내부 오류 (KeyError)" in fields["권장 조치"]
