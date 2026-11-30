"""add clicks.event_id for write-behind deduplication

Revision ID: 7b1e4c2a9f10
Revises: 3d954ef3e0ca
Create Date: 2026-11-30 12:00:00

클릭 Write-behind(Redis Stream → click-writer)는 최소 1회 전달이다. 저장 뒤 ACK 전에 죽으면
같은 이벤트를 다시 처리하므로, Stream ID 를 UNIQUE 로 두고 ON CONFLICT DO NOTHING 으로 막는다.
기존 행은 NULL 이다 (PostgreSQL UNIQUE 는 NULL 을 서로 다른 값으로 본다).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7b1e4c2a9f10'
down_revision: Union[str, Sequence[str], None] = '3d954ef3e0ca'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # NULL 허용 컬럼 추가는 기존 행을 다시 쓰지 않아 큰 테이블에서도 바로 끝난다.
    op.add_column("clicks", sa.Column("event_id", sa.String(length=32), nullable=True))
    op.create_index("ux_clicks_event_id", "clicks", ["event_id"], unique=True)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ux_clicks_event_id", table_name="clicks")
    op.drop_column("clicks", "event_id")
