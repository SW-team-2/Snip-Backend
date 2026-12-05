"""Redis 연결. 리다이렉트 캐시(app/core/cache.py)와 클릭 큐(app/services/click_queue.py)
가 같이 쓴다.

접속 방식은 설정으로 고른다 (둘 다 비면 Redis 를 쓰지 않는다).
  REDIS_SENTINELS    "host:port,host:port"  Sentinel 에 현재 master 를 물어 접속 (쿠버네티스)
  REDIS_MASTER_NAME  Sentinel 이 감시하는 master 이름 (기본 snip)
  REDIS_URL          redis://host:port/db   Redis 하나에 바로 접속 (로컬 개발)

Sentinel 방식은 master 가 바뀌면(failover) 다음 명령부터 새 master 로 다시 접속한다.
"""

import threading
import time

from app.core.config import Settings

# 같은 클러스터 안이라 정상이면 1ms 안쪽이다.
# 요청 경로(캐시 · 큐)에서는 이보다 느리면 DB 로 가는 편이 낫다.
REQUEST_TIMEOUT_SECONDS = 0.1


def redis_enabled(settings: Settings) -> bool:
    return bool(settings.redis_sentinels or settings.redis_url)


def make_redis(settings: Settings, timeout: float = REQUEST_TIMEOUT_SECONDS):
    """Redis 클라이언트. 설정이 없으면 None.

    timeout: 명령 하나의 소켓 제한 시간. 블로킹 읽기(XREADGROUP BLOCK)를 쓰는 쪽은 그보다 길게 준다.
    """
    import redis  # Redis 를 쓰는 환경에서만 필요하다
    from redis.sentinel import Sentinel

    if settings.redis_sentinels:
        hosts = []
        for item in settings.redis_sentinels.split(","):
            host, _, port = item.strip().rpartition(":")
            hosts.append((host, int(port)))
        sentinel = Sentinel(
            hosts,
            socket_timeout=REQUEST_TIMEOUT_SECONDS,
            sentinel_kwargs={"socket_timeout": REQUEST_TIMEOUT_SECONDS},
        )
        return sentinel.master_for(
            settings.redis_master_name,
            socket_timeout=timeout,
            socket_connect_timeout=REQUEST_TIMEOUT_SECONDS,
        )
    if settings.redis_url:
        return redis.Redis.from_url(
            settings.redis_url,
            socket_timeout=timeout,
            socket_connect_timeout=REQUEST_TIMEOUT_SECONDS,
        )
    return None


class Backoff:
    """Redis 호출이 실패하면 잠시 Redis 를 건너뛰게 한다.

    장애 중에 요청마다 타임아웃을 기다리지 않게 하고, 경고 로그도 실패가 시작될 때 한 번만 남긴다.
    """

    def __init__(self, seconds: float, clock=time.monotonic):
        self.seconds = seconds
        self.clock = clock
        self._until = 0.0
        self._lock = threading.Lock()

    def active(self) -> bool:
        return self.clock() < self._until

    def trip(self) -> bool:
        """건너뛰기를 시작(또는 연장)한다. 새로 시작했으면 True."""
        with self._lock:
            first = not self.active()
            self._until = self.clock() + self.seconds
        return first
