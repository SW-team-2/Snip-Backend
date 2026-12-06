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


def test_read_host_swaps_only_host(monkeypatch):
    from app.core import db as db_module

    s = settings(
        database_url="postgresql://snip:p%40ss@db:5432/snip",
        database_read_host="snip-pg-ro",
    )
    monkeypatch.setattr(db_module, "get_settings", lambda: s)
    url = db_module._read_engine().url
    assert (url.host, url.username, url.password, url.database, url.port) == (
        "snip-pg-ro",
        "snip",
        "p@ss",
        "snip",
        5432,
    )


def test_read_engine_is_primary_without_read_host(monkeypatch):
    from app.core import db as db_module

    monkeypatch.setattr(db_module, "get_settings", lambda: settings())
    assert db_module._read_engine() is db_module.engine


def test_read_session_falls_back_to_primary_when_replica_is_down(monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.core import db as db_module

    class DownEngine:
        calls = 0

        def connect(self):
            DownEngine.calls += 1
            raise OperationalError("connect", {}, Exception("could not translate host name"))

    now = [0.0]
    monkeypatch.setattr(db_module, "read_engine", DownEngine())
    monkeypatch.setattr(db_module, "_read_backoff", Backoff(30, clock=lambda: now[0]))

    for _ in range(2):
        gen = db_module.get_read_db()
        session = next(gen)
        assert session.get_bind() is db_module.engine  # primary
        gen.close()
    assert DownEngine.calls == 1  # 실패 뒤에는 잠시 replica 를 시도하지 않는다

    now[0] = 31
    gen = db_module.get_read_db()
    next(gen)
    gen.close()
    assert DownEngine.calls == 2
