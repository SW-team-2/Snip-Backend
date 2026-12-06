import os

# app.core.config 를 import 하기 전에 필수 환경변수를 채워 둔다.
os.environ.setdefault("VISITOR_HASH_SALT", "test-salt")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from hypothesis import settings as hypothesis_settings  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import close_all_sessions, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.api.summary import get_claude_client  # noqa: E402
from app.core.db import get_db, get_read_db, get_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402

# Hypothesis 공통 설정
# - deadline 없음: Jenkins 컨테이너는 실행 속도 편차가 커서 예제별 시간 제한이 간헐 실패를 만든다.
# - 예제 DB(.hypothesis/) 는 쓸 수 있을 때만: Jenkins 는 root 소유 /app 에서 돌아 쓰기가 안 된다.
_hypothesis_profile = {"deadline": None}
if not os.access(os.getcwd(), os.W_OK):
    _hypothesis_profile["database"] = None
hypothesis_settings.register_profile("snip", **_hypothesis_profile)
# mutation test(#88) 용: 같은 예제를 매번 써서 변이마다 결과가 흔들리지 않게 한다.
# HYPOTHESIS_PROFILE=mutmut mutmut run
hypothesis_settings.register_profile(
    "mutmut", parent=hypothesis_settings.get_profile("snip"), derandomize=True, database=None
)
hypothesis_settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "snip"))


# 테스트 DB (#46)
# - TEST_DATABASE_URL 이 있으면 그 Postgres 를 쓴다. Jenkins Test 단계는 postgres:16 을 띄워 넣는다.
#   SQLite 는 VARCHAR 길이 제약 등을 무시해 운영(Postgres)에서만 나는 오류를 놓친다 (#18).
# - 없으면 테스트마다 새 인메모리 SQLite. 빠른 로컬 실행과 mutmut 용이다.
#   (mutmut 은 테스트를 여러 프로세스로 동시에 돌려 DB 하나를 같이 쓰면 서로의 데이터를 지운다)
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
TABLES = ", ".join(table.name for table in Base.metadata.sorted_tables)


@pytest.fixture(scope="session")
def postgres_engine():
    """테스트 실행 전체에서 같이 쓰는 Postgres 엔진. 스키마는 실행마다 새로 만든다."""
    engine = create_engine(TEST_DATABASE_URL)
    # 지난 실행이 남긴 스키마(모델 변경 전 컬럼 등)가 있을 수 있어 지우고 다시 만든다.
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _truncate_all(engine) -> None:
    # 테스트가 닫지 않은 세션이 행 잠금을 쥐고 있으면 TRUNCATE 가 끝없이 기다린다.
    # 먼저 모든 세션을 닫고, 그래도 막히면 멈추지 않고 실패하도록 잠금 대기 시간을 둔다.
    close_all_sessions()
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        conn.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))


@pytest.fixture
def session_factory(request):
    """테스트 DB 의 세션 생성기. 테스트가 끝나면 비운다(Postgres) · 버린다(SQLite)."""
    if TEST_DATABASE_URL:
        engine = request.getfixturevalue("postgres_engine")
        try:
            yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        finally:
            _truncate_all(engine)
        return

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


class FakeClaude:
    """anthropic.Anthropic 처럼 client.messages.create(...) 로 부를 수 있는 가짜. 실제 호출 없음.

    text: 돌려줄 요약, error: 설정하면 호출 시 그 예외를 낸다. 호출 인자는 calls 에 쌓인다.
    """

    DEFAULT_TEXT = "- 인스타그램에서 가장 많이 유입돼요.\n제안: 저녁 시간에 공유해 보세요."

    class _Block:
        type = "text"

        def __init__(self, text):
            self.text = text

    class _Response:
        def __init__(self, text):
            self.content = [FakeClaude._Block(text)]

    def __init__(self, text=DEFAULT_TEXT, error=None):
        self.text = text
        self.error = error
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self._Response(self.text)


@pytest.fixture
def fake_claude():
    """get_claude_client 를 가짜 Claude 로 바꾼다. 테스트에서 text · error 를 바꿔 쓴다."""
    fake = FakeClaude()
    app.dependency_overrides[get_claude_client] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_claude_client, None)
