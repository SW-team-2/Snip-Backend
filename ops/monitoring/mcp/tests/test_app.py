"""실제 HTTP 로 띄워 Bearer 토큰 검사와 MCP 연결을 확인한다."""

import asyncio
import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from snip_ops_mcp.app import create_app, load_token

TOKEN = "t" * 40


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def base_url():
    upstream = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda r: httpx2.Response(404, json={}))
    )
    app = create_app(TOKEN, http_client=upstream, docker_url="http://docker")
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)


def _list_tools(url: str, token: str | None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def run():
        transport = streamable_http_client(url, http_client=create_mcp_http_client(headers=headers))
        async with Client(transport) as c:
            return [t.name for t in (await c.list_tools()).tools]

    return asyncio.run(run())


def test_correct_token_can_use_tools(base_url):
    assert "get_pod_status" in _list_tools(base_url, TOKEN)


@pytest.mark.parametrize("token", [None, "wrong-token", TOKEN + "x"])
def test_missing_or_wrong_token_is_rejected(base_url, token):
    with pytest.raises(BaseException):  # noqa: B017 - 연결 단계에서 401 로 실패한다
        _list_tools(base_url, token)


def test_wrong_token_gets_401(base_url):
    res = httpx2.post(base_url, json={}, headers={"Authorization": "Bearer nope"})

    assert res.status_code == 401
    assert res.headers["www-authenticate"] == "Bearer"


def test_load_token_rejects_short_token(tmp_path):
    path = tmp_path / "token"
    path.write_text("short\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="32자 이상"):
        load_token(str(path))


def test_load_token_strips_newline(tmp_path):
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n", encoding="utf-8")

    assert load_token(str(path)) == TOKEN


def test_try_tools_lists_and_calls(base_url):
    from snip_ops_mcp.try_tools import run

    listing = asyncio.run(run(base_url, TOKEN, None, {}))
    assert listing.splitlines()[0].startswith("get_pod_status: ")

    # 업스트림이 모두 404 → 컨테이너가 없다고 나온다
    out = asyncio.run(run(base_url, TOKEN, "get_pod_status", {}))
    assert '"state": "missing"' in out

    failed = asyncio.run(run(base_url, TOKEN, "search_error_logs", {"minutes": 999}))
    assert failed.startswith("[실패]")
