from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://snip:snip@localhost:5432/snip"
    # 읽기 전용 replica 호스트 (DB 복제, ops/k8s/app/base/db.yaml 의 snip-pg-ro).
    # 통계 API 만 쓴다. 계정 · DB 이름은 DATABASE_URL 과 같고 호스트만 바꾼다.
    # 비우면 primary 를 쓴다.
    database_read_host: str = ""
    # DB 연결 풀 크기 (프로세스마다). 동시 처리 요청 제한(MAX_CONCURRENT_REQUESTS)은 이 둘의 합이다.
    # 기본값은 SQLAlchemy 기본값과 같다. uvicorn worker 를 여러 개 띄울 때(WEB_CONCURRENCY) 줄여서
    # Pod 하나가 여는 연결 수를 같게 유지한다 (ops/k8s/app/stage.sh workers).
    db_pool_size: int = 5
    db_max_overflow: int = 10
    short_base_url: str = "http://localhost:8000"
    # 주 단위로 교체하는 비밀값이므로 기본값을 두지 않는다.
    visitor_hash_salt: str
    tz_display: str = "Asia/Seoul"
    # 브라우저에서 API 를 호출할 프론트엔드 주소. 여러 개면 쉼표로 구분한다.
    cors_origins: str = "http://localhost:3000"
    # json: 운영(Loki 수집용, 한 줄에 JSON 하나) / text: 로컬에서 읽기 쉬운 형식
    log_format: Literal["json", "text"] = "json"
    log_level: str = "INFO"
    # 배포 시 Jenkins 가 .env 에 넣는 이미지 이름. 태그를 snip_build_info 메트릭에 싣는다.
    app_image: str = ""
    # AI 요약(Claude API). 키가 없어도 앱은 정상 기동하고, 요약 API 만 503 을 준다.
    anthropic_api_key: str = ""
    summary_model: str = "claude-sonnet-5-5"
    # 같은 링크의 요약을 다시 만들지 않고 돌려주는 시간(초). 호출 비용을 줄인다.
    summary_cache_seconds: int = 1800
    # Redis (app/core/redis.py). 둘 다 비워 두면 캐시 · 클릭 큐 없이 DB 만 쓴다.
    # 쿠버네티스는 Sentinel(REDIS_SENTINELS), 로컬은 Redis 하나(REDIS_URL).
    redis_sentinels: str = ""
    redis_master_name: str = "snip"
    redis_url: str = ""
    redirect_cache_seconds: int = 300
    # 클릭 저장 방식. direct: 리다이렉트마다 DB 에 INSERT / stream: Redis Stream 에 넣고
    # click-writer 가 묶어서 저장 (Write-behind, app/services/click_queue.py).
    # stream 은 Redis 가 필요하다.
    click_write_mode: Literal["direct", "stream"] = "direct"
    # IP 별 요청 제한(#75). IP 는 request.client.host 이고, 프록시 뒤에서는 uvicorn 의
    # FORWARDED_ALLOW_IPS 가 맞게 설정돼 있어야 방문자마다 다른 IP 로 보인다.
    # 그 전에 켜면 모든 방문자가 프록시 IP 하나로 묶여 함께 막히므로 기본은 끈다.
    rate_limit_enabled: bool = False
    rate_limit_redirect_rps: float = 10  # GET /{code}: IP 당 초당 요청 수
    rate_limit_redirect_burst: int = 20
    rate_limit_api_rps: float = 20  # /api/*: IP 당 초당 요청 수
    rate_limit_api_burst: int = 40
    # /{code} 404 가 SCAN_WINDOW 초 안에 SCAN_404_LIMIT 번 → 그 IP 의 /{code} 를 SCAN_BLOCK 초 차단
    rate_limit_scan_404_limit: int = 20
    rate_limit_scan_window_seconds: int = 60
    rate_limit_scan_block_seconds: int = 600
    # 분산 트레이스(app/core/tracing.py). 수집 주소가 비어 있으면 끈다.
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "snip-api"
    otel_traces_sampler_arg: float = 1.0
    # prod / dev. Jenkins 가 배포 대상에 맞게 .env 에 넣는다. 트레이스의 환경 구분에 쓴다.
    deploy_env: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
