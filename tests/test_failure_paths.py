"""외부 의존(Claude API, DB, 시각)을 가짜로 바꿔 장애·실패 경로를 검사한다 (#89)."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import anthropic
import httpx2  # anthropic SDK 가 쓰는 HTTP 클라이언트. SDK 예외를 만들 때 필요하다.
import pytest
from sqlalchemy.exc import OperationalError

from app.api import summary as summary_api
from app.core import db as core_db
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.metrics import REGISTRY
from app.main import app
from app.models import Click, Url, User
from app.services import analytics, clicks
from app.services import summary as summary_service

KST = ZoneInfo("Asia/Seoul")


@pytest.fixture(autouse=True)
def fresh_cache():
    summary_service.clear_cache()
    yield
    summary_service.clear_cache()


@pytest.fixture
def me(db_session):
    user = User(username="장애테스트")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def link(db_session, me):
    url = Url(user_id=me.id, code="fail01", original_url="https://www.sogang.ac.kr")
    db_session.add(url)
    db_session.commit()
    return url


def _headers(user: User) -> dict:
    return {"X-User-Id": str(user.id)}


def _unhandled(exc_type: str) -> float:
    return (
        REGISTRY.get_sample_value("snip_unhandled_exceptions_total", {"exc_type": exc_type}) or 0.0
    )


def _click_failures() -> float:
    return REGISTRY.get_sample_value("snip_click_record_failures_total") or 0.0


def _db_down(*args, **kwargs):
    raise OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly"))


# 닉네임 동시 등록 (services/users.py) 은 tests/test_users.py


# ---------- 요약 캐시 (services/summary.py) ----------


def test_full_cache_evicts_entry_expiring_first(monkeypatch):
    monkeypatch.setattr(summary_service, "CACHE_MAX_ENTRIES", 2)
    created = datetime(2026, 12, 1)
    summary_service._cache_put(1, now=0, ttl=100, text="a", created=created)  # 만료 100
    summary_service._cache_put(2, now=0, ttl=50, text="b", created=created)  # 가장 먼저 만료

    summary_service._cache_put(3, now=0, ttl=100, text="c", created=created)

    assert summary_service._cache_get(2, 0) is None
    assert summary_service._cache_get(1, 0) == ("a", created)
    assert summary_service._cache_get(3, 0) == ("c", created)


def test_full_cache_updates_existing_key_without_eviction(monkeypatch):
    monkeypatch.setattr(summary_service, "CACHE_MAX_ENTRIES", 2)
    created = datetime(2026, 12, 1)
    summary_service._cache_put(1, now=0, ttl=100, text="a", created=created)
    summary_service._cache_put(2, now=0, ttl=50, text="b", created=created)

    summary_service._cache_put(2, now=0, ttl=100, text="b2", created=created)

    assert summary_service._cache_get(1, 0) == ("a", created)
    assert summary_service._cache_get(2, 0) == ("b2", created)


@pytest.mark.parametrize("ttl", [0, -1])
def test_non_positive_ttl_is_not_cached(ttl):
    summary_service._cache_put(1, now=0, ttl=ttl, text="a", created=datetime(2026, 12, 1))

    assert summary_service._cache_get(1, 0) is None


def test_summary_not_cached_when_ttl_is_zero(
    client, db_session, me, link, fake_claude, monkeypatch
):
    monkeypatch.setattr(get_settings(), "summary_cache_seconds", 0)
    db_session.add(Click(url_id=link.id, clicked_at=datetime.now(UTC).replace(tzinfo=None)))
    db_session.commit()

    client.post(f"/api/links/{link.id}/summary", headers=_headers(me))
    client.post(f"/api/links/{link.id}/summary", headers=_headers(me))

    assert len(fake_claude.calls) == 2


# ---------- 원본 URL 호스트 (services/summary.py) ----------


@pytest.mark.parametrize("original_url", ["http://[::1", "https://[bad-ipv6]/x"])
def test_unparsable_link_url_has_no_host(original_url):
    assert summary_service._link_host(Url(original_url=original_url)) is None


# ---------- Claude 클라이언트 생성 (api/summary.py) ----------


@pytest.fixture
def fresh_client_cache():
    summary_api._client_for.cache_clear()
    yield
    summary_api._client_for.cache_clear()


def test_client_is_created_once_per_api_key(monkeypatch, fresh_client_cache):
    made = []

    def fake_make_client(api_key):
        made.append(api_key)
        return object()

    monkeypatch.setattr(summary_service, "make_client", fake_make_client)
    monkeypatch.setattr(get_settings(), "anthropic_api_key", "sk-ant-test")

    first = summary_api.get_claude_client()
    second = summary_api.get_claude_client()

    assert first is second
    assert made == ["sk-ant-test"]


def test_no_api_key_means_no_client(monkeypatch, fresh_client_cache):
    monkeypatch.setattr(get_settings(), "anthropic_api_key", "")

    assert summary_api.get_claude_client() is None


def test_make_client_builds_anthropic_client_without_calling_api():
    client = summary_service.make_client("sk-ant-test")

    assert isinstance(client, anthropic.Anthropic)
    assert client.max_retries == 1


# ---------- 세션 정리 (core/db.py) ----------


class _TrackedSession:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_get_db_closes_session_after_request(monkeypatch):
    session = _TrackedSession()
    monkeypatch.setattr(core_db, "SessionLocal", lambda: session)

    gen = core_db.get_db()
    assert next(gen) is session
    with pytest.raises(StopIteration):
        next(gen)

    assert session.closed


def test_get_db_closes_session_on_error(monkeypatch):
    session = _TrackedSession()
    monkeypatch.setattr(core_db, "SessionLocal", lambda: session)

    gen = core_db.get_db()
    next(gen)
    with pytest.raises(RuntimeError):
        gen.throw(RuntimeError("handler failed"))

    assert session.closed


# ---------- Claude 오류 유형별 (401 · 429 · 시간 초과) ----------

_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _status_error(cls, status: int, message: str):
    return cls(message, response=httpx2.Response(status, request=_REQUEST), body=None)


@pytest.mark.parametrize(
    "error",
    [
        _status_error(anthropic.AuthenticationError, 401, "invalid x-api-key"),
        _status_error(anthropic.RateLimitError, 429, "rate_limit_error"),
        anthropic.APITimeoutError(request=_REQUEST),
        anthropic.APIConnectionError(request=_REQUEST),
    ],
    ids=["401-expired-key", "429-rate-limit", "timeout", "connection"],
)
def test_claude_errors_become_503_and_are_not_cached(
    client, db_session, me, link, fake_claude, error
):
    db_session.add(Click(url_id=link.id, clicked_at=datetime.now(UTC).replace(tzinfo=None)))
    db_session.commit()
    fake_claude.error = error

    res = client.post(f"/api/links/{link.id}/summary", headers=_headers(me))

    assert res.status_code == 503
    assert res.json() == {
        "error": {
            "code": "SUMMARY_UNAVAILABLE",
            "message": "AI 요약을 만들지 못했어요. 잠시 후 다시 시도해 주세요.",
            "field": None,
        }
    }
    # 실패는 캐시하지 않는다: 복구되면 바로 다시 호출한다
    fake_claude.error = None
    retry = client.post(f"/api/links/{link.id}/summary", headers=_headers(me))
    assert retry.status_code == 200
    assert len(fake_claude.calls) == 2


# ---------- DB 장애 → 500 INTERNAL_ERROR ----------

INTERNAL_ERROR = {
    "error": {"code": "INTERNAL_ERROR", "message": "서버 오류가 발생했습니다.", "field": None}
}


def test_db_commit_failure_returns_500_and_is_counted(client, db_session, me, monkeypatch):
    before = _unhandled("OperationalError")
    monkeypatch.setattr(db_session, "commit", _db_down)

    res = client.post(
        "/api/links", json={"originalUrl": "https://example.com"}, headers=_headers(me)
    )

    assert res.status_code == 500
    assert res.json() == INTERNAL_ERROR
    assert _unhandled("OperationalError") == before + 1


def test_db_connection_lost_returns_500_and_is_counted(client, db_session, me, monkeypatch):
    before = _unhandled("OperationalError")
    # 사용자 확인(db.get) 은 통과하고 목록 조회(개수 · 목록)에서 연결이 끊긴 상황
    monkeypatch.setattr(db_session, "scalar", _db_down)
    monkeypatch.setattr(db_session, "scalars", _db_down)
    monkeypatch.setattr(db_session, "execute", _db_down)

    res = client.get("/api/links", headers=_headers(me))

    assert res.status_code == 500
    assert res.json() == INTERNAL_ERROR
    assert _unhandled("OperationalError") == before + 1


def test_db_failure_on_redirect_lookup_returns_500(client, db_session, link, monkeypatch):
    before = _unhandled("OperationalError")
    monkeypatch.setattr(db_session, "scalar", _db_down)
    monkeypatch.setattr(db_session, "scalars", _db_down)
    monkeypatch.setattr(db_session, "execute", _db_down)

    res = client.get(f"/{link.code}", follow_redirects=False)

    assert res.status_code == 500
    assert res.json() == INTERNAL_ERROR
    assert _unhandled("OperationalError") == before + 1


# ---------- 클릭 기록 실패 → 리다이렉트 정상 ----------


class _BrokenClickSession:
    """with session_factory() as db: db.add(...); db.commit() 에서 commit 이 실패한다."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def add(self, obj):
        pass

    commit = staticmethod(_db_down)


