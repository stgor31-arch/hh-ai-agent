"""Add resumable, privacy-bounded account deletion requests.

Revision ID: 0012_admin_deletion
Revises: 0011_standalone_robokassa
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "0012_admin_deletion"
down_revision = "0011_standalone_robokassa"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_deletion_requests",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("stopped_at", sa.DateTime(timezone=True)),
        sa.Column("external_destroyed_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("completed_token_hash", sa.String(64)),
        sa.Column("trial_identity_digest", sa.String(64)),
        sa.Column("trial_digest_expires_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "user_id", name="uq_account_deletion_requests_user"
        ),
        sa.UniqueConstraint(
            "token_hash", name="uq_account_deletion_requests_token"
        ),
        sa.CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_deletion_requests_token_hash",
        ),
        sa.CheckConstraint(
            "completed_token_hash IS NULL OR "
            "completed_token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_account_deletion_requests_completed_token_hash",
        ),
        sa.CheckConstraint(
            "trial_identity_digest IS NULL OR "
            "trial_identity_digest ~ '^[0-9a-f]{64}$'",
            name="ck_account_deletion_requests_trial_digest",
        ),
        sa.CheckConstraint(
            "(trial_identity_digest IS NULL) = "
            "(trial_digest_expires_at IS NULL)",
            name="ck_account_deletion_requests_trial_digest_pair",
        ),
    )
    op.create_index(
        "ix_account_deletion_requests_expires",
        "account_deletion_requests",
        ["expires_at"],
    )
    op.create_index(
        "ix_account_deletion_requests_trial_expiry",
        "account_deletion_requests",
        ["trial_digest_expires_at"],
    )


def downgrade():
    op.drop_index(
        "ix_account_deletion_requests_trial_expiry",
        table_name="account_deletion_requests",
    )
    op.drop_index(
        "ix_account_deletion_requests_expires",
        table_name="account_deletion_requests",
    )
    op.drop_table("account_deletion_requests")
