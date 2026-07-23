"""Add durable one-time HH authorization tokens and exact reauth state.

Revision ID: 0003_hh_login_tokens
Revises: 0002_terminal_failure_timestamps
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0003_hh_login_tokens"
down_revision = "0002_terminal_failure_timestamps"
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)


_FORWARD_STATES = (
    "pending",
    "connected",
    "expired",
    "captcha",
    "reauth_required",
    "deleted",
)
_BACKWARD_STATES = (
    "pending",
    "connected",
    "expired",
    "captcha",
    "reconnect_required",
    "deleted",
)


def _state_check(values):
    return "state IN (%s)" % ", ".join("'%s'" % value for value in values)


def upgrade():
    op.create_table(
        "hh_login_tokens",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_hh_login_tokens_token_hash_sha256",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_hh_login_tokens_token_hash"),
    )
    op.create_index(
        "ix_hh_login_tokens_user_expires",
        "hh_login_tokens",
        ["user_id", "expires_at"],
        unique=False,
    )

    op.drop_constraint("hh_account_state", "hh_accounts", type_="check")
    op.execute(
        "UPDATE hh_accounts SET state = 'reauth_required' "
        "WHERE state = 'reconnect_required'"
    )
    op.alter_column(
        "hh_accounts",
        "state",
        existing_type=sa.String(length=18),
        type_=sa.String(length=15),
        existing_nullable=False,
        existing_server_default="pending",
    )
    op.create_check_constraint(
        "hh_account_state", "hh_accounts", _state_check(_FORWARD_STATES)
    )


def downgrade():
    op.drop_constraint("hh_account_state", "hh_accounts", type_="check")
    op.alter_column(
        "hh_accounts",
        "state",
        existing_type=sa.String(length=15),
        type_=sa.String(length=18),
        existing_nullable=False,
        existing_server_default="pending",
    )
    op.execute(
        "UPDATE hh_accounts SET state = 'reconnect_required' "
        "WHERE state = 'reauth_required'"
    )
    op.create_check_constraint(
        "hh_account_state", "hh_accounts", _state_check(_BACKWARD_STATES)
    )
    op.drop_index(
        "ix_hh_login_tokens_user_expires", table_name="hh_login_tokens"
    )
    op.drop_table("hh_login_tokens")
