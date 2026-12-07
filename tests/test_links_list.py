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
        "name",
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


def test_item_includes_name(client, db_session, me):
    named = make_url(db_session, me, "named1")
    named.name = "인스타 프로필 링크"
    db_session.commit()
    make_url(db_session, me, "plain1")

    items = get(client, me).json()["data"]["items"]

    assert {item["code"]: item["name"] for item in items} == {
        "named1": "인스타 프로필 링크",
        "plain1": None,
    }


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


def test_counts_on_later_page(client, db_session, me):
    """페이지의 링크마다 자기 클릭 수가 붙는다 (#71: 페이지 링크의 클릭만 따로 센다)."""
    base = datetime(2026, 9, 1)
    for i in range(5):
        make_url(db_session, me, f"cnt{i:02d}", created_at=base + timedelta(days=i), clicks=i)

    items = get(client, me, page=2, pageSize=2).json()["data"]["items"]

    assert [(item["code"], item["totalClicks"]) for item in items] == [("cnt02", 2), ("cnt01", 1)]


@pytest.mark.parametrize("sort", ["createdAtDesc", "createdAtAsc", "clicksDesc"])
def test_other_users_clicks_are_not_counted(client, db_session, me, other, sort):
    make_url(db_session, me, "mine01", clicks=2)
    make_url(db_session, other, "theirs", clicks=7)

    items = get(client, me, sort=sort).json()["data"]["items"]

    assert [(item["code"], item["totalClicks"]) for item in items] == [("mine01", 2)]


def test_clicks_desc_ties_and_zero_clicks_by_newest_id(client, db_session, me):
    first = make_url(db_session, me, "tie001", clicks=3)
    second = make_url(db_session, me, "tie002", clicks=3)
    make_url(db_session, me, "zero01")

    items = get(client, me, sort="clicksDesc", pageSize=2).json()["data"]["items"]
    rest = get(client, me, sort="clicksDesc", page=2, pageSize=2).json()["data"]["items"]

    assert second.id > first.id
    assert [item["code"] for item in items] == ["tie002", "tie001"]
    assert [(item["code"], item["totalClicks"]) for item in rest] == [("zero01", 0)]


@pytest.mark.parametrize("sort", ["createdAtDesc", "createdAtAsc", "clicksDesc"])
def test_click_count_query_is_scoped(client, db_session, session_factory, me, sort):
    """clicks 를 읽는 질의는 페이지 링크(IN)나 내 링크(urls 조인)로 범위가 좁혀져야 한다 (#71).

    예전 질의는 clicks 전체를 url_id 로 묶어 링크가 몇 개 없는 사용자도 모든 클릭을 훑었다.
    """
    from sqlalchemy import event

    make_url(db_session, me, "scope1", clicks=1)
    engine = session_factory.kw["bind"]
    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert get(client, me, sort=sort).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    on_clicks = [s for s in statements if "FROM clicks" in s]
    assert on_clicks
    for s in on_clicks:
        assert "clicks.url_id IN" in s or "JOIN urls ON urls.id = clicks.url_id" in s, s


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
