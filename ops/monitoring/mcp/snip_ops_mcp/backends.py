"""MCP 도구가 조회하는 대상(Docker 또는 Kubernetes · Loki · Prometheus · 배포 이력 파일).

모두 읽기 전용이다. 실패는 BackendError 로 올리고, 도구 쪽에서 MCP 실패 결과로 바꾼다.
"""

import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2

# 조회 대상 컨테이너. 공용 서버이므로 이 밖의 컨테이너는 조회하지 않는다.
TARGET_CONTAINERS = ("snip-api", "snip-db")
# 조회할 수 있는 namespace. 경보 라벨이 무엇이든 이 밖은 조회하지 않는다 (snip-dev 포함).
PROD_NAMESPACE = "snip-prod"
NAMESPACES = (PROD_NAMESPACE, "snip-chaos")
# CloudNativePG(ops/k8s/app/base/db.yaml)의 현재 primary Pod
PG_PRIMARY_SELECTOR = "cnpg.io/cluster=snip-pg,cnpg.io/instanceRole=primary"


class BackendError(Exception):
    """조회 대상에 접근하지 못했을 때. 메시지는 그대로 AI 에게 전달된다."""


async def _get_json(client: httpx2.AsyncClient, what: str, url: str, **params: Any) -> Any:
    try:
        res = await client.get(url, params=params or None)
    except httpx2.HTTPError as exc:
        raise BackendError(f"{what} 에 연결하지 못했습니다: {type(exc).__name__}") from exc
    if res.status_code >= 400:
        raise BackendError(f"{what} 가 {res.status_code} 를 응답했습니다: {res.text[:200]}")
    return res.json()


class Docker:
    """docker-socket-proxy 를 거쳐 컨테이너 정보만 읽는다 (쓰기 API 는 프록시가 막는다)."""

    def __init__(self, client: httpx2.AsyncClient, base_url: str):
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def inspect(self, name: str, namespace: str = PROD_NAMESPACE) -> dict[str, Any] | None:
        if name not in TARGET_CONTAINERS:
            raise BackendError(f"조회할 수 없는 컨테이너입니다: {name}")
        if namespace != PROD_NAMESPACE:
            raise BackendError(f"Docker 백엔드는 {PROD_NAMESPACE} 만 조회합니다: {namespace}")
        try:
            res = await self.client.get(f"{self.base_url}/containers/{name}/json")
        except httpx2.HTTPError as exc:
            raise BackendError(f"Docker 에 연결하지 못했습니다: {type(exc).__name__}") from exc
        if res.status_code == 404:
            return None
        if res.status_code >= 400:
            raise BackendError(f"Docker 가 {res.status_code} 를 응답했습니다: {res.text[:200]}")
        return res.json()


class Kubernetes:
    """쿠버네티스 API 에서 snip-api · snip-db Pod 를 읽어 Docker inspect 와 같은 모양으로 돌려준다.

    도구(server.py)는 Docker 와 Kubernetes 를 구분하지 않는다. namespace 는 호출마다 받고
    NAMESPACES 밖은 거부한다. ServiceAccount 권한은 각 namespace 의 pods get/list 뿐이다
    (ops/k8s/ops-access).
    snip-api 는 Deployment 의 Pod 중 Ready 인 것(없으면 가장 최근 것).
    snip-db 는 CloudNativePG 클러스터(snip-pg)의 현재 primary. 이전 전(StatefulSet)이면 snip-db-0.
    """

    def __init__(self, client: httpx2.AsyncClient, base_url: str, token: str):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    async def _get(self, namespace: str, path: str, **params: Any) -> dict[str, Any] | None:
        url = f"{self.base_url}/api/v1/namespaces/{namespace}/{path}"
        try:
            res = await self.client.get(url, params=params or None, headers=self.headers)
        except httpx2.HTTPError as exc:
            raise BackendError(f"Kubernetes API 에 연결하지 못했습니다: {type(exc).__name__}") from exc
        if res.status_code == 404:
            return None
        if res.status_code >= 400:
            raise BackendError(f"Kubernetes API 가 {res.status_code} 를 응답했습니다: {res.text[:200]}")
        return res.json()

    async def _pod(self, name: str, namespace: str) -> dict[str, Any] | None:
        if name == "snip-db":
            # failover 하면 primary Pod 가 바뀐다. 오퍼레이터가 붙이는 역할 라벨로 찾는다.
            body = await self._get(namespace, "pods", labelSelector=PG_PRIMARY_SELECTOR)
            primary = [
                p
                for p in (body or {}).get("items", [])
                if not p["metadata"].get("deletionTimestamp")
            ]
            if primary:
                return primary[0]
            return await self._get(namespace, "pods/snip-db-0")
        body = await self._get(namespace, "pods", labelSelector=f"app.kubernetes.io/name={name}")
        pods = [p for p in (body or {}).get("items", []) if not p["metadata"].get("deletionTimestamp")]
        if not pods:
            return None

        def ready(p: dict[str, Any]) -> bool:
            return any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in p.get("status", {}).get("conditions", [])
            )

        pods.sort(key=lambda p: (ready(p), p["metadata"].get("creationTimestamp", "")), reverse=True)
        return pods[0]

    async def inspect(self, name: str, namespace: str = PROD_NAMESPACE) -> dict[str, Any] | None:
        if name not in TARGET_CONTAINERS:
            raise BackendError(f"조회할 수 없는 컨테이너입니다: {name}")
        if namespace not in NAMESPACES:
            raise BackendError(f"조회할 수 없는 namespace 입니다: {namespace}")
        pod = await self._pod(name, namespace)
        if pod is None:
            return None
        spec = next((c for c in pod["spec"]["containers"] if c["name"] == name), pod["spec"]["containers"][0])
        cs = next(
            (c for c in pod.get("status", {}).get("containerStatuses", []) if c["name"] == spec["name"]),
            {},
        )
        state = cs.get("state", {})
        last = cs.get("lastState", {}).get("terminated") or {}
        if "running" in state:
            status, started = "running", state["running"].get("startedAt")
        elif "terminated" in state:
            status, started = "exited", state["terminated"].get("startedAt")
            last = state["terminated"]
        else:
            # waiting: CrashLoopBackOff 이면 재시작 반복, 그 밖(ContainerCreating 등)은 생성 중
            reason = state.get("waiting", {}).get("reason", "")
            status, started = ("restarting" if reason == "CrashLoopBackOff" else "created"), None
        return {
            "Name": f"/{name}",
            "RestartCount": cs.get("restartCount", 0),
            "State": {
                "Status": status,
                "Health": {"Status": "healthy" if cs.get("ready") else "unhealthy"},
                "StartedAt": started,
                "ExitCode": last.get("exitCode"),
                "OOMKilled": last.get("reason") == "OOMKilled",
            },
            "Config": {"Image": spec.get("image", "")},
            "Pod": pod["metadata"]["name"],
        }


