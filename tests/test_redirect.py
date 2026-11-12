"""GET /{code}: 302 리다이렉트, 404/410 안내 페이지, 클릭 저장."""

from datetime import datetime, timedelta

import pytest

from app.models import Click, Url, User
from app.services import clicks as click_service

ORIGINAL = "https://www.sogang.ac.kr/very/long/path?utm_source=instagram"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)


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


def get(client, path, **headers):
    return client.get(path, headers=headers, follow_redirects=False)


# --- 302 ---------------------------------------------------------------


def test_redirects_to_original_url(client, make_url):
    make_url()

    res = get(client, "/sogang")

    assert res.status_code == 302
    assert res.headers["location"] == ORIGINAL
    assert res.headers["cache-control"] == "no-store"


def test_code_is_case_sensitive(client, make_url):
    make_url()

    assert get(client, "/SoGang").status_code == 404


def test_link_with_future_expiry_redirects(client, make_url):
    make_url(expires_at=datetime.utcnow() + timedelta(days=1))

    assert get(client, "/sogang").status_code == 302


# --- 클릭 저장 -----------------------------------------------------------


def test_click_is_recorded(client, db_session, make_url):
    url = make_url()
    before = datetime.utcnow()

    get(client, "/sogang", **{"User-Agent": CHROME, "Referer": "https://t.co/abc"})

    click = db_session.query(Click).one()
    assert click.url_id == url.id
    assert before - timedelta(seconds=1) <= click.clicked_at <= datetime.utcnow()
    assert click.referrer == "t.co"
    assert click.device == "desktop"
    assert click.browser == "Chrome"
    # TestClient 의 요청 IP 는 "testclient"
    assert click.visitor_hash == click_service.visitor_hash(
        "testclient", CHROME, click.clicked_at
    )


def test_each_visit_is_recorded(client, db_session, make_url):
    make_url()

    for _ in range(3):
        get(client, "/sogang")

    assert db_session.query(Click).count() == 3


def test_bot_visit_is_redirected_and_recorded_as_bot(client, db_session, make_url):
    make_url()

    res = get(client, "/sogang", **{"User-Agent": "Slackbot-LinkExpanding 1.0"})

    assert res.status_code == 302
    assert db_session.query(Click).one().device == "bot"


def test_head_redirects_without_recording(client, db_session, make_url):
    make_url()

    res = client.head("/sogang", follow_redirects=False)

    assert res.status_code == 302
    assert res.headers["location"] == ORIGINAL
    assert db_session.query(Click).count() == 0


def test_click_failure_does_not_block_redirect(client, db_session, make_url, monkeypatch):
    make_url()

    def broken(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(click_service, "visitor_hash", broken)

    res = get(client, "/sogang")

    assert res.status_code == 302
    assert res.headers["location"] == ORIGINAL
    assert db_session.query(Click).count() == 0


# --- 404 / 410 -------------------------------------------------------------


def assert_html_page(res, status_code, title):
    assert res.status_code == status_code
    assert res.headers["content-type"].startswith("text/html")
    assert res.headers["cache-control"] == "no-store"
    assert title in res.text
    assert "location" not in res.headers


@pytest.mark.parametrize("path", ["/nosuch", "/aB3xY9"])
def test_unknown_code_404(client, db_session, path):
    assert_html_page(get(client, path), 404, "존재하지 않는 링크입니다")


@pytest.mark.parametrize("path", ["/favicon.ico", "/abc", "/a", "/서강대", "/" + "a" * 17])
def test_invalid_code_format_404(client, path):
    assert_html_page(get(client, path), 404, "존재하지 않는 링크입니다")


def test_expired_link_410(client, db_session, make_url):
    make_url(expires_at=datetime.utcnow() - timedelta(seconds=1))

    res = get(client, "/sogang")

    assert_html_page(res, 410, "만료된 링크입니다")
    assert db_session.query(Click).count() == 0


def test_deleted_link_410(client, db_session, make_url):
    make_url(deleted_at=datetime.utcnow())

    res = get(client, "/sogang")

    assert_html_page(res, 410, "삭제된 링크입니다")
    assert db_session.query(Click).count() == 0


def test_deleted_wins_over_expired(client, make_url):
    make_url(
        expires_at=datetime.utcnow() - timedelta(days=1),
        deleted_at=datetime.utcnow(),
    )

    assert_html_page(get(client, "/sogang"), 410, "삭제된 링크입니다")


def test_unknown_code_is_not_recorded(client, db_session):
    get(client, "/nosuch")

    assert db_session.query(Click).count() == 0


# --- 라우트 순서 -------------------------------------------------------------


def test_existing_routes_are_not_captured(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_root_is_not_a_code(client):
    assert client.get("/").status_code == 404


# --- 생성부터 리다이렉트까지 --------------------------------------------------


def test_create_then_redirect(client, db_session, user):
    created = client.post(
        "/api/links",
        json={"originalUrl": ORIGINAL},
        headers={"X-User-Id": str(user.id)},
    ).json()["data"]

    res = get(client, f"/{created['code']}")

    assert res.status_code == 302
    assert res.headers["location"] == ORIGINAL
    assert db_session.query(Click).one().url_id == created["id"]
