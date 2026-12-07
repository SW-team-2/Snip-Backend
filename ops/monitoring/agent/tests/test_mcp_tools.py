"""MCP 연결: 허용 목록, Claude 도구 형식 변환, 실행 결과, 잘라내기, 인증 · 접속 실패.

#28 서버 대신 같은 이름의 도구를 가진 가짜 MCP 서버를 쓴다. 여기에 rollback_deployment 를 넣어
허용 목록 밖의 도구가 Claude 에게 보이지 않는지 확인한다.
"""

import asyncio
import json
import socket
import threading
import time
from typing import Annotated

import pytest
import uvicorn
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from snip_ops_agent.mcp_tools import (
    ALLOWED_TOOLS,
    MAX_RESULT_CHARS,
    McpToolbox,
    McpUnavailable,
    connect,
)

TOKEN = "t" * 40
calls: list[str] = []


def build_fake_server() -> MCPServer:
    server = MCPServer("fake-snip-ops", instructions="가짜 서버 안내문")

    @server.tool()
    async def get_pod_status() -> dict:
        """컨테이너 상태."""
        calls.append("get_pod_status")
        return {"containers": [{"name": "snip-api", "state": "running"}]}

    @server.tool()
    async def search_error_logs(
        minutes: Annotated[int, Field(ge=1, le=60, description="조회 기간(분)")] = 15,
    ) -> dict:
        """에러 로그 검색."""
        calls.append("search_error_logs")
        return {"minutes": minutes, "entries": []}

    @server.tool()
    async def get_deployment_history() -> dict:
        """배포 이력."""
        raise ToolError("배포 이력 파일을 읽지 못했습니다")

    @server.tool()
    async def get_service_metrics(metric: str) -> str:
        """지표 요약."""
        return "x" * (MAX_RESULT_CHARS + 500)

    @server.tool()
    async def rollback_deployment(image_tag: str) -> str:
        """롤백 (#30). Claude 에게 보이면 안 된다."""
        calls.append("rollback_deployment")
        return f"rolled back to {image_tag}"

    return server


def run(coro):
    return asyncio.run(coro)


async def with_toolbox(fn):
    async with Client(build_fake_server()) as client:
        toolbox = McpToolbox(client)
        await toolbox.load()
        return await fn(toolbox)


@pytest.fixture(autouse=True)
def reset_calls():
    calls.clear()


# ── 도구 목록 ────────────────────────────────────────────────────────────


def test_only_allowed_tools_are_exposed():
    async def check(toolbox):
        return toolbox.names, toolbox.claude_tools(), toolbox.instructions

    names, tools, instructions = run(with_toolbox(check))
    assert names == sorted(ALLOWED_TOOLS)
    assert "rollback_deployment" not in [t["name"] for t in tools]
    assert instructions == "가짜 서버 안내문"


def test_claude_tool_format():
    tools = run(with_toolbox(lambda tb: _async(tb.claude_tools())))
    by_name = {t["name"]: t for t in tools}
    assert set(by_name["search_error_logs"]) == {"name", "description", "input_schema"}
    assert by_name["search_error_logs"]["description"] == "에러 로그 검색."
    schema = by_name["search_error_logs"]["input_schema"]
    assert schema["type"] == "object"
    assert schema["properties"]["minutes"]["maximum"] == 60
    assert by_name["get_pod_status"]["input_schema"]["type"] == "object"


async def _async(value):
    return value


# ── 실행 ─────────────────────────────────────────────────────────────────


def test_call_returns_tool_result_text():
    outcome = run(with_toolbox(lambda tb: tb.call("get_pod_status", {})))
    assert outcome.is_error is False
    assert json.loads(outcome.text)["containers"][0]["state"] == "running"


def test_call_passes_arguments():
    outcome = run(with_toolbox(lambda tb: tb.call("search_error_logs", {"minutes": 30})))
    assert json.loads(outcome.text)["minutes"] == 30


def test_tool_failure_is_returned_as_error_result():
    outcome = run(with_toolbox(lambda tb: tb.call("get_deployment_history", {})))
    assert outcome.is_error is True
    assert "배포 이력 파일을 읽지 못했습니다" in outcome.text


def test_invalid_arguments_are_returned_as_error_result():
    outcome = run(with_toolbox(lambda tb: tb.call("search_error_logs", {"minutes": 999})))
    assert outcome.is_error is True
    assert "search_error_logs" not in calls  # 서버의 입력 검증에서 막힌다


