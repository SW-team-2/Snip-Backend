"""리다이렉트 조회 캐시 (Redis). REDIS_URL 이 비어 있으면 꺼지고 지금처럼 DB 만 쓴다.

리다이렉트(GET /{code})는 요청의 90% 를 차지하고, 매번 urls 를 코드로 조회한다.
API Pod 가 여러 개여도 같은 Redis 를 보므로 삭제 즉시 모든 Pod 에서 캐시가 사라진다.

  키   snip:link:<code>
  값   {"id", "original_url", "expires_at", "deleted"} JSON
  TTL  REDIRECT_CACHE_SECONDS (기본 300초)

없는 코드(404)는 저장하지 않는다. 무작위 코드를 대량으로 보내는 요청이 Redis 를 채우지 못하게 한다.
만료는 저장해 둔 expires_at 으로 요청마다 다시 판단하므로 TTL 과 관계없이 제때 410 이 된다.

Redis 가 느리거나 죽어도 리다이렉트는 DB 로 계속 동작한다 (fail-open).
실패하면 RETRY_AFTER_SECONDS 동안 Redis 를 건너뛰어, 장애 중에 요청마다 타임아웃을 기다리지 않는다.
"""

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Protocol

from fastapi import Depends

from app.core.config import get_settings
from app.core.metrics import REDIRECT_CACHE

log = logging.getLogger("snip.cache")

KEY_PREFIX = "snip:link:"
# 같은 서버 안 네트워크라 정상이면 1ms 안쪽이다. 이보다 느리면 DB 로 가는 편이 낫다.
SOCKET_TIMEOUT_SECONDS = 0.1
RETRY_AFTER_SECONDS = 10.0


@dataclass(frozen=True)
class CachedLink:
    """리다이렉트 판단에 필요한 값만. link_status() 는 expires_at 만 본다."""

    id: int
    original_url: str
    expires_at: datetime | None
    deleted: bool


class RedisLike(Protocol):
    def get(self, name: str) -> bytes | str | None: ...
    def set(self, name: str, value: str, ex: int | None = None) -> object: ...
    def delete(self, *names: str) -> object: ...


class LinkCache:
    def __init__(
        self,
        client: RedisLike,
        ttl_seconds: int,
        clock=time.monotonic,
    ):
        self.client = client
        self.ttl = ttl_seconds
        self.clock = clock
        self._skip_until = 0.0
        self._lock = threading.Lock()

    def get(self, code: str) -> CachedLink | None:
        if self._skipping():
            REDIRECT_CACHE.labels("skipped").inc()
            return None
        try:
            raw = self.client.get(KEY_PREFIX + code)
        except Exception as exc:
            self._failed("get", exc)
            return None
        if raw is None:
            REDIRECT_CACHE.labels("miss").inc()
            return None
        try:
            data = json.loads(raw)
            link = CachedLink(
                id=int(data["id"]),
                original_url=str(data["original_url"]),
                expires_at=(
                    datetime.fromisoformat(data["expires_at"]) if data["expires_at"] else None
                ),
                deleted=bool(data["deleted"]),
            )
        except (ValueError, KeyError, TypeError):
            # 형식이 바뀐 옛 값 등. 지우고 DB 에서 다시 채운다.
            log.warning("invalid cache entry dropped: code=%s", code)
            self.invalidate(code)
            REDIRECT_CACHE.labels("miss").inc()
            return None
        REDIRECT_CACHE.labels("hit").inc()
        return link

    def put(self, code: str, link: CachedLink) -> None:
        if self._skipping():
            return
        value = json.dumps(
            {
                "id": link.id,
                "original_url": link.original_url,
                "expires_at": link.expires_at.isoformat() if link.expires_at else None,
                "deleted": link.deleted,
            }
        )
        try:
            self.client.set(KEY_PREFIX + code, value, ex=self.ttl)
        except Exception as exc:
            self._failed("set", exc)

    def invalidate(self, code: str) -> None:
        """삭제 직후 호출한다. 실패해도 TTL 이 지나면 사라진다 (최대 TTL 만큼 늦게 410)."""
        try:
            self.client.delete(KEY_PREFIX + code)
        except Exception as exc:
            self._failed("delete", exc)

    def _skipping(self) -> bool:
        return self.clock() < self._skip_until

    def _failed(self, op: str, exc: Exception) -> None:
        REDIRECT_CACHE.labels("error").inc()
        with self._lock:
            first = not self._skipping()
            self._skip_until = self.clock() + RETRY_AFTER_SECONDS
        if first:
            # 건너뛰는 동안에는 같은 경고를 반복해서 남기지 않는다.
            log.warning(
                "redis %s failed, using DB only for %.0fs: %s: %s",
                op,
                RETRY_AFTER_SECONDS,
                type(exc).__name__,
                exc,
            )


_cache: LinkCache | None = None
_cache_ready = False


def get_link_cache() -> LinkCache | None:
    """REDIS_URL 이 없으면 None (캐시 꺼짐). 처음 호출할 때 한 번만 만든다."""
    global _cache, _cache_ready
    if not _cache_ready:
        settings = get_settings()
        if settings.redis_url:
            import redis  # REDIS_URL 을 쓰는 환경에서만 필요하다

            client = redis.Redis.from_url(
                settings.redis_url,
                socket_timeout=SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
            )
            _cache = LinkCache(client, settings.redirect_cache_seconds)
        _cache_ready = True
    return _cache


LinkCacheDep = Annotated[LinkCache | None, Depends(get_link_cache)]
