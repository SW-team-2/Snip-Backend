"""Claude 분석 루프. 실제 API 대신 정해진 응답을 돌려주는 가짜 Claude 와 가짜 MCP 서버를 쓴다."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from snip_ops_agent.alerts import AlertGroup
from snip_ops_agent.analysis import (
    FALLBACK_BETA,
    MODEL,
    SYSTEM_PROMPT,
    AnalysisFailed,
    Analyzer,
    target_namespace,
)
from snip_ops_agent.mcp_tools import McpToolbox, McpUnavailable

HISTORY = {"entries": [{"type": "deploy", "image_tag": "prod-57"}, {"image_tag": "prod-56"}]}


def fake_mcp_server() -> MCPServer:
    server = MCPServer("fake-snip-ops", instructions="대상은 snip-api, snip-db")

    @server.tool()
    async def get_pod_status() -> dict:
        """컨테이너 상태."""
        return {"containers": [{"name": "snip-api", "state": "running"}]}

    @server.tool()
    async def search_error_logs(minutes: int = 15) -> dict:
        """에러 로그."""
        return {"summary": {"by_exc_type": {"KeyError": 120}}}

    @server.tool()
    async def get_deployment_history() -> dict:
        """배포 이력."""
        return HISTORY

    @server.tool()
    async def get_service_metrics(metric: str) -> dict:
        """지표."""
        raise ToolError("Prometheus 에 접속하지 못했습니다")

    return server


@asynccontextmanager
async def toolbox_factory():
    async with Client(fake_mcp_server()) as client:
        toolbox = McpToolbox(client)
        await toolbox.load()
        yield toolbox


# ── 가짜 Claude ──────────────────────────────────────────────────────────


def usage(inp=100, out=50, cache_read=0, iterations=None):
    return NS(
        input_tokens=inp,
        output_tokens=out,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=0,
        iterations=iterations,
    )


def tool_use(id_, name, input_=None):
    return NS(type="tool_use", id=id_, name=name, input=input_ or {})


def thinking():
    return NS(type="thinking", thinking="", signature="sig")


def report_text(**overrides):
    report = {
        "cause": "prod-57 배포 이후 리다이렉트 경로의 KeyError",
        "evidence": ["KeyError 120건 (search_error_logs)", "prod-57 배포 (get_deployment_history)"],
        "impact": "단축 URL 리다이렉트 전체",
        "action": "rollback",
        "rollback_tag": "prod-56",
        "confidence": "high",
    }
    report |= overrides
    return NS(type="text", text=json.dumps(report, ensure_ascii=False))


def response(content, stop_reason="end_turn", **kw):
    return NS(
        content=content,
        stop_reason=stop_reason,
        stop_details=kw.get("stop_details"),
        usage=kw.get("usage", usage()),
        model=kw.get("model", MODEL),
    )


class FakeClaude:
    def __init__(self, responses, delay: float = 0):
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.delay = delay
        self.beta = NS(messages=NS(create=self._create))

    async def _create(self, **kwargs):
        # 이후에 messages 리스트가 바뀌어도 보낸 당시 내용을 남긴다.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        if self.delay:
            await asyncio.sleep(self.delay)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


GROUP = AlertGroup.model_validate(
    {
        "status": "firing",
        "groupLabels": {"alertname": "SnipHigh5xxRate"},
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


def analyze(claude, **kw):
    analyzer = Analyzer(claude, toolbox_factory, **kw)
    return asyncio.run(analyzer.analyze(GROUP, GROUP.alerts))


# ── 정상 흐름 ────────────────────────────────────────────────────────────


def test_tool_loop_and_final_report():
    claude = FakeClaude(
        [
            response(
                [
                    thinking(),
                    tool_use("t1", "search_error_logs", {"minutes": 30}),
                    tool_use("t2", "get_deployment_history"),
                ],
                "tool_use",
            ),
            response([thinking(), report_text()], usage=usage(200, 80, cache_read=150)),
        ]
    )
    result = analyze(claude)

    assert result.report.action == "rollback"
    assert result.report.rollback_tag == "prod-56"
    assert result.rejected_rollback_tag is None
    assert result.tool_calls == [("search_error_logs", False), ("get_deployment_history", False)]
    assert result.hit_tool_limit is False
    assert (result.usage.requests, result.usage.input_tokens, result.usage.output_tokens) == (
        2,
        300,
        130,
    )
    assert result.usage.cache_read_input_tokens == 150

    second = claude.requests[1]["messages"]
    assert second[1]["role"] == "assistant"
    assert [b.type for b in second[1]["content"]] == ["thinking", "tool_use", "tool_use"]
    results = second[2]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]  # 결과는 한 메시지에 모아서
    assert "KeyError" in results[0]["content"]


def test_request_parameters():
    claude = FakeClaude([response([report_text(action="observe", rollback_tag="")])])
    analyze(claude)
    req = claude.requests[0]
    assert req["model"] == "claude-sonnet-5-5"
    assert req["thinking"] == {"type": "adaptive"}
    assert req["output_config"]["effort"] == "medium"
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert req["tool_choice"] == {"type": "auto"}
    assert req["fallbacks"] == "default" and req["betas"] == [FALLBACK_BETA]
    assert req["cache_control"] == {"type": "ephemeral"}
    assert [t["name"] for t in req["tools"]] == [
        "get_deployment_history",
        "get_pod_status",
        "get_service_metrics",
        "search_error_logs",
    ]
    assert req["system"].startswith(SYSTEM_PROMPT)
    assert "대상은 snip-api, snip-db" in req["system"]  # MCP 서버 안내문
    prompt = req["messages"][0]["content"]
    assert "SnipHigh5xxRate" in prompt and "5xx 비율 5% 초과" in prompt


def test_system_and_tools_stay_identical_across_requests():
    # 프롬프트 캐시는 앞부분이 한 글자라도 바뀌면 깨진다.
    claude = FakeClaude(
        [response([tool_use("t1", "get_pod_status")], "tool_use"), response([report_text()])]
    )
    analyze(claude)
    first, second = claude.requests
    assert first["system"] == second["system"]
    assert first["tools"] == second["tools"]


def test_tool_error_is_passed_to_claude():
    claude = FakeClaude(
        [
            response([tool_use("t1", "get_service_metrics", {"metric": "error_rate"})], "tool_use"),
            response([report_text(action="observe", rollback_tag="", confidence="low")]),
        ]
    )
    result = analyze(claude)
    assert result.tool_calls == [("get_service_metrics", True)]
    tool_result = claude.requests[1]["messages"][2]["content"][0]
    assert tool_result["is_error"] is True
    assert "Prometheus" in tool_result["content"]


# ── 롤백 태그 검증 ───────────────────────────────────────────────────────


def test_rollback_tag_not_in_history_is_removed():
    claude = FakeClaude(
        [
            response([tool_use("t1", "get_deployment_history")], "tool_use"),
            response([report_text(rollback_tag="prod-12")]),  # 이력에 없는 태그
        ]
    )
    result = analyze(claude)
    assert result.report.action == "rollback"
    assert result.report.rollback_tag == ""
    assert result.rejected_rollback_tag == "prod-12"


def test_rollback_tag_without_checking_history_is_removed():
    claude = FakeClaude([response([report_text(rollback_tag="prod-56")])])
    result = analyze(claude)
    assert result.report.rollback_tag == ""
    assert result.rejected_rollback_tag == "prod-56"


# ── 도구 호출 한도 ───────────────────────────────────────────────────────


def test_tool_limit_forces_a_final_answer():
    claude = FakeClaude(
        [
            response(
                [
                    tool_use("t1", "get_pod_status"),
                    tool_use("t2", "search_error_logs"),
                    tool_use("t3", "get_deployment_history"),
                ],
                "tool_use",
            ),
            response([report_text(action="observe", rollback_tag="", confidence="low")]),
        ]
    )
    result = analyze(claude, max_tool_calls=2)

    assert result.hit_tool_limit is True
    assert [name for name, _ in result.tool_calls] == ["get_pod_status", "search_error_logs"]
    final = claude.requests[1]
    assert final["tool_choice"] == {"type": "none"}
    assert final["tools"] == claude.requests[0]["tools"]  # 캐시 유지를 위해 tools 는 그대로
    content = final["messages"][2]["content"]
    assert content[2]["is_error"] is True and "한도" in content[2]["content"]
    assert content[-1]["type"] == "text" and "한도에 도달" in content[-1]["text"]


def test_tool_call_after_limit_fails():
    claude = FakeClaude(
        [
            response([tool_use("t1", "get_pod_status")], "tool_use"),
            response([tool_use("t2", "get_pod_status")], "tool_use"),
        ]
    )
    with pytest.raises(AnalysisFailed, match="한도"):
        analyze(claude, max_tool_calls=1)


# ── 실패 ─────────────────────────────────────────────────────────────────


def test_refusal_fails_analysis():
    claude = FakeClaude(
        [response([], "refusal", stop_details=NS(type="refusal", category="cyber"))]
    )
    with pytest.raises(AnalysisFailed, match="거절"):
        analyze(claude)


def test_max_tokens_fails_analysis():
    claude = FakeClaude([response([thinking()], "max_tokens")])
    with pytest.raises(AnalysisFailed, match="max_tokens"):
        analyze(claude)


def test_invalid_report_fails_analysis():
    claude = FakeClaude([response([NS(type="text", text='{"cause": "x"}')])])
    with pytest.raises(AnalysisFailed, match="형식"):
        analyze(claude)


def test_timeout_fails_analysis():
    claude = FakeClaude([response([report_text()])], delay=1)
    with pytest.raises(AnalysisFailed, match="시간 제한"):
        analyze(claude, timeout_seconds=0.05)


def test_api_error_fails_analysis():
    error = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.test"))
    with pytest.raises(AnalysisFailed, match="Claude API"):
        analyze(FakeClaude([error]))


def test_mcp_unavailable_fails_analysis():
    @asynccontextmanager
    async def broken():
        raise McpUnavailable("MCP 서버에 접속하지 못했습니다")
        yield  # pragma: no cover

    analyzer = Analyzer(FakeClaude([]), broken)
    with pytest.raises(AnalysisFailed, match="MCP"):
        asyncio.run(analyzer.analyze(GROUP, GROUP.alerts))


# ── 다른 모델로 넘어간 경우(fallback) ────────────────────────────────────


def test_fallback_is_detected_and_echo_drops_blocks_before_it():
    fallback = NS(type="fallback")
    first = response(
        [thinking(), fallback, thinking(), tool_use("t1", "get_pod_status")],
        "tool_use",
        usage=usage(iterations=[NS(type="message"), NS(type="fallback_message")]),
        model="claude-opus-4-8",
    )
    claude = FakeClaude([first, response([report_text(action="none", rollback_tag="")])])
    result = analyze(claude)
    assert result.fallback_used is True
    echoed = claude.requests[1]["messages"][1]["content"]
    assert [b.type for b in echoed] == ["fallback", "thinking", "tool_use"]


# ── namespace (#125) ─────────────────────────────────────────────────────


def alert(name="SnipChaosApiDown", **labels):
    return {
        "status": "firing",
        "labels": {"alertname": name, **labels},
        "annotations": {},
        "startsAt": "2026-12-07T07:00:00Z",
        "fingerprint": name + str(sorted(labels.items())),
    }


def group_of(*alerts):
    return AlertGroup.model_validate(
        {"status": "firing", "groupLabels": {"alertname": "x"}, "alerts": list(alerts)}
    )


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ([{}], ("snip-prod", False)),
        ([{"namespace": "snip-prod"}], ("snip-prod", False)),
        ([{"namespace": "snip-chaos"}, {"namespace": "snip-chaos"}], ("snip-chaos", False)),
        ([{"namespace": "snip-chaos"}, {}], ("snip-prod", True)),
        ([{"namespace": "snip-dev"}], ("snip-dev", False)),  # MCP 가 거부 → 확인 못 함으로 보고
    ],
)
def test_target_namespace(labels, expected):
    g = group_of(*(alert(f"A{i}", **lb) for i, lb in enumerate(labels)))
    assert target_namespace(g.alerts) == expected


class RecordingToolbox:
    """McpToolbox 대신 호출 인자만 기록한다."""

    def __init__(self):
        self.calls: list[tuple[str, dict, str | None]] = []
        self.instructions = ""

    def claude_tools(self):
        return [{"name": "get_pod_status", "description": "", "input_schema": {"type": "object"}}]

    async def call(self, name, arguments, namespace=None):
        from snip_ops_agent.mcp_tools import ToolOutcome

        self.calls.append((name, arguments, namespace))
        return ToolOutcome("{}", is_error=False)


def analyze_group(claude, g):
    box = RecordingToolbox()

    @asynccontextmanager
    async def factory():
        yield box

    result = asyncio.run(Analyzer(claude, factory).analyze(g, g.alerts))
    return result, box


def test_chaos_alert_queries_chaos_even_if_claude_asks_for_prod():
    claude = FakeClaude(
        [
            response(
                [tool_use("t1", "get_pod_status", {"namespace": "snip-prod"})],
                stop_reason="tool_use",
            ),
            response([report_text(action="observe", rollback_tag="")]),
        ]
    )
    g = group_of(alert(namespace="snip-chaos"))

    result, box = analyze_group(claude, g)

    assert box.calls == [("get_pod_status", {"namespace": "snip-prod"}, "snip-chaos")]
    assert result.namespace == "snip-chaos" and result.mixed_namespaces is False
    prompt = claude.requests[0]["messages"][0]["content"]
    assert '"target_namespace": "snip-chaos"' in prompt
    assert "도구는 snip-chaos 환경을 조회합니다." in prompt


def test_prod_alert_without_label_queries_prod():
    claude = FakeClaude([response([report_text(action="none", rollback_tag="")])])

    result, _ = analyze_group(claude, group_of(alert("SnipHigh5xxRate")))

    assert result.namespace == "snip-prod"
    assert '"target_namespace": "snip-prod"' in claude.requests[0]["messages"][0]["content"]


def test_mixed_namespaces_query_prod_and_say_so():
    claude = FakeClaude([response([report_text(action="none", rollback_tag="")])])

    result, _ = analyze_group(claude, group_of(alert("A", namespace="snip-chaos"), alert("B")))

    assert (result.namespace, result.mixed_namespaces) == ("snip-prod", True)
    assert "운영 기준으로 조회합니다" in claude.requests[0]["messages"][0]["content"]


def test_system_prompt_keeps_investigating_chaos_alerts():
    assert "그것으로 원인 조사를 대신하지 않는다" in SYSTEM_PROMPT
    assert "target_namespace" in SYSTEM_PROMPT
