"""Discord 전송: 요청 형식, 멘션 차단, 재시도, 실패. 실제 Discord 대신 가짜 응답을 쓴다."""

import asyncio
import json

import httpx2
import pytest

from snip_ops_agent import discord
from snip_ops_agent.discord import DiscordClient, DiscordError

EMBED = {"title": "🚨 SnipHigh5xxRate", "description": "@everyone 원인"}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(discord.asyncio, "sleep", instant)


def client_with(responses):
    requests: list[httpx2.Request] = []
    queue = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return DiscordClient("bot-token", "123", http_client=http), requests


def ok(message_id="999"):
    return httpx2.Response(200, json={"id": message_id})


def test_sends_embed_with_bot_token_and_returns_message_id():
    client, requests = client_with([ok("42")])
    assert asyncio.run(client.send(EMBED)) == "42"

    req = requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://discord.com/api/v10/channels/123/messages"
    assert req.headers["authorization"] == "Bot bot-token"
    assert req.headers["user-agent"].startswith("DiscordBot (")
    body = json.loads(req.content)
    assert body["embeds"] == [EMBED]


def test_all_mentions_are_disabled():
    client, requests = client_with([ok()])
    asyncio.run(client.send(EMBED))
    assert json.loads(requests[0].content)["allowed_mentions"] == {"parse": []}


@pytest.mark.parametrize(
    "first",
    [
        httpx2.Response(429, json={"retry_after": 0.5}),
        httpx2.Response(502, text="bad gateway"),
        httpx2.ConnectError("refused"),
    ],
)
def test_retries_once_on_rate_limit_server_error_or_connection_error(first):
    client, requests = client_with([first, ok("7")])
    assert asyncio.run(client.send(EMBED)) == "7"
    assert len(requests) == 2


def test_gives_up_after_second_failure():
    client, requests = client_with([httpx2.Response(503), httpx2.Response(503)])
    with pytest.raises(DiscordError, match="503"):
        asyncio.run(client.send(EMBED))
    assert len(requests) == 2


def test_client_error_is_not_retried():
    client, requests = client_with([httpx2.Response(403, json={"message": "Missing Access"})])
    with pytest.raises(DiscordError, match="403"):
        asyncio.run(client.send(EMBED))
    assert len(requests) == 1


# ── #30 승인 버튼 · 스레드 ────────────────────────────────────────────────


def test_send_with_buttons_includes_components():
    client, requests = client_with([ok("42")])
    buttons = [{"type": 1, "components": []}]
    asyncio.run(client.send(EMBED, buttons))
    assert json.loads(requests[0].content)["components"] == buttons


def test_edit_components_patches_message():
    client, requests = client_with([ok("42")])
    asyncio.run(client.edit_components("42", []))
    req = requests[0]
    assert req.method == "PATCH"
    assert str(req.url) == "https://discord.com/api/v10/channels/123/messages/42"
    assert json.loads(req.content) == {"components": []}


def test_start_thread_on_message_and_post_into_it():
    client, requests = client_with([ok("777"), ok("1")])
    thread = asyncio.run(client.start_thread("42", "롤백 " + "x" * 200))
    asyncio.run(client.post("@everyone 결과", thread))

    assert thread == "777"
    assert str(requests[0].url) == "https://discord.com/api/v10/channels/123/messages/42/threads"
    assert len(json.loads(requests[0].content)["name"]) == 100
    assert str(requests[1].url) == "https://discord.com/api/v10/channels/777/messages"
    body = json.loads(requests[1].content)
    assert body["allowed_mentions"] == {"parse": []}


def test_post_without_thread_goes_to_report_channel_and_is_clipped():
    client, requests = client_with([ok("1")])
    asyncio.run(client.post("가" * 3000))
    assert str(requests[0].url) == "https://discord.com/api/v10/channels/123/messages"
    assert len(json.loads(requests[0].content)["content"]) == 2000
