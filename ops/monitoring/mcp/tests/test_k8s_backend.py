"""Kubernetes 백엔드: Pod 를 Docker inspect 모양으로 바꾸는지, 도구가 그대로 동작하는지."""

import httpx2
import pytest

from snip_ops_mcp.backends import BackendError, DeployHistory, Kubernetes, Loki, Prometheus
from snip_ops_mcp.server import build_server
from tests.test_tools import call, payload


def pod(name, *, ready=True, state=None, last=None, restarts=0, created="2026-11-27T03:00:00Z",
        image="hjkim18/snip-backend:prod-8", container="snip-api", deleting=False):
    meta = {"name": name, "creationTimestamp": created}
    if deleting:
        meta["deletionTimestamp"] = "2026-11-27T03:10:00Z"
    return {
        "metadata": meta,
        "spec": {"containers": [{"name": container, "image": image}]},
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{
                "name": container,
                "ready": ready,
                "restartCount": restarts,
                "state": state or {"running": {"startedAt": "2026-11-27T03:00:05Z"}},
                "lastState": {"terminated": last} if last else {},
            }],
        },
    }


class FakeKube:
    def __init__(self):
        self.api_pods: list[dict] = []
        self.db_pod: dict | None = pod("snip-db-0", container="snip-db", image="postgres:16")
        self.pg_primary: list[dict] = []  # CloudNativePG 로 옮긴 뒤
        self.chaos_api_pods: list[dict] = []  # 장애 실험 환경(snip-chaos)
        self.requests: list[httpx2.Request] = []
        self.status = 200

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx2.Response(self.status, text="forbidden")
        path = request.url.path
        if path == "/api/v1/namespaces/snip-chaos/pods":
            selector = request.url.params["labelSelector"]
            if selector == "app.kubernetes.io/name=snip-api":
                return httpx2.Response(200, json={"items": self.chaos_api_pods})
            return httpx2.Response(200, json={"items": []})
        if path == "/api/v1/namespaces/snip-prod/pods/snip-db-0":
            return httpx2.Response(200, json=self.db_pod) if self.db_pod else httpx2.Response(404)
        if path == "/api/v1/namespaces/snip-prod/pods":
            selector = request.url.params["labelSelector"]
            if selector == "cnpg.io/cluster=snip-pg,cnpg.io/instanceRole=primary":
                return httpx2.Response(200, json={"items": self.pg_primary})
            assert selector == "app.kubernetes.io/name=snip-api"
            return httpx2.Response(200, json={"items": self.api_pods})
        return httpx2.Response(404)


@pytest.fixture
def kube():
    return FakeKube()


@pytest.fixture
def k8s(kube):
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(kube.handler))
    return Kubernetes(client, "https://api", "sa-token")


def inspect(k8s, name, namespace="snip-prod"):
    import asyncio
    return asyncio.run(k8s.inspect(name, namespace))


def test_running_ready_pod_maps_to_docker_shape(kube, k8s):
    kube.api_pods = [pod("snip-api-abc", restarts=2)]
    info = inspect(k8s, "snip-api")
    assert info["State"]["Status"] == "running"
    assert info["State"]["Health"]["Status"] == "healthy"
    assert info["RestartCount"] == 2
    assert info["Config"]["Image"] == "hjkim18/snip-backend:prod-8"
    assert kube.requests[0].headers["authorization"] == "Bearer sa-token"


def test_prefers_ready_pod_during_rollout_and_skips_terminating(kube, k8s):
    kube.api_pods = [
        pod("old", image="x:prod-7", created="2026-11-27T01:00:00Z", deleting=True),
        pod("new-not-ready", image="x:prod-9", ready=False, created="2026-11-27T03:05:00Z"),
        pod("current", image="x:prod-8", created="2026-11-27T02:00:00Z"),
    ]
    assert inspect(k8s, "snip-api")["Config"]["Image"] == "x:prod-8"


