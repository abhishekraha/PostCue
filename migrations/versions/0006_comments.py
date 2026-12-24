"""Add comment inbox, replies, and per-post auto-reply settings

Revision ID: 0006_comments
Revises: 0005_creator_features
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0006_comments"
down_revision: Union[str, None] = "0005_creator_features"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("scheduled_posts") as batch_op:
        batch_op.add_column(
            sa.Column("auto_reply_mode", sa.String(length=20), nullable=False, server_default="OFF")
        )
        batch_op.add_column(
            sa.Column("auto_reply_keywords", sa.Text(), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("auto_reply_message", sa.Text(), nullable=False, server_default="")
        )

    with op.batch_alter_table("social_accounts") as batch_op:
        batch_op.add_column(sa.Column("comments_last_synced_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("comments_last_error", sa.Text(), nullable=True))

    op.create_table(
        "ig_comments",
        sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
        sa.Column(
            "account_id",
            sa.String(length=36),
            sa.ForeignKey("social_accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "post_id",
            sa.String(length=36),
            sa.ForeignKey("scheduled_posts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("ig_media_id", sa.String(length=255), nullable=True),
        sa.Column("ig_comment_id", sa.String(length=255), nullable=False, unique=True),
        sa.Column("parent_ig_comment_id", sa.String(length=255), nullable=True),
        sa.Column("author_username", sa.String(length=255), nullable=False),
        sa.Column("author_ig_user_id", sa.String(length=128), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("like_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ig_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("source", sa.String(length=32), nullable=False, server_default="graph_api"),
        sa.Column("raw_payload", sa.Text(), nullable=False, server_default="{}"),
    )
    op.create_index("ix_ig_comments_account_id", "ig_comments", ["account_id"])
    op.create_index("ix_ig_comments_post_id", "ig_comments", ["post_id"])
    op.create_index("ix_ig_comments_ig_media_id", "ig_comments", ["ig_media_id"])
    op.create_index("ix_ig_comments_parent_ig_comment_id", "ig_comments", ["parent_ig_comment_id"])

    op.create_table(
        "comment_replies",
        sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
        sa.Column(
            "comment_id",
            sa.String(length=36),
            sa.ForeignKey("ig_comments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            sa.String(length=36),
            sa.ForeignKey("social_accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("trigger", sa.String(length=20), nullable=False, server_default="MANUAL"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="PENDING"),
        sa.Column("ig_reply_id", sa.String(length=255), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("comment_id", name="uq_comment_replies_comment_id"),
    )
    op.create_index("ix_comment_replies_comment_id", "comment_replies", ["comment_id"])
    op.create_index("ix_comment_replies_account_id", "comment_replies", ["account_id"])


def downgrade() -> None:
    op.drop_index("ix_comment_replies_account_id", table_name="comment_replies")
    op.drop_index("ix_comment_replies_comment_id", table_name="comment_replies")
    op.drop_table("comment_replies")
    op.drop_index("ix_ig_comments_parent_ig_comment_id", table_name="ig_comments")
    op.drop_index("ix_ig_comments_ig_media_id", table_name="ig_comments")
    op.drop_index("ix_ig_comments_post_id", table_name="ig_comments")
    op.drop_index("ix_ig_comments_account_id", table_name="ig_comments")
    op.drop_table("ig_comments")

    with op.batch_alter_table("social_accounts") as batch_op:
        batch_op.drop_column("comments_last_error")
        batch_op.drop_column("comments_last_synced_at")

    with op.batch_alter_table("scheduled_posts") as batch_op:
        batch_op.drop_column("auto_reply_message")
        batch_op.drop_column("auto_reply_keywords")
        batch_op.drop_column("auto_reply_mode")
