"""add urls.is_public

Revision ID: 5f2a8c1d7e34
Revises: d39062eec5ad
Create Date: 2026-12-08 12:00:00

링크 공개 여부. 기본은 공개.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5f2a8c1d7e34"
down_revision: str | Sequence[str] | None = "d39062eec5ad"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("urls", sa.Column("is_public", sa.Boolean(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("urls", "is_public")
