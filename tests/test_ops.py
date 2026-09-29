from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import __version__
from app.core.db import get_db
from app.main import app


class FakeSession:
    def __init__(self, fail: bool = False):
        self.fail = fail

    def execute(self, *args, **kwargs):
        if self.fail:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))


def _client_with(session: FakeSession) -> TestClient:
    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


def teardown_function():
    app.dependency_overrides.clear()


def test_healthz_ok():
    res = _client_with(FakeSession()).get("/healthz")

    assert res.status_code == 200
    assert res.json() == {"status": "ok", "version": __version__, "db": "ok"}


def test_healthz_db_down_returns_503():
    res = _client_with(FakeSession(fail=True)).get("/healthz")

    assert res.status_code == 503
    assert res.json()["db"] == "degraded"
