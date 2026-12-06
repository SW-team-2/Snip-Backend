"""add urls.name

Revision ID: d39062eec5ad
Revises: 7b1e4c2a9f10
Create Date: 2026-12-05 12:00:00

링크 별명. 대시보드 링크 선택 목록에서 링크를 구분하는 데 쓴다 (#110).
값이 없는 기존 행은 그대로 둔다(NULL = 별명 없음).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d39062eec5ad"
down_revision: str | Sequence[str] | None = "7b1e4c2a9f10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("urls", sa.Column("name", sa.String(length=50), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("urls", "name")
