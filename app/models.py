from datetime import datetime

from sqlalchemy import TIMESTAMP, Boolean, Column, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String(30), unique=True, nullable=False)
    created_at = Column(TIMESTAMP, default=datetime.utcnow, nullable=False)


class Url(Base):
    __tablename__ = "urls"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    code = Column(String(10), unique=True, nullable=False)
    original_url = Column(Text, nullable=False)
    # 링크 이름. 대시보드에서 링크를 구분하는 데 쓴다 (#110). NULL = 이름 없음.
    name = Column(String(50), nullable=True)
    # 공개 링크 여부. 기본은 공개.
    is_public = Column(Boolean, default=True, nullable=False)
    created_at = Column(TIMESTAMP, default=datetime.utcnow, nullable=False)
    expires_at = Column(TIMESTAMP, nullable=True)
    deleted_at = Column(TIMESTAMP, nullable=True)

    __table_args__ = (
        Index("ix_urls_user_id", "user_id"),
    )


class Click(Base):
    __tablename__ = "clicks"

    id = Column(Integer, primary_key=True)
    url_id = Column(Integer, ForeignKey("urls.id"), nullable=False)
    clicked_at = Column(TIMESTAMP, default=datetime.utcnow, nullable=False)
    referrer = Column(Text, nullable=True)
    # 앱 안 브라우저(카카오톡·인스타그램 등)에서 열린 클릭의 앱 이름.
    # UA 의 앱 표시로 판별한다 (#65).
    referrer_app = Column(String(20), nullable=True)
    device = Column(String(20), nullable=True)
    browser = Column(String(30), nullable=True)
    visitor_hash = Column(String(64), nullable=True)
    # Write-behind(Redis Stream) 로 들어온 클릭의 Stream ID. 같은 이벤트가 두 번 저장되지 않게 한다.
    # 큐를 거치지 않고 바로 저장한 클릭은 NULL (UNIQUE 는 NULL 끼리 겹쳐도 된다).
    event_id = Column(String(32), nullable=True)

    __table_args__ = (
        Index("ix_clicks_url_id_clicked_at", "url_id", "clicked_at"),
        Index("ux_clicks_event_id", "event_id", unique=True),
    )
