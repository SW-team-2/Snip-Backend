import asyncio
import json
import math
from pathlib import Path

import httpx2
import pytest
from mcp import Client

from snip_ops_mcp.backends import DeployHistory, Docker, Loki, Prometheus, summarize
from snip_ops_mcp.server import METRICS, build_logql, build_server, compact_log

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
            end = float(request.url.params["end"])
            for key, result in self.prom_results.items():
                if key in query:
                    # 테스트 데이터의 시각은 질의 끝(end) 기준 상대 초 (0 = 끝, -60 = 1분 전)
                    result = [
                        {**s, "values": [[end + ts, v] for ts, v in s["values"]]} for s in result
                    ]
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
def chaos_history_file(tmp_path):
    return tmp_path / "chaos-deploy-history.jsonl"


@pytest.fixture
def server(upstream, history_file, chaos_history_file):
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(upstream.handler))
    return build_server(
        Docker(client, "http://docker"),
        Loki(client, "http://loki"),
        Prometheus(client, "http://prom"),
        DeployHistory(history_file),
        DeployHistory(chaos_history_file),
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


# ── 도구 목록 ─────────────────────────────────────────────────


def test_lists_four_read_only_tools(server):
    async def run():
        async with Client(server) as c:
            return (await c.list_tools()).tools

    tools = {t.name: t for t in asyncio.run(run())}

    assert set(tools) == {
        "get_pod_status",
        "search_error_logs",
        "get_deployment_history",
        "get_service_metrics",
    }
    assert all(t.annotations.read_only_hint for t in tools.values())
    assert tools["search_error_logs"].input_schema["properties"]["minutes"]["maximum"] == 60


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


# ── search_error_logs ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("container", "level", "contains", "expected"),
    [
        (
            "snip-api",
            "error",
            None,
            '{container="snip-api", namespace!="snip-chaos", level=~"error|critical"}',
        ),
        (
            "snip-api",
            "warning",
            None,
            '{container="snip-api", namespace!="snip-chaos", level=~"warning|error|critical"}',
        ),
        ("snip-api", "all", "abc", '{container="snip-api", namespace!="snip-chaos"} |= "abc"'),
        (
            "snip-api",
            "all",
            'a"b\\c',
            '{container="snip-api", namespace!="snip-chaos"} |= "a\\"b\\\\c"',
        ),
        (
            "snip-db",
            "error",
            None,
            '{container="snip-db", namespace!="snip-chaos"} |~ "(?i)(error|fatal|panic)"',
        ),
        ("snip-db", "all", None, '{container="snip-db", namespace!="snip-chaos"}'),
    ],
)
def test_build_logql(container, level, contains, expected):
    assert build_logql(container, level, contains) == expected


def test_compact_log_keeps_useful_fields_and_trims():
    line = json.dumps(
        {
            "ts": "ignored",
            "level": "error",
            "logger": "app.core.exceptions",
            "msg": "x" * 900,
            "request_id": "r1",
            "route": "/{code}",
            "status": 500,
            "exc_type": "OperationalError",
            "stacktrace": "T" * 2000,
            "color_message": "drop me",
        }
    )

    entry = compact_log(1_763_000_000 * NS, line)

    assert entry["ts"].startswith("2025-11-13T")
    assert len(entry["msg"]) == 500
    assert len(entry["stacktrace_tail"]) == 800
    assert "color_message" not in entry and "stacktrace" not in entry
    assert entry["exc_type"] == "OperationalError"


def test_compact_log_handles_plain_lines():
    entry = compact_log(0, "INFO:     Uvicorn running on http://0.0.0.0:8000")

    assert entry["line"].startswith("INFO:")


def test_search_error_logs_returns_newest_first_with_summary(server, upstream):
    def log(**kw):
        return json.dumps({"level": "error", "msg": "boom", **kw})

    upstream.loki_result = [
        {
            "stream": {"container": "snip-api"},
            "values": [
                [str(100 * NS), log(exc_type="OperationalError", route="/{code}")],
                [str(300 * NS), log(exc_type="OperationalError", route="/{code}")],
            ],
        },
        {
            "stream": {"container": "snip-api"},
            "values": [[str(200 * NS), log(exc_type="KeyError", route="/api/links")]],
        },
    ]

    data = payload(call(server, "search_error_logs", {"minutes": 10, "limit": 50}))

    assert [e["exc_type"] for e in data["entries"]] == [
        "OperationalError",
        "KeyError",
        "OperationalError",
    ]
    assert data["summary"]["by_exc_type"] == {"OperationalError": 2, "KeyError": 1}
    assert data["summary"]["by_route"] == {"/{code}": 2, "/api/links": 1}
    assert "by_status" not in data["summary"]  # 값이 없는 요약은 넣지 않는다
    assert data["count"] == 3 and data["truncated"] is False
    req = upstream.requests[-1]
    assert req.url.params["query"] == (
        '{container="snip-api", namespace!="snip-chaos", level=~"error|critical"}'
    )
    assert req.url.params["limit"] == "50"
    span = int(req.url.params["end"]) - int(req.url.params["start"])
    assert span == 10 * 60 * NS


