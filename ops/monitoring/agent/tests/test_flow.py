"""전체 흐름: Alertmanager webhook → 분류 → Claude 분석(MCP 도구) → Discord 보고.

Claude · MCP · Discord 는 가짜다 (test_analysis 의 가짜 Claude · 가짜 MCP 서버를 그대로 쓴다).
"""

import pytest
from conftest import AGENT_TOKEN
from fastapi.testclient import TestClient
from test_analysis import FakeClaude, report_text, response, thinking, tool_use, toolbox_factory

from snip_ops_agent.alerts import AlertTriage
from snip_ops_agent.analysis import Analyzer
from snip_ops_agent.app import create_app
from snip_ops_agent.config import Settings
from snip_ops_agent.handlers import AgentHandler

AUTH = {"Authorization": f"Bearer {AGENT_TOKEN}"}


class FakeDiscord:
    def __init__(self):
        self.embeds: list[dict] = []

    async def send(self, embed):
        self.embeds.append(embed)
        return str(5000 + len(self.embeds))


def webhook(status: str) -> dict:
    return {
        "version": "4",
        "status": status,
        "receiver": "ops-agent",
        "groupLabels": {"alertname": "SnipHigh5xxRate"},
        "externalURL": "http://snip-alertmanager:9093",
        "alerts": [
            {
                "status": status,
                "labels": {"alertname": "SnipHigh5xxRate", "severity": "critical"},
                "annotations": {"summary": "5xx 비율 5% 초과"},
                "startsAt": "2026-11-13T12:00:00.123456789Z",
                "endsAt": "2026-11-13T12:20:00Z"
                if status == "resolved"
                else "0001-01-01T00:00:00Z",
                "generatorURL": "http://snip-prometheus:9090/graph",
                "fingerprint": "fp-5xx",
            }
        ],
    }


def build(env, claude):
    discord = FakeDiscord()
    handler = AgentHandler(
        Analyzer(claude, toolbox_factory), discord, grafana_url="http://grafana:3000/d/snip"
    )
    app = create_app(
        Settings.from_env(env), handler=handler, triage=AlertTriage(cooldown_seconds=3600)
    )
    return TestClient(app), discord, handler


@pytest.fixture
def claude():
    return FakeClaude(
        [
            response(
                [
                    thinking(),
                    tool_use("t1", "search_error_logs"),
                    tool_use("t2", "get_deployment_history"),
                ],
                "tool_use",
            ),
            response([thinking(), report_text()]),
        ]
    )


def test_firing_alert_is_analyzed_and_reported_then_resolved(env, claude):
    client, discord, handler = build(env, claude)

    # 1) 알림 발생 → 분석 → 보고
    res = client.post("/alerts", json=webhook("firing"), headers=AUTH)
    assert res.status_code == 202
    assert len(claude.requests) == 2  # 도구 호출 1번 + 결론 1번
    report = discord.embeds[0]
    assert report["title"] == "🔴 5xx 비율 5% 초과"  # 심각도 이모지 + 알림 summary
    fields = {f["name"]: f["value"] for f in report["fields"]}
    assert "롤백 권장 → `prod-56`" in fields["권장 조치"]  # 배포 이력에 있는 태그라 유지된다
    assert fields["시작"] == "2026-11-13 21:00 KST"
    assert handler.records[-1].rollback_tag == "prod-56"

    # 2) Alertmanager 재전송(쿨다운 안) → 다시 분석하지 않는다
    client.post("/alerts", json=webhook("firing"), headers=AUTH)
    assert len(claude.requests) == 2
    assert len(discord.embeds) == 1

    # 3) 해결 → 분석 없이 보고
    client.post("/alerts", json=webhook("resolved"), headers=AUTH)
    assert len(claude.requests) == 2
    # title 주석이 없으면 알림 이름을 쓴다
    assert discord.embeds[1]["title"] == "✅ 해결됨 · SnipHigh5xxRate"
    resolved_fields = {f["name"]: f["value"] for f in discord.embeds[1]["fields"]}
    assert resolved_fields["종료"] == "2026-11-13 21:20 KST"


def test_failed_analysis_still_reaches_discord(env):
    claude = FakeClaude([response([], "refusal")])
    client, discord, handler = build(env, claude)

    res = client.post("/alerts", json=webhook("firing"), headers=AUTH)
    assert res.status_code == 202
    assert "자동 분석 실패" in discord.embeds[0]["description"]
    assert handler.records[-1].kind == "failure"


def test_unauthenticated_webhook_never_reaches_claude(env, claude):
    client, discord, _ = build(env, claude)
    res = client.post("/alerts", json=webhook("firing"))
    assert res.status_code == 401
    assert claude.requests == [] and discord.embeds == []
