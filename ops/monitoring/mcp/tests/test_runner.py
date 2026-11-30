"""롤백 실행 서버(#30): 승인 토큰 검사, deployctl.sh 호출 인자, 결과 해석, 동시 실행 제한.

deployctl.sh 대신 받은 인자를 기록하고 태그에 따라 종료 코드를 고르는 가짜 스크립트(파이썬)를 쓴다.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import sys
import time

import pytest
from mcp import Client

from snip_ops_mcp.approval import ApprovalError, NonceStore, verify_token
from snip_ops_mcp.runner import DRY_RUN_BY, Deployctl, RunnerBusy, build_runner_server
from snip_ops_mcp.runner_app import preflight

SECRET = b"s" * 40

FAKE_DEPLOYCTL = r"""
import json, sys, time
sys.stdout.reconfigure(encoding="utf-8")
log_path, args = sys.argv[1], sys.argv[2:]
with open(log_path, "a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\n")
tag = args[1]
if tag == "prod-sleep":
    time.sleep(1.5)
if tag == "prod-leak":
    print("sqlalchemy.exc.OperationalError: postgresql://snip:SuperSecret123@snip-db/snip")
    print("debug: password is SuperSecret123, runner token " + "r" * 40)
    sys.exit(1)
codes = {"prod-1": 1, "prod-2": 2, "prod-3": 3}
code = codes.get(tag, 0)
if code == 3:
    print("[deployctl] 마이그레이션 보호: 현재 DB 리비전(b)과 prod-3 배포 시 리비전(a)이 다릅니다.")
elif code == 2:
    print("[deployctl] 배포 이력에 없는 태그입니다: prod-2")
else:
    print(f"[deployctl] 롤백 계획: prod-57 → {tag} (alembic a, 요청자 x)")
    if code == 1:
        print("[deployctl] 교체 또는 헬스 체크 실패. 원래 이미지(prod-57)로 되돌립니다.")
