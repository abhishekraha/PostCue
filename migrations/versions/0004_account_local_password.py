"""Add local_password_hash column to social_accounts

Revision ID: 0004_account_local_password
Revises: 0003_app_settings
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_account_local_password"
down_revision: Union[str, None] = "0003_app_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("social_accounts") as batch_op:
        batch_op.add_column(sa.Column("local_password_hash", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("social_accounts") as batch_op:
        batch_op.drop_column("local_password_hash")
