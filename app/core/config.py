from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://snip:snip@localhost:5432/snip"
    short_base_url: str = "http://localhost:8000"
    # 방문자 해시 salt. 주 단위로 교체한다 (순 방문자는 주차별 집계).
    visitor_hash_salt: str = "change-me"
    # 집계 기준 시간대. 주 경계와 요일 라벨 계산에 사용.
    tz_display: str = "Asia/Seoul"

    version: str = "0.2.0"


settings = Settings()
