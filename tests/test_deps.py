import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import CurrentUser
from app.core.db import get_db
from app.core.exceptions import register_exception_handlers
from app.models import User

USER_REQUIRED = {
    "error": {"code": "USER_REQUIRED", "message": "닉네임을 먼저 등록해 주세요.", "field": None}
}


@pytest.fixture
def deps_client(db_session):
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/whoami")
    def whoami(user: CurrentUser):
        return {"id": user.id, "name": user.username}

    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


@pytest.fixture
def user(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    return user


def test_valid_header_returns_user(deps_client, user):
    res = deps_client.get("/whoami", headers={"X-User-Id": str(user.id)})

    assert res.status_code == 200
    assert res.json() == {"id": user.id, "name": "홍길동"}


def test_missing_header_401(deps_client):
    res = deps_client.get("/whoami")

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED


def test_unknown_user_401(deps_client, user):
    res = deps_client.get("/whoami", headers={"X-User-Id": "9999"})

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED


# DB 정수(int4) 범위를 벗어난 id 는 없는 사용자와 같다. 조회하면 DB 오류로 500 이 났다.
@pytest.mark.parametrize("value", ["0", "-1", "2147483648", "99999999999999999999"])
def test_out_of_range_user_id_401(deps_client, user, value):
    res = deps_client.get("/whoami", headers={"X-User-Id": value})

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED


@pytest.mark.parametrize("value", ["abc", "null", "undefined", "", "1.5", "7abc"])
def test_non_integer_header_401(deps_client, user, value):
    res = deps_client.get("/whoami", headers={"X-User-Id": value})

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED
