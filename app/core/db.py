from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

# DB 연결 풀 크기 (SQLAlchemy 기본값과 같음). 동시 요청 제한(MAX_CONCURRENT_REQUESTS)의 기준이다.
POOL_SIZE = 5
MAX_OVERFLOW = 10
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
