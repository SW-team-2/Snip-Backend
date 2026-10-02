"""init: users / urls / clicks

Revision ID: 0001
Revises:
Create Date: 2026-09-28
"""
import sqlalchemy as sa

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(30), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_users_name", "users", ["name"], unique=True)

    op.create_table(
        "urls",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("original_url", sa.Text(), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(), nullable=True),
        sa.Column("deleted_at", sa.TIMESTAMP(), nullable=True),
    )
    op.create_index("ix_urls_user_id", "urls", ["user_id"])
    op.create_index("ix_urls_code", "urls", ["code"], unique=True)

    op.create_table(
        "clicks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("url_id", sa.Integer(), sa.ForeignKey("urls.id"), nullable=False),
        sa.Column("clicked_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
        sa.Column("referrer", sa.String(255), nullable=True),
        sa.Column("device", sa.String(20), nullable=True),
        sa.Column("browser", sa.String(30), nullable=True),
        sa.Column("country_code", sa.String(2), nullable=True),
        sa.Column("visitor_hash", sa.String(64), nullable=True),
    )
    op.create_index("ix_clicks_url_clicked", "clicks", ["url_id", "clicked_at"])
    op.create_index("ix_clicks_visitor", "clicks", ["url_id", "visitor_hash"])


def downgrade() -> None:
    op.drop_table("clicks")
    op.drop_table("urls")
    op.drop_table("users")