@pytest.mark.parametrize(
    "args",
    [
        {"minutes": 61},
        {"limit": 201},
        {"level": "debug"},
        {"container": "FastApi-app"},
        {"contains": "x" * 201},
    ],
)
def test_search_error_logs_rejects_out_of_range_input(server, upstream, args):
    result = call(server, "search_error_logs", args)

    assert result.is_error
    assert upstream.requests == []  # Loki 를 부르지 않는다


def test_search_error_logs_keeps_one_stacktrace_per_exception_type(server, upstream):
    def log(exc):
        return json.dumps({"level": "error", "exc_type": exc, "stacktrace": "Traceback..."})

    upstream.loki_result = [
        {
            "stream": {},
            "values": [[str(3 * NS), log("A")], [str(2 * NS), log("A")], [str(1 * NS), log("B")]],
        },
    ]

    data = payload(call(server, "search_error_logs"))

    assert ["stacktrace_tail" in e for e in data["entries"]] == [True, False, True]


# ── get_deployment_history ────────────────────────────────────


def test_deployment_history_newest_first_skips_broken_lines(server, upstream, history_file):
    upstream.containers["snip-api"] = api_container()
    history_file.write_text(
        '{"type":"deploy","image_tag":"prod-4"}\n'
        "not json\n"
        '{"type":"deploy","image_tag":"prod-5"}\n'
        '{"type":"deploy","image_tag":"prod-6"}\n',
        encoding="utf-8",
    )

    data = payload(call(server, "get_deployment_history", {"limit": 2}))

    assert data["current"] == {"image": "hjkim18/snip-backend:prod-6", "image_tag": "prod-6"}
    assert [e["image_tag"] for e in data["entries"]] == ["prod-6", "prod-5"]
    assert "note" not in data


def test_deployment_history_without_file_explains(server, upstream, history_file):
    upstream.containers["snip-api"] = api_container()

    data = payload(call(server, "get_deployment_history"))

    assert data["entries"] == []
    assert "배포 이력 파일이 없습니다" in data["note"]


# ── get_service_metrics ───────────────────────────────────────


def test_summarize_ignores_nan():
    points = [(60.0, math.nan), (120.0, 0.1), (180.0, 0.3), (240.0, math.nan)]
    assert summarize(points) == {
        "current": 0.3,
        "last_at": "1970-01-01T00:03:00+00:00",  # NaN 이 아닌 마지막 점
        "ended": False,
        "min": 0.1,
        "max": 0.3,
        "avg": 0.2,
    }
    assert summarize([(60.0, math.nan)]) == {
        "current": None,
        "last_at": None,
        "ended": True,
        "min": None,
        "max": None,
        "avg": None,
    }


def test_summarize_marks_series_ended_before_cutoff():
    points = [(100.0, 1.9), (200.0, 2.0)]

    assert summarize(points, stale_before=200.0)["ended"] is False  # 경계는 살아 있음
    ended = summarize(points, stale_before=200.5)
    assert ended["ended"] is True
    assert ended["current"] is None
    assert (ended["max"], ended["avg"]) == (2.0, 1.95)  # 과거 규모는 남긴다


def test_service_metrics_latency_by_route(server, upstream):
    upstream.prom_results["snip_http_request_duration_seconds_bucket"] = [
        {
            "metric": {"path": "/{code}", "job": "snip-api", "instance": "snip-api:8000"},
            "values": [[-360, "0.05"], [-180, "NaN"], [0, "0.4"]],
        },
    ]

    data = payload(call(server, "get_service_metrics", {"metric": "latency_p95", "minutes": 180}))

    assert data["unit"] == "seconds"
    assert data["step_seconds"] == 180  # 180분 / 60개 점
    [series] = data["series"]
    assert series.pop("last_at") == data["end"]
    assert series == {
        "series": "by_route",
        "labels": {"path": "/{code}"},
        "current": 0.4,
        "ended": False,
        "min": 0.05,
        "max": 0.4,
        "avg": 0.225,
    }


