"""Add durable display-runtime destruction outbox.

Revision ID: 0005_hh_destroy_outbox
Revises: 0004_hh_auth_generations
"""

from alembic import op
import sqlalchemy as sa


revision = "0005_hh_destroy_outbox"
down_revision = "0004_hh_auth_generations"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "hh_authorization_sessions",
        sa.Column(
            "destroy_pending",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "hh_authorization_sessions",
        sa.Column(
            "destroy_attempts",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "hh_authorization_sessions",
        sa.Column("destroy_last_error", sa.String(length=500)),
    )
    op.add_column(
        "hh_authorization_sessions",
        sa.Column("destroyed_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_hh_authorization_destroy_pending",
        "hh_authorization_sessions",
        ["destroy_pending", "updated_at"],
        unique=False,
    )


def downgrade():
    op.drop_index(
        "ix_hh_authorization_destroy_pending",
        table_name="hh_authorization_sessions",
    )
    op.drop_column("hh_authorization_sessions", "destroyed_at")
    op.drop_column("hh_authorization_sessions", "destroy_last_error")
    op.drop_column("hh_authorization_sessions", "destroy_attempts")
    op.drop_column("hh_authorization_sessions", "destroy_pending")
