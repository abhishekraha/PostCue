"""Add OAuth token validity and auto-renew columns to social_accounts

Revision ID: 0002_oauth_token_settings
Revises: 0001_initial_schema
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_oauth_token_settings"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("social_accounts") as batch_op:
        batch_op.add_column(
            sa.Column("token_validity_days", sa.Integer(), nullable=False, server_default="60")
        )
        batch_op.add_column(
            sa.Column("auto_renew_token", sa.Boolean(), nullable=False, server_default=sa.true())
        )


def downgrade() -> None:
    with op.batch_alter_table("social_accounts") as batch_op:
        batch_op.drop_column("auto_renew_token")
        batch_op.drop_column("token_validity_days")
