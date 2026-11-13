"""장애 분석용 MCP 도구 4종. 모두 읽기 전용이고 대상은 운영 snip-api / snip-db 로 고정한다.

결과는 AI 의 입력 토큰이 되므로 원시 데이터 대신 요약해서 돌려준다.
"""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from snip_ops_mcp.backends import (
    DeployHistory,
    Docker,
    Loki,
    Prometheus,
)

INSTRUCTIONS = """\
Snip 운영 환경(단축 URL 서비스, FastAPI + PostgreSQL, 단일 서버 docker compose)의 장애 분석용 도구.
대상 컨테이너는 snip-api(API), snip-db(PostgreSQL) 두 개뿐이며 모든 도구는 읽기 전용이다.
시각은 모두 UTC. 앱 로그의 route 는 라우트 템플릿(예: /{code} 는 단축 코드 리다이렉트)이다.
배포 이미지 태그는 prod-<Jenkins 빌드 번호> 형식이다.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)


def build_server(
    docker: Docker, loki: Loki, prometheus: Prometheus, history: DeployHistory
) -> MCPServer:
    server = MCPServer("snip-ops", instructions=INSTRUCTIONS)

    return server
