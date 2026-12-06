import logging
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.redis import Backoff

log = logging.getLogger("snip.db")

# DB 연결 풀 크기 (기본 5 + 10, SQLAlchemy 기본값과 같음).
# 동시 요청 제한(MAX_CONCURRENT_REQUESTS)의 기준이다. 프로세스(uvicorn worker)마다 따로 생긴다.
# 환경변수 DB_POOL_SIZE · DB_MAX_OVERFLOW 로 바꾼다 (app/core/config.py).
POOL_SIZE = get_settings().db_pool_size
MAX_OVERFLOW = get_settings().db_max_overflow
# 요청 1건은 한 번에 연결을 1개만 쓴다 (엔드포인트 세션을 닫은 뒤에 백그라운드 작업이 새로 연다).
# 처리 중인 요청을 연결 수 이하로 두면 요청이 연결을 기다리는 일이 없다.
# app/core/concurrency.py 참고
MAX_CONCURRENT_REQUESTS = POOL_SIZE + MAX_OVERFLOW

engine = create_engine(
    get_settings().database_url,
    pool_pre_ping=True,
    pool_size=POOL_SIZE,
    max_overflow=MAX_OVERFLOW,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


READ_CONNECT_TIMEOUT_SECONDS = 2
# replica 연결이 실패하면 이 시간 동안은 primary 만 쓴다 (요청마다 연결 시도로 늦어지지 않게).
READ_RETRY_AFTER_SECONDS = 30.0


def _read_engine():
    """통계 집계용 replica 연결. DATABASE_READ_HOST 가 없으면 primary(engine)를 그대로 쓴다.

    replica 는 primary 보다 수 ms 늦다. 그래서 방금 쓴 값을 바로 읽어야 하는 곳(목록 · 리다이렉트 ·
    생성 · 삭제)은 primary 를 쓰고, 수 초 늦어도 되는 무거운 집계(통계)만 replica 로 보낸다.
    """
    settings = get_settings()
    if not settings.database_read_host:
        return engine
    return create_engine(
        make_url(settings.database_url).set(host=settings.database_read_host),
        pool_pre_ping=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        # replica 에 닿지 않으면 오래 기다리지 않고 primary 로 넘어간다 (get_read_db).
        connect_args={"connect_timeout": READ_CONNECT_TIMEOUT_SECONDS},
    )


read_engine = _read_engine()
_read_backoff = Backoff(READ_RETRY_AFTER_SECONDS)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# scope="function": 엔드포인트 함수가 끝나는 즉시 세션을 닫는다
# (응답 전송·백그라운드 작업보다 먼저).
# 기본값(request)이면 백그라운드 작업이 끝날 때까지 연결을 붙잡아, 리다이렉트 1건이 연결 2개를 쓰고
# 동시 요청이 몰리면 연결 풀이 서로를 기다리는 교착 상태가 된다.
DbSession = Annotated[Session, Depends(get_db, scope="function")]


def get_session_factory() -> sessionmaker[Session]:
    """요청이 끝난 뒤 실행되는 백그라운드 작업이 자기 세션을 열 때 쓴다."""
    return SessionLocal


SessionFactory = Annotated[sessionmaker[Session], Depends(get_session_factory)]


def get_read_db() -> Iterator[Session]:
    """replica 세션. replica 에 연결할 수 없으면 primary 세션을 준다.

    replica 가 모두 내려갔거나, DB 복제로 옮기기 전이라 snip-pg-ro 가 아직 없을 때도
    통계가 동작한다.
    """
    if read_engine is not engine and not _read_backoff.active():
        try:
            conn = read_engine.connect()
        except OperationalError as exc:
            if _read_backoff.trip():
                log.warning(
                    "read replica unavailable, using primary for %.0fs: %s",
                    READ_RETRY_AFTER_SECONDS,
                    str(exc).splitlines()[0] if str(exc) else type(exc).__name__,
                )
        else:
            db = Session(bind=conn, autoflush=False, expire_on_commit=False)
            try:
                yield db
            finally:
                db.close()
                conn.close()
            return
    yield from get_db()


# 통계처럼 무거운 읽기 전용 집계. replica 를 쓴다 (get_read_db). 쓰기는 하지 않는다.
ReadDbSession = Annotated[Session, Depends(get_read_db, scope="function")]
