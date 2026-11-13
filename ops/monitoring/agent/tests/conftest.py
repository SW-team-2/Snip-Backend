import pytest

AGENT_TOKEN = "a" * 40
MCP_TOKEN = "m" * 40


@pytest.fixture
def env(tmp_path):
    agent_file = tmp_path / "ops_agent_token"
    agent_file.write_text(AGENT_TOKEN + "\n", encoding="utf-8")
    mcp_file = tmp_path / "ops_mcp_token"
    mcp_file.write_text(MCP_TOKEN, encoding="utf-8")
    return {
        "ANTHROPIC_API_KEY": "sk-ant-test",
        "DISCORD_BOT_TOKEN": "discord-test",
        "DISCORD_CHANNEL_ID": "123456789012345678",
        "AGENT_TOKEN_FILE": str(agent_file),
        "MCP_TOKEN_FILE": str(mcp_file),
    }
