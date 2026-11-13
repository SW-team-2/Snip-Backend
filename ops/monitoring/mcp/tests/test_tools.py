import asyncio
import json

import httpx2
import pytest
from mcp import Client

from snip_ops_mcp.backends import DeployHistory, Docker, Loki, Prometheus
from snip_ops_mcp.server import build_server

NS = 1_000_000_000


class FakeUpstream:
    """Docker 프록시 · Loki · Prometheus 를 흉내 낸다. 받은 요청을 기록한다."""

    def __init__(self):
        self.requests: list[httpx2.Request] = []
        self.containers: dict[str, dict] = {}
        self.loki_result: list[dict] = []
        self.prom_results: dict[str, list[dict]] = {}
        self.fail: str | None = None

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        host = request.url.host
        if self.fail == host:
            raise httpx2.ConnectError("connection refused", request=request)
        if host == "docker":
            name = request.url.path.split("/")[2]
            if name not in self.containers:
                return httpx2.Response(404, json={"message": "No such container"})
            return httpx2.Response(200, json=self.containers[name])
        if host == "loki":
            return httpx2.Response(200, json={"data": {"result": self.loki_result}})
        if host == "prom":
            query = request.url.params["query"]
            for key, result in self.prom_results.items():
                if key in query:
                    return httpx2.Response(
                        200, json={"status": "success", "data": {"result": result}}
                    )
            return httpx2.Response(200, json={"status": "success", "data": {"result": []}})
        return httpx2.Response(500)


@pytest.fixture
def upstream():
    return FakeUpstream()


@pytest.fixture
def history_file(tmp_path):
    return tmp_path / "deploy-history.jsonl"


@pytest.fixture
def server(upstream, history_file):
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream.handler))
    return build_server(
        Docker(client, "http://docker"),
        Loki(client, "http://loki"),
        Prometheus(client, "http://prom"),
        DeployHistory(history_file),
    )


def call(server, name, args=None):
    async def run():
        async with Client(server) as c:
            return await c.call_tool(name, args or {})

    return asyncio.run(run())


def payload(result):
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def api_container(image="hjkim18/snip-backend:prod-6", **state):
    return {
        "Config": {"Image": image},
        "RestartCount": 2,
        "State": {
            "Status": "running",
            "StartedAt": "2026-11-13T01:00:00Z",
            "Health": {"Status": "healthy"},
            "ExitCode": 0,
            "OOMKilled": False,
            **state,
        },
    }


# ── get_pod_status ────────────────────────────────────────────


def test_pod_status_reports_running_and_missing(server, upstream):
    upstream.containers["snip-api"] = api_container()

    data = payload(call(server, "get_pod_status"))

    api, db = data["containers"]
    assert api == {
        "name": "snip-api",
        "state": "running",
        "health": "healthy",
        "restart_count": 2,
        "started_at": "2026-11-13T01:00:00Z",
        "image": "hjkim18/snip-backend:prod-6",
        "image_tag": "prod-6",
        "exit_code": 0,
        "oom_killed": False,
    }
    assert db == {"name": "snip-db", "state": "missing"}


def test_pod_status_only_asks_for_target_containers(server, upstream):
    call(server, "get_pod_status")

    paths = {r.url.path for r in upstream.requests}
    assert paths == {"/containers/snip-api/json", "/containers/snip-db/json"}
    assert all(r.method == "GET" for r in upstream.requests)


def test_pod_status_returns_tool_error_when_docker_is_down(server, upstream):
    upstream.fail = "docker"

    result = call(server, "get_pod_status")

    assert result.is_error
    assert "Docker 에 연결하지 못했습니다" in result.content[0].text
