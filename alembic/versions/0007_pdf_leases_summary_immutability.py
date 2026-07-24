"""Add durable PDF decode leases and confirmed-summary immutability.

Revision ID: 0007_pdf_leases_immutable
Revises: 0006_resume_summary_ai_claims
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0007_pdf_leases_immutable"
down_revision = "0006_resume_summary_ai_claims"
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)


def upgrade():
    op.create_table(
        "pdf_decode_leases",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("lease_token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "lease_token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_pdf_decode_leases_token_sha256",
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name="ck_pdf_decode_leases_positive_ttl",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_pdf_decode_leases_expires",
        "pdf_decode_leases",
        ["expires_at"],
    )
    op.create_index(
        "ix_pdf_decode_leases_user_expires",
        "pdf_decode_leases",
        ["user_id", "expires_at"],
    )

    for name in (
        "fk_vacancies_ai_claim_summary_user_resume",
        "fk_vacancies_confirmed_summary_user_resume",
    ):
        op.drop_constraint(name, "vacancies", type_="foreignkey")
    op.create_foreign_key(
        "fk_vacancies_confirmed_summary_user_resume",
        "vacancies",
        "resume_summary_versions",
        ["confirmed_summary_version_id", "user_id", "resume_id"],
        ["id", "user_id", "resume_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_vacancies_ai_claim_summary_user_resume",
        "vacancies",
        "resume_summary_versions",
        ["ai_claim_summary_version_id", "user_id", "resume_id"],
        ["id", "user_id", "resume_id"],
        ondelete="CASCADE",
    )

    op.execute(
        """
        CREATE FUNCTION reject_resume_summary_version_update()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION
                'confirmed resume summary versions are immutable'
                USING ERRCODE = '55000';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_resume_summary_versions_immutable
        BEFORE UPDATE ON resume_summary_versions
        FOR EACH ROW
        EXECUTE FUNCTION reject_resume_summary_version_update()
        """
    )


def downgrade():
    op.execute(
        "DROP TRIGGER trg_resume_summary_versions_immutable "
        "ON resume_summary_versions"
    )
    op.execute("DROP FUNCTION reject_resume_summary_version_update()")

    for name in (
        "fk_vacancies_ai_claim_summary_user_resume",
        "fk_vacancies_confirmed_summary_user_resume",
    ):
        op.drop_constraint(name, "vacancies", type_="foreignkey")
    op.create_foreign_key(
        "fk_vacancies_confirmed_summary_user_resume",
        "vacancies",
        "resume_summary_versions",
        ["confirmed_summary_version_id", "user_id", "resume_id"],
        ["id", "user_id", "resume_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_vacancies_ai_claim_summary_user_resume",
        "vacancies",
        "resume_summary_versions",
        ["ai_claim_summary_version_id", "user_id", "resume_id"],
        ["id", "user_id", "resume_id"],
        ondelete="RESTRICT",
    )

    op.drop_index(
        "ix_pdf_decode_leases_user_expires",
        table_name="pdf_decode_leases",
    )
    op.drop_index(
        "ix_pdf_decode_leases_expires",
        table_name="pdf_decode_leases",
    )
    op.drop_table("pdf_decode_leases")
