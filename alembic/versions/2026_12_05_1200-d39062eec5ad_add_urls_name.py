"""add urls.name

링크 별명. 대시보드 링크 선택 목록에서 링크를 구분하는 데 쓴다 (#110).
값이 없는 기존 행은 그대로 둔다(NULL = 별명 없음).

Revision ID: d39062eec5ad
Revises: 60060beaa7b7
Create Date: 2026-12-05 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd39062eec5ad'
down_revision: Union[str, Sequence[str], None] = '60060beaa7b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("urls", sa.Column("name", sa.String(length=50), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("urls", "name")
