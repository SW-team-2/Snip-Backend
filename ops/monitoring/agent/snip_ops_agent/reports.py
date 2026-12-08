"""Discord Embed 만들기. 네 종류: 분석 성공 · 분석 실패 · 해결됨 · 분석 중이라 건너뜀.

네 종류 모두 같은 틀을 쓴다 (Alertmanager 안전망 메시지도 alertmanager.yml 템플릿으로 맞춘다).
  제목      이모지 + 한국어 한 문장 (알림 규칙의 summary. 해결됨은 짧은 이름 title)
  설명      종류별 핵심 내용 (분석: 원인 · 영향)
  필드      종류별 내용 → 공통 정보(알림 이름 · 심각도, 시작 · 종료 시각 KST, Grafana 링크)

Discord 제한(제목 256, 설명 4096, 필드 이름 256 · 값 1024, 필드 25개, 푸터 2048, 전체 6000자)을
넘으면 메시지 전체가 거부되므로 미리 잘라 둔다.
"""

import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from snip_ops_agent.alerts import Alert, Job
from snip_ops_agent.analysis import PROD_NAMESPACE, AnalysisResult

TITLE_MAX = 256
DESCRIPTION_MAX = 4096
FIELD_VALUE_MAX = 1024
FOOTER_MAX = 2048
TOTAL_MAX = 6000

RED = 0xE5484D
ORANGE = 0xF5A524
GREEN = 0x2EA043
GRAY = 0x8B949E

ACTION_TEXT = {
    "rollback": ("🔁 롤백 권장", RED),
    "observe": ("👀 관찰 필요", ORANGE),
    "none": ("✅ 조치 불필요", GREEN),
}
CONFIDENCE_TEXT = {"high": "높음", "medium": "보통", "low": "낮음"}
SEVERITY_EMOJI = {"critical": "🔴", "warning": "🟠"}
MAX_EVIDENCE = 4  # 근거는 4줄까지만 보여 준다 (넘으면 "외 n개")
EVIDENCE_LINE_MAX = 200

KST = timezone(timedelta(hours=9), "KST")
_FRACTION = re.compile(r"\.(\d+)")


def kst(value: str) -> str:
    """Alertmanager 시각(UTC, RFC3339)을 '2026-11-13 21:00 KST' 로. 읽지 못하면 원문 그대로."""
    if not value or value.startswith("0001-"):  # firing 알림의 endsAt 은 0001-01-01
        return "?"
    # Alertmanager 는 소수점 아래 9자리(나노초)까지 쓰지만 파이썬은 6자리까지만 읽는다.
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6], value.replace("Z", "+00:00"))
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _headline(job: Job) -> str:
    """제목 문장: 첫 알림의 summary (규칙에 한국어 한 문장으로 적어 둔다). 없으면 알림 이름."""
    first = job.alerts[0] if job.alerts else None
    text = (first.annotations.get("summary") if first else None) or (
        first.name if first else "알림"
    )
    if len(job.alerts) > 1:
        text += f" 외 {len(job.alerts) - 1}건"
    return text


def _short_name(job: Job) -> str:
    """해결됨 제목에 쓰는 짧은 이름: 규칙의 title. 없으면 알림 이름."""
    first = job.alerts[0] if job.alerts else None
    return (first.annotations.get("title") if first else None) or (first.name if first else "알림")


def _title(job: Job, label: str) -> str:
    return clip(f"{label} {_headline(job)}", TITLE_MAX)


def _severity_emoji(job: Job) -> str:
    severities = {a.labels.get("severity") for a in job.alerts}
    if "critical" in severities:
        return SEVERITY_EMOJI["critical"]
    return SEVERITY_EMOJI["warning"] if "warning" in severities else "🔵"