sys.exit(code)
"""


def mint(tag="prod-56", by="홍길동", ttl=600, nonce="n" * 32, msg="5001", secret=SECRET, now=None):
    """에이전트(snip_ops_agent.approval.mint_token)와 같은 형식."""
    now = time.time() if now is None else now
    body = {"tag": tag, "by": by, "exp": int(now + ttl), "nonce": nonce, "msg": msg}
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    sig = hmac.new(secret, f"v1.{payload}".encode(), hashlib.sha256).digest()
    return f"v1.{payload}." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()


@pytest.fixture
def fake(tmp_path):
    script = tmp_path / "fake_deployctl.py"
    script.write_text(FAKE_DEPLOYCTL, encoding="utf-8")
    calls = tmp_path / "calls.jsonl"

    def read_calls() -> list[list[str]]:
        if not calls.exists():
            return []
        return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]

    deployctl = Deployctl([sys.executable, str(script), str(calls)], timeout_seconds=10)
    return deployctl, read_calls


@pytest.fixture
def server(fake, tmp_path):
    deployctl, _ = fake
    return build_runner_server(deployctl, SECRET, NonceStore(tmp_path / "used.jsonl"))


def call(server, args):
    async def run():
        async with Client(server) as c:
            return await c.call_tool("rollback_deployment", args)

    return asyncio.run(run())


def payload(result):
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def error_text(result) -> str:
    assert result.is_error
    return result.content[0].text


# ── 도구 ──────────────────────────────────────────────────────────────────


def test_provides_only_rollback_tool_marked_destructive(server):
    async def run():
        async with Client(server) as c:
            return (await c.list_tools()).tools

    tools = asyncio.run(run())
    assert [t.name for t in tools] == ["rollback_deployment"]
    assert tools[0].annotations.destructive_hint is True
    assert tools[0].annotations.read_only_hint is False


def test_rollback_without_token_is_refused_and_never_runs(server, fake):
    _, calls = fake
    assert "승인 토큰이 없습니다" in error_text(call(server, {"image_tag": "prod-56"}))
    assert calls() == []


def test_dry_run_needs_no_token(server, fake):
    _, calls = fake
    body = payload(call(server, {"image_tag": "prod-56", "dry_run": True, "reason": "사전 검사"}))

    assert body["result"] == "dry_run_passed"
    assert body["from_image_tag"] == "prod-57"
    assert body["approved_by"] == DRY_RUN_BY
    assert calls() == [
        ["rollback", "prod-56", "--by", DRY_RUN_BY, "--reason", "사전 검사", "--dry-run"]
    ]


def test_approved_rollback_uses_approver_from_token(server, fake):
    _, calls = fake
    token = mint(by="홍길동")
    body = payload(
        call(server, {"image_tag": "prod-56", "approval_token": token, "reason": "5xx 급증"})
    )

    assert body["result"] == "success"
    assert body["exit_code"] == 0
    assert body["approved_by"] == "홍길동"
    assert "롤백 계획: prod-57 → prod-56" in body["output"]
    # 승인자는 인자가 아니라 서명된 토큰에서 온다. 빈 reason 은 넘기지 않는다.
    assert calls() == [["rollback", "prod-56", "--by", "홍길동", "--reason", "5xx 급증"]]


def test_empty_reason_is_not_passed(server, fake):
    _, calls = fake
    payload(call(server, {"image_tag": "prod-56", "approval_token": mint()}))
    assert calls() == [["rollback", "prod-56", "--by", "홍길동"]]


def test_token_can_be_used_only_once(server, fake):
    _, calls = fake
    token = mint()
    payload(call(server, {"image_tag": "prod-56", "approval_token": token}))

    again = call(server, {"image_tag": "prod-56", "approval_token": token})
    assert "이미 사용한 승인 토큰" in error_text(again)
    assert len(calls()) == 1


@pytest.mark.parametrize(
    ("token", "message"),
    [
        (mint(tag="prod-55"), "다릅니다"),
        (mint(ttl=-1), "만료"),
        (mint(ttl=3600), "10분을 넘습니다"),
        (mint(secret=b"x" * 40), "서명"),
        ("v1.abc", "형식"),
        ("garbage", "형식"),
    ],
)
def test_invalid_tokens_are_refused(server, fake, token, message):
    _, calls = fake
    result = call(server, {"image_tag": "prod-56", "approval_token": token})
    assert message in error_text(result)
    assert calls() == []


@pytest.mark.parametrize(
    ("tag", "result"),
    [("prod-1", "failed"), ("prod-2", "rejected"), ("prod-3", "rejected_migration")],
)
def test_exit_codes_are_mapped(server, tag, result):
    body = payload(call(server, {"image_tag": tag, "approval_token": mint(tag=tag)}))
    assert body["result"] == result


def test_dry_run_rejection_keeps_reason_in_output(server):
    body = payload(call(server, {"image_tag": "prod-3", "dry_run": True}))
    assert body["result"] == "rejected_migration"
    assert "마이그레이션 보호" in body["output"]


@pytest.mark.parametrize("tag", ["prod-56; rm -rf /", "-rf", "", "a" * 200, "../x"])
def test_invalid_tag_is_rejected_before_running(server, fake, tag):
    _, calls = fake
    result = call(server, {"image_tag": tag, "dry_run": True})
    assert result.is_error
    assert calls() == []


def test_output_secrets_are_masked_before_leaving_runner(fake, tmp_path):
    deployctl, _ = fake
    deployctl.env_file = tmp_path / ".env"
    deployctl.env_file.write_text("POSTGRES_PASSWORD=SuperSecret123\n", encoding="utf-8")
    server = build_runner_server(
        deployctl, SECRET, NonceStore(tmp_path / "used.jsonl"), hidden=["r" * 40]
    )
    body = payload(call(server, {"image_tag": "prod-leak", "approval_token": mint(tag="prod-leak")}))

    assert body["result"] == "failed"
    assert "SuperSecret123" not in body["output"]
    assert "r" * 40 not in body["output"]
    assert "OperationalError" in body["output"]  # 원인은 그대로 보인다


def test_env_file_defaults_to_deployctl_folder(tmp_path):
    assert Deployctl(str(tmp_path / "deployctl.sh")).env_file == tmp_path / ".env"


def test_missing_script_is_reported(tmp_path):
    deployctl = Deployctl(str(tmp_path / "nope.sh"))
    server = build_runner_server(deployctl, SECRET, NonceStore(tmp_path / "used.jsonl"))
    assert "deployctl.sh 를 실행하지 못했습니다" in error_text(
        call(server, {"image_tag": "prod-56", "dry_run": True})
    )


# ── 실행기 ────────────────────────────────────────────────────────────────


def test_second_rollback_while_running_is_busy(fake):
    deployctl, _ = fake

    async def run():
        first = asyncio.create_task(
            deployctl.rollback("prod-sleep", by="a", reason="", dry_run=True)
        )
        await asyncio.sleep(0.2)
        with pytest.raises(RunnerBusy):
            await deployctl.rollback("prod-56", by="b", reason="", dry_run=True)
        return await first

    assert asyncio.run(run()).exit_code == 0


def test_timeout_keeps_lock_until_process_ends(fake):
    deployctl, calls = fake
    deployctl.timeout = 0.2

    async def run():
        outcome = await deployctl.rollback("prod-sleep", by="a", reason="", dry_run=True)
        assert outcome.exit_code is None
        # 프로세스는 죽이지 않는다. 끝날 때까지 다음 롤백은 막힌다.
        with pytest.raises(RunnerBusy):
            await deployctl.rollback("prod-56", by="b", reason="", dry_run=True)
        await deployctl._running
        deployctl.timeout = 10
        return await deployctl.rollback("prod-56", by="b", reason="", dry_run=True)

    assert asyncio.run(run()).exit_code == 0
    assert [c[1] for c in calls()] == ["prod-sleep", "prod-56"]


# ── 승인 토큰 · nonce ─────────────────────────────────────────────────────


def test_verify_token_returns_approval():
    now = 1_800_000_000
    approval = verify_token(mint(now=now, msg="777"), SECRET, "prod-56", now=now + 10)
    assert approval.approved_by == "홍길동"
    assert approval.message_id == "777"
    assert approval.expires_at == now + 600


def test_tampered_payload_is_refused():
    token = mint()
    head, _, sig = token.split(".")
    other = mint(tag="prod-1").split(".")[1]
    with pytest.raises(ApprovalError, match="서명"):
        verify_token(f"{head}.{other}.{sig}", SECRET, "prod-1")


def test_nonce_store_survives_restart_and_prunes_expired(tmp_path):
    path = tmp_path / "used.jsonl"
    assert NonceStore(path).consume("a" * 32, expires_at=200, now=100)
    # 다른 인스턴스(재시작)에서도 막힌다
    assert not NonceStore(path).consume("a" * 32, expires_at=200, now=150)
    # 만료된 항목은 다음 기록 때 지워진다
    assert NonceStore(path).consume("b" * 32, expires_at=900, now=300)
    assert "a" * 32 not in path.read_text(encoding="utf-8")


def test_nonce_store_ignores_broken_lines(tmp_path):
    path = tmp_path / "used.jsonl"
    path.write_text('not json\n{"nonce": "x"}\n', encoding="utf-8")
    assert NonceStore(path).consume("c" * 32, expires_at=900, now=100)


# ── 시작 점검 ─────────────────────────────────────────────────────────────


def test_preflight_requires_absolute_path():
    assert "절대 경로" in preflight("deployctl.sh", "/tmp/used.jsonl")[0]


def test_preflight_reports_missing_script(tmp_path):
    problems = preflight(str(tmp_path / "deployctl.sh"), str(tmp_path / "used.jsonl"))
    assert any("deployctl.sh 가 없습니다" in p for p in problems)


def test_preflight_passes_for_real_files(tmp_path, monkeypatch):
    script = tmp_path / "deployctl.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr("snip_ops_mcp.runner_app.shutil.which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr("snip_ops_mcp.runner_app.subprocess.run", lambda *a, **k: None)
    assert preflight(str(script), str(tmp_path / "used.jsonl")) == []


def test_fake_token_format_matches_documented_format():
    head, payload_b64, _ = mint().split(".")
    assert head == "v1"
    body = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    assert set(body) == {"tag", "by", "exp", "nonce", "msg"}


def test_preflight_checks_kubectl_when_kubeconfig_given(tmp_path, monkeypatch):
    script = tmp_path / "deployctl.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "missing-kubeconfig"))
    monkeypatch.setattr(
        "snip_ops_mcp.runner_app.shutil.which",
        lambda c: "/usr/bin/kubectl" if c == "kubectl" else None,
    )
    problems = preflight(str(script), str(tmp_path / "used.jsonl"))
    assert any("KUBECONFIG 파일이 없습니다" in p for p in problems)


def test_preflight_skips_kubectl_without_kubeconfig(tmp_path, monkeypatch):
    script = tmp_path / "deployctl.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    monkeypatch.delenv("KUBECONFIG", raising=False)
    problems = preflight(str(script), str(tmp_path / "used.jsonl"))
    assert not any("kubectl" in p or "KUBECONFIG" in p for p in problems)


def _k8s_deploy_dir(tmp_path):
    script = tmp_path / "deployctl.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    (tmp_path / ".env").write_text("APP_IMAGE=x\nDEPLOY_RUNTIME=k8s\nK8S_NAMESPACE=snip-prod\n")
    return script


def test_preflight_k8s_mode_does_not_need_docker(tmp_path, monkeypatch):
    script = _k8s_deploy_dir(tmp_path)
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("x")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    # docker CLI 도 데몬도 없다 (docker.sock 미마운트)
    monkeypatch.setattr(
        "snip_ops_mcp.runner_app.shutil.which",
        lambda c: "/usr/bin/kubectl" if c == "kubectl" else None,
    )
    monkeypatch.setattr("snip_ops_mcp.runner_app.subprocess.run", lambda *a, **k: None)
    assert preflight(str(script), str(tmp_path / "used.jsonl")) == []


def test_preflight_k8s_mode_requires_kubeconfig(tmp_path, monkeypatch):
    script = _k8s_deploy_dir(tmp_path)
    monkeypatch.delenv("KUBECONFIG", raising=False)
    problems = preflight(str(script), str(tmp_path / "used.jsonl"))
    assert any("KUBECONFIG 가 없습니다" in p for p in problems)
    assert not any("Docker" in p or "docker" in p for p in problems)


def test_preflight_compose_mode_still_checks_docker(tmp_path, monkeypatch):
    script = tmp_path / "deployctl.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    (tmp_path / ".env").write_text("DEPLOY_RUNTIME=compose\n")
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.setattr("snip_ops_mcp.runner_app.shutil.which", lambda _: None)
    problems = preflight(str(script), str(tmp_path / "used.jsonl"))
    assert any("docker CLI 가 없습니다" in p for p in problems)
