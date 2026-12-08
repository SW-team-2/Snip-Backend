"""장애 분석용 MCP 도구 4종. 모두 읽기 전용이고 대상은 snip-api / snip-db 두 가지다.

조회할 환경은 namespace 인자(snip-prod 운영, snip-chaos 장애 실험)로 고르며 그 밖은 거부한다.
ops-agent 는 경보의 namespace 라벨을 이 인자에 넣는다 (AI 가 고르지 않는다).

결과는 AI 의 입력 토큰이 되므로 원시 데이터 대신 요약해서 돌려준다.
"""

import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, get_args

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from snip_ops_mcp.backends import (
    NAMESPACES,
    PROD_NAMESPACE,
    TARGET_CONTAINERS,
    BackendError,
    DeployHistory,
    Docker,
    Kubernetes,
    Loki,
    Prometheus,
    summarize,
)

INSTRUCTIONS = """\
Snip(단축 URL 서비스, FastAPI + PostgreSQL, 쿠버네티스)의 장애 분석용 도구. 모두 읽기 전용이다.
조회 대상은 snip-api(API Pod), snip-db(PostgreSQL Pod) 두 가지다.
모든 도구는 namespace 로 환경을 고른다: snip-prod(운영), snip-chaos(장애 실험 환경).
경보의 namespace 와 같은 환경을 조회해야 한다. 다른 환경의 결과는 근거로 쓰지 않는다.
시각은 모두 UTC. 앱 로그의 route 는 라우트 템플릿(예: /{code} 는 단축 코드 리다이렉트)이다.
배포 이미지 태그는 운영 prod-<Jenkins 빌드 번호>, 실험 환경 dev-<빌드 번호>(main 빌드) 형식이다.
지표 시리즈의 ended=true 는 last_at 이후 끊긴 시리즈다.
그 값(에러 등)이 지금도 이어진다고 보지 않는다.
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

_J = 'job="snip-api"'
# namespace 별 Prometheus 수집 job (ops/monitoring/prometheus/prometheus.yml).
# 프리셋은 운영 job(_J)으로 적고, 조회할 때 이 값으로 바꾼다.
METRIC_JOBS = {PROD_NAMESPACE: "snip-api", "snip-chaos": "snip-chaos-api"}
# 모든 시리즈에 같은 값이라 정보가 없는 라벨. 결과에서 뺀다.
_DROP_LABELS = frozenset({"__name__", "job", "instance", "env"})
# 마지막 점이 질의 끝보다 이 step 수 넘게 앞서면 끊긴 시리즈 (살아 있으면 끝 시각에 점이 있다)
_STALE_STEPS = 2


@dataclass(frozen=True)
class MetricPreset:
    description: str
    unit: str
    queries: tuple[tuple[str, str], ...]  # (시리즈 이름, PromQL)


# AI 가 임의 PromQL 을 실행하지 못하도록 미리 정한 질의만 쓴다.
METRICS: dict[str, MetricPreset] = {
    "request_rate": MetricPreset(
        "전체 요청 수(초당)",
        "req/s",
        (("total", f"sum(rate(snip_http_requests_total{{{_J}}}[1m]))"),),
    ),
    "status_codes": MetricPreset(
        "상태 코드별 요청 수(초당)",
        "req/s",
        (("by_status", f"sum by (status) (rate(snip_http_requests_total{{{_J}}}[1m]))"),),
    ),
    "error_rate": MetricPreset(
        "5xx 응답 비율 (0~1). 요청이 없는 구간은 값 없음",
        "ratio",
        (
            (
                "5xx_ratio",
                f'(sum(rate(snip_http_requests_total{{{_J}, status=~"5.."}}[1m])) or vector(0))'
                f" / (sum(rate(snip_http_requests_total{{{_J}}}[1m])) > 0)",
            ),
        ),
    ),
    "latency_p95": MetricPreset(
        "경로(route)별 p95 응답 시간",
        "seconds",
        (
            (
                "by_route",
                "histogram_quantile(0.95, sum by (le, path) "
                f"(rate(snip_http_request_duration_seconds_bucket{{{_J}}}[5m])))",
            ),
        ),
    ),
    "db_pool": MetricPreset(
        "DB 연결 사용량. in_use 가 max 에 붙어 있으면 요청이 연결을 기다리는 중",
        "connections",
        (
            ("in_use", f"snip_db_pool_connections_in_use{{{_J}}}"),
            ("max", f"snip_db_pool_connections_max{{{_J}}}"),
        ),
    ),
    "unhandled_exceptions": MetricPreset(
        "처리되지 않은 예외 수 (5분 증가량, 예외 종류별)",
        "count/5m",
        (
            (
                "by_exc_type",
                f"sum by (exc_type) (increase(snip_unhandled_exceptions_total{{{_J}}}[5m]))",
            ),
        ),
    ),
    "click_record_failures": MetricPreset(
        "클릭 저장 실패 수 (5분 증가량). 응답 코드에는 드러나지 않는 실패",
        "count/5m",
        (("failures", f"sum(increase(snip_click_record_failures_total{{{_J}}}[5m]))"),),
    ),
    "up": MetricPreset(
        "메트릭 수집 성공 여부 (1 정상, 0 수집 실패)",
        "bool",
        (("up", f"up{{{_J}}}"),),
    ),
}

Namespace = Literal["snip-prod", "snip-chaos"]
assert set(get_args(Namespace)) == set(NAMESPACES) == set(METRIC_JOBS)

LogLevel = Literal["error", "warning", "all"]
LogContainer = Literal["snip-api", "snip-db"]
_MINUTES_HELP = "최근 몇 분(1~60)"
_LEVEL_HELP = "error: 에러만, warning: 경고 이상, all: 전부"
_CONTAINER_HELP = "snip-api(앱) 또는 snip-db(PostgreSQL)"
_CONTAINS_HELP = "이 문자열이 들어간 줄만 (예: request_id, 예외 이름)"
_NAMESPACE_HELP = "조회할 환경: snip-prod(운영) 또는 snip-chaos(장애 실험). 경보와 같은 값"
_NO_HISTORY = "배포 이력 파일이 없습니다 (이력 기록 기능 도입 이전이거나 경로 설정 오류)."
_NO_CHAOS_HISTORY = (
    "snip-chaos 배포 이력이 없습니다 "
    "(ops/chaos 의 이미지 교체 명령을 쓰지 않았거나 경로 설정 오류). "
    "지금 실행 중인 이미지(current)만 근거로 쓴다."
)

MetricName = Literal[
    "request_rate",
    "status_codes",
    "error_rate",
    "latency_p95",
    "db_pool",
    "unhandled_exceptions",
    "click_record_failures",
    "up",
]


def _iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, UTC).isoformat(timespec="milliseconds")


def _logql_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _namespace_matcher(namespace: str) -> str:
    """운영은 실험 로그만 뺀다. namespace 라벨이 없는 기존 운영 로그도 그대로 잡힌다."""
    if namespace == PROD_NAMESPACE:
        return 'namespace!="snip-chaos"'
    return f'namespace="{namespace}"'


def build_logql(
    container: str, level: str, contains: str | None, namespace: str = PROD_NAMESPACE
) -> str:
    ns = _namespace_matcher(namespace)
    if container == "snip-api":
        # 앱 로그는 Alloy 가 level 라벨을 붙인다 (ops/monitoring/alloy/config.alloy)
        levels = {"error": "error|critical", "warning": "warning|error|critical"}.get(level)
        if levels:
            query = f'{{container="snip-api", {ns}, level=~"{levels}"}}'
        else:
            query = f'{{container="snip-api", {ns}}}'
    else:
        # PostgreSQL 로그는 JSON 이 아니므로 줄 내용으로 거른다
        query = f'{{container="snip-db", {ns}}}'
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


def metric_query(expr: str, namespace: str) -> str:
    return expr.replace(_J, f'job="{METRIC_JOBS[namespace]}"')


NamespaceArg = Annotated[Namespace, Field(description=_NAMESPACE_HELP)]


def build_server(
    docker: Docker | Kubernetes,
    loki: Loki,
    prometheus: Prometheus,
    history: DeployHistory,
    chaos_history: DeployHistory | None = None,
) -> MCPServer:
    server = MCPServer("snip-ops", instructions=INSTRUCTIONS)
    histories = {PROD_NAMESPACE: history, "snip-chaos": chaos_history}

    @server.tool(annotations=READ_ONLY)
    async def get_pod_status(namespace: NamespaceArg = PROD_NAMESPACE) -> dict[str, Any]:
        """snip-api, snip-db 컨테이너의 현재 상태.

        상태(running/exited/restarting), 헬스 체크 결과, 재시작 횟수, 시작 시각,
        실행 중인 이미지 태그, 마지막 종료 코드와 OOM 여부를 돌려준다.
        컨테이너가 꺼졌는지, 재시작을 반복하는지, 어떤 버전이 떠 있는지 확인할 때 쓴다.
        """
        containers = []
        for name in TARGET_CONTAINERS:
            try:
                info = await docker.inspect(name, namespace)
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
            "namespace": namespace,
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
        namespace: NamespaceArg = PROD_NAMESPACE,
    ) -> dict[str, Any]:
        """Loki 에서 최근 로그를 최신순으로 찾는다.

        snip-api 로그는 JSON 이라 level, route, status, request_id, exc_type, exc_message 와
        스택트레이스 끝부분을 필드로 돌려준다. 예외 종류·경로별 건수 요약(summary)도 함께 준다.
        같은 요청의 다른 로그는 contains 에 request_id 를 넣어 찾는다.
        """
        query = build_logql(container, level, contains, namespace)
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
            "namespace": namespace,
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
        namespace: NamespaceArg = PROD_NAMESPACE,
    ) -> dict[str, Any]:
        """배포·롤백 이력(최신순)과 지금 실행 중인 이미지. 이력은 namespace 별로 따로 있다.

        deploy 항목: 시각, image_tag, commit, build_number,
        alembic_head(그 배포 때 DB 마이그레이션 리비전).
        rollback 항목: 시각, image_tag, from_image_tag, result, by, reason.
        장애 시작 직전에 배포가 있었는지, 롤백할 수 있는 직전 태그가 무엇인지 볼 때 쓴다.
        alembic_head 가 지금과 다른 태그로는 롤백할 수 없다 (스키마는 되돌리지 않는다).
        """
        try:
            api = await docker.inspect("snip-api", namespace)
        except BackendError as exc:
            raise ToolError(str(exc)) from exc
        image = (api or {}).get("Config", {}).get("Image")
        current = {"image": image, "image_tag": _image_tag(image)} if image else None
        source = histories[namespace]
        entries = source.tail(limit) if source else None
        result: dict[str, Any] = {
            "namespace": namespace,
            "current": current,
            "entries": entries or [],
        }
        if entries is None:
            result["note"] = _NO_HISTORY if namespace == PROD_NAMESPACE else _NO_CHAOS_HISTORY
        return result

    @server.tool(annotations=READ_ONLY)
    async def get_service_metrics(
        metric: Annotated[MetricName, Field(description=_metric_help())],
        minutes: Annotated[int, Field(ge=5, le=180, description="최근 몇 분(5~180)")] = 30,
        namespace: NamespaceArg = PROD_NAMESPACE,
    ) -> dict[str, Any]:
        """Prometheus 에서 미리 정한 지표 하나를 조회해 시리즈별 요약값을 돌려준다.

        요약값: current(지금 값), last_at(마지막 점 시각), ended, min, max, avg.
        값이 없는 구간(요청 없음)은 계산에서 뺀다.
        ended=true 면 last_at 이후 값이 없는 끊긴 시리즈다 (Pod 재시작으로 이전 Pod 의 시리즈가
        사라졌거나 요청이 없음). current 는 null 이고, 지금 그 상태가 이어지는 근거가 아니다.
        장애 시작 시점·규모를 볼 때는 minutes 를 넉넉히 잡고 max 와 current 를 비교한다.
        """
        preset = METRICS[metric]
        step = max(15, minutes * 60 // 60)  # 시리즈당 최대 60개 점
        end = time.time()
        stale_before = end - _STALE_STEPS * step
        series_out = []
        for name, expr in preset.queries:
            try:
                series = await prometheus.query_range(
                    metric_query(expr, namespace), minutes, step, end
                )
            except BackendError as exc:
                raise ToolError(str(exc)) from exc
            for labels, points in series:
                labels = {k: v for k, v in labels.items() if k not in _DROP_LABELS}
                series_out.append(
                    {"series": name, "labels": labels, **summarize(points, stale_before)}
                )
        return {
            "namespace": namespace,
            "metric": metric,
            "description": preset.description,
            "unit": preset.unit,
            "minutes": minutes,
            "step_seconds": step,
            "end": datetime.fromtimestamp(end, UTC).isoformat(timespec="seconds"),
            "series": series_out,
        }

    return server


def _metric_help() -> str:
    return "조회할 지표. " + "; ".join(f"{k}: {v.description}" for k, v in METRICS.items())
