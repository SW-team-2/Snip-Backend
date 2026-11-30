"""Redis 접속 방식 선택: Sentinel 우선, 없으면 REDIS_URL, 둘 다 없으면 꺼짐."""

from redis import Redis

from app.core.config import Settings
from app.core.redis import Backoff, make_redis, redis_enabled


def settings(**kw) -> Settings:
    return Settings(visitor_hash_salt="s", **kw)


def test_disabled_without_settings():
    s = settings()
    assert not redis_enabled(s)
    assert make_redis(s) is None


def test_sentinel_is_preferred_and_parsed():
    s = settings(
        redis_sentinels="snip-redis-sentinel:26379, other:26380",
        redis_master_name="snip",
        redis_url="redis://ignored:6379/0",
    )
    client = make_redis(s, timeout=5)

    pool = client.connection_pool
    assert pool.service_name == "snip"
    assert pool.sentinel_manager.sentinels[0].connection_pool.connection_kwargs["host"] == (
        "snip-redis-sentinel"
    )
    assert pool.sentinel_manager.sentinels[1].connection_pool.connection_kwargs["port"] == 26380
    assert pool.connection_kwargs["socket_timeout"] == 5


def test_url_when_no_sentinel():
    client = make_redis(settings(redis_url="redis://localhost:6390/2"))
    assert isinstance(client, Redis)
    assert client.connection_pool.connection_kwargs["port"] == 6390


def test_backoff_trips_once_and_expires():
    now = [0.0]
    b = Backoff(10, clock=lambda: now[0])
    assert not b.active()
    assert b.trip() is True
    assert b.trip() is False  # 이미 건너뛰는 중
    now[0] = 11
    assert not b.active()
