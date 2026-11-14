"""discord.py 어댑터(#30): 버튼 클릭을 ApprovalService 로 넘기고, 누른 사람에게만 답한다.

Discord 에 연결하지 않는다. interaction 은 필요한 속성만 가진 가짜 객체다.
"""

import asyncio
from types import SimpleNamespace

import discord

from snip_ops_agent.approval import APPROVE
from snip_ops_agent.discord_gateway import ApprovalGateway

CHANNEL = "123"


class FakeService:
    def __init__(self):
        self.clicks: list[dict] = []

    def handle_click(self, **kwargs):
        self.clicks.append(kwargs)
        return "답"


class FakeResponse:
    def __init__(self):
        self.sent: list[tuple[str, bool]] = []

    async def send_message(self, text, ephemeral=False):
        self.sent.append((text, ephemeral))


def interaction(custom_id=APPROVE, channel_id=123, roles=(900,), kind=None, message_id=5001):
    return SimpleNamespace(
        type=kind or discord.InteractionType.component,
        data={"custom_id": custom_id},
        message=SimpleNamespace(id=message_id) if message_id else None,
        channel_id=channel_id,
        user=SimpleNamespace(
            id=42, name="hong", display_name="홍길동", roles=[SimpleNamespace(id=r) for r in roles]
        ),
        response=FakeResponse(),
    )


def gateway():
    service = FakeService()
    return ApprovalGateway("token", service, CHANNEL), service


def test_click_is_passed_with_role_ids_and_answered_privately():
    gw, service = gateway()
    it = interaction(roles=(1, 900))
    asyncio.run(gw.on_interaction(it))

    assert service.clicks == [
        {
            "custom_id": APPROVE,
            "message_id": "5001",
            "user_id": "42",
            "user_name": "홍길동",
            "role_ids": ["1", "900"],
        }
    ]
    assert it.response.sent == [("답", True)]


def test_member_without_roles_attribute_gets_empty_roles():
    gw, service = gateway()
    it = interaction()
    del it.user.roles  # DM 등 User 객체에는 roles 가 없다 → 권한 없음으로 처리된다
    asyncio.run(gw.on_interaction(it))
    assert service.clicks[0]["role_ids"] == []


def test_other_channel_is_refused_without_calling_service():
    gw, service = gateway()
    it = interaction(channel_id=999)
    asyncio.run(gw.on_interaction(it))
    assert service.clicks == []
    assert it.response.sent[0][1] is True


def test_unrelated_interactions_are_ignored():
    gw, service = gateway()
    for it in (
        interaction(custom_id="other:button"),
        interaction(kind=discord.InteractionType.application_command),
        interaction(message_id=None),
    ):
        asyncio.run(gw.on_interaction(it))
        assert it.response.sent == []
    assert service.clicks == []


def test_only_guilds_intent_is_requested():
    gw, _ = gateway()
    intents = gw.client.intents
    assert intents.guilds
    assert not intents.members and not intents.message_content and not intents.presences