class Loki:
    def __init__(self, client: httpx2.AsyncClient, base_url: str):
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def query_range(
        self, query: str, minutes: int, limit: int
    ) -> list[tuple[int, str, dict[str, str]]]:
        """(나노초 시각, 로그 한 줄, 스트림 라벨) 목록. 최신순."""
        end = time.time_ns()
        start = end - minutes * 60 * 1_000_000_000
        body = await _get_json(
            self.client,
            "Loki",
            f"{self.base_url}/loki/api/v1/query_range",
            query=query,
            start=str(start),
            end=str(end),
            limit=str(limit),
            direction="backward",
        )
        rows = [
            (int(ts), line, stream.get("stream", {}))
            for stream in body.get("data", {}).get("result", [])
            for ts, line in stream.get("values", [])
        ]
        rows.sort(key=lambda r: r[0], reverse=True)
        return rows[:limit]


class Prometheus:
    def __init__(self, client: httpx2.AsyncClient, base_url: str):
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def query_range(
        self, expr: str, minutes: int, step_seconds: int, end: float | None = None
    ) -> list[tuple[dict[str, str], list[tuple[float, float]]]]:
        """(라벨, 시간순 (시각, 값) 목록). 시각은 epoch 초. NaN 은 빼지 않고 그대로 둔다."""
        if end is None:
            end = time.time()
        body = await _get_json(
            self.client,
            "Prometheus",
            f"{self.base_url}/api/v1/query_range",
            query=expr,
            start=str(end - minutes * 60),
            end=str(end),
            step=str(step_seconds),
        )
        if body.get("status") != "success":
            raise BackendError(f"Prometheus 질의 실패: {body.get('error', body)}")
        return [
            (
                series.get("metric", {}),
                [(float(ts), float(v)) for ts, v in series.get("values", [])],
            )
            for series in body["data"]["result"]
        ]


def summarize(
    points: list[tuple[float, float]], stale_before: float | None = None
) -> dict[str, Any]:
    """시계열을 AI 가 읽기 쉬운 요약값으로 줄인다. NaN(요청 없음 등)은 계산에서 뺀다.

    마지막 점이 stale_before(epoch 초)보다 이전이면 끊긴 시리즈(ended)로 보고 current 를 비운다.
    Pod 재시작으로 이전 Pod 의 시리즈가 사라져도 range 질의에는 과거 점이 남기 때문이다.
    """
    finite = [(ts, v) for ts, v in points if not math.isnan(v) and not math.isinf(v)]
    if not finite:
        return {
            "current": None,
            "last_at": None,
            "ended": True,
            "min": None,
            "max": None,
            "avg": None,
        }
    values = [v for _, v in finite]
    last_ts = finite[-1][0]
    ended = stale_before is not None and last_ts < stale_before
    return {
        "current": None if ended else _round(values[-1]),
        "last_at": datetime.fromtimestamp(last_ts, UTC).isoformat(timespec="seconds"),
        "ended": ended,
        "min": _round(min(values)),
        "max": _round(max(values)),
        "avg": _round(sum(values) / len(values)),
    }


def _round(v: float) -> float:
    return float(f"{v:.4g}")


class DeployHistory:
    """배포 이력 jsonl (읽기 전용 마운트). 운영은 deployctl.sh, 실험 환경은 ops/chaos 가 쓴다."""

    def __init__(self, path: Path):
        self.path = path

    def tail(self, limit: int) -> list[dict[str, Any]] | None:
        """최신순 최대 limit 건. 파일이 없으면 None."""
        if not self.path.is_file():
            return None
        entries = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # 손상된 줄은 건너뛴다
        return list(reversed(entries[-limit:]))
