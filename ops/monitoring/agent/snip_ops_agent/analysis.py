"""Claude 가 #28 MCP 도구로 장애 원인을 조사하고, 정해진 형식(JSON)으로 결론을 낸다.

  analyze 작업 → MCP 접속 → [Claude 호출 → 도구 실행 → 결과 전달] 반복
              → 최종 답(JSON) → AnalysisResult

- 모델 claude-sonnet-5-5, adaptive thinking, effort medium.
- 도구 호출은 최대 MAX_TOOL_CALLS 회. 한도에 닿으면 도구 없이 한 번 더 불러 지금까지 모은 정보로
  결론을 내게 한다. 전체 시간 제한(기본 3분)을 넘기면 분석 실패.
- 안전 분류기가 요청을 거절하면 서버가 다른 모델로 자동 재시도한다(fallbacks: "default", 베타).
  그래도 거절되면 분석 실패.
- 시스템 프롬프트와 도구 목록은 고정해 두고 프롬프트 캐싱을 쓴다. 매번 바뀌는 값(알림 내용,
  현재 시각)은 사용자 메시지에만 넣는다.
- 조회 환경(namespace)은 경보 라벨로 정해 모든 도구 호출에 넣는다 (#125). 라벨이 없으면 운영
  (snip-prod). 한 묶음에 서로 다른 값이 섞이면 운영으로 조회하고 결과에 표시한다.
- 롤백 권장 태그가 get_deployment_history 결과에 없으면 태그를 지운다. #30 에서 이 태그로 롤백
  버튼을 만들기 때문에, AI 가 지어낸 태그가 버튼으로 이어지지 않게 한다.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, ValidationError

from snip_ops_agent.alerts import Alert, AlertGroup
from snip_ops_agent.mcp_tools import McpToolbox, McpUnavailable

log = logging.getLogger("snip_ops_agent.analysis")

MODEL = "claude-sonnet-5-5"
EFFORT = "medium"
MAX_TOOL_CALLS = 15
MAX_TOKENS = 16_000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
HISTORY_TOOL = "get_deployment_history"
PROD_NAMESPACE = "snip-prod"
LIMIT_NOTICE = (
    "도구 호출 한도에 도달했습니다. 더 조사하지 말고 지금까지 모은 정보로 결론을 내세요. "
    "확인하지 못한 부분은 추정이라고 밝히고 신뢰도에 반영하세요."
)

SYSTEM_PROMPT = """\
당신은 Snip 운영팀의 장애 1차 분석 담당이다. Prometheus 알림을 받아, 주어진 읽기 전용 도구로
로그 · 지표 · 컨테이너 상태 · 배포 이력을 조사하고 원인을 추정한다. 결과는 팀 Discord 에 그대로
올라가고, 사람이 읽고 조치를 결정한다.

조사 원칙
- 알림 내용에서 출발해 가설을 세우고, 도구로 확인한 사실만 근거로 쓴다.
- 근거에는 도구 결과의 구체적인 값(로그 메시지, 예외 종류, 경로, 지표 수치, 시각,
  이미지 태그)을 인용한다.
- 도구로 확인하지 못한 내용은 단정하지 말고 "추정" 이라고 밝힌다. 근거가 약하면 신뢰도를 낮춘다.
- 도구가 실패하면 다른 도구로 우회한다. 같은 호출을 그대로 반복하지 않는다.
- 필요한 만큼만 조사하고, 결론에 충분한 근거가 모이면 멈춘다.
- 도구는 알림의 target_namespace 환경(snip-prod 운영, snip-chaos 장애 실험)을 조회한다.
- 장애 실험 환경(snip-chaos) 알림이면 그렇다고 밝혀도 되지만, 그것으로 원인 조사를 대신하지 않는다.
  운영 알림과 같은 기준으로 원인 · 근거 · 권장 조치를 낸다.

