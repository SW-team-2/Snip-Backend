"""Discord Embed 만들기. 네 종류: 분석 성공 · 분석 실패 · 해결됨 · 분석 중이라 건너뜀.

Discord 제한(제목 256, 설명 4096, 필드 이름 256 · 값 1024, 필드 25개, 푸터 2048, 전체 6000자)을
넘으면 메시지 전체가 거부되므로 미리 잘라 둔다.
"""

import re
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from snip_ops_agent.alerts import Alert, Job
from snip_ops_agent.analysis import AnalysisResult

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


def _title(job: Job, label: str) -> str:
    names = sorted({a.name for a in job.alerts})
    title = f"{label} {', '.join(names)}"
    if len(job.alerts) > 1:
        title += f" ({len(job.alerts)}건)"
    return clip(title, TITLE_MAX)


def _alert_lines(alerts: list[Alert]) -> str:
    lines = []
    for a in alerts[:5]:
        summary = a.annotations.get("summary") or a.annotations.get("description") or a.name
        severity = a.labels.get("severity")
        prefix = f"[{severity}] " if severity else ""
        lines.append(f"• {prefix}{summary} (시작 {kst(a.starts_at)})")
    if len(alerts) > 5:
        lines.append(f"• 외 {len(alerts) - 5}건")
    return clip("\n".join(lines), FIELD_VALUE_MAX)


def _field(name: str, value: str, inline: bool = False) -> dict[str, Any]:
    return {"name": clip(name, 256), "value": clip(value or "-", FIELD_VALUE_MAX), "inline": inline}


def _finish(embed: dict[str, Any], grafana_url: str | None) -> dict[str, Any]:
    if grafana_url:
        embed["url"] = grafana_url  # 제목을 누르면 Grafana 로 이동
        embed.setdefault("fields", []).append(_field("Grafana", grafana_url))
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


def analysis_embed(
    job: Job, result: AnalysisResult, grafana_url: str | None, *, precheck: str | None = None
) -> dict[str, Any]:
    """precheck: 롤백 사전 검사 결과(#30). 있으면 '권장 조치' 아래 칸으로 붙인다."""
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
    action_text += "\n(AI 는 제안만 합니다. 조치는 사람이 결정합니다.)"

    evidence = "\n".join(f"• {e}" for e in report.evidence) or "-"
    failed_tools = sum(1 for _, is_error in result.tool_calls if is_error)
    usage = result.usage
    footer = [
        result.model,
        f"도구 {len(result.tool_calls)}회" + (f"(실패 {failed_tools})" if failed_tools else ""),
        f"토큰 입력 {usage.input_tokens:,} · 출력 {usage.output_tokens:,}"
        f" · 캐시 {usage.cache_read_input_tokens:,}",
    ]
    if result.hit_tool_limit:
        footer.append("도구 호출 한도 도달")
    if result.fallback_used:
        footer.append("대체 모델 사용")

    embed = {
        "title": _title(job, "🚨"),
        "description": clip(f"**원인 추정**\n{report.cause}", DESCRIPTION_MAX),
        "color": color,
        "fields": [
            _field("근거", evidence),
            _field("영향 범위", report.impact),
            _field("권장 조치", action_text),
            _field("신뢰도", CONFIDENCE_TEXT[report.confidence], inline=True),
            _field("알림", _alert_lines(job.alerts)),
        ],
        "footer": {"text": clip(" · ".join(footer), FOOTER_MAX)},
    }
    if precheck:
        embed["fields"].insert(3, _field("롤백 사전 검사", precheck))
    return _finish(embed, grafana_url)


def failure_embed(job: Job, reason: str, grafana_url: str | None) -> dict[str, Any]:
    embed = {
        "title": _title(job, "⚠️"),
        "description": clip(
            f"**자동 분석 실패** — 직접 확인이 필요합니다.\n이유: {reason}",
            DESCRIPTION_MAX,
        ),
        "color": GRAY,
        "fields": [_field("알림", _alert_lines(job.alerts))],
    }
    return _finish(embed, grafana_url)


def resolved_embed(job: Job, grafana_url: str | None) -> dict[str, Any]:
    ended = sorted({a.ends_at for a in job.alerts if a.ends_at})
    embed = {
        "title": _title(job, "✅"),
        "description": "**해결됨**" + (f" (종료 {kst(ended[-1])})" if ended else ""),
        "color": GREEN,
        "fields": [_field("알림", _alert_lines(job.alerts))],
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
        "fields": [_field("알림", _alert_lines(job.alerts))],
    }
    return _finish(embed, grafana_url)
