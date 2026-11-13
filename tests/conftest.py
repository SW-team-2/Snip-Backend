import os

# app.core.config 를 import 하기 전에 필수 환경변수를 채워 둔다.
os.environ.setdefault("VISITOR_HASH_SALT", "test-salt")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.db import get_db, get_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402

# 운영과 같은 Postgres 에서 테스트한다.
# SQLite 는 VARCHAR 길이 제약 등을 무시해 운영 오류를 놓친다 (#18).
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TEST_DB_HELP = """TEST_DATABASE_URL 이 없습니다. 테스트 전용 Postgres 를 띄운 뒤 실행하세요.

  docker run -d --name snip-test-db -p 5433:5432 -e POSTGRES_USER=snip \\
    -e POSTGRES_PASSWORD=snip -e POSTGRES_DB=snip_test \\
    --tmpfs /var/lib/postgresql/data postgres:16
  TEST_DATABASE_URL=postgresql://snip:snip@localhost:5433/snip_test pytest
"""
TABLES = ", ".join(table.name for table in Base.metadata.sorted_tables)


@pytest.fixture(scope="session")
def engine():
    if not TEST_DATABASE_URL:
        pytest.exit(TEST_DB_HELP, returncode=1)
    engine = create_engine(TEST_DATABASE_URL)
    # 지난 실행의 스키마가 남아 있을 수 있어 매번 새로 만든다.
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(engine):
    """테스트 DB 의 세션 생성기. 테스트가 끝나면 모든 테이블을 비우고 id 를 1부터 다시 시작한다."""
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))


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
    # 백그라운드 작업(클릭 저장)도 같은 테스트 DB 를 쓰게 한다.
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
