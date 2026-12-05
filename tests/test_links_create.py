"""POST /api/links. 요청 값 검증 규칙은 test_link_request.py 에서 다룬다."""

import re
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.models import Url, User
from app.services import links as link_service

URL = "https://www.sogang.ac.kr/path?utm_source=instagram"
ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


@pytest.fixture
def user(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def post(client, user):
    def _post(body, user_id=user.id):
        headers = {} if user_id is None else {"X-User-Id": str(user_id)}
        return client.post("/api/links", json=body, headers=headers)

    return _post


def test_create_with_auto_code_201(post, db_session, user):
    res = post({"originalUrl": URL})

    assert res.status_code == 201
    data = res.json()["data"]
    assert set(data) == {
        "id",
        "code",
        "name",
        "shortUrl",
        "originalUrl",
        "createdAt",
        "expiresAt",
        "status",
        "totalClicks",
    }
    assert re.fullmatch(r"[A-Za-z0-9]{6}", data["code"])
    assert data["shortUrl"] == f"{get_settings().short_base_url.rstrip('/')}/{data['code']}"
    assert data["originalUrl"] == URL
    assert ISO_UTC.match(data["createdAt"])
    assert data["expiresAt"] is None
    assert data["status"] == "active"
    assert data["totalClicks"] == 0
    assert data["name"] is None

    saved = db_session.get(Url, data["id"])
    assert saved.user_id == user.id
    assert saved.code == data["code"]


def test_create_with_custom_code_201(post):
    res = post({"originalUrl": URL, "customCode": "sogang"})

    assert res.status_code == 201
    assert res.json()["data"]["code"] == "sogang"
    assert res.json()["data"]["shortUrl"].endswith("/sogang")


def test_name_is_stored_and_returned(post, db_session):
    res = post({"originalUrl": URL, "name": "  인스타 프로필 링크 "})

    assert res.status_code == 201
    data = res.json()["data"]
    assert data["name"] == "인스타 프로필 링크"
    assert db_session.get(Url, data["id"]).name == "인스타 프로필 링크"


@pytest.mark.parametrize("name", [None, "", "   "])
def test_empty_name_is_saved_as_null(post, db_session, name):
    res = post({"originalUrl": URL, "name": name})

    assert res.status_code == 201
    assert res.json()["data"]["name"] is None
    assert db_session.get(Url, res.json()["data"]["id"]).name is None


def test_expires_at_is_stored_and_returned_in_utc(post, db_session):
    res = post({"originalUrl": URL, "expiresAt": "2099-12-31T23:59:59+09:00"})

    data = res.json()["data"]
    assert data["expiresAt"] == "2099-12-31T14:59:59Z"
    assert data["status"] == "active"
    assert db_session.get(Url, data["id"]).expires_at == datetime(2099, 12, 31, 14, 59, 59)


def test_auto_codes_are_unique(post):
    codes = {post({"originalUrl": URL}).json()["data"]["code"] for _ in range(20)}

    assert len(codes) == 20


# --- 409 CODE_ALREADY_EXISTS ---------------------------------------------


CODE_ALREADY_EXISTS = {
    "error": {
        "code": "CODE_ALREADY_EXISTS",
        "message": "이미 사용 중인 코드입니다.",
        "field": "customCode",
    }
}


def test_duplicate_custom_code_409(post, db_session):
    post({"originalUrl": URL, "customCode": "sogang"})

    res = post({"originalUrl": "https://other.com", "customCode": "sogang"})

    assert res.status_code == 409
    assert res.json() == CODE_ALREADY_EXISTS
    assert db_session.query(Url).count() == 1


def test_custom_code_used_by_another_user_409(post, db_session):
    other = User(username="김철수")
    db_session.add(other)
    db_session.commit()
    post({"originalUrl": URL, "customCode": "sogang"}, user_id=other.id)

    res = post({"originalUrl": URL, "customCode": "sogang"})

    assert res.status_code == 409


def test_custom_code_is_case_sensitive(post):
    post({"originalUrl": URL, "customCode": "sogang"})

    res = post({"originalUrl": URL, "customCode": "SoGang"})

    assert res.status_code == 201


def test_custom_code_race_falls_back_to_409(post, db_session, user, monkeypatch):
    # 중복 조회는 통과했지만, 저장 직전에 다른 요청이 같은 코드를 먼저 저장한 상황
    db_session.add(Url(user_id=user.id, code="sogang", original_url=URL))
    db_session.commit()
    monkeypatch.setattr(link_service, "code_exists", lambda db, code: False)

    res = post({"originalUrl": URL, "customCode": "sogang"})

    assert res.status_code == 409
    assert res.json() == CODE_ALREADY_EXISTS


# --- 자동 발급 충돌 ------------------------------------------------------


def test_auto_code_retries_on_collision(post, db_session, user, monkeypatch):
    db_session.add(Url(user_id=user.id, code="taken1", original_url=URL))
    db_session.commit()
    codes = iter(["taken1", "docs00", "fresh1"])
    monkeypatch.setattr(link_service, "generate_code", lambda: next(codes))

    res = post({"originalUrl": URL})

    assert res.status_code == 201
    assert res.json()["data"]["code"] == "docs00"


def test_auto_code_skips_reserved_words(post, monkeypatch):
    # 실제 발급 길이(6자)와 겹치는 예약어는 없지만, 길이가 바뀌어도 걸러지는지 확인한다.
    codes = iter(["docs", "Redoc", "abc123"])
    monkeypatch.setattr(link_service, "generate_code", lambda: next(codes))

    res = post({"originalUrl": URL})

    assert res.json()["data"]["code"] == "abc123"


def test_auto_code_retries_when_insert_collides(post, db_session, user, monkeypatch):
    # 조회는 통과했지만 INSERT 에서 UNIQUE 위반 → 다음 코드로 재시도
    db_session.add(Url(user_id=user.id, code="taken1", original_url=URL))
    db_session.commit()
    codes = iter(["taken1", "fresh1"])
    monkeypatch.setattr(link_service, "generate_code", lambda: next(codes))
    monkeypatch.setattr(link_service, "code_exists", lambda db, code: False)

    res = post({"originalUrl": URL})

    assert res.status_code == 201
    assert res.json()["data"]["code"] == "fresh1"


def test_auto_code_gives_up_after_max_attempts(post, db_session, user, monkeypatch):
    db_session.add(Url(user_id=user.id, code="taken1", original_url=URL))
    db_session.commit()
    monkeypatch.setattr(link_service, "generate_code", lambda: "taken1")

    res = post({"originalUrl": URL})

    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert db_session.query(Url).count() == 1


# --- 401 USER_REQUIRED ---------------------------------------------------


@pytest.mark.parametrize("user_id", [None, 9999, "abc", "null"])
def test_user_required_401(post, db_session, user_id):
    res = post({"originalUrl": URL}, user_id=user_id)

    assert res.status_code == 401
    assert res.json()["error"]["code"] == "USER_REQUIRED"
    assert db_session.query(Url).count() == 0


def test_user_check_comes_before_body_validation(post):
    res = post({"originalUrl": "ftp://bad"}, user_id=None)

    assert res.status_code == 401


# --- 요청 검증이 API 에 연결됐는지 (규칙별 상세는 test_link_request.py) -------


@pytest.mark.parametrize(
    ("body", "status_code", "code"),
    [
        ({"originalUrl": "ftp://example.com"}, 400, "INVALID_URL"),
        ({"originalUrl": URL, "customCode": "ab"}, 400, "INVALID_CODE_FORMAT"),
        ({"originalUrl": URL, "customCode": "docs"}, 409, "CODE_ALREADY_EXISTS"),
        ({"originalUrl": URL, "expiresAt": "2020-01-01T00:00:00Z"}, 422, "VALIDATION_ERROR"),
        ({"originalUrl": URL, "name": "가" * 51}, 422, "VALIDATION_ERROR"),
        ({}, 422, "VALIDATION_ERROR"),
    ],
)
def test_request_validation_is_wired(post, db_session, body, status_code, code):
    res = post(body)

    assert res.status_code == status_code
    assert res.json()["error"]["code"] == code
    assert db_session.query(Url).count() == 0


# --- 상태 계산 -------------------------------------------------------------


def test_link_status():
    now = datetime(2026, 9, 29, 12, 0, 0, tzinfo=UTC)

    def url(expires_at):
        return Url(code="abcd12", original_url=URL, expires_at=expires_at)

    assert link_service.link_status(url(None), now) == "active"
    assert link_service.link_status(url(datetime(2026, 9, 30)), now) == "active"
    assert link_service.link_status(url(datetime(2026, 9, 29, 12, 0, 0)), now) == "expired"
    assert link_service.link_status(url(datetime(2026, 9, 1)), now) == "expired"
    assert link_service.link_status(url(now + timedelta(seconds=1)), now) == "active"
