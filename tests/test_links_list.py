"""GET /api/links: 내 링크 목록 조회."""

from datetime import datetime, timedelta

import pytest

from app.models import Click, Url, User

USER_REQUIRED = {
    "error": {"code": "USER_REQUIRED", "message": "닉네임을 먼저 등록해 주세요.", "field": None}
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


def make_url(db_session, user, code, *, created_at=None, deleted_at=None, clicks=0):
    url = Url(
        user_id=user.id,
        code=code,
        original_url=f"https://example.com/{code}",
        created_at=created_at or datetime(2026, 9, 1, 12, 0, 0),
        deleted_at=deleted_at,
    )
    db_session.add(url)
    db_session.commit()
    for _ in range(clicks):
        db_session.add(Click(url_id=url.id, clicked_at=datetime(2026, 9, 2, 12, 0, 0)))
    db_session.commit()
    return url


def get(client, user, **params):
    return client.get("/api/links", headers={"X-User-Id": str(user.id)}, params=params)


def test_requires_user_header(client):
    res = client.get("/api/links")

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED


def test_empty_list(client, me):
    res = get(client, me)

    assert res.status_code == 200
    assert res.json() == {"data": {"items": [], "page": 1, "pageSize": 20, "total": 0}}


def test_returns_only_my_links(client, db_session, me, other):
    make_url(db_session, me, "mine01")
    make_url(db_session, other, "yours1")

    res = get(client, me)

    codes = [item["code"] for item in res.json()["data"]["items"]]
    assert codes == ["mine01"]
    assert res.json()["data"]["total"] == 1


def test_deleted_links_are_excluded(client, db_session, me):
    make_url(db_session, me, "alive1")
    make_url(db_session, me, "gone01", deleted_at=datetime(2026, 9, 3))

    res = get(client, me)

    assert [item["code"] for item in res.json()["data"]["items"]] == ["alive1"]
    assert res.json()["data"]["total"] == 1


def test_item_shape_is_camel_case(client, db_session, me):
    make_url(db_session, me, "shape1", clicks=2)

    item = get(client, me).json()["data"]["items"][0]

    assert set(item) == {
        "id",
        "code",
        "shortUrl",
        "originalUrl",
        "createdAt",
        "expiresAt",
        "status",
        "totalClicks",
    }
    assert item["totalClicks"] == 2
    assert item["shortUrl"].endswith("/shape1")
    assert item["status"] == "active"


def test_link_without_clicks_counts_zero(client, db_session, me):
    make_url(db_session, me, "quiet1")

    assert get(client, me).json()["data"]["items"][0]["totalClicks"] == 0


def test_default_sort_is_newest_first(client, db_session, me):
    base = datetime(2026, 9, 1)
    make_url(db_session, me, "older1", created_at=base)
    make_url(db_session, me, "newer1", created_at=base + timedelta(days=1))

    codes = [item["code"] for item in get(client, me).json()["data"]["items"]]

    assert codes == ["newer1", "older1"]


def test_sort_created_at_asc(client, db_session, me):
    base = datetime(2026, 9, 1)
    make_url(db_session, me, "older1", created_at=base)
    make_url(db_session, me, "newer1", created_at=base + timedelta(days=1))

    codes = [
        item["code"] for item in get(client, me, sort="createdAtAsc").json()["data"]["items"]
    ]

    assert codes == ["older1", "newer1"]


def test_sort_clicks_desc(client, db_session, me):
    make_url(db_session, me, "few001", clicks=1)
    make_url(db_session, me, "many01", clicks=5)
    make_url(db_session, me, "none01")

    codes = [
        item["code"] for item in get(client, me, sort="clicksDesc").json()["data"]["items"]
    ]

    assert codes == ["many01", "few001", "none01"]


def test_pagination(client, db_session, me):
    base = datetime(2026, 9, 1)
    for i in range(5):
        make_url(db_session, me, f"page{i:02d}", created_at=base + timedelta(days=i))

    res = get(client, me, page=2, pageSize=2)

    data = res.json()["data"]
    assert data["page"] == 2
    assert data["pageSize"] == 2
    assert data["total"] == 5
    assert [item["code"] for item in data["items"]] == ["page02", "page01"]


def test_page_beyond_last_returns_empty_items_with_total(client, db_session, me):
    make_url(db_session, me, "only01")

    data = get(client, me, page=5).json()["data"]

    assert data["items"] == []
    assert data["total"] == 1


def test_huge_page_returns_empty_items_with_total(client, db_session, me):
    """OFFSET 이 DB 정수 범위를 넘는 page 도 500 이 아니라 빈 목록이다."""
    make_url(db_session, me, "only01")

    res = get(client, me, page=99999999999999999999)

    assert res.status_code == 200
    assert res.json()["data"]["items"] == []
    assert res.json()["data"]["total"] == 1


@pytest.mark.parametrize(("param", "value"), [("page", 0), ("pageSize", 0), ("pageSize", 101)])
def test_out_of_range_paging_422(client, me, param, value):
    res = get(client, me, **{param: value})

    assert res.status_code == 422
    assert res.json()["error"]["field"] == param


def test_unknown_sort_422(client, me):
    res = get(client, me, sort="randomOrder")

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "sort"
