import re

import pytest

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
    # 첫 조회만 "없음" 으로 만들어 INSERT → IntegrityError → 재조회 경로를 실제로 탄다.
    existing = User(username="홍길동")
    db_session.add(existing)
    db_session.commit()
    real_find = user_service.find_by_name
    misses = [None]

    def find_missing_once(db, name):
        return misses.pop() if misses else real_find(db, name)

    monkeypatch.setattr(user_service, "find_by_name", find_missing_once)

    user, created = user_service.register_or_enter(db_session, "홍길동")

    assert created is False
    assert user.id == existing.id
    assert db_session.query(User).count() == 1


# ── 무작위 사용자 id (#73) ────────────────────────────────────────


def test_new_user_id_is_random_and_not_sequential(client):
    """id 가 순번이면 X-User-Id 를 차례로 넣어 남의 링크를 볼 수 있었다 (#73)."""
    first = client.post("/api/users", json={"name": "첫번째"}).json()["data"]["id"]
    second = client.post("/api/users", json={"name": "두번째"}).json()["data"]["id"]

    for user_id in (first, second):
        assert user_service.USER_ID_MIN <= user_id <= user_service.USER_ID_MAX
    assert second != first + 1


def test_neighbor_ids_of_a_user_are_unknown(client):
    me = client.post("/api/users", json={"name": "이웃확인"}).json()["data"]["id"]

    for guess in (me - 1, me + 1, 1, 2):
        res = client.get("/api/links", headers={"X-User-Id": str(guess)})
        assert res.status_code == 401


def test_new_user_id_skips_taken_id(db_session, monkeypatch):
    taken = User(id=user_service.USER_ID_MIN + 5, username="이미있음")
    db_session.add(taken)
    db_session.commit()
    picks = iter([5, 6])
    monkeypatch.setattr(user_service.secrets, "randbelow", lambda n: next(picks))

    user, created = user_service.register_or_enter(db_session, "새사용자")

    assert created is True
    assert user.id == user_service.USER_ID_MIN + 6


def test_new_user_id_gives_up_after_attempts(db_session, monkeypatch):
    db_session.add(User(id=user_service.USER_ID_MIN, username="고정"))
    db_session.commit()
    monkeypatch.setattr(user_service.secrets, "randbelow", lambda n: 0)

    with pytest.raises(RuntimeError):
        user_service.new_user_id(db_session)


def test_concurrent_registration_gives_up_when_refetch_keeps_failing(db_session, monkeypatch):
    # INSERT 가 계속 UNIQUE 위반인데 재조회도 계속 실패하면, 정해진 횟수만 다시 시도하고
    # 숨기지 않고 예외를 올린다 (→ 500 INTERNAL_ERROR).
    db_session.add(User(id=user_service.USER_ID_MIN, username="홍길동"))
    db_session.commit()
    monkeypatch.setattr(user_service, "find_by_name", lambda db, name: None)
    attempts = []
    real_new_id = user_service.new_user_id

    def counting_new_id(db):
        attempts.append(1)
        return real_new_id(db)

    monkeypatch.setattr(user_service, "new_user_id", counting_new_id)

    with pytest.raises(RuntimeError):
        user_service.register_or_enter(db_session, "홍길동")
    assert len(attempts) == user_service.ID_ATTEMPTS
