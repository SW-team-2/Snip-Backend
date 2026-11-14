"""Discord 버튼 클릭 수신 (#30). discord.py 로 gateway 에 상시 연결한다.

에이전트는 호스트 포트를 열지 않으므로 Discord 의 HTTP interaction 엔드포인트 대신 gateway 를 쓴다.
메시지 보내기 · 수정은 기존 REST 클라이언트(snip_ops_agent.discord)를 그대로 쓰고,
여기서는 클릭을 받아 ApprovalService 에 넘기기만 한다.

- 인텐트는 guilds 하나만 켠다 (권한 확인에 필요한 역할 정보). 메시지 내용 · 멤버 목록 같은
  특권 인텐트는 쓰지 않는다.
- 역할 정보를 못 읽으면 빈 목록이 되어 권한 없음으로 처리된다 (fail closed).
"""

import logging

import discord

from snip_ops_agent.approval import APPROVE, REJECT, ApprovalService

log = logging.getLogger("snip_ops_agent.gateway")


class ApprovalGateway:
    def __init__(self, bot_token: str, service: ApprovalService, channel_id: str):
        self.bot_token = bot_token
        self.service = service
        self.channel_id = channel_id
        intents = discord.Intents.none()
        intents.guilds = True
        self.client = discord.Client(intents=intents)
        self.client.event(self.on_ready)
        self.client.event(self.on_interaction)

    @property
    def connected(self) -> bool:
        return self.client.is_ready() and not self.client.is_closed()

    async def on_ready(self) -> None:
        log.info("discord gateway connected as %s", self.client.user)

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is not discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "")
        if custom_id not in (APPROVE, REJECT) or interaction.message is None:
            return
        if str(interaction.channel_id) != self.channel_id:
            await interaction.response.send_message("보고 채널에서만 처리합니다.", ephemeral=True)
            return
        user = interaction.user
        role_ids = [str(r.id) for r in getattr(user, "roles", [])]
        reply = self.service.handle_click(
            custom_id=custom_id,
            message_id=str(interaction.message.id),
            user_id=str(user.id),
            user_name=getattr(user, "display_name", None) or user.name,
            role_ids=role_ids,
        )
        await interaction.response.send_message(reply, ephemeral=True)

    async def run(self) -> None:
        """gateway 에 연결한다. 끊기면 discord.py 가 다시 연결한다. 토큰이 틀리면 로그를 남기고 끝낸다.

        승인 기능이 멈춰도 알림 분석 · 보고(/alerts)는 계속 동작해야 하므로 예외를 밖으로 던지지 않는다.
        """
        try:
            await self.client.start(self.bot_token)
        except discord.LoginFailure:
            log.error("discord gateway login failed (DISCORD_BOT_TOKEN 확인). 승인 버튼 동작 안 함")
        except discord.PrivilegedIntentsRequired:
            log.error("discord gateway: 특권 인텐트가 필요하다는 응답을 받았습니다 (설정 확인)")
        except Exception:
            log.exception("discord gateway stopped. 승인 버튼이 동작하지 않습니다")

    async def close(self) -> None:
        if not self.client.is_closed():
            await self.client.close()