def test_service_metrics_db_pool_runs_both_queries(server, upstream):
    upstream.prom_results["snip_db_pool_connections_in_use"] = [
        {"metric": {}, "values": [[-30, "3"], [0, "15"]]}
    ]
    upstream.prom_results["snip_db_pool_connections_max"] = [
        {"metric": {}, "values": [[-30, "15"], [0, "15"]]}
    ]

    data = payload(call(server, "get_service_metrics", {"metric": "db_pool"}))

    assert all(s["labels"] == {} for s in data["series"])  # __name__ 등은 뺀다
    assert [(s["series"], s["current"]) for s in data["series"]] == [
        ("in_use", 15.0),
        ("max", 15.0),
    ]


def test_service_metrics_ended_series_has_no_current(server, upstream):
    # 2026-12-07 snip-chaos: Pod 재시작으로 이전 Pod 의 500 시리즈가 50분 전에 끊겼다
    upstream.prom_results["snip_http_requests_total"] = [
        {"metric": {"status": "500"}, "values": [[-3060, "1.8"], [-3000, "1.93"]]},
        {"metric": {"status": "200"}, "values": [[-3060, "0.2"], [-60, "0.5"], [0, "0.4"]]},
    ]

    data = payload(
        call(
            server,
            "get_service_metrics",
            {"metric": "status_codes", "minutes": 60, "namespace": "snip-chaos"},
        )
    )

    assert data["step_seconds"] == 60
    by_status = {s["labels"]["status"]: s for s in data["series"]}
    old = by_status["500"]
    assert (old["ended"], old["current"], old["max"]) == (True, None, 1.93)
    assert old["last_at"] < data["end"]
    live = by_status["200"]
    assert (live["ended"], live["current"]) == (False, 0.4)
    assert live["last_at"] == data["end"]


def test_service_metrics_series_within_two_steps_is_live(server, upstream):
    # 마지막 점이 1 step(30초) 늦어도 끊긴 것으로 보지 않는다
    upstream.prom_results["snip_unhandled_exceptions_total"] = [
        {"metric": {"exc_type": "ProgrammingError"}, "values": [[-60, "3"], [-30, "4"]]},
    ]

    data = payload(call(server, "get_service_metrics", {"metric": "unhandled_exceptions"}))

    [series] = data["series"]
    assert (series["ended"], series["current"]) == (False, 4.0)


def test_service_metrics_rejects_unknown_metric(server, upstream):
    result = call(server, "get_service_metrics", {"metric": "snip_http_requests_total"})

    assert result.is_error
    assert upstream.requests == []


def test_service_metrics_returns_tool_error_when_prometheus_is_down(server, upstream):
    upstream.fail = "prom"

    result = call(server, "get_service_metrics", {"metric": "up"})

    assert result.is_error
    assert "Prometheus 에 연결하지 못했습니다" in result.content[0].text


def test_history_tail_reads_real_deployctl_format(tmp_path: Path):
    # ops/scripts/deployctl.sh 가 쓰는 형식 그대로
    path = tmp_path / "h.jsonl"
    path.write_text(
        '{"ts":"2026-11-13T01:00:00Z","type":"deploy","image":"hjkim18/snip-backend:prod-5",'
        '"image_tag":"prod-5","commit":"c641f17","build_number":"5","alembic_head":"3d954ef3e0ca"}\n',
        encoding="utf-8",
    )

    [entry] = DeployHistory(path).tail(10)

    assert entry["alembic_head"] == "3d954ef3e0ca"


# ── namespace (#125) ──────────────────────────────────────────


def test_every_tool_takes_namespace_limited_to_prod_and_chaos(server):
    async def run():
        async with Client(server) as c:
            return (await c.list_tools()).tools

    for tool in asyncio.run(run()):
        prop = tool.input_schema["properties"]["namespace"]
        assert prop["enum"] == ["snip-prod", "snip-chaos"], tool.name
        assert prop["default"] == "snip-prod", tool.name


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_pod_status", {}),
        ("search_error_logs", {}),
        ("get_deployment_history", {}),
        ("get_service_metrics", {"metric": "up"}),
    ],
)
@pytest.mark.parametrize("namespace", ["snip-dev", "kube-system"])
def test_other_namespaces_are_rejected_before_any_request(server, upstream, tool, args, namespace):
    result = call(server, tool, {**args, "namespace": namespace})

    assert result.is_error
    assert upstream.requests == []


