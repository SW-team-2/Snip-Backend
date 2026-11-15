"""POST /alerts: 인증, 형식 검사, 분류 규칙(중복 · 쿨다운 · resolved · 동시 1건 · 묶음)."""

import pytest
from conftest import AGENT_TOKEN
from fastapi.testclient import TestClient

from snip_ops_agent.alerts import AlertTriage, Job
from snip_ops_agent.app import create_app
from snip_ops_agent.config import Settings

AUTH = {"Authorization": f"Bearer {AGENT_TOKEN}"}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RecordingHandler:
    def __init__(self, fail: bool = False) -> None:
        self.jobs: list[Job] = []
        self.fail = fail
        self.busy_during_analysis: list[bool] = []
        self.triage: AlertTriage | None = None

    async def handle(self, job: Job) -> None:
        self.jobs.append(job)
        if self.triage is not None:
            self.busy_during_analysis.append(self.triage.busy)
        if self.fail:
            raise RuntimeError("boom")


def alert(fingerprint: str, status: str = "firing", name: str = "SnipHigh5xxRate") -> dict:
    return {
        "status": status,
        "labels": {"alertname": name, "severity": "critical", "job": "snip-api"},
        "annotations": {"summary": "5xx 비율 5% 초과"},
        "startsAt": "2026-11-13T12:00:00Z",
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://snip-prometheus:9090/graph?g0.expr=...",
        "fingerprint": fingerprint,
    }


def payload(*alerts: dict) -> dict:
    status = "firing" if any(a["status"] == "firing" for a in alerts) else "resolved"
    return {
        "version": "4",
        "groupKey": '{}:{alertname="SnipHigh5xxRate"}',
        "truncatedAlerts": 0,
        "status": status,
        "receiver": "ops-agent",
        "groupLabels": {"alertname": "SnipHigh5xxRate"},
        "commonLabels": {"alertname": "SnipHigh5xxRate"},
        "commonAnnotations": {},
        "externalURL": "http://snip-alertmanager:9093",
        "alerts": list(alerts),
    }


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def handler():
    return RecordingHandler()


@pytest.fixture
def triage(clock):
    return AlertTriage(cooldown_seconds=3600, clock=clock)


@pytest.fixture
def client(env, handler, triage):
    handler.triage = triage
    app = create_app(Settings.from_env(env), handler=handler, triage=triage)
    return TestClient(app)


def kinds(response) -> list[str]:
    return [j["kind"] for j in response.json()["jobs"]]


# ── 인증 · 형식 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": AGENT_TOKEN}],
)
def test_rejects_missing_or_wrong_token(client, handler, headers):
    response = client.post("/alerts", json=payload(alert("fp1")), headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert handler.jobs == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"status": "firing", "alerts": []},
        {"status": "firing", "alerts": [{"status": "firing", "labels": {}}]},  # fingerprint 없음
        {"status": "weird", "alerts": [alert("fp1")]},
    ],
)
def test_rejects_malformed_body(client, handler, body):
    response = client.post("/alerts", json=body, headers=AUTH)
    assert response.status_code == 422
    assert handler.jobs == []


# ── 분류 규칙 ────────────────────────────────────────────────────────────


def test_new_firing_alert_is_analyzed(client, handler):
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert response.status_code == 202
    assert kinds(response) == ["analyze"]
    assert [j.kind for j in handler.jobs] == ["analyze"]
    assert handler.jobs[0].alerts[0].name == "SnipHigh5xxRate"
    assert handler.jobs[0].group.receiver == "ops-agent"


def test_repeat_within_cooldown_is_skipped(client, handler):
    client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert response.status_code == 202
    assert kinds(response) == []
    assert len(handler.jobs) == 1


def test_repeat_after_cooldown_is_analyzed_again(client, handler, clock):
    client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    clock.now += 3601
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert kinds(response) == ["analyze"]


def test_resolved_is_reported_without_analysis_and_resets_cooldown(client, handler):
    client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    response = client.post("/alerts", json=payload(alert("fp1", "resolved")), headers=AUTH)
    assert kinds(response) == ["resolved"]
    # 해결된 뒤 다시 발생하면 쿨다운과 관계없이 새 장애로 분석한다.
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert kinds(response) == ["analyze"]
    assert [j.kind for j in handler.jobs] == ["analyze", "resolved", "analyze"]


def test_group_with_several_alerts_is_analyzed_once(client, handler):
    body = payload(alert("fp1"), alert("fp2"), alert("fp3"))
    response = client.post("/alerts", json=body, headers=AUTH)
    assert kinds(response) == ["analyze"]
    assert len(handler.jobs) == 1
    assert {a.fingerprint for a in handler.jobs[0].alerts} == {"fp1", "fp2", "fp3"}


def test_only_new_alerts_in_group_are_analyzed(client, handler):
    client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    client.post("/alerts", json=payload(alert("fp1"), alert("fp2")), headers=AUTH)
    assert [a.fingerprint for a in handler.jobs[1].alerts] == ["fp2"]


def test_mixed_group_gives_resolved_and_analyze_jobs(client, handler):
    body = payload(alert("fp1", "resolved"), alert("fp2"))
    response = client.post("/alerts", json=body, headers=AUTH)
    assert kinds(response) == ["resolved", "analyze"]


def test_new_alert_while_busy_is_reported_not_analyzed(client, handler, triage):
    triage.busy = True  # 다른 분석이 진행 중
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert kinds(response) == ["busy"]
    # 분석했다고 기록하지 않았으므로, 분석이 끝난 뒤 다시 오면 분석한다.
    triage.finish_analysis()
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert kinds(response) == ["analyze"]


def test_busy_is_set_during_analysis_and_cleared_after(client, handler, triage):
    client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert handler.busy_during_analysis == [True]
    assert triage.busy is False


def test_failing_handler_still_clears_busy(env, triage):
    handler = RecordingHandler(fail=True)
    client = TestClient(create_app(Settings.from_env(env), handler=handler, triage=triage))
    response = client.post("/alerts", json=payload(alert("fp1")), headers=AUTH)
    assert response.status_code == 202
    assert triage.busy is False
    response = client.post("/alerts", json=payload(alert("fp2")), headers=AUTH)
    assert kinds(response) == ["analyze"]
