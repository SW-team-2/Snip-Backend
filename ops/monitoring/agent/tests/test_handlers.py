"""AgentHandler: 작업 종류별 Discord 보고, 실패 보고, 메시지 기록. 분석기와 Discord 는 가짜."""

import asyncio
import logging

import pytest

from snip_ops_agent.alerts import AlertGroup, Job
from snip_ops_agent.analysis import AnalysisFailed, AnalysisResult, Report, Usage
from snip_ops_agent.discord import DiscordError
from snip_ops_agent.handlers import REPORT_HISTORY, AgentHandler

GROUP = AlertGroup.model_validate(
    {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "SnipHigh5xxRate", "severity": "critical"},
                "annotations": {"summary": "5xx 비율 5% 초과"},
                "startsAt": "2026-11-13T12:00:00Z",
                "fingerprint": "fp1",
            }
        ],
    }
)


def result(action="rollback", tag="prod-56") -> AnalysisResult:
    return AnalysisResult(
        report=Report(
            cause="prod-57 배포 이후 KeyError",
            evidence=["KeyError 120건"],
            impact="리다이렉트 전체",
            action=action,
            rollback_tag=tag,
            confidence="high",
        ),
        model="claude-opus-5-5",
        tool_calls=[("search_error_logs", False)],
        usage=Usage(requests=2, input_tokens=300, output_tokens=120),
    )


class FakeAnalyzer:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = 0

    async def analyze(self, group, alerts):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class FakeDiscord:
    def __init__(self, fail: bool = False):
        self.embeds: list[dict] = []
        self.fail = fail

    async def send(self, embed):
        if self.fail:
            raise DiscordError("HTTP 403")
        self.embeds.append(embed)
        return str(1000 + len(self.embeds))


def handle(handler, kind):
    asyncio.run(handler.handle(Job(kind, GROUP, GROUP.alerts)))


def test_analysis_is_reported_and_recorded():
    discord = FakeDiscord()
    handler = AgentHandler(FakeAnalyzer(result()), discord, grafana_url="http://grafana")
    handle(handler, "analyze")

    assert len(discord.embeds) == 1
    assert discord.embeds[0]["title"].startswith("🔴")
    record = handler.records[-1]
    assert record.message_id == "1001"
    assert (record.kind, record.action, record.rollback_tag) == ("analysis", "rollback", "prod-56")
    assert record.fingerprints == ["fp1"]


@pytest.mark.parametrize(
    "error, reason",
    [
        (AnalysisFailed("분석 시간 제한(180초)을 넘겼습니다"), "시간 제한"),
        (RuntimeError("bug"), "내부 오류 (RuntimeError)"),
    ],
)
def test_failed_analysis_is_still_reported(error, reason):
    discord = FakeDiscord()
    handler = AgentHandler(FakeAnalyzer(error), discord)
    handle(handler, "analyze")
    assert "자동 분석 실패" in discord.embeds[0]["description"]
    assert reason in discord.embeds[0]["description"]
    assert handler.records[-1].kind == "failure"


@pytest.mark.parametrize("kind, mark", [("resolved", "✅"), ("busy", "⏳")])
def test_resolved_and_busy_are_reported_without_analysis(kind, mark):
    analyzer = FakeAnalyzer(result())
    discord = FakeDiscord()
    handler = AgentHandler(analyzer, discord)
    handle(handler, kind)
    assert analyzer.calls == 0
    assert discord.embeds[0]["title"].startswith(mark)
    assert handler.records[-1].kind == kind


def test_discord_failure_is_logged_not_raised(caplog):
    handler = AgentHandler(FakeAnalyzer(result()), FakeDiscord(fail=True))
    with caplog.at_level(logging.INFO, logger="snip_ops_agent"):
        handle(handler, "analyze")
    assert "analysis done" in caplog.text  # 분석 결과는 로그에 남는다
    assert "discord report failed" in caplog.text
    assert len(handler.records) == 0


def test_usage_is_logged(caplog):
    handler = AgentHandler(FakeAnalyzer(result()), FakeDiscord())
    with caplog.at_level(logging.INFO, logger="snip_ops_agent"):
        handle(handler, "analyze")
    assert '"input_tokens": 300' in caplog.text


def test_records_keep_only_recent_reports():
    handler = AgentHandler(FakeAnalyzer(result()), FakeDiscord())
    for _ in range(REPORT_HISTORY + 5):
        handle(handler, "resolved")
    assert len(handler.records) == REPORT_HISTORY