def test_hidden_tool_is_refused_without_calling_server():
    outcome = run(with_toolbox(lambda tb: tb.call("rollback_deployment", {"image_tag": "prod-1"})))
    assert outcome.is_error is True
    assert "사용할 수 없는 도구" in outcome.text
    assert "rollback_deployment" not in calls


def test_long_result_is_truncated():
    outcome = run(with_toolbox(lambda tb: tb.call("get_service_metrics", {"metric": "up"})))
    assert outcome.text.startswith("x" * 100)
    assert len(outcome.text) < MAX_RESULT_CHARS + 100
    assert "잘랐습니다" in outcome.text


# ── HTTP 접속 (Bearer 토큰) ──────────────────────────────────────────────


class BearerAuth:
    """#28 서버처럼 Authorization 헤더가 맞지 않으면 401."""

    def __init__(self, app, token):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope.get("headers", [])).get(b"authorization", b"")
            if given != self.expected:
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def mcp_url():
    app = build_fake_server().streamable_http_app(
        stateless_http=True, json_response=True, host="127.0.0.1"
    )
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(BearerAuth(app, TOKEN), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)


def test_connect_with_token_lists_and_calls_tools(mcp_url):
    async def go():
        async with connect(mcp_url, TOKEN) as toolbox:
            return toolbox.names, await toolbox.call("get_pod_status", {})

    names, outcome = run(go())
    assert names == sorted(ALLOWED_TOOLS)
    assert outcome.is_error is False


def test_wrong_token_raises_unavailable(mcp_url):
    async def go():
        async with connect(mcp_url, "wrong" * 10):
            pass

    with pytest.raises(McpUnavailable, match="접속하지 못했습니다"):
        run(go())


def test_unreachable_server_raises_unavailable():
    async def go():
        async with connect(f"http://127.0.0.1:{_free_port()}/mcp", TOKEN, timeout=2):
            pass

    with pytest.raises(McpUnavailable):
        run(go())


def test_errors_inside_session_are_not_converted(mcp_url):
    async def go():
        async with connect(mcp_url, TOKEN):
            raise ValueError("분석 코드의 버그")

    with pytest.raises(ValueError, match="분석 코드의 버그"):
        run(go())


# ── namespace (#125) ─────────────────────────────────────────────────────

ns_seen: list[str | None] = []


def build_ns_server() -> MCPServer:
    """namespace 인자를 받는 #125 이후의 도구 하나 + 받지 않는 이전 도구 하나."""
    server = MCPServer("fake-snip-ops-ns")

    @server.tool()
    async def get_pod_status(
        namespace: Annotated[str, Field(description="조회할 환경")] = "snip-prod",
    ) -> dict:
        """컨테이너 상태."""
        ns_seen.append(namespace)
        return {"namespace": namespace}

    @server.tool()
    async def search_error_logs(minutes: int = 15) -> dict:
        """이전 버전 (namespace 없음)."""
        ns_seen.append(None)
        return {"minutes": minutes}

    return server


async def with_ns_toolbox(fn):
    async with Client(build_ns_server()) as client:
        toolbox = McpToolbox(client)
        await toolbox.load()
        return await fn(toolbox)


@pytest.fixture(autouse=True)
def reset_ns_seen():
    ns_seen.clear()


def test_namespace_is_hidden_from_claude():
    tools = run(with_ns_toolbox(lambda tb: _async(tb.claude_tools())))

    pod = next(t for t in tools if t["name"] == "get_pod_status")
    assert "namespace" not in pod["input_schema"]["properties"]
    assert "namespace" not in pod["input_schema"].get("required", [])


def test_agent_namespace_overrides_claude_input():
    outcome = run(
        with_ns_toolbox(
            lambda tb: tb.call("get_pod_status", {"namespace": "snip-prod"}, "snip-chaos")
        )
    )

    assert not outcome.is_error
    assert ns_seen == ["snip-chaos"]
    assert json.loads(outcome.text)["namespace"] == "snip-chaos"


def test_claude_namespace_is_dropped_without_agent_value():
    run(with_ns_toolbox(lambda tb: tb.call("get_pod_status", {"namespace": "snip-chaos"})))

    assert ns_seen == ["snip-prod"]  # 서버 기본값


def test_namespace_is_not_sent_to_tools_without_it():
    outcome = run(
        with_ns_toolbox(lambda tb: tb.call("search_error_logs", {"minutes": 5}, "snip-chaos"))
    )

    assert not outcome.is_error  # 이전 버전 서버도 그대로 동작
    assert ns_seen == [None]