def test_chaos_logs_query_only_chaos_namespace(server, upstream):
    data = payload(call(server, "search_error_logs", {"namespace": "snip-chaos", "level": "all"}))

    assert data["namespace"] == "snip-chaos"
    assert upstream.requests[-1].url.params["query"] == (
        '{container="snip-api", namespace="snip-chaos"}'
    )


def test_build_logql_chaos_db():
    assert build_logql("snip-db", "all", None, "snip-chaos") == (
        '{container="snip-db", namespace="snip-chaos"}'
    )


@pytest.mark.parametrize("metric", sorted(METRICS))
def test_chaos_metrics_use_chaos_job_only(server, upstream, metric):
    data = payload(
        call(server, "get_service_metrics", {"metric": metric, "namespace": "snip-chaos"})
    )

    assert data["namespace"] == "snip-chaos"
    queries = [r.url.params["query"] for r in upstream.requests]
    assert queries and all('job="snip-chaos-api"' in q for q in queries)
    assert not any('job="snip-api"' in q for q in queries)


def test_prod_metrics_keep_prod_job(server, upstream):
    data = payload(call(server, "get_service_metrics", {"metric": "error_rate"}))

    assert data["namespace"] == "snip-prod"
    query = upstream.requests[-1].url.params["query"]
    assert 'job="snip-api"' in query and "snip-chaos" not in query


def test_chaos_pod_status_is_rejected_by_docker_backend(server, upstream):
    result = call(server, "get_pod_status", {"namespace": "snip-chaos"})

    assert result.is_error
    assert "Docker 백엔드는 snip-prod 만" in result.content[0].text
    assert upstream.requests == []


def test_prod_history_ignores_chaos_file(server, upstream, history_file, chaos_history_file):
    upstream.containers["snip-api"] = api_container()
    history_file.write_text('{"type":"deploy","image_tag":"prod-19"}\n', encoding="utf-8")
    chaos_history_file.write_text('{"type":"deploy","image_tag":"dev-57"}\n', encoding="utf-8")

    prod = payload(call(server, "get_deployment_history"))

    assert prod["namespace"] == "snip-prod"
    assert [e["image_tag"] for e in prod["entries"]] == ["prod-19"]


def test_chaos_history_without_file_explains(tmp_path):
    from snip_ops_mcp.backends import Kubernetes
    from tests.test_k8s_backend import FakeKube, pod

    kube = FakeKube()
    kube.chaos_api_pods = [pod("chaos-api", image="x:dev-57")]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(kube.handler))
    other = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(500)))
    prod_file = tmp_path / "prod.jsonl"
    prod_file.write_text('{"type":"deploy","image_tag":"prod-19"}\n', encoding="utf-8")
    server = build_server(
        Kubernetes(client, "https://api", "t"),
        Loki(other, "http://loki"),
        Prometheus(other, "http://prom"),
        DeployHistory(prod_file),
        DeployHistory(tmp_path / "missing.jsonl"),
    )

    data = payload(call(server, "get_deployment_history", {"namespace": "snip-chaos"}))

    assert data["current"]["image_tag"] == "dev-57"
    assert data["entries"] == []  # 운영 이력(prod-19)을 돌려주지 않는다
    assert "snip-chaos 배포 이력이 없습니다" in data["note"]


def test_chaos_history_with_k8s_reads_chaos_file(tmp_path):
    from snip_ops_mcp.backends import Kubernetes
    from tests.test_k8s_backend import FakeKube, pod

    kube = FakeKube()
    kube.chaos_api_pods = [pod("chaos-api", image="x:dev-57")]
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(kube.handler))
    other = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(500)))
    chaos_file = tmp_path / "chaos.jsonl"
    chaos_file.write_text(
        '{"type":"deploy","image_tag":"dev-53"}\n{"type":"deploy","image_tag":"dev-57"}\n',
        encoding="utf-8",
    )
    server = build_server(
        Kubernetes(client, "https://api", "t"),
        Loki(other, "http://loki"),
        Prometheus(other, "http://prom"),
        DeployHistory(tmp_path / "prod.jsonl"),
        DeployHistory(chaos_file),
    )

    data = payload(call(server, "get_deployment_history", {"namespace": "snip-chaos"}))

    assert data["namespace"] == "snip-chaos"
    assert [e["image_tag"] for e in data["entries"]] == ["dev-57", "dev-53"]
    assert "note" not in data
