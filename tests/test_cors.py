"""브라우저(프론트 http://localhost:3000)에서 호출할 때의 CORS 동작."""

import pytest

from app.core.config import Settings
from app.models import User

FRONT = "http://localhost:3000"


def preflight(client, origin=FRONT, method="POST", headers="x-user-id,content-type"):
    return client.options(
        "/api/links",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_preflight_allows_front_with_user_id_header(client):
    res = preflight(client)

    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == FRONT
    allowed = res.headers["access-control-allow-headers"].lower()
    assert "x-user-id" in allowed
    assert "content-type" in allowed
    assert "POST" in res.headers["access-control-allow-methods"]


def test_preflight_rejects_unknown_origin(client):
    res = preflight(client, origin="http://evil.example.com")

    assert res.status_code == 400
    assert "access-control-allow-origin" not in res.headers


def test_preflight_rejects_unlisted_header(client):
    res = preflight(client, headers="x-user-id,authorization")

    assert res.status_code == 400


def test_actual_request_has_cors_header(client):
    res = client.post("/api/users", json={"name": "홍길동"}, headers={"Origin": FRONT})

    assert res.status_code == 201
    assert res.headers["access-control-allow-origin"] == FRONT


def test_error_response_has_cors_header(client):
    # 401 을 받은 프론트가 USER_REQUIRED 를 읽을 수 있어야 닉네임 화면으로 보낼 수 있다.
    res = client.post(
        "/api/links", json={"originalUrl": "https://a.com"}, headers={"Origin": FRONT}
    )

    assert res.status_code == 401
    assert res.headers["access-control-allow-origin"] == FRONT
    assert res.json()["error"]["code"] == "USER_REQUIRED"


def test_unhandled_500_has_cors_header(client, db_session, monkeypatch):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr("app.services.links.create_link", boom)

    res = client.post(
        "/api/links",
        json={"originalUrl": "https://a.com"},
        headers={"Origin": FRONT, "X-User-Id": str(user.id)},
    )

    assert res.status_code == 500
    assert res.headers["access-control-allow-origin"] == FRONT
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://localhost:3000", ["http://localhost:3000"]),
        (
            "http://localhost:3000, https://snip.example.com/",
            ["http://localhost:3000", "https://snip.example.com"],
        ),
        ("", []),
    ],
)
def test_cors_origins_setting(raw, expected):
    settings = Settings(visitor_hash_salt="x", cors_origins=raw)

    assert settings.cors_origin_list == expected
