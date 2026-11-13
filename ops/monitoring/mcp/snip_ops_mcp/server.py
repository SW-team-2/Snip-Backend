"""장애 분석용 MCP 도구 4종. 모두 읽기 전용이고 대상은 운영 snip-api / snip-db 로 고정한다.

결과는 AI 의 입력 토큰이 되므로 원시 데이터 대신 요약해서 돌려준다.
"""

import json
from collections import Counter
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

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

# 로그 한 줄에서 AI 에게 넘길 필드와 최대 길이 (app/core/logging.py 의 JSON 형식)
_LOG_FIELDS = (
    "level",
    "logger",
    "msg",
    "request_id",
    "method",
    "path",
    "route",
    "status",
    "duration_ms",
    "exc_type",
    "exc_message",
)
_MAX_MSG = 500
_MAX_STACK_TAIL = 800

LogLevel = Literal["error", "warning", "all"]
LogContainer = Literal["snip-api", "snip-db"]
_MINUTES_HELP = "최근 몇 분(1~60)"
_LEVEL_HELP = "error: 에러만, warning: 경고 이상, all: 전부"
_CONTAINER_HELP = "snip-api(앱) 또는 snip-db(PostgreSQL)"
_CONTAINS_HELP = "이 문자열이 들어간 줄만 (예: request_id, 예외 이름)"
_NO_HISTORY = "배포 이력 파일이 없습니다 (이력 기록 기능 도입 이전이거나 경로 설정 오류)."


def _iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, UTC).isoformat(timespec="milliseconds")


def _logql_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_logql(container: str, level: str, contains: str | None) -> str:
    if container == "snip-api":
        # 앱 로그는 Alloy 가 level 라벨을 붙인다 (ops/monitoring/alloy/config.alloy)
        levels = {"error": "error|critical", "warning": "warning|error|critical"}.get(level)
        if levels:
            query = f'{{container="snip-api", level=~"{levels}"}}'
        else:
            query = '{container="snip-api"}'
    else:
        # PostgreSQL 로그는 JSON 이 아니므로 줄 내용으로 거른다
        query = '{container="snip-db"}'
        if level == "error":
            query += ' |~ "(?i)(error|fatal|panic)"'
        elif level == "warning":
            query += ' |~ "(?i)(warning|error|fatal|panic)"'
    if contains:
        query += f" |= {_logql_string(contains)}"
    return query


def compact_log(ts_ns: int, line: str) -> dict[str, Any]:
    """JSON 로그는 필요한 필드만, 그 밖의 줄은 앞부분만 남긴다."""
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return {"ts": _iso(ts_ns), "line": line[:_MAX_MSG]}
    entry: dict[str, Any] = {"ts": _iso(ts_ns)}
    for key in _LOG_FIELDS:
        if data.get(key) is not None:
            value = data[key]
            entry[key] = value[:_MAX_MSG] if isinstance(value, str) else value
    if isinstance(data.get("stacktrace"), str):
        entry["stacktrace_tail"] = data["stacktrace"][-_MAX_STACK_TAIL:]
    return entry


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

    @server.tool(annotations=READ_ONLY)
    async def search_error_logs(
        minutes: Annotated[int, Field(ge=1, le=60, description=_MINUTES_HELP)] = 15,
        level: Annotated[LogLevel, Field(description=_LEVEL_HELP)] = "error",
        container: Annotated[LogContainer, Field(description=_CONTAINER_HELP)] = "snip-api",
        contains: Annotated[str | None, Field(max_length=200, description=_CONTAINS_HELP)] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="최대 줄 수(1~200)")] = 20,
    ) -> dict[str, Any]:
        """Loki 에서 최근 로그를 최신순으로 찾는다.

        snip-api 로그는 JSON 이라 level, route, status, request_id, exc_type, exc_message 와
        스택트레이스 끝부분을 필드로 돌려준다. 예외 종류·경로별 건수 요약(summary)도 함께 준다.
        같은 요청의 다른 로그는 contains 에 request_id 를 넣어 찾는다.
        """
        query = build_logql(container, level, contains)
        try:
            rows = await loki.query_range(query, minutes, limit)
        except BackendError as exc:
            raise ToolError(str(exc)) from exc
        entries = [compact_log(ts, line) for ts, line, _ in rows]
        # 같은 예외는 스택트레이스도 같다. 예외 종류별 첫(가장 최근) 항목에만 남겨 결과를 줄인다.
        seen_exc: set[str] = set()
        for e in entries:
            if "stacktrace_tail" in e:
                if e.get("exc_type") in seen_exc:
                    del e["stacktrace_tail"]
                else:
                    seen_exc.add(e.get("exc_type"))
        summary = {
            key: dict(counter.most_common(10))
            for key, counter in (
                ("by_exc_type", Counter(e["exc_type"] for e in entries if "exc_type" in e)),
                ("by_route", Counter(e["route"] for e in entries if "route" in e)),
                ("by_status", Counter(e["status"] for e in entries if "status" in e)),
            )
            if counter
        }
        return {
            "query": query,
            "minutes": minutes,
            "count": len(entries),
            "truncated": len(entries) >= limit,
            "summary": summary,
            "entries": entries,
        }

    @server.tool(annotations=READ_ONLY)
    async def get_deployment_history(
        limit: Annotated[int, Field(ge=1, le=20, description="최근 몇 건(1~20)")] = 10,
    ) -> dict[str, Any]:
        """운영 배포·롤백 이력(최신순)과 지금 실행 중인 이미지.

        deploy 항목: 시각, image_tag, commit, build_number,
        alembic_head(그 배포 때 DB 마이그레이션 리비전).
        rollback 항목: 시각, image_tag, from_image_tag, result, by, reason.
        장애 시작 직전에 배포가 있었는지, 롤백할 수 있는 직전 태그가 무엇인지 볼 때 쓴다.
        alembic_head 가 지금과 다른 태그로는 롤백할 수 없다 (스키마는 되돌리지 않는다).
        """
        try:
            api = await docker.inspect("snip-api")
        except BackendError as exc:
            raise ToolError(str(exc)) from exc
        image = (api or {}).get("Config", {}).get("Image")
        current = {"image": image, "image_tag": _image_tag(image)} if image else None
        entries = history.tail(limit)
        result: dict[str, Any] = {"current": current, "entries": entries or []}
        if entries is None:
            result["note"] = _NO_HISTORY
        return result

    return server
