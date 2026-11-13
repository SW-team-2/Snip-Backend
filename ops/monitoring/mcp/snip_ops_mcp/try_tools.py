"""서버에서 MCP 도구를 직접 호출해 보는 점검용 명령.

    docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools                    # 도구 목록
    docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_pod_status
    docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools search_error_logs '{"minutes": 30}'

컨테이너 안의 토큰 파일로 자기 자신(localhost:8000)에 접속한다. AI 를 거치지 않는다.
"""

import asyncio
import json
import os
import sys

from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from snip_ops_mcp.app import load_token


async def run(url: str, token: str, tool: str | None, args: dict) -> str:
    headers = {"Authorization": f"Bearer {token}"}
    transport = streamable_http_client(url, http_client=create_mcp_http_client(headers=headers))
    async with Client(transport) as client:
        if tool is None:
            tools = (await client.list_tools()).tools
            return "\n".join(f"{t.name}: {(t.description or '').splitlines()[0]}" for t in tools)
        result = await client.call_tool(tool, args)
        text = result.content[0].text if result.content else ""
        if result.is_error:
            return f"[실패] {text}"
        try:
            return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            return text


def main() -> None:
    tool = sys.argv[1] if len(sys.argv) > 1 else None
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    token = load_token(os.environ.get("MCP_TOKEN_FILE", "/run/secrets/ops_mcp_token"))
    url = f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/mcp"
    print(asyncio.run(run(url, token, tool, args)))


if __name__ == "__main__":
    main()
