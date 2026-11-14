import pytest
from conftest import AGENT_TOKEN, MCP_TOKEN
from fastapi.testclient import TestClient

from snip_ops_agent.app import create_app
from snip_ops_agent.config import ConfigError, Settings


def test_settings_load_from_env_and_files(env):
    s = Settings.from_env(env)
    assert s.agent_token == AGENT_TOKEN  # 파일 끝 줄바꿈은 지운다
    assert s.mcp_token == MCP_TOKEN
    assert s.mcp_url == "http://snip-ops-mcp:8000/mcp"
    assert s.grafana_url is None
    assert s.alert_cooldown_minutes == 60


def test_optional_settings(env):
    env |= {
        "MCP_URL": "http://mcp:9000/mcp",
        "GRAFANA_URL": "http://grafana:3000/",
        "ALERT_COOLDOWN_MINUTES": "15",
    }
    s = Settings.from_env(env)
    assert s.mcp_url == "http://mcp:9000/mcp"
    assert s.grafana_url == "http://grafana:3000"
    assert s.alert_cooldown_minutes == 15


@pytest.mark.parametrize("value", ["0", "-5", "abc"])
def test_cooldown_must_be_positive_number(env, value):
    env["ALERT_COOLDOWN_MINUTES"] = value
    with pytest.raises(ConfigError, match="ALERT_COOLDOWN_MINUTES"):
        Settings.from_env(env)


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
    assert response.json() == {"status": "ok", "approval_gateway": "disabled"}


def test_healthz_shows_gateway_state_without_failing(env):
    class Gateway:
        connected = False

    app = create_app(Settings.from_env(env))
    app.state.gateway = Gateway()
    response = TestClient(app).get("/healthz")
    # gateway 가 끊겨도 알림 처리는 되므로 200 을 유지한다
    assert response.status_code == 200
    assert response.json()["approval_gateway"] == "disconnected"


def test_approval_is_off_without_role(env):
    settings = Settings.from_env(env)
    assert not settings.approval_enabled
    assert settings.runner_token == ""


def test_approval_settings_are_read_when_role_is_set(env, tmp_path):
    (tmp_path / "runner").write_text("r" * 40, encoding="utf-8")
    (tmp_path / "secret").write_text("k" * 40 + "\n", encoding="utf-8")
    env |= {
        "DISCORD_APPROVER_ROLE_ID": "111222333444555666",
        "RUNNER_TOKEN_FILE": str(tmp_path / "runner"),
        "ROLLBACK_SECRET_FILE": str(tmp_path / "secret"),
    }
    settings = Settings.from_env(env)
    assert settings.approval_enabled
    assert settings.runner_token == "r" * 40
    assert settings.rollback_secret == "k" * 40
    assert settings.runner_url == "http://snip-ops-runner:8000/mcp"
    assert "k" * 40 not in repr(settings)


def test_approval_settings_report_all_problems(env, tmp_path):
    (tmp_path / "same").write_text("s" * 40, encoding="utf-8")
    env |= {
        "DISCORD_APPROVER_ROLE_ID": "approvers",
        "RUNNER_TOKEN_FILE": str(tmp_path / "same"),
        "ROLLBACK_SECRET_FILE": str(tmp_path / "same"),
    }
    with pytest.raises(ConfigError) as exc:
        Settings.from_env(env)
    message = str(exc.value)
    assert "DISCORD_APPROVER_ROLE_ID 는 숫자" in message
    assert "서로 다른 값" in message


def test_approval_requires_secret_files(env, tmp_path):
    env |= {
        "DISCORD_APPROVER_ROLE_ID": "111",
        "RUNNER_TOKEN_FILE": str(tmp_path / "missing1"),
        "ROLLBACK_SECRET_FILE": str(tmp_path / "missing2"),
    }
    with pytest.raises(ConfigError) as exc:
        Settings.from_env(env)
    assert "RUNNER_TOKEN_FILE" in str(exc.value)
    assert "ROLLBACK_SECRET_FILE" in str(exc.value)


def test_api_docs_are_not_exposed(env):
    client = TestClient(create_app(Settings.from_env(env)))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
