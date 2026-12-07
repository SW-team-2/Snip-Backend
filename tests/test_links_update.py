"""PATCH /api/links/{linkId}: 링크 이름 (#110) · 만료 시각 (#123) 수정.

이름 검증 규칙은 test_link_request.py 에서 다룬다.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.models import Click, Url, User

USER_REQUIRED = {
    "error": {"code": "USER_REQUIRED", "message": "닉네임을 먼저 등록해 주세요.", "field": None}
}
LINK_NOT_FOUND = {
    "error": {"code": "LINK_NOT_FOUND", "message": "존재하지 않는 링크입니다.", "field": None}
}


@pytest.fixture
def me(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def other(db_session):
    user = User(username="임꺽정")
    db_session.add(user)
    db_session.commit()
    return user


def make_url(db_session, user, code="sogang", *, name=None, clicks=0, deleted_at=None):
    url = Url(
        user_id=user.id,
        code=code,
        original_url=f"https://example.com/{code}",
        name=name,
        deleted_at=deleted_at,
    )
    db_session.add(url)
    db_session.commit()
    for _ in range(clicks):
        db_session.add(Click(url_id=url.id, clicked_at=datetime(2026, 10, 1, 12, 0, 0)))
    db_session.commit()
    return url


def patch(client, user, link_id, body):
    headers = {} if user is None else {"X-User-Id": str(user.id)}
    return client.patch(f"/api/links/{link_id}", json=body, headers=headers)


def saved_name(db_session, url):
    db_session.expire_all()
    return db_session.get(Url, url.id).name


def saved_expiry(db_session, url):
    db_session.expire_all()
    return db_session.get(Url, url.id).expires_at


def utc_naive(delta):
    """DB 에 저장되는 형태: 시간대 없는 UTC."""
    return (datetime.now(UTC) + delta).replace(tzinfo=None, microsecond=0)


def iso(value):
    return value.isoformat() + "Z"


# --- 성공 --------------------------------------------------------------------
def test_update_name_returns_link(client, db_session, me):
    url = make_url(db_session, me, clicks=2)

    res = patch(client, me, url.id, {"name": "  인스타 프로필 링크 "})

    assert res.status_code == 200
    data = res.json()["data"]
    assert data["id"] == url.id
    assert data["code"] == "sogang"
    assert data["name"] == "인스타 프로필 링크"
    assert data["totalClicks"] == 2
    assert data["status"] == "active"
    assert saved_name(db_session, url) == "인스타 프로필 링크"


def test_update_replaces_existing_name(client, db_session, me):
    url = make_url(db_session, me, name="예전 이름")

    res = patch(client, me, url.id, {"name": "새 이름"})

    assert res.json()["data"]["name"] == "새 이름"
    assert saved_name(db_session, url) == "새 이름"


@pytest.mark.parametrize("name", [None, "", "   "])
def test_empty_name_removes_name(client, db_session, me, name):
    url = make_url(db_session, me, name="지울 이름")

    res = patch(client, me, url.id, {"name": name})

    assert res.status_code == 200
    assert res.json()["data"]["name"] is None
    assert saved_name(db_session, url) is None


def test_updated_name_shows_in_list(client, db_session, me):
    url = make_url(db_session, me)

    patch(client, me, url.id, {"name": "목록 확인"})

    items = client.get("/api/links", headers={"X-User-Id": str(me.id)}).json()["data"]["items"]
    assert items[0]["name"] == "목록 확인"


def test_update_keeps_other_fields(client, db_session, me):
    url = make_url(db_session, me)
    url.expires_at = datetime(2099, 1, 1)
    db_session.commit()

    patch(client, me, url.id, {"name": "이름"})

    db_session.expire_all()
    row = db_session.get(Url, url.id)
    assert row.code == "sogang"
    assert row.original_url == "https://example.com/sogang"
    assert row.expires_at == datetime(2099, 1, 1)
    assert row.deleted_at is None


# --- 실패 --------------------------------------------------------------------
def test_requires_user_header(client, db_session, me):
    url = make_url(db_session, me)

    res = patch(client, None, url.id, {"name": "이름"})

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED
    assert saved_name(db_session, url) is None


def test_cannot_update_others_link(client, db_session, me, other):
    url = make_url(db_session, other, name="남의 이름")

    res = patch(client, me, url.id, {"name": "바꿈"})

    # 403 이 아니라 404: 다른 사람 링크의 존재 여부를 노출하지 않는다.
    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND
    assert saved_name(db_session, url) == "남의 이름"


def test_unknown_link_404(client, me):
    res = patch(client, me, 999999, {"name": "이름"})

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


def test_deleted_link_404(client, db_session, me):
    url = make_url(db_session, me, deleted_at=datetime.now(UTC).replace(tzinfo=None))

    res = patch(client, me, url.id, {"name": "이름"})

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND
    assert saved_name(db_session, url) is None


def test_name_too_long_422(client, db_session, me):
    url = make_url(db_session, me, name="그대로")

    res = patch(client, me, url.id, {"name": "가" * 51})

    assert res.status_code == 422
    assert res.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "링크 이름은 50자 이하여야 합니다.",
            "field": "name",
        }
    }
    assert saved_name(db_session, url) == "그대로"


def test_empty_body_422(client, db_session, me):
    # 아무 필드도 없으면 지우기로 보지 않는다. 지우려면 null 을 보낸다.
    url = make_url(db_session, me, name="그대로")

    res = patch(client, me, url.id, {})

    assert res.status_code == 422
    assert res.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "바꿀 항목(name 또는 expiresAt)을 보내 주세요.",
            "field": None,
        }
    }
    assert saved_name(db_session, url) == "그대로"


# --- 만료 시각 (#123) ----------------------------------------------------------
def test_set_expiry(client, db_session, me):
    url = make_url(db_session, me)
    expires = utc_naive(timedelta(days=7))

    res = patch(client, me, url.id, {"expiresAt": iso(expires)})

    assert res.status_code == 200
    data = res.json()["data"]
    assert data["expiresAt"] == iso(expires)
    assert data["status"] == "active"
    assert saved_expiry(db_session, url) == expires


def test_expiry_with_timezone_is_saved_as_utc(client, db_session, me):
    url = make_url(db_session, me)
    expires = utc_naive(timedelta(days=1))
    kst = (expires + timedelta(hours=9)).isoformat() + "+09:00"

    res = patch(client, me, url.id, {"expiresAt": kst})

    assert res.json()["data"]["expiresAt"] == iso(expires)
    assert saved_expiry(db_session, url) == expires


def test_null_expiry_removes_expiry(client, db_session, me):
    url = make_url(db_session, me)
    url.expires_at = utc_naive(timedelta(days=1))
    db_session.commit()

    res = patch(client, me, url.id, {"expiresAt": None})

    assert res.status_code == 200
    assert res.json()["data"]["expiresAt"] is None
    assert saved_expiry(db_session, url) is None


def test_expired_link_can_be_extended(client, db_session, me):
    url = make_url(db_session, me)
    url.expires_at = utc_naive(-timedelta(days=1))
    db_session.commit()
    before = client.get("/api/links", headers={"X-User-Id": str(me.id)}).json()
    assert before["data"]["items"][0]["status"] == "expired"

    res = patch(client, me, url.id, {"expiresAt": iso(utc_naive(timedelta(days=30)))})

    assert res.status_code == 200
    assert res.json()["data"]["status"] == "active"


@pytest.mark.parametrize("delta", [timedelta(0), -timedelta(minutes=1)])
def test_past_expiry_422(client, db_session, me, delta):
    url = make_url(db_session, me)
    url.expires_at = datetime(2099, 1, 1)
    db_session.commit()

    res = patch(client, me, url.id, {"expiresAt": iso(utc_naive(delta))})

    assert res.status_code == 422
    assert res.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "만료 시각은 현재 이후여야 합니다.",
            "field": "expiresAt",
        }
    }
    assert saved_expiry(db_session, url) == datetime(2099, 1, 1)


def test_expiry_only_keeps_name(client, db_session, me):
    url = make_url(db_session, me, name="그대로")

    res = patch(client, me, url.id, {"expiresAt": iso(utc_naive(timedelta(days=1)))})

    assert res.json()["data"]["name"] == "그대로"
    assert saved_name(db_session, url) == "그대로"


def test_name_and_expiry_together(client, db_session, me):
    url = make_url(db_session, me)
    expires = utc_naive(timedelta(days=1))

    res = patch(client, me, url.id, {"name": "둘 다", "expiresAt": iso(expires)})

    assert res.json()["data"]["name"] == "둘 다"
    assert saved_name(db_session, url) == "둘 다"
    assert saved_expiry(db_session, url) == expires


def test_invalid_expiry_does_not_change_name(client, db_session, me):
    # 한 필드라도 틀리면 아무것도 바꾸지 않는다.
    url = make_url(db_session, me, name="그대로")

    res = patch(client, me, url.id, {"name": "바꿈", "expiresAt": "not-a-date"})

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "expiresAt"
    assert saved_name(db_session, url) == "그대로"


def test_cors_preflight_allows_patch(client):
    res = client.options(
        "/api/links/1",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "X-User-Id, Content-Type",
        },
    )

    assert res.status_code == 200
    assert "PATCH" in res.headers["access-control-allow-methods"]
