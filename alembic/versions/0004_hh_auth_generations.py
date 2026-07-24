"""Add durable HH authorization generations and runtime lifecycle.

Revision ID: 0004_hh_auth_generations
Revises: 0003_hh_login_tokens
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0004_hh_auth_generations"
down_revision = "0003_hh_login_tokens"
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)


def _status_type():
    return sa.Enum(
        "pending",
        "active",
        "completed",
        "revoked",
        "expired",
        "failed",
        name="hh_authorization_status",
        native_enum=False,
        create_constraint=True,
    )


def upgrade():
    op.add_column(
        "hh_accounts",
        sa.Column("auth_generation", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "hh_accounts",
        sa.Column("session_generation", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "hh_accounts",
        sa.Column("session_ciphertext_hash", sa.String(length=64)),
    )
    op.create_table(
        "hh_authorization_sessions",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("nonce_hash", sa.String(length=64), nullable=False),
        sa.Column("runtime_id", sa.String(length=128)),
        sa.Column(
            "status",
            _status_type(),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "generation > 0", name="ck_hh_authorization_generation"
        ),
        sa.CheckConstraint(
            "nonce_hash ~ '^[0-9a-f]{64}$'",
            name="ck_hh_authorization_nonce_sha256",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "generation", name="uq_hh_authorization_user_generation"
        ),
        sa.UniqueConstraint(
            "nonce_hash", name="uq_hh_authorization_nonce_hash"
        ),
        sa.UniqueConstraint(
            "runtime_id", name="uq_hh_authorization_runtime_id"
        ),
    )
    op.create_index(
        "ix_hh_authorization_status_expires",
        "hh_authorization_sessions",
        ["status", "expires_at"],
        unique=False,
    )
    # Legacy envelopes were tenant-bound but not purpose-bound. They must not
    # be accepted as HH storage state after this revision introduces AAD
    # purpose separation.
    op.execute(
        sa.text(
            """
            UPDATE hh_accounts
            SET encrypted_session = NULL,
                session_expires_at = NULL,
                state = 'reauth_required',
                last_error_code = 'reauth_required'
            WHERE encrypted_session IS NOT NULL
            """
        )
    )


def downgrade():
    op.drop_index(
        "ix_hh_authorization_status_expires",
        table_name="hh_authorization_sessions",
    )
    op.drop_table("hh_authorization_sessions")
    op.drop_column("hh_accounts", "session_ciphertext_hash")
    op.drop_column("hh_accounts", "session_generation")
    op.drop_column("hh_accounts", "auth_generation")
