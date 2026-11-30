"""DELETE /api/links/{linkId}: 소프트 삭제 (v0.4)."""

from datetime import datetime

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


def make_url(db_session, user, code="sogang", *, clicks=0, deleted_at=None):
    url = Url(
        user_id=user.id,
        code=code,
        original_url=f"https://example.com/{code}",
        deleted_at=deleted_at,
    )
    db_session.add(url)
    db_session.commit()
    for _ in range(clicks):
        db_session.add(Click(url_id=url.id, clicked_at=datetime(2026, 10, 1, 12, 0, 0)))
    db_session.commit()
    return url


def delete(client, user, link_id):
    headers = {} if user is None else {"X-User-Id": str(user.id)}
    return client.delete(f"/api/links/{link_id}", headers=headers)


# --- 성공 --------------------------------------------------------------------
def test_delete_returns_204_without_body(client, db_session, me):
    url = make_url(db_session, me)

    res = delete(client, me, url.id)

    assert res.status_code == 204
    assert res.content == b""


def test_delete_is_soft(client, db_session, me):
    url = make_url(db_session, me, clicks=3)

    delete(client, me, url.id)

    db_session.expire_all()
    row = db_session.get(Url, url.id)
    assert row is not None
    assert row.deleted_at is not None
    # 통계 보존: 클릭 기록은 지우지 않는다.
    assert db_session.query(Click).filter_by(url_id=url.id).count() == 3


def test_deleted_link_disappears_from_list(client, db_session, me):
    keep = make_url(db_session, me, "keep01")
    gone = make_url(db_session, me, "gone01")

    delete(client, me, gone.id)

    data = client.get("/api/links", headers={"X-User-Id": str(me.id)}).json()["data"]
    assert [item["id"] for item in data["items"]] == [keep.id]
    assert data["total"] == 1


def test_deleted_link_analytics_404(client, db_session, me):
    url = make_url(db_session, me)

    delete(client, me, url.id)

    res = client.get(f"/api/links/{url.id}/analytics", headers={"X-User-Id": str(me.id)})
    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


def test_deleted_link_redirect_shows_410(client, db_session, me):
    url = make_url(db_session, me)

    delete(client, me, url.id)

    res = client.get(f"/{url.code}", follow_redirects=False)
    assert res.status_code == 410
    assert "삭제된 링크입니다" in res.text


def test_deleted_code_is_not_reissued(client, db_session, me):
    url = make_url(db_session, me, "mycode")
    delete(client, me, url.id)

    res = client.post(
        "/api/links",
        headers={"X-User-Id": str(me.id)},
        json={"originalUrl": "https://example.com/new", "customCode": "mycode"},
    )

    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CODE_ALREADY_EXISTS"


# --- 실패 --------------------------------------------------------------------
def test_requires_user_header(client, db_session, me):
    url = make_url(db_session, me)

    res = delete(client, None, url.id)

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED


def test_cannot_delete_others_link(client, db_session, me, other):
    url = make_url(db_session, other)

    res = delete(client, me, url.id)

    # 403 이 아니라 404: 다른 사람 링크의 존재 여부를 노출하지 않는다.
    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND
    db_session.expire_all()
    assert db_session.get(Url, url.id).deleted_at is None


def test_unknown_link_404(client, me):
    res = delete(client, me, 999999)

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


# DB 정수(int4) 범위를 벗어난 linkId 는 없는 링크와 같다. 조회하면 DB 오류로 500 이 났다.
@pytest.mark.parametrize("link_id", [0, -1, 2147483648, 99999999999999999999])
def test_out_of_range_link_id_404(client, me, link_id):
    res = delete(client, me, link_id)

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND

    res = client.get(f"/api/links/{link_id}/analytics", headers={"X-User-Id": str(me.id)})

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


def test_delete_twice_404(client, db_session, me):
    url = make_url(db_session, me)

    assert delete(client, me, url.id).status_code == 204
    res = delete(client, me, url.id)

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


def test_non_integer_link_id_422(client, me):
    res = client.delete("/api/links/abc", headers={"X-User-Id": str(me.id)})

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "linkId"


def test_cors_preflight_allows_delete(client):
    res = client.options(
        "/api/links/1",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "X-User-Id",
        },
    )

    assert res.status_code == 200
    assert "DELETE" in res.headers["access-control-allow-methods"]
