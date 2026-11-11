from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

engine = create_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# scope="function": 엔드포인트 함수가 끝나는 즉시 세션을 닫는다 (응답 전송·백그라운드 작업보다 먼저).
# 기본값(request)이면 백그라운드 작업이 끝날 때까지 연결을 붙잡아, 리다이렉트 1건이 연결 2개를 쓰고
# 동시 요청이 몰리면 연결 풀이 서로를 기다리는 교착 상태가 된다.
DbSession = Annotated[Session, Depends(get_db, scope="function")]


def get_session_factory() -> sessionmaker[Session]:
    """요청이 끝난 뒤 실행되는 백그라운드 작업이 자기 세션을 열 때 쓴다."""
    return SessionLocal


SessionFactory = Annotated[sessionmaker[Session], Depends(get_session_factory)]
