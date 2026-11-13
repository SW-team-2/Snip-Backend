"""장애 분석용 MCP 도구 4종. 모두 읽기 전용이고 대상은 운영 snip-api / snip-db 로 고정한다.

결과는 AI 의 입력 토큰이 되므로 원시 데이터 대신 요약해서 돌려준다.
"""

from datetime import UTC, datetime
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from snip_ops_mcp.backends import (
    TARGET_CONTAINERS,
    BackendError,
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


def _image_tag(image: str) -> str:
    name = image.rsplit("/", 1)[-1]
    return name.split(":", 1)[1] if ":" in name else "unknown"


def build_server(
    docker: Docker, loki: Loki, prometheus: Prometheus, history: DeployHistory
) -> MCPServer:
    server = MCPServer("snip-ops", instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    async def get_pod_status() -> dict[str, Any]:
        """snip-api, snip-db 컨테이너의 현재 상태.

        상태(running/exited/restarting), 헬스 체크 결과, 재시작 횟수, 시작 시각,
        실행 중인 이미지 태그, 마지막 종료 코드와 OOM 여부를 돌려준다.
        컨테이너가 꺼졌는지, 재시작을 반복하는지, 어떤 버전이 떠 있는지 확인할 때 쓴다.
        """
        containers = []
        for name in TARGET_CONTAINERS:
            try:
                info = await docker.inspect(name)
            except BackendError as exc:
                raise ToolError(str(exc)) from exc
            if info is None:
                containers.append({"name": name, "state": "missing"})
                continue
            state = info.get("State", {})
            image = info.get("Config", {}).get("Image", "")
            containers.append(
                {
                    "name": name,
                    "state": state.get("Status"),
                    "health": (state.get("Health") or {}).get("Status", "none"),
                    "restart_count": info.get("RestartCount", 0),
                    "started_at": state.get("StartedAt"),
                    "image": image,
                    "image_tag": _image_tag(image),
                    "exit_code": state.get("ExitCode"),
                    "oom_killed": state.get("OOMKilled", False),
                }
            )
        return {
            "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "containers": containers,
        }

    return server
