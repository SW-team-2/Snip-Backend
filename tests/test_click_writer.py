"""클릭 Write-behind: 큐 적재 → click-writer 묶음 저장, 중복 방지, 실패 시 재처리,
큐 장애 시 DB 직접 저장."""

from datetime import datetime

import fakeredis
import pytest

from app.main import app
from app.models import Click, Url, User
from app.services import click_queue as queue_module
from app.services.click_queue import FIELD, GROUP, STREAM, ClickQueue, get_click_queue
from app.workers import click_writer
from app.workers.click_writer import Writer, ensure_group, process

CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)


@pytest.fixture
def redis():
    return fakeredis.FakeRedis()


@pytest.fixture
def url(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    url = Url(user_id=user.id, code="sogang", original_url="https://www.sogang.ac.kr/")
    db_session.add(url)
    db_session.commit()
    return url


@pytest.fixture
def writer(redis, session_factory):
    ensure_group(redis)
    return Writer(redis, session_factory, consumer="w1")


def row(url_id, **kw):
    return {
        "url_id": url_id,
        "clicked_at": datetime(2026, 11, 30, 12, 0, 0),
        "referrer": "instagram.com",
        "device": "mobile",
        "browser": "Chrome",
        "visitor_hash": "h" * 64,
        **kw,
    }


def clicks(db_session):
    db_session.expire_all()
    return db_session.query(Click).order_by(Click.id).all()


def test_queued_clicks_are_saved_in_one_batch_and_removed(redis, writer, db_session, url):
    queue = ClickQueue(redis)
    for _ in range(3):
        assert queue.enqueue(row(url.id)) is True

    writer.step()

    saved = clicks(db_session)
    assert len(saved) == 3
    assert all(c.event_id for c in saved)
    assert saved[0].referrer == "instagram.com"
    assert saved[0].clicked_at == datetime(2026, 11, 30, 12, 0, 0)
    assert redis.xlen(STREAM) == 0  # 저장 후 지운다
    assert redis.xpending(STREAM, GROUP)["pending"] == 0


def test_in_app_name_survives_the_queue(redis, writer, db_session, url):
    # 유입 앱(referrer_app, #65)도 큐를 거쳐 그대로 저장된다
    ClickQueue(redis).enqueue(row(url.id, referrer=None, referrer_app="KakaoTalk"))

    writer.step()

    (saved,) = clicks(db_session)
    assert saved.referrer_app == "KakaoTalk"


def test_redelivered_event_is_not_saved_twice(redis, session_factory, db_session, url):
    ensure_group(redis)
    ClickQueue(redis).enqueue(row(url.id))
    entries = redis.xreadgroup(GROUP, "w1", {STREAM: ">"})[0][1]

    process(redis, session_factory, entries)
    process(redis, session_factory, entries)  # ACK 전에 죽어 다시 처리된 상황

    assert len(clicks(db_session)) == 1


def test_db_failure_keeps_events_pending_then_another_writer_reclaims(
    redis, session_factory, db_session, url, monkeypatch
):
    ensure_group(redis)
    ClickQueue(redis).enqueue(row(url.id))

    def broken(db, rows):
        raise RuntimeError("db down")

    monkeypatch.setattr(click_writer, "insert_clicks", broken)
    with pytest.raises(RuntimeError):
        Writer(redis, session_factory, consumer="dead").step()
    assert redis.xpending(STREAM, GROUP)["pending"] == 1
    assert clicks(db_session) == []

    monkeypatch.undo()
    monkeypatch.setattr(click_writer, "CLAIM_IDLE_MS", 0)
    Writer(redis, session_factory, consumer="alive").step()

    assert len(clicks(db_session)) == 1
    assert redis.xpending(STREAM, GROUP)["pending"] == 0


def test_failed_batch_is_retried_by_same_writer_without_waiting_for_claim(
    redis, writer, db_session, url, monkeypatch
):
    # DB 가 1초 만에 돌아와도 CLAIM_IDLE_MS(60초)를 기다리면 클릭이 그만큼 늦게 저장된다
    # (2026-12-06 dev 측정: 81초). 같은 writer 가 다음 차례에 바로 다시 저장한다.
    ClickQueue(redis).enqueue(row(url.id))

    def broken(db, rows):
        raise RuntimeError("db down")

    monkeypatch.setattr(click_writer, "insert_clicks", broken)
    with pytest.raises(RuntimeError):
        writer.step()
    assert redis.xpending(STREAM, GROUP)["pending"] == 1

    monkeypatch.undo()  # DB 복구. CLAIM_IDLE_MS 는 기본값(60초) 그대로
    writer.step()

    assert len(clicks(db_session)) == 1
    assert redis.xpending(STREAM, GROUP)["pending"] == 0
    assert redis.xlen(STREAM) == 0


def test_event_that_keeps_failing_does_not_block_new_events(
    redis, writer, db_session, url, monkeypatch
):
    # DB 장애가 아니라 데이터 문제로 계속 실패하는 이벤트가 있어도, 그 재시도가 실패한 뒤에는
    # RETRY_OWN_SECONDS 동안 새 이벤트를 처리한다 (큐 전체가 멈추지 않게).
    real_insert = click_writer.insert_clicks

    def insert(db, rows):
        if any(r["referrer"] == "bad" for r in rows):
            raise RuntimeError("bad row")
        real_insert(db, rows)

    monkeypatch.setattr(click_writer, "insert_clicks", insert)
    queue = ClickQueue(redis)
    queue.enqueue(row(url.id, referrer="bad"))
    with pytest.raises(RuntimeError):
        writer.step()  # 새 이벤트로 읽어 실패 → pending
    queue.enqueue(row(url.id, referrer="naver.com"))
    with pytest.raises(RuntimeError):
        writer.step()  # 자기 pending 재시도 실패 → 잠시 쉰다
    writer.step()  # 그동안 새 이벤트는 저장된다

    assert [c.referrer for c in clicks(db_session)] == ["naver.com"]
    assert redis.xpending(STREAM, GROUP)["pending"] == 1  # 실패한 것은 버리지 않고 남는다


def test_pending_event_deleted_from_stream_is_acked_not_retried(redis, writer, db_session, url):
    ClickQueue(redis).enqueue(row(url.id))
    entry_id = redis.xreadgroup(GROUP, "w1", {STREAM: ">"}, count=10)[0][1][0][0]
    redis.xdel(STREAM, entry_id)  # 내용 없이 pending 만 남은 상태

    writer.step()

    assert redis.xpending(STREAM, GROUP)["pending"] == 0
    assert clicks(db_session) == []


def test_invalid_event_is_dropped_without_blocking_others(redis, writer, db_session, url):
    redis.xadd(STREAM, {FIELD: "not-json"})
    ClickQueue(redis).enqueue(row(url.id))

    writer.step()

    assert len(clicks(db_session)) == 1
    assert redis.xlen(STREAM) == 0


def test_click_for_missing_link_is_dropped_without_blocking_others(
    redis, writer, session_factory, db_session, url
):
    # seed.sql · 백업 복원처럼 링크 행이 지워진 뒤, 캐시에 남은 옛 id 로 들어온 클릭
    with session_factory() as db:
        if db.get_bind().dialect.name == "sqlite":  # SQLite 는 외래키 검사가 기본으로 꺼져 있다
            db.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
    queue = ClickQueue(redis)
    queue.enqueue(row(url.id + 999))
    queue.enqueue(row(url.id))

    writer.step()

    saved = clicks(db_session)
    assert [c.url_id for c in saved] == [url.id]
    assert redis.xlen(STREAM) == 0  # 버린 이벤트도 지운다 → 큐가 멈추지 않는다
    assert redis.xpending(STREAM, GROUP)["pending"] == 0


def test_other_integrity_errors_keep_events_pending(redis, writer, db_session, url, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    ClickQueue(redis).enqueue(row(url.id))

    def broken(db, rows):
        raise IntegrityError("insert", {}, Exception("not null violation"))

    monkeypatch.setattr(click_writer, "insert_clicks", broken)
    with pytest.raises(IntegrityError):
        writer.step()
    assert redis.xpending(STREAM, GROUP)["pending"] == 1  # 버리지 않고 다시 시도한다


def test_enqueue_failure_falls_back_and_backs_off():
    class Down:
        calls = 0

        def xadd(self, *a, **kw):
            Down.calls += 1
            raise ConnectionError("redis down")

    now = [0.0]
    queue = ClickQueue(Down(), clock=lambda: now[0])
    assert queue.enqueue(row(1)) is False
    assert queue.enqueue(row(1)) is False
    assert Down.calls == 1  # 실패 직후에는 Redis 를 부르지 않는다
    now[0] = queue_module.RETRY_AFTER_SECONDS + 1
    queue.enqueue(row(1))
    assert Down.calls == 2


# --- 리다이렉트와 연결 ----------------------------------------------------


@pytest.fixture
def stream_client(client, redis):
    app.dependency_overrides[get_click_queue] = lambda: ClickQueue(redis)
    return client


def test_redirect_queues_click_instead_of_inserting(stream_client, redis, db_session, url):
    res = stream_client.get("/sogang", headers={"User-Agent": CHROME}, follow_redirects=False)

    assert res.status_code == 302
    assert clicks(db_session) == []  # 아직 DB 에는 없다
    assert redis.xlen(STREAM) == 1
    (_, fields), *_ = redis.xrange(STREAM)
    assert b"visitor_hash" in fields[FIELD.encode()]
    assert b"127.0.0.1" not in fields[FIELD.encode()]  # 원본 IP 는 큐에도 남기지 않는다


def test_redirect_writes_directly_when_queue_is_down(client, db_session, url):
    class Down:
        def xadd(self, *a, **kw):
            raise ConnectionError("redis down")

    app.dependency_overrides[get_click_queue] = lambda: ClickQueue(Down())

    client.get("/sogang", headers={"User-Agent": CHROME}, follow_redirects=False)

    saved = clicks(db_session)
    assert len(saved) == 1
    assert saved[0].event_id is None


def test_queue_is_off_by_default(monkeypatch):
    monkeypatch.setattr(queue_module, "_queue", None)
    monkeypatch.setattr(queue_module, "_queue_ready", False)
    assert get_click_queue() is None
