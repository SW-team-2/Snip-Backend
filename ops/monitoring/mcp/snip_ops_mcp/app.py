"""Streamable HTTP 로 MCP 서버를 띄운다. 모든 요청에 Bearer 토큰이 필요하다.

환경변수
  MCP_TOKEN_FILE   토큰 파일 경로 (기본 /run/secrets/ops_mcp_token). 32자 이상
  CONTAINER_BACKEND  컨테이너 상태를 읽을 곳: docker(기본) 또는 k8s
  DOCKER_URL       docker-socket-proxy 주소 (기본 http://snip-docker-proxy:2375)
  K8S_API_URL      CONTAINER_BACKEND=k8s 일 때 API 서버 (예: https://163.239.77.77:6443)
  K8S_TOKEN_FILE   ServiceAccount 토큰 (기본 /run/secrets/k8s_ops_mcp_token)
  K8S_CA_FILE      API 서버 CA 인증서 (기본 /run/secrets/k8s_ca.crt)
  LOKI_URL         (기본 http://snip-loki:3100)
  PROMETHEUS_URL   (기본 http://snip-prometheus:9090)
  HISTORY_FILE     운영 배포 이력 파일 (기본 /data/deploy-history.jsonl)
  CHAOS_HISTORY_FILE  장애 실험(snip-chaos) 배포 이력 파일 (기본 /data/chaos-deploy-history.jsonl)

조회할 namespace(snip-prod, snip-chaos)는 코드에 고정한다 (backends.NAMESPACES).
"""

import hmac
import json
import logging
import os
import ssl
import sys
from pathlib import Path

import httpx2
import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from snip_ops_mcp.backends import DeployHistory, Docker, Kubernetes, Loki, Prometheus
from snip_ops_mcp.server import build_server

MIN_TOKEN_LENGTH = 32

log = logging.getLogger("snip_ops_mcp")


class BearerAuthMiddleware:
    """Authorization: Bearer <토큰> 이 맞지 않으면 401. 비교는 시간 차이로 새지 않게 한다."""

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            given = dict(scope.get("headers", [])).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                body = json.dumps({"error": "unauthorized"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def load_token(path: str) -> str:
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"MCP 토큰 파일을 읽지 못했습니다: {path} ({exc})") from exc
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(f"MCP 토큰은 {MIN_TOKEN_LENGTH}자 이상이어야 합니다: {path}")
    return token


def kubernetes_from_env() -> Kubernetes:
    """CONTAINER_BACKEND=k8s 일 때 쓸 백엔드. API 서버 인증서는 클러스터 CA 로 검증한다."""
    api = os.environ.get("K8S_API_URL", "").strip()
    if not api:
        raise SystemExit("CONTAINER_BACKEND=k8s 이면 K8S_API_URL 이 필요합니다")
    ca_file = os.environ.get("K8S_CA_FILE", "/run/secrets/k8s_ca.crt")
    token_file = os.environ.get("K8S_TOKEN_FILE", "/run/secrets/k8s_ops_mcp_token")
    try:
        k8s_token = Path(token_file).read_text(encoding="utf-8").strip()
        tls = ssl.create_default_context(cafile=ca_file)
    except (OSError, ssl.SSLError) as exc:
        raise SystemExit(f"쿠버네티스 인증 파일을 읽지 못했습니다: {exc}") from exc
    client = httpx2.AsyncClient(timeout=10.0, verify=tls)
    return Kubernetes(client, api, k8s_token)


def create_app(
    token: str,
    *,
    http_client: httpx2.AsyncClient | None = None,
    containers: Docker | Kubernetes | None = None,
    docker_url: str = "http://snip-docker-proxy:2375",
    loki_url: str = "http://snip-loki:3100",
    prometheus_url: str = "http://snip-prometheus:9090",
    history_file: str = "/data/deploy-history.jsonl",
    chaos_history_file: str = "/data/chaos-deploy-history.jsonl",
) -> ASGIApp:
    client = http_client or httpx2.AsyncClient(timeout=10.0)
    server = build_server(
        containers or Docker(client, docker_url),
        Loki(client, loki_url),
        Prometheus(client, prometheus_url),
        DeployHistory(Path(history_file)),
        DeployHistory(Path(chaos_history_file)),
    )
    # stateless: 요청마다 독립적으로 처리한다 (세션 상태가 없어 재시작에 강하다).
    # host="0.0.0.0": 컨테이너 이름(snip-ops-mcp)으로 들어오는 요청을 받는다.
    #   접근 통제는 Docker 네트워크(호스트 포트 없음)와 Bearer 토큰이 맡는다.
    mcp_app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    return BearerAuthMiddleware(mcp_app, token)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    token = load_token(os.environ.get("MCP_TOKEN_FILE", "/run/secrets/ops_mcp_token"))
    backend = os.environ.get("CONTAINER_BACKEND", "docker").strip()
    if backend not in ("docker", "k8s"):
        raise SystemExit(f"CONTAINER_BACKEND 는 docker 또는 k8s 입니다: {backend}")
    app = create_app(
        token,
        containers=kubernetes_from_env() if backend == "k8s" else None,
        docker_url=os.environ.get("DOCKER_URL", "http://snip-docker-proxy:2375"),
        loki_url=os.environ.get("LOKI_URL", "http://snip-loki:3100"),
        prometheus_url=os.environ.get("PROMETHEUS_URL", "http://snip-prometheus:9090"),
        history_file=os.environ.get("HISTORY_FILE", "/data/deploy-history.jsonl"),
        chaos_history_file=os.environ.get(
            "CHAOS_HISTORY_FILE", "/data/chaos-deploy-history.jsonl"
        ),
    )
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
