"""#28 MCP 서버(snip-ops-mcp)의 도구를 Claude 도구로 바꿔 주고, Claude 의 도구 호출을 대신 실행한다.

  Claude ──tool_use──▶ 에이전트(McpToolbox.call) ──Bearer 토큰──▶ snip-ops-mcp
                                                                   └─▶ Docker · Loki · Prometheus

- Claude 에게는 ALLOWED_TOOLS 에 있는 읽기 전용 도구만 보여 준다. MCP 서버에 다른 도구가 생겨도
  여기 목록에 넣기 전에는 Claude 가 보지도, 부르지도 못한다. #30 의 rollback_deployment 는 아예
  다른 서버(snip-ops-runner)에 있고, 승인 흐름(approval.py)만 접속한다.
- 분석 1건마다 connect() 로 새로 접속하고 끝나면 닫는다. MCP 서버는 상태가 없는(stateless) 방식이다.
- 도구가 실패하면(예: Loki 다운) 실패 결과(is_error)를 Claude 에게 그대로 넘겨
  다른 도구로 우회하게 한다. MCP 서버에 접속 자체가 안 되면 McpUnavailable 을 던지고,
  분석은 실패로 처리된다.
"""

import json
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

log = logging.getLogger("snip_ops_agent.mcp")

ALLOWED_TOOLS = (
    "get_deployment_history",
    "get_pod_status",
    "get_service_metrics",
    "search_error_logs",
)
# 도구 결과는 Claude 의 입력 토큰이 된다. MCP 서버가 이미 요약하지만,
# 예상 밖으로 긴 결과에 대비한 상한.
MAX_RESULT_CHARS = 20_000


class McpUnavailable(Exception):
    """MCP 서버에 접속하지 못했거나 연결이 끊김."""


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    is_error: bool


class McpToolbox:
    def __init__(self, client: Client, allowed: Sequence[str] = ALLOWED_TOOLS):
        self._client = client
        self._allowed = set(allowed)
        self._tools: list[Any] = []
        self.instructions: str = ""

    async def load(self) -> None:
        listed = (await self._client.list_tools()).tools
        self._tools = sorted((t for t in listed if t.name in self._allowed), key=lambda t: t.name)
        hidden = sorted(t.name for t in listed if t.name not in self._allowed)
        missing = sorted(self._allowed - {t.name for t in self._tools})
        if hidden:
            log.info("MCP tools hidden from Claude: %s", hidden)
        if missing:
            log.warning("MCP server does not provide expected tools: %s", missing)
        self.instructions = self._client.instructions or ""

    @property
    def names(self) -> list[str]:
        return [t.name for t in self._tools]

    def claude_tools(self) -> list[dict[str, Any]]:
        """Messages API 의 tools 형식. 순서를 고정해 프롬프트 캐시가 깨지지 않게 한다."""
        return [
            {
                "name": t.name,
                "description": t.description or "",
                "input_schema": t.input_schema or {"type": "object", "properties": {}},
            }
            for t in self._tools
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name not in self.names:
            # 허용 목록에 없는 이름은 MCP 서버로 보내지도 않는다.
            return ToolOutcome(f"사용할 수 없는 도구입니다: {name}", is_error=True)
        try:
            result = await self._client.call_tool(name, arguments)
        except Exception as exc:
            raise McpUnavailable(f"MCP 도구 호출 중 연결 오류: {name} ({exc})") from exc
        return ToolOutcome(_truncate(_result_text(result)), is_error=bool(result.is_error))


def _result_text(result: Any) -> str:
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    if texts:
        return "\n".join(texts)
    if result.structured_content is not None:
        return json.dumps(result.structured_content, ensure_ascii=False)
    return ""


def _truncate(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return text
    cut = len(text) - MAX_RESULT_CHARS
    return f"{text[:MAX_RESULT_CHARS]}\n...[결과가 길어 뒤쪽 {cut}자를 잘랐습니다]"


@asynccontextmanager
async def connect(
    url: str, token: str, timeout: float = 30.0, allowed: Sequence[str] = ALLOWED_TOOLS
) -> AsyncIterator[McpToolbox]:
    """MCP 서버에 접속해 도구 목록을 받아 둔 McpToolbox 를 돌려준다.

    allowed 기본값은 Claude 에게 주는 읽기 전용 4종이다. 롤백 실행 서버(#30)는 에이전트가
    allowed=("rollback_deployment",) 로 따로 접속한다. 이 경로는 Claude 에게 연결되지 않는다.
    """
    http_client = create_mcp_http_client(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx2.Timeout(timeout),
    )
    stack = AsyncExitStack()
    try:
        client = await stack.enter_async_context(
            Client(streamable_http_client(url, http_client=http_client))
        )
        toolbox = McpToolbox(client, allowed)
        await toolbox.load()
    except Exception as exc:
        await stack.aclose()
        raise McpUnavailable(f"MCP 서버에 접속하지 못했습니다: {url} ({exc})") from exc
    # 접속 이후 분석 코드에서 난 예외는 McpUnavailable 로 바꾸지 않고 그대로 올려 보낸다.
    try:
        yield toolbox
    finally:
        await stack.aclose()