def test_click_db_failure_keeps_redirect_and_is_counted(client, db_session, link):
    before = _click_failures()
    app.dependency_overrides[get_session_factory] = lambda: _BrokenClickSession

    res = client.get(f"/{link.code}", follow_redirects=False)

    assert res.status_code == 302
    assert res.headers["location"] == link.original_url
    assert _click_failures() == before + 1
    assert db_session.query(Click).count() == 0


# ---------- 시각 고정: 주 경계 ----------


def _utc(local: datetime) -> datetime:
    """KST 시각 → DB 에 저장하는 시간대 없는 UTC."""
    return local.astimezone(UTC).replace(tzinfo=None)


def test_monday_early_visitor_is_one_unique_visitor(session_factory, db_session, link):
    # #57: 월요일 00~09시 KST 방문 후 같은 주에 다시 와도 순 방문자 1명
    monday = datetime(2026, 11, 30, tzinfo=KST)
    for local in (monday + timedelta(hours=2), monday + timedelta(hours=15)):
        clicks.record_click(
            session_factory,
            url_id=link.id,
            clicked_at=_utc(local),
            ip="1.2.3.4",
            user_agent="Mozilla/5.0",
            referer=None,
        )

    summary = analytics.build(db_session, link.id, now=monday + timedelta(hours=16))["summary"]

    assert summary["total_clicks"]["value"] == 2
    assert summary["unique_visitors"]["value"] == 1


