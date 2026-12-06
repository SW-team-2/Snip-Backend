"""리다이렉트 캐시: 적중 시 DB 를 조회하지 않음, 삭제 즉시 반영, Redis 장애 시 DB 로 계속 동작."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.core import cache as cache_module
from app.core.cache import KEY_PREFIX, LinkCache, get_link_cache
from app.core.metrics import REDIRECT_CACHE
from app.main import app
from app.models import Url, User

ORIGINAL = "https://www.sogang.ac.kr/"


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}
        self.down = False
        self.calls = 0

    def _check(self):
        self.calls += 1
        if self.down:
            raise ConnectionError("redis down")

    def get(self, name):
        self._check()
        return self.data.get(name)

    def set(self, name, value, ex=None):
        self._check()
        self.data[name] = value
        self.ttl[name] = ex

    def delete(self, *names):
        self._check()
        for n in names:
            self.data.pop(n, None)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def redis():
    return FakeRedis()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cached_client(client, redis, clock):
    link_cache = LinkCache(redis, ttl_seconds=300, clock=clock)
    app.dependency_overrides[get_link_cache] = lambda: link_cache
    return client


@pytest.fixture
def user(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def make_url(db_session, user):
    def _make(code="sogang", **kwargs):
        url = Url(user_id=user.id, code=code, original_url=ORIGINAL, **kwargs)
        db_session.add(url)
        db_session.commit()
        return url

    return _make


@pytest.fixture
def url_queries(db_session):
    """urls 테이블 SELECT 횟수."""
    seen: list[str] = []
    engine = db_session.get_bind()

    def on_execute(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT") and "FROM urls" in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", on_execute)
    yield seen
    event.remove(engine, "before_cursor_execute", on_execute)


def get(client, path):
    return client.get(path, follow_redirects=False)


def count(result):
    return REDIRECT_CACHE.labels(result)._value.get()


def test_second_visit_is_served_from_cache_without_db_lookup(cached_client, make_url, url_queries):
    make_url()
    hits = count("hit")

    first = get(cached_client, "/sogang")
    queries_after_first = len(url_queries)
    second = get(cached_client, "/sogang")

    assert first.status_code == second.status_code == 302
    assert second.headers["location"] == ORIGINAL
    assert queries_after_first == 1
    assert len(url_queries) == 1  # 두 번째는 DB 를 보지 않는다
    assert count("hit") == hits + 1


def test_cache_hit_still_records_click(cached_client, db_session, make_url):
    from app.models import Click

    url = make_url()
    get(cached_client, "/sogang")
    get(cached_client, "/sogang")

    assert db_session.query(Click).filter_by(url_id=url.id).count() == 2


def test_entry_has_ttl(cached_client, redis, make_url):
    make_url()
    get(cached_client, "/sogang")
    assert redis.ttl[KEY_PREFIX + "sogang"] == 300


def test_unknown_code_is_not_cached(cached_client, redis):
    assert get(cached_client, "/nothere").status_code == 404
    assert redis.data == {}


def test_delete_invalidates_cache_immediately(cached_client, redis, make_url, user):
    url = make_url()
    assert get(cached_client, "/sogang").status_code == 302
    assert KEY_PREFIX + "sogang" in redis.data

    res = cached_client.delete(f"/api/links/{url.id}", headers={"X-User-Id": str(user.id)})

    assert res.status_code == 204
    assert KEY_PREFIX + "sogang" not in redis.data
    assert get(cached_client, "/sogang").status_code == 410


def test_patch_expiry_invalidates_cache(cached_client, redis, make_url, user):
    # 만료된 링크(410)를 연장하면 캐시를 비워 바로 302 가 된다 (#123).
    now = datetime.now(UTC).replace(tzinfo=None)
    url = make_url(expires_at=now - timedelta(days=1))
    assert get(cached_client, "/sogang").status_code == 410

    future = (now + timedelta(days=1)).isoformat() + "Z"
    res = cached_client.patch(
        f"/api/links/{url.id}", json={"expiresAt": future}, headers={"X-User-Id": str(user.id)}
    )

    assert res.status_code == 200
    assert KEY_PREFIX + "sogang" not in redis.data
    assert get(cached_client, "/sogang").status_code == 302


def test_patch_name_only_keeps_cache(cached_client, redis, make_url, user):
    url = make_url()
    assert get(cached_client, "/sogang").status_code == 302

    cached_client.patch(
        f"/api/links/{url.id}", json={"name": "이름"}, headers={"X-User-Id": str(user.id)}
    )

    assert KEY_PREFIX + "sogang" in redis.data


def test_cached_link_expires_on_time(cached_client, make_url):
    # 캐시에 담긴 뒤 만료 시각이 지나도, TTL 과 관계없이 저장된 expires_at 으로 다시 판단한다.
    make_url(expires_at=datetime.utcnow() + timedelta(seconds=1))
    link_cache = app.dependency_overrides[get_link_cache]()
    assert get(cached_client, "/sogang").status_code == 302

    entry = link_cache.get("sogang")
    past = cache_module.CachedLink(
        id=entry.id,
        original_url=entry.original_url,
        expires_at=datetime.utcnow() - timedelta(seconds=1),
        deleted=False,
    )
    link_cache.put("sogang", past)  # 시간이 흐른 것과 같은 상태

    assert get(cached_client, "/sogang").status_code == 410


def test_redis_down_falls_back_to_db_and_backs_off(cached_client, redis, clock, make_url):
    make_url()
    redis.down = True
    errors = count("error")

    assert get(cached_client, "/sogang").status_code == 302
    calls = redis.calls
    assert get(cached_client, "/sogang").status_code == 302

    assert count("error") == errors + 1
    assert redis.calls == calls  # 실패 직후에는 Redis 를 부르지 않는다

    redis.down = False
    clock.now += cache_module.RETRY_AFTER_SECONDS + 1
    assert get(cached_client, "/sogang").status_code == 302
    assert redis.calls > calls  # 시간이 지나면 다시 쓴다


def test_corrupt_entry_is_dropped_and_refilled(cached_client, redis, make_url):
    make_url()
    redis.data[KEY_PREFIX + "sogang"] = "not-json"

    assert get(cached_client, "/sogang").status_code == 302
    assert redis.data[KEY_PREFIX + "sogang"] != "not-json"


def test_cache_is_off_without_redis_url(monkeypatch):
    monkeypatch.setattr(cache_module, "_cache", None)
    monkeypatch.setattr(cache_module, "_cache_ready", False)
    assert get_link_cache() is None
