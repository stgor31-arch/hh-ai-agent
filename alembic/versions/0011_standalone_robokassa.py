"""Add standalone account tokens and tenant-owned Robokassa orders.

Revision ID: 0011_standalone_robokassa
Revises: 0010_subscriptions_stars
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "0011_standalone_robokassa"
down_revision = "0010_subscriptions_stars"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_login_tokens",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("token_hash", name="uq_account_login_tokens_hash"),
        sa.CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_login_tokens_hash",
        ),
    )
    op.create_index(
        "ix_account_login_tokens_user_expires",
        "account_login_tokens",
        ["user_id", "expires_at"],
    )
    op.create_table(
        "robokassa_orders",
        sa.Column("inv_id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column("public_id", sa.String(64), nullable=False),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "quote_id",
            UUID(as_uuid=True),
            sa.ForeignKey("billing_quotes.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("currency", sa.String(8), nullable=False),
        sa.Column("gross_amount", sa.BigInteger(), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("receipt_reference", sa.String(255)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("public_id", name="uq_robokassa_orders_public"),
        sa.UniqueConstraint("quote_id", name="uq_robokassa_orders_quote"),
    )
    op.create_index(
        "ix_robokassa_orders_user_created",
        "robokassa_orders",
        ["user_id", "created_at"],
    )
    op.create_table(
        "account_checkout_tokens",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("session_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.UniqueConstraint("token_hash", name="uq_account_checkout_tokens_hash"),
        sa.CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$' AND "
            "session_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_checkout_tokens_hashes",
        ),
    )
    op.create_index(
        "ix_account_checkout_tokens_user_expires",
        "account_checkout_tokens",
        ["user_id", "expires_at"],
    )


def downgrade():
    op.drop_index(
        "ix_account_checkout_tokens_user_expires",
        table_name="account_checkout_tokens",
    )
    op.drop_table("account_checkout_tokens")
    op.drop_index(
        "ix_robokassa_orders_user_created", table_name="robokassa_orders"
    )
    op.drop_table("robokassa_orders")
    op.drop_index(
        "ix_account_login_tokens_user_expires",
        table_name="account_login_tokens",
    )
    op.drop_table("account_login_tokens")
