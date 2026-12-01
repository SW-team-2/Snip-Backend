"""add clicks.referrer_app

앱 안 브라우저(카카오톡·인스타그램 등)에서 열린 클릭의 앱 이름 (#65).
값이 없는 기존 행은 그대로 둔다(NULL = 앱 판별 없음).

Revision ID: 60060beaa7b7
Revises: 3d954ef3e0ca
Create Date: 2026-11-25 16:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '60060beaa7b7'
down_revision: Union[str, Sequence[str], None] = '3d954ef3e0ca'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("clicks", sa.Column("referrer_app", sa.String(length=20), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("clicks", "referrer_app")
