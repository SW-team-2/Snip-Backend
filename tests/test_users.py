import re

from app.models import User
from app.services import users as user_service

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def test_new_name_creates_user_201(client, db_session):
    res = client.post("/api/users", json={"name": "홍길동"})

    assert res.status_code == 201
    data = res.json()["data"]
    assert set(data) == {"id", "name", "createdAt"}
    assert data["name"] == "홍길동"
    assert isinstance(data["id"], int)
    assert ISO_UTC.match(data["createdAt"])
    assert db_session.query(User).count() == 1


def test_existing_name_reenters_200(client, db_session):
    first = client.post("/api/users", json={"name": "홍길동"}).json()["data"]

    res = client.post("/api/users", json={"name": "홍길동"})

    assert res.status_code == 200
    assert res.json()["data"] == first
    assert db_session.query(User).count() == 1


def test_name_is_trimmed(client):
    created = client.post("/api/users", json={"name": "  홍길동 "}).json()["data"]

    res = client.post("/api/users", json={"name": "홍길동"})

    assert created["name"] == "홍길동"
    assert res.status_code == 200


def test_name_too_short_422(client):
    res = client.post("/api/users", json={"name": "a"})

    assert res.status_code == 422
    assert res.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "닉네임은 2자 이상이어야 합니다.",
            "field": "name",
        }
    }


def test_blank_name_counts_as_too_short(client):
    res = client.post("/api/users", json={"name": "   "})

    assert res.status_code == 422
    assert res.json()["error"]["message"] == "닉네임은 2자 이상이어야 합니다."


def test_name_too_long_422(client):
    res = client.post("/api/users", json={"name": "가" * 31})

    assert res.status_code == 422
    assert res.json()["error"]["message"] == "닉네임은 30자 이하여야 합니다."
    assert res.json()["error"]["field"] == "name"


def test_name_boundary_lengths_ok(client):
    assert client.post("/api/users", json={"name": "ab"}).status_code == 201
    assert client.post("/api/users", json={"name": "가" * 30}).status_code == 201


def test_missing_name_422(client):
    res = client.post("/api/users", json={})

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "name"


def test_non_string_name_422(client):
    res = client.post("/api/users", json={"name": 123})

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "name"


def test_concurrent_registration_falls_back_to_existing(db_session, monkeypatch):
    # 다른 요청이 먼저 같은 닉네임을 저장한 상황: 조회 시점엔 없었지만 INSERT 는 UNIQUE 위반.
    db_session.add(User(username="홍길동"))
    db_session.commit()
    real_find = user_service.find_by_name
    calls = iter([None])
    monkeypatch.setattr(
        user_service, "find_by_name", lambda db, name: next(calls, None) or real_find(db, name)
    )

    user, created = user_service.register_or_enter(db_session, "홍길동")

    assert created is False
    assert user.username == "홍길동"
    assert db_session.query(User).count() == 1