권장 조치(action)
- rollback: 문제가 최근 배포 직후에 시작됐고, 배포 이력과 시점이 맞으며, 직전 정상 버전이 이력에
  있을 때만 권한다. rollback_tag 에는 get_deployment_history 결과에 실제로 있는 이미지 태그를
  그대로 적는다.
- observe: 일시적이거나 원인이 불분명해 지켜볼 필요가 있을 때.
- none: 조치가 필요 없을 때(오탐, 이미 회복 등).
- rollback 이 아니면 rollback_tag 는 빈 문자열로 둔다. 당신은 조치를 실행하지 않는다.

보고 작성 (Discord 에서 한눈에 읽히도록 짧게)
- cause: 원인 추정 한 문장 (80자 안팎). 무엇이 언제부터 어디서 문제인지.
- impact: 영향 범위 한 문장 (어떤 기능 · 사용자가 영향을 받는지).
- evidence: 가장 중요한 근거 최대 4개. 각 항목은 한 줄(100자 안팎)로, 수치 · 예외 이름 · 시각 ·
  이미지 태그 같은 구체적인 값을 담고, 끝에 출처 도구 이름을 괄호로 붙인다.
  예: "prod-31 배포(05:02Z) 3분 뒤부터 5xx 시작 (get_deployment_history)"
  예: "KeyError 'expires_at' 214건, route /api/links (search_error_logs)"
  알림 내용 자체를 되풀이하거나 이상이 없다는 확인을 길게 나열하지 않는다.

