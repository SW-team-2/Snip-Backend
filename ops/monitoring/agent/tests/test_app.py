import pytest
from fastapi.testclient import TestClient

from snip_ops_agent.app import create_app
from snip_ops_agent.config import ConfigError, Settings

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


def test_settings_load_from_env_and_files(env):
    s = Settings.from_env(env)
    assert s.agent_token == AGENT_TOKEN  # 파일 끝 줄바꿈은 지운다
    assert s.mcp_token == MCP_TOKEN
    assert s.mcp_url == "http://snip-ops-mcp:8000/mcp"
    assert s.grafana_url is None


def test_optional_settings(env):
    env |= {"MCP_URL": "http://mcp:9000/mcp", "GRAFANA_URL": "http://grafana:3000/"}
    s = Settings.from_env(env)
    assert s.mcp_url == "http://mcp:9000/mcp"
    assert s.grafana_url == "http://grafana:3000"


def test_secrets_are_not_in_repr(env):
    text = repr(Settings.from_env(env))
    for secret in ("sk-ant-test", "discord-test", AGENT_TOKEN, MCP_TOKEN):
        assert secret not in text


def test_all_missing_values_are_reported_at_once(env, tmp_path):
    del env["ANTHROPIC_API_KEY"]
    env["DISCORD_BOT_TOKEN"] = "  "
    env["AGENT_TOKEN_FILE"] = str(tmp_path / "missing")
    with pytest.raises(ConfigError) as exc:
        Settings.from_env(env)
    message = str(exc.value)
    assert "ANTHROPIC_API_KEY" in message
    assert "DISCORD_BOT_TOKEN" in message
    assert "AGENT_TOKEN_FILE" in message


def test_short_token_is_rejected(env, tmp_path):
    short = tmp_path / "short"
    short.write_text("too-short", encoding="utf-8")
    env["MCP_TOKEN_FILE"] = str(short)
    with pytest.raises(ConfigError, match="MCP_TOKEN_FILE"):
        Settings.from_env(env)


def test_channel_id_must_be_numeric(env):
    env["DISCORD_CHANNEL_ID"] = "#ops"
    with pytest.raises(ConfigError, match="DISCORD_CHANNEL_ID"):
        Settings.from_env(env)


def test_healthz(env):
    client = TestClient(create_app(Settings.from_env(env)))
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_api_docs_are_not_exposed(env):
    client = TestClient(create_app(Settings.from_env(env)))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
