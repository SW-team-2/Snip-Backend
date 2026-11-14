"""Discord 봇 토큰으로 채널에 메시지를 보내고 고친다 (REST API).

봇이 보낸 메시지여야 [롤백 승인] / [거절] 버튼(components)을 붙일 수 있다. 일반 webhook 메시지에는
버튼을 붙일 수 없다. 버튼 클릭은 discord_gateway.py 의 상시 연결(gateway)로 받는다 (#30).

- 모든 멘션(@everyone, @사용자, @역할)을 끈다. AI 답변이나 인용한 로그에 @everyone 이 섞여도
  채널 전체에 알림이 가지 않는다. <@사용자ID> 는 이름으로 보이기만 하고 알림은 가지 않는다.
- 429(요청 과다) · 5xx · 연결 오류는 1번 다시 시도한다. 그래도 실패하면 DiscordError.
"""

import asyncio
import logging
from typing import Any

import httpx2

log = logging.getLogger("snip_ops_agent.discord")

API_BASE = "https://discord.com/api/v10"
# Discord 는 봇 요청에 "DiscordBot (URL, 버전)" 형식의 User-Agent 를 요구한다.
USER_AGENT = "DiscordBot (snip-ops-agent, 0.2)"
MAX_RETRY_WAIT = 5.0
NO_MENTIONS = {"parse": []}
CONTENT_MAX = 2000
THREAD_NAME_MAX = 100
THREAD_ARCHIVE_MINUTES = 1440  # 24시간 동안 대화가 없으면 보관


class DiscordError(Exception):
    """메시지를 보내거나 고치지 못함."""


class DiscordClient:
    def __init__(
        self,
        bot_token: str,
        channel_id: str,
        *,
        http_client: httpx2.AsyncClient | None = None,
        api_base: str = API_BASE,
    ):
        self.channel_id = channel_id
        self.api_base = api_base
        self.url = f"{api_base}/channels/{channel_id}/messages"
        self.headers = {"Authorization": f"Bot {bot_token}", "User-Agent": USER_AGENT}
        self.http = http_client or httpx2.AsyncClient(timeout=10.0)

    async def send(self, embed: dict[str, Any], components: list | None = None) -> str:
        """보고 채널에 Embed 를 보내고 메시지 ID 를 돌려준다. components 는 버튼 줄."""
        body: dict[str, Any] = {"embeds": [embed], "allowed_mentions": NO_MENTIONS}
        if components is not None:
            body["components"] = components
        return str((await self._request("POST", self.url, body))["id"])

    async def edit_components(self, message_id: str, components: list) -> None:
        """보고 메시지의 버튼만 바꾼다(Embed 는 그대로)."""
        await self._request("PATCH", f"{self.url}/{message_id}", {"components": components})

    async def start_thread(self, message_id: str, name: str) -> str:
        """보고 메시지에 스레드를 만들고 스레드(채널) ID 를 돌려준다."""
        body = {"name": name[:THREAD_NAME_MAX], "auto_archive_duration": THREAD_ARCHIVE_MINUTES}
        return str((await self._request("POST", f"{self.url}/{message_id}/threads", body))["id"])

    async def post(self, content: str, channel_id: str | None = None) -> str:
        """글 한 줄. channel_id 가 스레드 ID 면 스레드에, 없으면 보고 채널에 올린다."""
        url = f"{self.api_base}/channels/{channel_id or self.channel_id}/messages"
        text = content if len(content) <= CONTENT_MAX else content[: CONTENT_MAX - 1] + "…"
        body = {"content": text, "allowed_mentions": NO_MENTIONS}
        return str((await self._request("POST", url, body))["id"])

    async def _request(self, method: str, url: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in (1, 2):
            try:
                res = await self.http.request(method, url, json=body, headers=self.headers)
            except httpx2.HTTPError as exc:
                if attempt == 2:
                    raise DiscordError(f"Discord 에 연결하지 못했습니다: {exc}") from exc
                await asyncio.sleep(1)
                continue
            if res.status_code < 300:
                return res.json() if res.content else {}
            if attempt == 1 and (res.status_code == 429 or res.status_code >= 500):
                await asyncio.sleep(_retry_after(res))
                continue
            # 응답 본문에 토큰이 담기지는 않지만, 길이는 제한해서 남긴다.
            raise DiscordError(f"Discord 요청 실패: HTTP {res.status_code} {res.text[:300]}")
        raise DiscordError("Discord 요청 실패")  # pragma: no cover - 위 반복에서 항상 끝난다


def _retry_after(res: httpx2.Response) -> float:
    try:
        wait = float(res.json().get("retry_after", 1))
    except Exception:
        wait = 1.0
    return min(max(wait, 0.0), MAX_RETRY_WAIT)