모든 답변은 한국어로 쓴다. 시각은 도구가 주는 UTC 그대로 쓰되 필요하면 KST(UTC+9)를 함께 적는다.
"""

REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cause": {"type": "string", "description": "원인 추정. 한 문장."},
        "evidence": {
            "type": "array",
            "items": {"type": "string"},
            "description": "근거 최대 4개. 각 한 줄, 끝에 (출처 도구 이름).",
        },
        "impact": {
            "type": "string",
            "description": "영향 범위 한 문장 (어떤 기능 · 사용자가 영향을 받는지).",
        },
        "action": {"type": "string", "enum": ["none", "observe", "rollback"]},
        "rollback_tag": {
            "type": "string",
            "description": "action 이 rollback 일 때 되돌릴 이미지 태그. 아니면 빈 문자열.",
        },
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["cause", "evidence", "impact", "action", "rollback_tag", "confidence"],
    "additionalProperties": False,
}


class Report(BaseModel):
    cause: str
    evidence: list[str]
    impact: str
    action: Literal["none", "observe", "rollback"]
    rollback_tag: str
    confidence: Literal["low", "medium", "high"]


class AnalysisFailed(Exception):
    """분석을 끝내지 못함. 사람에게는 '자동 분석 실패' 로 보고된다."""


@dataclass
class Usage:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def add(self, usage: Any) -> None:
        self.requests += 1
        self.input_tokens += usage.input_tokens or 0
        self.output_tokens += usage.output_tokens or 0
        self.cache_read_input_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cache_creation_input_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0


@dataclass
class AnalysisResult:
    report: Report
    model: str
    tool_calls: list[tuple[str, bool]] = field(default_factory=list)  # (도구 이름, 실패 여부)
    hit_tool_limit: bool = False
    fallback_used: bool = False
    rejected_rollback_tag: str | None = None  # 배포 이력에 없어 지운 태그
    usage: Usage = field(default_factory=Usage)
    namespace: str = PROD_NAMESPACE  # 도구로 조회한 환경
    mixed_namespaces: bool = False  # 알림 묶음에 namespace 가 섞여 운영으로 조회했는지


ToolboxFactory = Callable[[], AbstractAsyncContextManager[McpToolbox]]


def target_namespace(alerts: list[Alert]) -> tuple[str, bool]:
    """(조회할 namespace, 섞였는지). 라벨이 없으면 운영이다 (handlers 의 롤백 버튼 판단과 같다)."""
    values = {a.labels.get("namespace") or PROD_NAMESPACE for a in alerts}
    if len(values) == 1:
        return values.pop(), False
    return PROD_NAMESPACE, True


class Analyzer:
    def __init__(
        self,
        client: Any,  # anthropic.AsyncAnthropic (테스트에서는 같은 모양의 가짜)
        toolbox_factory: ToolboxFactory,
        *,
        timeout_seconds: float = 180,
        max_tool_calls: int = MAX_TOOL_CALLS,
    ):
        self.client = client
        self.toolbox_factory = toolbox_factory
        self.timeout = timeout_seconds
        self.max_tool_calls = max_tool_calls

    async def analyze(self, group: AlertGroup, alerts: list[Alert]) -> AnalysisResult:
        try:
            async with asyncio.timeout(self.timeout):
                try:
                    async with self.toolbox_factory() as toolbox:
                        return await self._run(toolbox, group, alerts)
                except BaseExceptionGroup as eg:
                    # MCP 클라이언트(anyio TaskGroup) 안에서 난 예외는 묶음으로 감싸져 나온다.
                    raise _unwrap(eg) from None
        except TimeoutError as exc:
            raise AnalysisFailed(f"분석 시간 제한({self.timeout:.0f}초)을 넘겼습니다") from exc
        except McpUnavailable as exc:
            raise AnalysisFailed(str(exc)) from exc
        except anthropic.APIError as exc:
            raise AnalysisFailed(f"Claude API 오류: {exc}") from exc

    async def _run(
        self, toolbox: McpToolbox, group: AlertGroup, alerts: list[Alert]
    ) -> AnalysisResult:
        system = SYSTEM_PROMPT
        if toolbox.instructions:
            system += f"\n도구 서버 안내\n{toolbox.instructions}\n"
        tools = toolbox.claude_tools()
        namespace, mixed = target_namespace(alerts)
        if mixed:
            log.warning("alerts in one group have different namespaces; querying %s", namespace)
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": _alert_prompt(group, alerts, namespace, mixed)}
        ]
        result_usage = Usage()
        tool_calls: list[tuple[str, bool]] = []
        history_texts: list[str] = []
        hit_limit = False
        fallback_used = False

        while True:
            response = await self._create(system, tools, messages, final=hit_limit)
            result_usage.add(response.usage)
            fallback_used = fallback_used or _fell_back(response)

            if response.stop_reason == "refusal":
                category = getattr(response.stop_details, "category", None)
                raise AnalysisFailed(f"Claude 가 요청을 거절했습니다 (category={category})")
            if response.stop_reason == "max_tokens":
                raise AnalysisFailed("응답이 max_tokens 에서 잘렸습니다")

            uses = [b for b in response.content if b.type == "tool_use"]
            # 응답은 받은 그대로 덧붙인다(thinking 블록 포함). 이전 내용을 고치면 안 된다.
            messages.append({"role": "assistant", "content": _echo(response.content)})

            if response.stop_reason != "tool_use" or not uses:
                report = _parse_report(response)
                break
            if hit_limit:
                # 도구를 막은 마지막 호출에서도 도구를 부르면 더 진행하지 않는다.
                raise AnalysisFailed("도구 호출 한도 이후에도 결론을 내지 못했습니다")

            results = []
            for use in uses:
                if len(tool_calls) >= self.max_tool_calls:
                    hit_limit = True
                    results.append(
                        _tool_result(use.id, "도구 호출 한도를 넘어 실행하지 않았습니다", True)
                    )
                    continue
                outcome = await toolbox.call(use.name, dict(use.input or {}), namespace)
                tool_calls.append((use.name, outcome.is_error))
                log.info("tool call: %s error=%s", use.name, outcome.is_error)
                if use.name == HISTORY_TOOL and not outcome.is_error:
                    history_texts.append(outcome.text)
                results.append(_tool_result(use.id, outcome.text, outcome.is_error))
            if len(tool_calls) >= self.max_tool_calls:
                hit_limit = True
            content: list[dict[str, Any]] = list(results)
            if hit_limit:
                content.append({"type": "text", "text": LIMIT_NOTICE})
            messages.append({"role": "user", "content": content})

        rejected = None
        if report.action == "rollback" and report.rollback_tag:
            if not any(report.rollback_tag in text for text in history_texts):
                rejected = report.rollback_tag
                report = report.model_copy(update={"rollback_tag": ""})
                log.warning("rollback tag not found in deployment history: %s", rejected)

        return AnalysisResult(
            report=report,
            model=response.model,
            tool_calls=tool_calls,
            hit_tool_limit=hit_limit,
            fallback_used=fallback_used,
            rejected_rollback_tag=rejected,
            usage=result_usage,
            namespace=namespace,
            mixed_namespaces=mixed,
        )

    async def _create(self, system: str, tools: list, messages: list, *, final: bool) -> Any:
        return await self.client.beta.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system,
            tools=tools,
            # 한도에 닿은 마지막 호출은 도구를 쓰지 못하게 한다.
            # tools 는 그대로 둬야 프롬프트 캐시가 유지된다.
            tool_choice={"type": "none"} if final else {"type": "auto"},
            messages=messages,
            thinking={"type": "adaptive"},
            output_config={
                "effort": EFFORT,
                "format": {"type": "json_schema", "schema": REPORT_SCHEMA},
            },
            cache_control={"type": "ephemeral"},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )


def _alert_prompt(
    group: AlertGroup, alerts: list[Alert], namespace: str = PROD_NAMESPACE, mixed: bool = False
) -> str:
    payload = {
        "now_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "target_namespace": namespace,
        "group_labels": group.group_labels,
        "alerts": [
            {
                "name": a.name,
                "labels": a.labels,
                "annotations": a.annotations,
                "starts_at": a.starts_at,
            }
            for a in alerts
        ],
    }
    return (
        f"다음 Prometheus 알림의 원인을 조사해 주세요. {_scope(namespace, mixed)}\n\n"
        f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    )


def _scope(namespace: str, mixed: bool) -> str:
    text = f"도구는 {namespace} 환경을 조회합니다."
    if mixed:
        text += " 알림의 namespace 가 서로 달라 운영 기준으로 조회합니다."
    return text


def _unwrap(eg: BaseExceptionGroup) -> BaseException:
    """묶음 예외에서 실제 원인을 꺼낸다. 원인이 하나면 그것을, 여럿이면 분석 실패로."""
    leaves: list[BaseException] = []

    def walk(exc: BaseException) -> None:
        if isinstance(exc, BaseExceptionGroup):
            for inner in exc.exceptions:
                walk(inner)
        else:
            leaves.append(exc)

    walk(eg)
    if len(leaves) == 1:
        return leaves[0]
    return AnalysisFailed("; ".join(f"{type(e).__name__}: {e}" for e in leaves))


def _tool_result(tool_use_id: str, text: str, is_error: bool) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": text}
    if is_error:
        block["is_error"] = True
    return block


def _echo(content: list[Any]) -> list[Any]:
    """다음 요청에 넣을 assistant 내용.

    다른 모델로 넘어간(fallback) 응답이면, 마지막 fallback 블록 앞의 thinking · tool_use 블록은
    빼고 보내야 한다(fallback 블록 자체는 위치 그대로 둔다). 그 밖에는 받은 그대로 보낸다.
    """
    last = max((i for i, b in enumerate(content) if b.type == "fallback"), default=-1)
    if last < 0:
        return list(content)
    drop = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(content) if i >= last or b.type not in drop]


def _fell_back(response: Any) -> bool:
    if any(b.type == "fallback" for b in response.content):
        return True
    iterations = getattr(response.usage, "iterations", None) or []
    return any(getattr(it, "type", None) == "fallback_message" for it in iterations)


def _parse_report(response: Any) -> Report:
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise AnalysisFailed("Claude 응답에 결론(text)이 없습니다")
    try:
        return Report.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise AnalysisFailed(f"결론 형식이 올바르지 않습니다: {exc}") from exc
