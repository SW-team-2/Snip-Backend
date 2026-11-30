import os

# app.core.config 를 import 하기 전에 필수 환경변수를 채워 둔다.
os.environ.setdefault("VISITOR_HASH_SALT", "test-salt")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.core.db import get_db, get_read_db, get_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402


@pytest.fixture
def session_factory():
    """테스트마다 새로 만드는 인메모리 SQLite DB 의 세션 생성기."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture
def db_session(session_factory):
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(db_session, session_factory):
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_read_db] = lambda: db_session
    # 백그라운드 작업(클릭 저장)도 같은 테스트 DB 를 쓰게 한다.
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
