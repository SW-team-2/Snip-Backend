"""DB 모델.

2026-09-23 팀 회의 확정 스키마. DB 모델은 이 저장소에서 관리한다.
"""
from datetime import datetime

from sqlalchemy import (
    TIMESTAMP,
    ForeignKey,
    Index,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 유일하다. 한 닉네임 = 한 계정이며, 같은 닉네임으로 재진입한다.
    name: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP, server_default=func.now(), nullable=False
    )

    urls: Mapped[list["Url"]] = relationship(back_populates="user")


class Url(Base):
    __tablename__ = "urls"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    original_url: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP, server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)
    # soft delete. DELETE 엔드포인트는 v0.4 예정이지만 컬럼은 미리 둔다.
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)

    user: Mapped[User] = relationship(back_populates="urls")
    clicks: Mapped[list["Click"]] = relationship(back_populates="url")


class Click(Base):
    __tablename__ = "clicks"

    id: Mapped[int] = mapped_column(primary_key=True)
    url_id: Mapped[int] = mapped_column(ForeignKey("urls.id"), nullable=False)
    clicked_at: Mapped[datetime] = mapped_column(
        TIMESTAMP, server_default=func.now(), nullable=False
    )
    referrer: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # device / browser 는 수집만 하고 MVP 응답에는 포함하지 않는다.
    device: Mapped[str | None] = mapped_column(String(20), nullable=True)
    browser: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # 국가 판별 방식은 미정. 컬럼만 미리 확보한다.
    country_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    # sha256(ip + userAgent + 주간 salt). 원본 IP 는 저장하지 않는다.
    visitor_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    url: Mapped[Url] = relationship(back_populates="clicks")

    __table_args__ = (
        Index("ix_clicks_url_clicked", "url_id", "clicked_at"),
        Index("ix_clicks_visitor", "url_id", "visitor_hash"),
    )