def test_change_rate_uses_exact_same_period_of_last_week(db_session, link):
    # #19: 지난주 같은 기간 = 지난주 월 00:00 KST ~ 정확히 7일 전 지금 (그 시각은 제외)
    now = datetime(2026, 12, 2, 12, 0, tzinfo=KST)  # 수요일 12:00 KST
    this_monday = datetime(2026, 11, 30, tzinfo=KST)
    last_monday = this_monday - timedelta(days=7)
    times = {
        "이번 주 시작": this_monday,
        "지난주 시작": last_monday,
        "7일 전 직전": now - timedelta(days=7, seconds=1),
        "정확히 7일 전 (제외)": now - timedelta(days=7),
        "지지난주 마지막 (제외)": last_monday - timedelta(seconds=1),
    }
    for local in times.values():
        db_session.add(Click(url_id=link.id, clicked_at=_utc(local), visitor_hash="v"))
    db_session.commit()

    total = analytics.build(db_session, link.id, now=now)["summary"]["total_clicks"]

    assert total["value"] == 1
    assert total["change_rate"] == -50.0  # 이번 주 1, 지난주 같은 기간 2


def test_change_rate_at_monday_midnight_compares_empty_periods(db_session, link):
    # 월요일 00:00:00 KST 정각: 이번 주와 지난주 같은 기간 모두 길이 0
    now = datetime(2026, 11, 30, tzinfo=KST)
    for local in (now - timedelta(days=7), now):
        db_session.add(Click(url_id=link.id, clicked_at=_utc(local), visitor_hash="v"))
    db_session.commit()

    summary = analytics.build(db_session, link.id, now=now)["summary"]

    assert summary["total_clicks"]["value"] == 1  # 정각 클릭은 이번 주
    assert summary["total_clicks"]["change_rate"] == 100.0  # 지난주 같은 기간 0
