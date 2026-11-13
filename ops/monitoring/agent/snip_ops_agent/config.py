"""에이전트 설정. 환경변수와 비밀 파일에서 읽고, 빠진 값이 있으면 시작하지 않는다.

환경변수 (서버 ~/snip-monitoring/.env 에서 compose 가 넣어 준다)
  ANTHROPIC_API_KEY    Claude API 키
  DISCORD_BOT_TOKEN    보고서를 올릴 Discord 봇 토큰
  DISCORD_CHANNEL_ID   보고서를 올릴 채널 ID (숫자)
  GRAFANA_URL          보고서에 붙일 Grafana 주소 (선택)
  MCP_URL              #28 MCP 서버 주소 (기본 http://snip-ops-mcp:8000/mcp)
  ALERT_COOLDOWN_MINUTES  같은 알림(fingerprint)을 다시 분석하지 않는 시간 (기본 60)
  ANALYSIS_TIMEOUT_SECONDS  분석 1건의 전체 시간 제한 (기본 180)

비밀 파일 (서버 ~/snip-monitoring/secrets/, 커밋하지 않는다)
  AGENT_TOKEN_FILE     Alertmanager → 에이전트 webhook 인증 토큰
                       (기본 /run/secrets/ops_agent_token)
  MCP_TOKEN_FILE       에이전트 → MCP 서버 인증 토큰. #28 과 같은 파일
                       (기본 /run/secrets/ops_mcp_token)
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

MIN_TOKEN_LENGTH = 32


class ConfigError(Exception):
    """설정이 빠졌거나 잘못됨. main() 이 받아서 시작을 멈춘다."""


@dataclass(frozen=True)
class Settings:
    # repr=False: 설정을 로그에 찍어도 비밀값이 나오지 않게 한다.
    anthropic_api_key: str = field(repr=False)
    agent_token: str = field(repr=False)
    mcp_token: str = field(repr=False)
    discord_bot_token: str = field(repr=False)
    discord_channel_id: str
    mcp_url: str = "http://snip-ops-mcp:8000/mcp"
    grafana_url: str | None = None
    alert_cooldown_minutes: float = 60
    analysis_timeout_seconds: float = 180

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        """빠진 값을 하나씩이 아니라 한 번에 모아서 알려 준다."""
        errors: list[str] = []

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                errors.append(f"환경변수 {name} 이(가) 없습니다")
            return value

        def token_file(name: str, default: str) -> str:
            path = env.get(name, default)
            try:
                token = Path(path).read_text(encoding="utf-8").strip()
            except OSError as exc:
                errors.append(f"{name} 파일을 읽지 못했습니다: {path} ({exc.strerror})")
                return ""
            if len(token) < MIN_TOKEN_LENGTH:
                errors.append(f"{name} 의 토큰은 {MIN_TOKEN_LENGTH}자 이상이어야 합니다: {path}")
            return token

        settings = cls(
            anthropic_api_key=required("ANTHROPIC_API_KEY"),
            agent_token=token_file("AGENT_TOKEN_FILE", "/run/secrets/ops_agent_token"),
            mcp_token=token_file("MCP_TOKEN_FILE", "/run/secrets/ops_mcp_token"),
            discord_bot_token=required("DISCORD_BOT_TOKEN"),
            discord_channel_id=required("DISCORD_CHANNEL_ID"),
            mcp_url=env.get("MCP_URL", "").strip() or cls.mcp_url,
            grafana_url=env.get("GRAFANA_URL", "").strip().rstrip("/") or None,
            alert_cooldown_minutes=_positive_number(
                env, "ALERT_COOLDOWN_MINUTES", cls.alert_cooldown_minutes, errors
            ),
            analysis_timeout_seconds=_positive_number(
                env, "ANALYSIS_TIMEOUT_SECONDS", cls.analysis_timeout_seconds, errors
            ),
        )
        if settings.discord_channel_id and not settings.discord_channel_id.isdigit():
            errors.append("DISCORD_CHANNEL_ID 는 숫자여야 합니다")
        if errors:
            raise ConfigError("\n".join(errors))
        return settings


def _positive_number(env: Mapping[str, str], name: str, default: float, errors: list[str]) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if value <= 0:
        errors.append(f"{name} 는 0보다 큰 숫자여야 합니다: {raw}")
        return default
    return value
