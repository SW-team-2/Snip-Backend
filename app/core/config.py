from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://snip:snip@localhost:5432/snip"
    short_base_url: str = "http://localhost:8000"
    # 주 단위로 교체하는 비밀값이므로 기본값을 두지 않는다.
    visitor_hash_salt: str
    tz_display: str = "Asia/Seoul"


@lru_cache
def get_settings() -> Settings:
    return Settings()
