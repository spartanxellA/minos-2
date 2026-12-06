"""Verificación diaria de las fuentes de listas negras.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-06
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("watchlist_sources", sa.Column("health_status", sa.String(16), nullable=True))
    op.add_column("watchlist_sources", sa.Column("health_detail", sa.Text(), nullable=True))
    op.add_column("watchlist_sources", sa.Column("health_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("watchlist_sources", "health_checked_at")
    op.drop_column("watchlist_sources", "health_detail")
    op.drop_column("watchlist_sources", "health_status")