def test_crashloop_reports_restarting_and_oom(kube, k8s):
    kube.api_pods = [pod(
        "snip-api-abc", ready=False, restarts=5,
        state={"waiting": {"reason": "CrashLoopBackOff"}},
        last={"exitCode": 137, "reason": "OOMKilled"},
    )]
    info = inspect(k8s, "snip-api")
    assert info["State"]["Status"] == "restarting"
    assert info["State"]["Health"]["Status"] == "unhealthy"
    assert info["State"]["ExitCode"] == 137
    assert info["State"]["OOMKilled"] is True


def test_missing_pods_return_none(kube, k8s):
    kube.db_pod = None
    assert inspect(k8s, "snip-api") is None
    assert inspect(k8s, "snip-db") is None


def test_only_target_containers(k8s):
    with pytest.raises(BackendError):
        inspect(k8s, "other-team-app")


def test_api_error_is_backend_error(kube, k8s):
    kube.status = 403
    with pytest.raises(BackendError, match="403"):
        inspect(k8s, "snip-db")


def test_pod_status_tool_works_with_kubernetes(kube, k8s, tmp_path):
    kube.api_pods = [pod("snip-api-abc")]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(500)))
    server = build_server(k8s, Loki(client, "http://loki"), Prometheus(client, "http://prom"),
                          DeployHistory(tmp_path / "h.jsonl"))
    out = payload(call(server, "get_pod_status"))
    by_name = {c["name"]: c for c in out["containers"]}
    assert by_name["snip-api"]["state"] == "running"
    assert by_name["snip-api"]["image_tag"] == "prod-8"
    assert by_name["snip-db"]["image"] == "postgres:16"


def test_db_is_cloudnativepg_primary_after_migration(kube, k8s):
    kube.pg_primary = [
        pod("snip-pg-2", container="postgres", image="ghcr.io/cloudnative-pg/postgresql:16")
    ]
    info = inspect(k8s, "snip-db")
    assert info["Pod"] == "snip-pg-2"  # failover 로 바뀐 primary
    assert info["Config"]["Image"] == "ghcr.io/cloudnative-pg/postgresql:16"


def test_db_falls_back_to_statefulset_before_migration(kube, k8s):
    assert inspect(k8s, "snip-db")["Pod"] == "snip-db-0"


# ── namespace (#125) ──────────────────────────────────────────


def test_chaos_namespace_reads_chaos_pods(kube, k8s):
    kube.api_pods = [pod("prod-api", image="x:prod-19")]
    kube.chaos_api_pods = [pod("chaos-api", image="x:dev-57")]

    assert inspect(k8s, "snip-api", "snip-chaos")["Config"]["Image"] == "x:dev-57"
    assert inspect(k8s, "snip-api")["Config"]["Image"] == "x:prod-19"
    paths = [r.url.path for r in kube.requests]
    assert paths == ["/api/v1/namespaces/snip-chaos/pods", "/api/v1/namespaces/snip-prod/pods"]


@pytest.mark.parametrize("namespace", ["snip-dev", "kube-system", "other-team"])
def test_other_namespaces_are_rejected_without_request(kube, k8s, namespace):
    with pytest.raises(BackendError, match="namespace"):
        inspect(k8s, "snip-api", namespace)
    assert kube.requests == []


def test_pod_status_tool_uses_namespace_argument(kube, k8s, tmp_path):
    kube.chaos_api_pods = [pod("chaos-api", image="x:dev-57")]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(500)))
    server = build_server(k8s, Loki(client, "http://loki"), Prometheus(client, "http://prom"),
                          DeployHistory(tmp_path / "h.jsonl"))
    out = payload(call(server, "get_pod_status", {"namespace": "snip-chaos"}))
    by_name = {c["name"]: c for c in out["containers"]}
    assert out["namespace"] == "snip-chaos"
    assert by_name["snip-api"]["image_tag"] == "dev-57"
    assert by_name["snip-db"] == {"name": "snip-db", "state": "missing"}
