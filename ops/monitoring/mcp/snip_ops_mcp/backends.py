"""MCP 도구가 조회하는 대상(Docker · Loki · Prometheus · 배포 이력 파일).

모두 읽기 전용이다. 실패는 BackendError 로 올리고, 도구 쪽에서 MCP 실패 결과로 바꾼다.
"""

import json
import math
import time
from pathlib import Path
from typing import Any

import httpx2

# 조회 대상 컨테이너. 공용 서버이므로 이 밖의 컨테이너는 조회하지 않는다.
TARGET_CONTAINERS = ("snip-api", "snip-db")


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

    async def inspect(self, name: str) -> dict[str, Any] | None:
        if name not in TARGET_CONTAINERS:
            raise BackendError(f"조회할 수 없는 컨테이너입니다: {name}")
        try:
            res = await self.client.get(f"{self.base_url}/containers/{name}/json")
        except httpx2.HTTPError as exc:
            raise BackendError(f"Docker 에 연결하지 못했습니다: {type(exc).__name__}") from exc
        if res.status_code == 404:
            return None
        if res.status_code >= 400:
            raise BackendError(f"Docker 가 {res.status_code} 를 응답했습니다: {res.text[:200]}")
        return res.json()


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
        self, expr: str, minutes: int, step_seconds: int
    ) -> list[tuple[dict[str, str], list[float]]]:
        """(라벨, 시간순 값 목록). NaN 은 빼지 않고 그대로 둔다."""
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
            (series.get("metric", {}), [float(v) for _, v in series.get("values", [])])
            for series in body["data"]["result"]
        ]


def summarize(values: list[float]) -> dict[str, float | None]:
    """시계열을 AI 가 읽기 쉬운 요약값으로 줄인다. NaN(요청 없음 등)은 계산에서 뺀다."""
    finite = [v for v in values if not math.isnan(v) and not math.isinf(v)]
    if not finite:
        return {"current": None, "min": None, "max": None, "avg": None}
    return {
        "current": _round(finite[-1]),
        "min": _round(min(finite)),
        "max": _round(max(finite)),
        "avg": _round(sum(finite) / len(finite)),
    }


def _round(v: float) -> float:
    return float(f"{v:.4g}")


class DeployHistory:
    """deployctl.sh 가 쓰는 deploy-history.jsonl (읽기 전용 마운트)."""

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
