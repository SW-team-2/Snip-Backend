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
                    "annotations": {
                        "summary": f"운영 API 오류(5xx) 비율이 12.4%로 기준 5%를 넘었습니다 #{i}",
                        "title": "운영 API 오류 비율 상승",
                    },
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
    # 제목은 알림 이름이 아니라 심각도 이모지 + 규칙의 summary 문장
    assert embed["title"] == "🔴 운영 API 오류(5xx) 비율이 12.4%로 기준 5%를 넘었습니다 #0"
    assert embed["color"] == reports.RED
    assert embed["description"] == (
        "**원인** prod-57 배포 이후 리다이렉트 경로의 KeyError\n**영향** 단축 URL 리다이렉트 전체"
    )
    assert "• KeyError 120건 (/{code})" in f["근거"]
    assert "롤백 권장 → `prod-56`" in f["권장 조치"]
    # 도구 이름은 그대로, 호출 순서대로, 실패 표시
    assert f["조사한 도구"] == "`search_error_logs` → `get_service_metrics` ❌\n(2회, 실패 1)"
    assert f["신뢰도"] == "높음"
    # 공통 정보: 알림 이름 · 심각도 / 시작(KST) / Grafana 링크
    assert f["알림"] == "`SnipHigh5xxRate` · critical"
    assert f["시작"] == "2026-11-13 21:00 KST"  # 12:00 UTC
    assert f["Grafana"] == "📊 [대시보드 열기](http://grafana:3000/d/snip)"
    assert embed["url"] == "http://grafana:3000/d/snip"
    footer = embed["footer"]["text"]
    assert "사람이 결정" in footer and "claude-opus-5-5" in footer
    assert "입력 12,000" in footer and "캐시 8,000" in footer


def test_field_order_is_shared_by_all_kinds():
    meta = ["알림", "시작", "Grafana"]
    a = reports.analysis_embed(job(), result(), "http://g")
    assert [f["name"] for f in a["fields"]] == ["근거", "권장 조치", "조사한 도구", "신뢰도", *meta]
    for embed in (
        reports.failure_embed(job(), "x", "http://g"),
        reports.busy_embed(job("busy"), "http://g"),
    ):
        assert [f["name"] for f in embed["fields"]] == meta
    resolved = reports.resolved_embed(job("resolved", status="resolved"), "http://g")
    assert [f["name"] for f in resolved["fields"]] == ["알림", "시작", "종료", "Grafana"]


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        ([], "없음 (알림 내용만으로 판단)"),
        (
            [
                ("get_service_metrics", False),
                ("get_service_metrics", True),
                ("get_pod_status", False),
            ],
            "`get_service_metrics` ×2 ❌1 → `get_pod_status`\n(3회, 실패 1)",
        ),
    ],
)
def test_tools_text(calls, expected):
    assert reports._tools_text(calls) == expected


def test_precheck_is_part_of_recommended_action():
    embed = reports.analysis_embed(
        job(), result(), None, precheck="✅ 통과 — `prod-57` → `prod-56`"
    )
    f = fields(embed)
    assert "롤백 사전 검사" not in f
    assert f["권장 조치"].endswith("✅ 통과 — `prod-57` → `prod-56`")


def test_evidence_is_capped_to_four_lines():
    embed = reports.analysis_embed(job(), result(evidence=[f"근거 {i}" for i in range(6)]), None)
    assert fields(embed)["근거"].splitlines()[-1] == "• 외 2개"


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
    assert embed["title"].startswith("⚠️ 운영 API 오류(5xx) 비율이")
    assert embed["title"].endswith(" 외 7건")
    assert "외 3건" in fields(embed)["알림 목록"]


def test_failure_resolved_busy_embeds():
    failure = reports.failure_embed(job(), "Claude API 오류", None)
    assert (
        "자동 분석 실패" in failure["description"] and "Claude API 오류" in failure["description"]
    )
    resolved = reports.resolved_embed(job("resolved", status="resolved"), None)
    assert resolved["title"] == "✅ 해결됨 · 운영 API 오류 비율 상승"
    assert fields(resolved)["종료"] == "2026-11-13 21:20 KST"
    busy = reports.busy_embed(job("busy"), None)
    assert busy["title"].startswith("⏳") and "분석하지 않았습니다" in busy["description"]


def test_title_falls_back_to_alert_name_without_annotations():
    g = AlertGroup.model_validate(
        {
            "status": "firing",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": "SnipTestAlert"},
                    "annotations": {},
                    "startsAt": "",
                    "fingerprint": "f",
                }
            ],
        }
    )
    assert reports.busy_embed(Job("busy", g, g.alerts), None)["title"] == "⏳ SnipTestAlert"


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


# ── namespace (#125) ─────────────────────────────────────────────────────


def test_prod_footer_has_no_namespace_note():
    footer = reports.analysis_embed(job(), result(), None)["footer"]["text"]
    assert "조회 환경" not in footer and "namespace" not in footer


def test_chaos_footer_shows_namespace():
    res = result()
    res.namespace = "snip-chaos"
    footer = reports.analysis_embed(job(), res, None)["footer"]["text"]
    assert "조회 환경 snip-chaos" in footer


def test_mixed_namespace_footer():
    res = result()
    res.mixed_namespaces = True
    footer = reports.analysis_embed(job(), res, None)["footer"]["text"]
    assert "namespace 섞임 → snip-prod 기준 조회" in footer