def _meta_fields(job: Job, grafana_url: str | None, *, ended: bool = False) -> list[dict]:
    """모든 메시지 끝에 같은 순서로 붙는 정보: 알림 이름 · 심각도 / 시작(· 종료) / Grafana."""
    names = sorted({a.name for a in job.alerts})
    severities = sorted({a.labels["severity"] for a in job.alerts if a.labels.get("severity")})
    alert = " · ".join([", ".join(f"`{n}`" for n in names)] + severities)
    starts = sorted(a.starts_at for a in job.alerts if a.starts_at)
    out = [
        _field("알림", alert, inline=True),
        _field("시작", kst(starts[0]) if starts else "?", True),
    ]
    if ended:
        ends = sorted(a.ends_at for a in job.alerts if a.ends_at)
        out.append(_field("종료", kst(ends[-1]) if ends else "?", inline=True))
    if grafana_url:
        out.append(_field("Grafana", f"📊 [대시보드 열기]({grafana_url})", inline=True))
    if len(job.alerts) > 1:
        out.append(_field("알림 목록", _alert_lines(job.alerts)))
    return out


def _alert_lines(alerts: list[Alert]) -> str:
    lines = []
    for a in alerts[:5]:
        summary = a.annotations.get("summary") or a.annotations.get("description") or a.name
        lines.append(f"• {summary} (시작 {kst(a.starts_at)})")
    if len(alerts) > 5:
        lines.append(f"• 외 {len(alerts) - 5}건")
    return clip("\n".join(lines), FIELD_VALUE_MAX)


def _field(name: str, value: str, inline: bool = False) -> dict[str, Any]:
    return {"name": clip(name, 256), "value": clip(value or "-", FIELD_VALUE_MAX), "inline": inline}


def _finish(embed: dict[str, Any], grafana_url: str | None) -> dict[str, Any]:
    if grafana_url:
        embed["url"] = grafana_url  # 제목을 누르면 Grafana 로 이동
    embed["timestamp"] = datetime.now(UTC).isoformat()
    embed["fields"] = embed.get("fields", [])[:25]
    _fit_total(embed)
    return embed


def _size(embed: dict[str, Any]) -> int:
    n = len(embed.get("title", "")) + len(embed.get("description", ""))
    n += len(embed.get("footer", {}).get("text", ""))
    return n + sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))


def _fit_total(embed: dict[str, Any]) -> None:
    """전체 6000자를 넘으면 설명(원인)과 긴 필드부터 줄인다."""
    while _size(embed) > TOTAL_MAX:
        over = _size(embed) - TOTAL_MAX
        longest = max(embed.get("fields", []), key=lambda f: len(f["value"]), default=None)
        desc = embed.get("description", "")
        if longest is not None and len(longest["value"]) >= len(desc):
            longest["value"] = clip(longest["value"], max(len(longest["value"]) - over, 50))
        else:
            embed["description"] = clip(desc, max(len(desc) - over, 50))


# ── 네 종류 ──────────────────────────────────────────────────────────────


def _tools_text(tool_calls: list[tuple[str, bool]]) -> str:
    """조사한 도구를 호출 순서대로. 이름은 MCP 도구 이름 그대로, 연속 호출은 ×n, 실패는 ❌."""
    if not tool_calls:
        return "없음 (알림 내용만으로 판단)"
    runs: list[list] = []  # [이름, 횟수, 실패 횟수]
    for name, failed in tool_calls:
        if runs and runs[-1][0] == name:
            runs[-1][1] += 1
            runs[-1][2] += int(failed)
        else:
            runs.append([name, 1, int(failed)])
    parts = []
    for name, count, failed in runs:
        part = f"`{name}`" + (f" ×{count}" if count > 1 else "")
        if failed:
            part += " ❌" + (f"{failed}" if count > 1 else "")
        parts.append(part)
    failures = sum(int(f) for _, f in tool_calls)
    summary = f"\n({len(tool_calls)}회" + (f", 실패 {failures}" if failures else "") + ")"
    return " → ".join(parts) + summary


