"""Discord Embed 내용과 길이 제한."""

import pytest

from snip_ops_agent import reports
from snip_ops_agent.alerts import AlertGroup, Job
from snip_ops_agent.analysis import AnalysisResult, Report, Usage


def group(n=1, status="firing") -> AlertGroup:
    return AlertGroup.model_validate(
        {
            "status": status,
            "alerts": [
                {
                    "status": status,
                    "labels": {"alertname": "SnipHigh5xxRate", "severity": "critical"},
                    "annotations": {"summary": f"5xx 비율 5% 초과 #{i}"},
                    "startsAt": "2026-11-13T12:00:00Z",
                    "endsAt": "2026-11-13T12:20:00Z",
                    "fingerprint": f"fp{i}",
                }
                for i in range(n)
            ],
        }
    )


def job(kind="analyze", n=1, status="firing") -> Job:
    g = group(n, status)
    return Job(kind, g, g.alerts)


def result(**report_overrides) -> AnalysisResult:
    report = {
        "cause": "prod-57 배포 이후 리다이렉트 경로의 KeyError",
        "evidence": ["KeyError 120건 (/{code})", "12:00 prod-57 배포"],
        "impact": "단축 URL 리다이렉트 전체",
        "action": "rollback",
        "rollback_tag": "prod-56",
        "confidence": "high",
    } | report_overrides
    return AnalysisResult(
        report=Report(**report),
        model="claude-opus-5-5",
        tool_calls=[("search_error_logs", False), ("get_service_metrics", True)],
        usage=Usage(
            requests=3, input_tokens=12000, output_tokens=900, cache_read_input_tokens=8000
        ),
    )


def fields(embed) -> dict[str, str]:
    return {f["name"]: f["value"] for f in embed["fields"]}


def size(embed) -> int:
    return reports._size(embed)


def test_analysis_embed_contents():
    embed = reports.analysis_embed(job(), result(), "http://grafana:3000/d/snip")
    f = fields(embed)
    assert embed["title"] == "🚨 SnipHigh5xxRate"
    assert embed["color"] == reports.RED
    assert "KeyError" in embed["description"]
    assert "• KeyError 120건 (/{code})" in f["근거"]
    assert f["영향 범위"] == "단축 URL 리다이렉트 전체"
    assert "롤백 권장 → `prod-56`" in f["권장 조치"]
    assert "사람이 결정" in f["권장 조치"]
    assert f["신뢰도"] == "높음"
    assert "5xx 비율 5% 초과" in f["알림"]
    assert "(시작 2026-11-13 21:00 KST)" in f["알림"]  # 12:00 UTC
    assert embed["url"] == f["Grafana"] == "http://grafana:3000/d/snip"
    footer = embed["footer"]["text"]
    assert "claude-opus-5-5" in footer and "도구 2회(실패 1)" in footer
    assert "입력 12,000" in footer and "캐시 8,000" in footer


def test_action_colors():
    assert (
        reports.analysis_embed(job(), result(action="observe", rollback_tag=""), None)["color"]
        == reports.ORANGE
    )
    embed = reports.analysis_embed(job(), result(action="none", rollback_tag=""), None)
    assert embed["color"] == reports.GREEN
    assert "Grafana" not in fields(embed) and "url" not in embed


def test_rejected_rollback_tag_is_explained():
    res = result(rollback_tag="")
    res.rejected_rollback_tag = "prod-12"
    value = fields(reports.analysis_embed(job(), res, None))["권장 조치"]
    assert "대상 태그 없음" in value
    assert "`prod-12`" in value and "확인되지 않아" in value


def test_limit_and_fallback_flags_in_footer():
    res = result()
    res.hit_tool_limit = True
    res.fallback_used = True
    footer = reports.analysis_embed(job(), res, None)["footer"]["text"]
    assert "도구 호출 한도 도달" in footer and "대체 모델 사용" in footer


def test_group_title_and_alert_list_are_capped():
    embed = reports.failure_embed(job(n=8), "시간 제한", None)
    assert embed["title"] == "⚠️ SnipHigh5xxRate (8건)"
    assert "외 3건" in fields(embed)["알림"]


def test_failure_resolved_busy_embeds():
    failure = reports.failure_embed(job(), "Claude API 오류", None)
    assert (
        "자동 분석 실패" in failure["description"] and "Claude API 오류" in failure["description"]
    )
    resolved = reports.resolved_embed(job("resolved", status="resolved"), None)
    assert resolved["title"].startswith("✅")
    assert "(종료 2026-11-13 21:20 KST)" in resolved["description"]
    busy = reports.busy_embed(job("busy"), None)
    assert busy["title"].startswith("⏳") and "분석하지 않았습니다" in busy["description"]


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-11-13T12:00:00Z", "2026-11-13 21:00 KST"),
        ("2026-11-13T15:30:05.123456789Z", "2026-11-14 00:30 KST"),  # 나노초 · 날짜 넘김
        ("2026-11-13T21:00:00+09:00", "2026-11-13 21:00 KST"),
        ("0001-01-01T00:00:00Z", "?"),  # firing 알림의 endsAt
        ("", "?"),
        ("not-a-time", "not-a-time"),
    ],
)
def test_kst(value, expected):
    assert reports.kst(value) == expected


def test_long_report_fits_discord_limits():
    res = result(
        cause="원" * 5000,
        evidence=["근" * 900] * 10,
        impact="영" * 3000,
    )
    embed = reports.analysis_embed(job(), res, "http://grafana")
    assert len(embed["description"]) <= reports.DESCRIPTION_MAX
    assert all(len(f["value"]) <= reports.FIELD_VALUE_MAX for f in embed["fields"])
    assert size(embed) <= reports.TOTAL_MAX
    assert embed["description"].endswith("…")