def analysis_embed(
    job: Job, result: AnalysisResult, grafana_url: str | None, *, precheck: str | None = None
) -> dict[str, Any]:
    """precheck: 롤백 사전 검사 결과(#30). 있으면 '권장 조치' 칸에 함께 적는다."""
    report = result.report
    action_text, color = ACTION_TEXT[report.action]
    if report.action == "rollback":
        if report.rollback_tag:
            action_text += f" → `{report.rollback_tag}`"
        else:
            action_text += " (대상 태그 없음, 사람이 직접 판단)"
    if result.rejected_rollback_tag:
        action_text += (
            f"\n⚠️ 제안된 태그 `{result.rejected_rollback_tag}` 는 배포 이력에서 확인되지 않아 "
            "제외했습니다."
        )
    if precheck:
        action_text += f"\n{precheck}"

    shown = [clip(e, EVIDENCE_LINE_MAX) for e in report.evidence[:MAX_EVIDENCE]]
    evidence = "\n".join(f"• {e}" for e in shown) or "-"
    if len(report.evidence) > MAX_EVIDENCE:
        evidence += f"\n• 외 {len(report.evidence) - MAX_EVIDENCE}개"

    usage = result.usage
    footer = [
        "AI 분석 · 조치는 사람이 결정",
        result.model,
        f"토큰 입력 {usage.input_tokens:,} · 출력 {usage.output_tokens:,}"
        f" · 캐시 {usage.cache_read_input_tokens:,}",
    ]
    if result.hit_tool_limit:
        footer.append("도구 호출 한도 도달")
    if result.fallback_used:
        footer.append("대체 모델 사용")
    if result.mixed_namespaces:
        footer.append(f"namespace 섞임 → {result.namespace} 기준 조회")
    elif result.namespace != PROD_NAMESPACE:
        footer.append(f"조회 환경 {result.namespace}")

    embed = {
        "title": _title(job, _severity_emoji(job)),
        "description": clip(f"**원인** {report.cause}\n**영향** {report.impact}", DESCRIPTION_MAX),
        "color": color,
        "fields": [
            _field("근거", evidence),
            _field("권장 조치", action_text),
            _field("조사한 도구", _tools_text(result.tool_calls)),
            _field("신뢰도", CONFIDENCE_TEXT[report.confidence], inline=True),
            *_meta_fields(job, grafana_url),
        ],
        "footer": {"text": clip(" · ".join(footer), FOOTER_MAX)},
    }
    return _finish(embed, grafana_url)


def failure_embed(job: Job, reason: str, grafana_url: str | None) -> dict[str, Any]:
    embed = {
        "title": _title(job, "⚠️"),
        "description": clip(
            f"**자동 분석 실패** — 직접 확인이 필요합니다.\n이유: {reason}",
            DESCRIPTION_MAX,
        ),
        "color": GRAY,
        "fields": _meta_fields(job, grafana_url),
        "footer": {"text": "AI 분석 실패 · 조치는 사람이 결정"},
    }
    return _finish(embed, grafana_url)


def resolved_embed(job: Job, grafana_url: str | None) -> dict[str, Any]:
    embed = {
        "title": clip(f"✅ 해결됨 · {_short_name(job)}", TITLE_MAX),
        "description": clip(f"**해결되었습니다.** 처음 알림: {_headline(job)}", DESCRIPTION_MAX),
        "color": GREEN,
        "fields": _meta_fields(job, grafana_url, ended=True),
        "footer": {"text": "알림 해결"},
    }
    return _finish(embed, grafana_url)


def busy_embed(job: Job, grafana_url: str | None) -> dict[str, Any]:
    embed = {
        "title": _title(job, "⏳"),
        "description": (
            "다른 알림을 분석하는 중이라 이 알림은 **분석하지 않았습니다**. "
            "같은 장애일 수 있으니 진행 중인 분석 결과와 함께 확인하세요."
        ),
        "color": GRAY,
        "fields": _meta_fields(job, grafana_url),
        "footer": {"text": "AI 분석 건너뜀"},
    }
    return _finish(embed, grafana_url)
